"""Kanal-Hub: Identität + Scope je Absender, serielle Verarbeitung je Konversation, Antwortversand."""

from __future__ import annotations

import logging
import queue
import random
import re
import threading
import time
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

log = logging.getLogger("stan.channels")

# Befehle und Freigabecodes werden nie mit anderen Nachrichten zusammengefasst
NO_MERGE = re.compile(r"^\s*([/!]\w+|(ok|ja|freigeben|nein|ablehnen)\s+[A-Z2-9]{5}\s*$|(fertig|stopp?|ende)\W*$)", re.I)
PROGRESS = ["Bin noch dran.", "Dauert einen Moment länger. Ich melde mich gleich."]  # weiß nichts vom Gespräch: keine Sprüche


@dataclass
class Inbound:
    channel: str
    peer: str                     # z. B. Telefonnummer oder "local"
    text: str
    attachments: list[tuple[str, bytes]] = field(default_factory=list)
    message_id: str | None = None
    is_group: bool = False
    group_id: str | None = None
    quoted: str | None = None     # Text der zitierten Nachricht (Antwort auf …)
    self_chat: bool = False       # WhatsApp „Nachricht an dich selbst“ (nur vom Sidecar gesetzt)
    voice: bool = False           # Anhang ist eine Sprachnachricht -> transkribieren statt ablegen
    reply_to: str | None = None   # Kanaladresse für Zwischenmeldungen/Sprachantwort


def mergeable(msg: Inbound) -> bool:
    return bool(msg.text.strip()) and not msg.attachments and not msg.voice and not NO_MERGE.match(msg.text)


