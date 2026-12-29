"""WhatsApp über den lokalen Baileys-Sidecar (sidecar/whatsapp). Kommunikation nur über 127.0.0.1 mit Token."""

from __future__ import annotations

import base64
import logging
import re

import httpx

from .base import Inbound, Unsendable

log = logging.getLogger("stan.whatsapp")
CHUNK = 3500


TABLE = re.compile(r"(?m)^[ \t]*\|.+\|[ \t]*\n[ \t]*\|(?:[ \t]*:?-{2,}:?[ \t]*\|)+[ \t]*(?:\n[ \t]*\|.*\|[ \t]*)*$")


def _rows(m: re.Match) -> str:
    """Eine Markdown-Tabelle als Zeilen: Auf dem Handy wären es sonst nur Striche und Balken."""
    head, _, *rows = [[c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))] for line in m.group(0).splitlines()]
    return "\n".join(["*" + " · ".join(c.replace("*", "") for c in head if c) + "*", *("• " + " · ".join(c for c in r if c) for r in rows)])


def to_whatsapp(text: str) -> str:
    """Markdown des Modells in WhatsApp-Schreibweise: fett ist hier *so*, Überschriften und benannte Links gibt es nicht."""
    text = TABLE.sub(_rows, text)
    text = re.sub(r"(?m)^#{1,6}\s+(.+?)\s*#*$", lambda m: "*" + m.group(1).replace("*", "") + "*", text)
    text = re.sub(r"\*{2,3}(?=\S)([^*\n]+?)(?<=\S)\*{2,3}", r"*\1*", text)
    return re.sub(r"(?<!!)\[([^\]\n]+)\]\((https?://[^\s)]+)\)", lambda m: m.group(2) if m.group(1) == m.group(2) else f"{m.group(1)}: {m.group(2)}", text)


def split_message(text: str, size: int = CHUNK) -> list[str]:
    parts, cur = [], ""
    for para in text.split("\n"):
        while len(para) > size:
            parts.append((cur + "\n" + para[:size]).strip() if cur else para[:size])
            cur, para = "", para[size:]
        if len(cur) + len(para) + 1 > size:
            parts.append(cur.strip())
            cur = para
        else:
            cur = f"{cur}\n{para}" if cur else para
    if cur.strip():
        parts.append(cur.strip())
    return parts or [""]


def _bytes(b64: str | None) -> bytes | None:
    """Eine mitgeschickte Datei. None: keine da oder unterwegs beschädigt."""
    try:
        return base64.b64decode(b64) if b64 else None
    except ValueError:
        return None


