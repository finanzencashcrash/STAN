"""WhatsApp über den lokalen Baileys-Sidecar (sidecar/whatsapp). Kommunikation nur über 127.0.0.1 mit Token."""

from __future__ import annotations

import base64
import logging
import re

import httpx

from .base import Inbound

log = logging.getLogger("stan.whatsapp")
CHUNK = 3500


def to_whatsapp(text: str) -> str:
    """Markdown des Modells in WhatsApp-Schreibweise: fett ist hier *so*, Überschriften und benannte Links gibt es nicht."""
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


class WhatsAppChannel:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.whatsapp
        token = app.cfg.secrets.get("STAN_SIDECAR_TOKEN", "")
        self._http = httpx.Client(base_url=self.cfg.sidecar_url, timeout=30, headers={"X-Stan-Token": token})
        self._self_phone: str | None = None

    def self_phone(self) -> str | None:
        """Eigene Nummer des gekoppelten WhatsApp-Kontos (für den Self-Chat)."""
        if self._self_phone is None:
            try:
                self._self_phone = self._http.get("/self", timeout=3).json().get("phone") or None
            except Exception:
                return None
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

    def qr(self) -> dict:
        return self._http.get("/qr", timeout=5).json()

    def send_text(self, to: str, text: str) -> None:
        for part in split_message(to_whatsapp(text)):
            try:
                r = self._http.post("/send", json={"to": to, "text": part})
            except httpx.TimeoutException as exc:
                raise TimeoutError("Sidecar-Timeout beim Senden – Zustellung unklar") from exc
            if r.status_code >= 400:
                raise RuntimeError(f"Senden fehlgeschlagen: {r.text[:200]}")

    def send_voice(self, to: str, ogg: bytes) -> None:
        r = self._http.post("/send_voice", json={"to": to, "ogg_b64": base64.b64encode(ogg).decode()}, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"Sprachnachricht fehlgeschlagen: {r.text[:200]}")

    def send_media(self, to: str, filename: str, data: bytes, mime: str, caption: str = "") -> None:
        """Bild (inline) oder Dokument (PDF) senden."""
        r = self._http.post("/send_media", json={"to": to, "b64": base64.b64encode(data).decode(), "mimetype": mime,
                                                  "filename": filename, "caption": caption}, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"Datei senden fehlgeschlagen: {r.text[:200]}")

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

    def handle_inbound(self, payload: dict) -> bool:
        """Vom Sidecar gemeldete Nachricht verarbeiten (Aufruf aus dem Web-Endpoint)."""
        attachments = []
        media = payload.get("media") or {}
        if media.get("data_b64"):
            data = base64.b64decode(media["data_b64"])
            if len(data) <= self.cfg.max_media_mb * 1024 * 1024:
                attachments.append((media.get("filename") or "datei", data))
        peer = "".join(ch for ch in str(payload.get("from", "")) if ch.isdigit())
        quoted = payload.get("quoted") or {}
        is_group = bool(payload.get("is_group"))
        reply_to = payload.get("reply_jid") or (payload.get("chat_id") if is_group else None) or peer
        msg = Inbound(channel="whatsapp", peer=peer, text=payload.get("text") or "", attachments=attachments,
                      message_id=payload.get("message_id"), is_group=is_group,
                      group_id=payload.get("chat_id") if is_group else None,
                      quoted=(quoted.get("text") or None) if isinstance(quoted, dict) else None,
                      self_chat=bool(payload.get("self_chat")) and not is_group,
                      voice=bool(media.get("voice")) and bool(attachments), reply_to=reply_to)

        def reply(text: str) -> None:
            self.typing(reply_to, False)
            self.send_text(reply_to, text)

        accepted = self.app.channels.submit(msg, reply)
        if accepted:
            self.typing(reply_to, True)
        return accepted