class ChannelHub:
    def __init__(self, app):
        self.app = app
        self.channels: dict[str, object] = {}
        self._queues: dict[str, queue.Queue] = {}
        self._lock = threading.Lock()

    def register(self, name: str, channel) -> None:
        self.channels[name] = channel

    def get(self, name: str):
        return self.channels.get(name)

    def status(self) -> dict:
        out = {}
        for name, ch in self.channels.items():
            try:
                out[name] = ch.status()
            except Exception as exc:
                out[name] = f"Fehler: {exc}"
        return out or "keine"

    def resolve_identity(self, msg: Inbound) -> tuple[str, str] | None:
        """(scope, role) oder None = ignorieren. Fremde bekommen nie Owner-Kontext."""
        cfg = self.app.cfg.whatsapp
        if msg.channel in ("web", "cli"):
            return "owner", "owner"
        if msg.channel == "whatsapp":
            if msg.self_chat and cfg.self_chat and not msg.is_group:
                return "owner", "owner"
            if msg.is_group:
                if msg.group_id not in cfg.allow_groups or msg.peer not in cfg.owner_numbers:
                    return None
                return "owner", "owner"
            if msg.peer in cfg.owner_numbers:
                return "owner", "owner"
            person = cfg.shared_contacts.get(msg.peer)
            if person:
                pid = person if person.startswith("person_") else f"person_{person}"
                return pid, "shared"
        return None

    def dedupe(self, msg: Inbound) -> bool:
        if not msg.message_id:
            return False
        key = f"msg:{msg.channel}:{msg.message_id}"
        with self.app.db.tx() as c:
            if c.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone():
                return True
            c.execute("INSERT INTO meta(key, value) VALUES (?, '1')", (key,))
        return False

    def submit(self, msg: Inbound, reply_fn) -> bool:
        """Nachricht einreihen; Verarbeitung seriell je Absender in eigenem Thread."""
        ident = self.resolve_identity(msg)
        if ident is None:
            log.info("ignoriere Nachricht von nicht autorisiertem Absender auf %s", msg.channel)
            return False
        if self.dedupe(msg):
            return False
        key = f"{msg.channel}:{msg.group_id or msg.peer}"
        with self._lock:
            q = self._queues.get(key)
            if q is None:
                q = queue.Queue()
                self._queues[key] = q
                threading.Thread(target=self._drain, args=(key, q), daemon=True, name=f"conv-{key}").start()
        q.put((msg, ident, reply_fn))
        return True

    def _drain(self, key: str, q: queue.Queue) -> None:
        pending = None
        while True:
            msg, ident, reply_fn = pending or q.get()
            pending = None
            wait = self.app.cfg.whatsapp.debounce_s if msg.channel == "whatsapp" else 0
            if wait > 0 and mergeable(msg):
                # Kurz warten: „Hey“ + „kannst du…“ + „und morgen?“ werden ein Turn statt drei
                while True:
                    try:
                        nxt = q.get(timeout=wait)
                    except queue.Empty:
                        break
                    if mergeable(nxt[0]) and nxt[1] == ident:
                        n = nxt[0]
                        msg = replace(msg, text=f"{msg.text}\n{n.text}", message_id=n.message_id,
                                      quoted=msg.quoted or n.quoted)
                        reply_fn = nxt[2]
                    else:
                        pending = nxt
                        break
            self._process(msg, ident, reply_fn)

    def _process(self, msg: Inbound, ident: tuple[str, str], reply_fn) -> None:
        scope, role = ident
        ch = self.get(msg.channel)
        started = time.monotonic()
        timer = None
        after = self.app.cfg.whatsapp.progress_after_s if msg.channel == "whatsapp" else 0
        if after > 0 and msg.reply_to and hasattr(ch, "progress"):
            timer = threading.Timer(after, lambda: ch.progress(msg.reply_to, random.choice(PROGRESS)))
            timer.daemon = True
            timer.start()
        try:
            conv = self.app.sessions.get_or_create(msg.channel, msg.group_id or msg.peer, scope, role)
            text, attachments, spoken = msg.text, msg.attachments, False
            if msg.voice and attachments:
                heard, problem = self._transcribe(attachments[0])
                if problem:
                    reply_fn(problem)
                    return
                text, attachments, spoken = (f"{text}\n{heard}".strip() if text else heard), [], True
            reply = self.app.agent.handle(conv, text, attachments, quoted=msg.quoted)
            if timer:
                timer.cancel()
            reply_fn(f"Verstanden: „{text}“\n\n{reply.text}" if spoken else reply.text)
            self._send_files(ch, msg, reply)
            n = self.app.cfg.notify  # für eigene Nachrichten (Chat mit dir selbst) meldet WhatsApp am Handy nichts
            if role == "owner" and msg.channel == "whatsapp" and n.answers and not getattr(reply, "handed_over", False) and time.monotonic() - started >= n.answers_after_s:
                self.app.push.send("STAN: Fertig", "Die Antwort steht in WhatsApp.")
            if spoken and hasattr(ch, "send_voice") and self.app.voice.can_speak():
                try:
                    ch.send_voice(msg.reply_to or msg.peer, self.app.voice.synthesize(reply.text))
                except Exception as exc:
                    log.warning("Sprachantwort fehlgeschlagen: %s", exc)
        except Exception as exc:
            log.exception("Verarbeitung fehlgeschlagen")
            try:
                reply_fn(f"Interner Fehler ({type(exc).__name__}). Details stehen im Log.")
            except Exception:
                pass
        finally:
            if timer:
                timer.cancel()

    def _send_files(self, ch, msg, reply) -> None:
        for name, data, mime in getattr(reply, "files", None) or []:
            try:
                if hasattr(ch, "send_media"):
                    ch.send_media(msg.reply_to or msg.peer, name, data, mime)
            except Exception as exc:
                log.warning("Datei %s nicht gesendet: %s", name, exc)

    def _transcribe(self, att: tuple[str, bytes]) -> tuple[str, str | None]:
        voice = self.app.voice
        if not voice.can_transcribe():
            return "", "Sprachnachricht erhalten, aber ohne lokale Transkription kann ich sie nicht hören " \
                       "(pip install 'stan[stt]'). Bis dahin bitte tippen."
        try:
            heard = voice.transcribe(att[1], att[0])
        except Exception as exc:
            log.warning("Transkription fehlgeschlagen: %s", exc)
            return "", f"Transkription fehlgeschlagen ({type(exc).__name__}). Bitte nochmal oder tippen."
        if not heard:
            return "", "Nichts Verständliches gehört. Rauschen ist kein Auftrag."
        return heard, None

    def _owner_conv(self):
        """Das Gespräch, in dem der Owner zuletzt per WhatsApp geschrieben hat (dort antwortet er auch auf Meldungen)."""
        return next((c for c in self.app.sessions.list() if c.role == "owner" and c.channel == "whatsapp"), None)

    def notify_owner(self, text: str, *, push: str | None = None, push_kind: str = "reminders", files=None,
                     remember: bool | str = True) -> bool:
        """Owner benachrichtigen: vollständiger Text per WhatsApp, optional neutraler Push (ohne Inhalt).
        Die Meldung kommt in den Gesprächsverlauf, damit „erledigt“, „ja“ oder „schreib ihm“ danach Bezug hat.
        remember als Text: nur dieser Teil kommt in den Verlauf (Kairos-Daten bleiben draußen).

        Ist WhatsApp nicht erreichbar, wird immer ein neutraler Push versucht, damit nichts verloren geht."""
        delivered = False
        wa = self.get("whatsapp")
        target = wa.owner_target() if wa and hasattr(wa, "owner_target") else \
            (self.app.cfg.whatsapp.owner_numbers[:1] or [None])[0]
        for num in [target] if target else []:
            if wa:
                try:
                    wa.send_text(num, text)
                    delivered = True
                    if files:
                        self._send_files(wa, Inbound("whatsapp", num, "", reply_to=num), SimpleNamespace(files=files))
                except Exception as exc:
                    log.warning("Owner-Benachrichtigung fehlgeschlagen: %s", exc)
        if delivered and remember:
            try:
                c = self._owner_conv()
                if c:
                    self.app.sessions.add(c.conv_id, "assistant", (remember if isinstance(remember, str) else text)[:1800], {"announce": False, "notice": True})
            except Exception as exc:
                log.warning("Meldung nicht im Verlauf: %s", exc)
        pusher = self.app.push
        if pusher.enabled and (push or not delivered) and getattr(pusher.cfg, push_kind, True):
            pusher.send(push or "STAN: Neue Nachricht", "Details in WhatsApp oder in der STAN-Web-UI.",
                        click=pusher.cfg.review_url.split("#")[0])
        return delivered