class WhatsAppChannel:
    keyed = True  # der Sidecar erkennt eine Wiederholung an ihrer Kennung und schickt nichts doppelt

    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.whatsapp
        token = app.cfg.secrets.get("STAN_SIDECAR_TOKEN", "")
        self._http = httpx.Client(base_url=self.cfg.sidecar_url, timeout=30, headers={"X-Stan-Token": token})
        self._self_phone: str | None = None

    def self_phone(self) -> str | None:
        """Eigene Nummer des gekoppelten WhatsApp-Kontos (für den Self-Chat). Gemerkt, damit Meldungen auch bei getrennter Verbindung ein Ziel haben."""
        if self._self_phone is None:
            db = self.app.db
            try:
                self._self_phone = self._http.get("/self", timeout=3).json().get("phone") or None
            except Exception:
                pass
            if self._self_phone:
                with db.tx() as c:
                    c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('wa_self', ?)", (self._self_phone,))
            else:
                row = db.one("SELECT value FROM meta WHERE key='wa_self'")
                return row["value"] if row else None
        return self._self_phone

    def owner_target(self) -> str | None:
        if self.cfg.owner_numbers:
            return self.cfg.owner_numbers[0]
        return self.self_phone() if self.cfg.self_chat else None

    def status(self) -> str:
        try:
            return self._http.get("/status", timeout=3).json().get("state", "unbekannt")
        except Exception:
            return "Sidecar nicht erreichbar"

    def connected(self) -> bool:
        return self.status() == "open"

    def qr(self) -> dict:
        return self._http.get("/qr", timeout=5).json()

    def _post(self, path: str, body: dict, key: str | None, timeout: float) -> None:
        try:
            r = self._http.post(path, json={**body, **({"key": key} if key else {})}, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise TimeoutError("Sidecar-Timeout beim Senden – Zustellung unklar") from exc
        if r.status_code in (400, 413):
            raise Unsendable(r.text[:200])
        if r.status_code >= 400:
            raise RuntimeError(f"Senden fehlgeschlagen: {r.text[:200]}")

    def send_text(self, to: str, text: str, key: str | None = None) -> None:
        for n, part in enumerate(split_message(to_whatsapp(text))):
            self._post("/send", {"to": to, "text": part}, key and f"{key}-{n}", 30)

    def send_voice(self, to: str, ogg: bytes) -> None:
        self._post("/send_voice", {"to": to, "ogg_b64": base64.b64encode(ogg).decode()}, None, 60)

    def send_media(self, to: str, filename: str, data: bytes, mime: str, caption: str = "", key: str | None = None) -> None:
        """Bild (inline) oder Dokument (PDF) senden."""
        self._post("/send_media", {"to": to, "b64": base64.b64encode(data).decode(), "mimetype": mime, "filename": filename, "caption": caption}, key, 180)

    def progress(self, to: str, text: str) -> None:
        """Zwischenmeldung bei langen Turns; danach wieder „schreibt …“."""
        try:
            self.send_text(to, text)
            self.typing(to, True)
        except Exception as exc:
            log.debug("Zwischenmeldung fehlgeschlagen: %s", exc)

    def typing(self, to: str, on: bool) -> None:
        try:
            self._http.post("/typing", json={"to": to, "on": on}, timeout=3)
        except Exception:
            pass

    def replier(self, to: str):
        def reply(text: str) -> None:
            self.typing(to, False)
            self.send_text(to, text)
        return reply

    def concerns(self, payload: dict) -> bool:
        """Gilt diese Nachricht STAN? Der Helfer fragt vorher, damit private Post ungelesen und unberührt bleibt."""
        is_group, quoted = bool(payload.get("is_group")), payload.get("quoted") or {}
        return self.app.channels.wants(Inbound(channel="whatsapp", peer="".join(ch for ch in str(payload.get("from", "")) if ch.isdigit()), text=payload.get("text") or "",
                                               is_group=is_group, group_id=payload.get("chat_id") if is_group else None, quoted=quoted.get("text") if isinstance(quoted, dict) else None))

    def handle_inbound(self, payload: dict) -> bool:
        """Vom Sidecar gemeldete Nachricht verarbeiten (Aufruf aus dem Web-Endpoint)."""
        attachments, problem = [], None
        media = payload.get("media") or {}
        name = media.get("filename") or "datei"
        too_large = f"„{name}“ ist zu groß für WhatsApp (über {self.cfg.max_media_mb} MB). Leg die Datei auf dem PC ab und sag mir, wo sie liegt."
        data = _bytes(media.get("data_b64"))
        if data is not None:
            if len(data) <= self.cfg.max_media_mb * 1024 * 1024:
                attachments.append((name, data))
            else:
                problem = too_large
        elif media:
            problem = too_large if media.get("too_large") else f"„{name}“ ließ sich von WhatsApp nicht abrufen. Bitte noch einmal schicken."
        peer = "".join(ch for ch in str(payload.get("from", "")) if ch.isdigit())
        quoted = payload.get("quoted") or {}
        is_group = bool(payload.get("is_group"))
        reply_to = payload.get("reply_jid") or (payload.get("chat_id") if is_group else None) or peer
        msg = Inbound(channel="whatsapp", peer=peer, text=payload.get("text") or "", attachments=attachments,
                      message_id=payload.get("message_id"), is_group=is_group,
                      group_id=payload.get("chat_id") if is_group else None,
                      quoted=(quoted.get("text") or None) if isinstance(quoted, dict) else None,
                      self_chat=bool(payload.get("self_chat")) and not is_group,
                      voice=bool(media.get("voice")) and bool(attachments), reply_to=reply_to, problem=problem)
        accepted = self.app.channels.submit(msg, self.replier(reply_to))
        if accepted:
            self.typing(reply_to, True)
        return accepted
