"""Kanal-Hub: Identität + Scope je Absender, serielle Verarbeitung je Konversation, Antwortversand."""

from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass, field

log = logging.getLogger("stan.channels")


@dataclass
class Inbound:
    channel: str
    peer: str                     # z. B. Telefonnummer oder "local"
    text: str
    attachments: list[tuple[str, bytes]] = field(default_factory=list)
    message_id: str | None = None
    is_group: bool = False
    group_id: str | None = None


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
        while True:
            msg, (scope, role), reply_fn = q.get()
            try:
                conv = self.app.sessions.get_or_create(msg.channel, msg.group_id or msg.peer, scope, role)
                reply = self.app.agent.handle(conv, msg.text, msg.attachments)
                reply_fn(reply.text)
            except Exception as exc:
                log.exception("Verarbeitung fehlgeschlagen")
                try:
                    reply_fn(f"Interner Fehler ({type(exc).__name__}). Details stehen im Log.")
                except Exception:
                    pass

    def notify_owner(self, text: str, *, push: str | None = None, push_kind: str = "reminders") -> bool:
        """Owner benachrichtigen: vollständiger Text per WhatsApp, optional neutraler Push (ohne Inhalt).

        Ist WhatsApp nicht erreichbar, wird immer ein neutraler Push versucht, damit nichts verloren geht."""
        delivered = False
        wa = self.get("whatsapp")
        for num in self.app.cfg.whatsapp.owner_numbers[:1]:
            if wa:
                try:
                    wa.send_text(num, text)
                    delivered = True
                except Exception as exc:
                    log.warning("Owner-Benachrichtigung fehlgeschlagen: %s", exc)
        pusher = self.app.push
        if pusher.enabled and (push or not delivered) and getattr(pusher.cfg, push_kind, True):
            pusher.send(push or "STAN: Neue Nachricht", "Details in WhatsApp oder in der STAN-Web-UI.",
                        click=pusher.cfg.review_url.split("#")[0])
        return delivered
