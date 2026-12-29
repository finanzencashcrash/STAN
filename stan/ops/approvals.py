"""Freigabedienst (Blueprint §7).

- Jede Aktion wird vollständig aufgelöst und als unveränderliche Revision mit Payload-Hash gespeichert.
- Nur authentifizierte Owner-Kanäle dürfen entscheiden (Web-Session, WhatsApp-Owner-JID, lokale CLI).
- Einmalfreigabe wird atomar für genau eine execution_id geclaimt (Doppelklick-sicher).
- Inhalt geändert => neue Revision, alte Revision wird widerrufen.
"""

from __future__ import annotations

import json
import secrets
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..util import iso, new_id, payload_hash, utcnow
from .db import Database

OWNER_CHANNELS = {"web_session", "whatsapp_owner", "cli_local"}
# Eine Freigabe gilt genau für das Gezeigte; er liest sie oft erst Stunden später
DEFAULT_TTL_MIN = 24 * 60
UNATTENDED_TTL_MIN = 48 * 60
UNATTENDED: ContextVar[bool] = ContextVar("stan_unattended", default=False)
ALL_AT_ONCE = "gilt für alle"
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class ApprovalError(Exception):
    pass


@dataclass
class Approval:
    approval_id: str
    action_id: str
    revision: int
    operation: str
    summary: str
    preview: str
    payload: dict
    payload_sha256: str
    target_state_sha256: str | None
    scope: str
    short_code: str
    decision: str
    expires_at: str
    consumed_by_execution_id: str | None
    again: bool = False  # genau das lag dem Owner schon vor: noch offen oder von ihm abgelehnt

    def until(self) -> str:
        """Ablauf als Ortszeit für die Nachricht an den Owner."""
        from ..util import BERLIN
        t = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00")).astimezone(BERLIN)
        return t.strftime("%H:%M Uhr" if t.date() == datetime.now(BERLIN).date() else "%d.%m. %H:%M Uhr")

    @classmethod
    def from_row(cls, r) -> "Approval":
        return cls(r["approval_id"], r["action_id"], r["revision"], r["operation"], r["summary"], r["preview"],
                   json.loads(r["payload"]), r["payload_sha256"], r["target_state_sha256"], r["scope"],
                   r["short_code"], r["decision"], r["expires_at"], r["consumed_by_execution_id"])


def approval_text(a: Approval, whole: bool = False) -> str:
    """Die Freigabefrage, wie der Owner sie sieht. whole: Das „ja“ gilt für den ganzen Auftrag (PC)."""
    from ..util import clip
    op = a.payload.get("operation") or ""
    # Eine Mail muss man ganz lesen können, seitenlanger Programmtext hilft niemandem beim Entscheiden
    room = 700 if op.startswith("pc.") else 1500 if op.startswith("skill") else 6000
    detail = "" if op == "calendar.create" else f"\n{clip(a.preview, room, 'gekürzt, alles steht in der Web-Oberfläche unter Freigaben' if room < 6000 else 'Vorschau gekürzt, ausgeführt wird alles')}"
    if whole:
        detail += "\nDas „ja“ gilt auch für alle weiteren Schritte dieses Auftrags auf dem PC. Mails und Nachrichten an andere frage ich trotzdem einzeln."
    return f"Noch nicht ausgeführt. Freigabe nötig: {a.summary}{detail}\n„ja“ oder „nein“ genügt (auch 'ok {a.short_code}', gültig bis {a.until()})"


def action_payload(operation: str, args: dict, scope: str) -> dict:
    return {"operation": operation, "args": args, "scope": scope}


class Approvals:
    def __init__(self, db: Database, audit=None, ttl_minutes: int = DEFAULT_TTL_MIN):
        self.db = db
        self.audit = audit
        self.ttl = timedelta(minutes=ttl_minutes)
        self.cut_off: set[str] = set()  # entschieden, aber der Neustart kam, bevor der Owner davon erfuhr

    def request(self, *, operation: str, args: dict, scope: str, summary: str, preview: str,
                target_state_sha256: str | None = None, action_id: str | None = None) -> Approval:
        payload = action_payload(operation, args, scope)
        ph = payload_hash(payload)
        now = utcnow()
        with self.db.tx() as c:
            # Identische offene Anfrage wiederverwenden statt Freigabeflut.
            row = c.execute(
                "SELECT * FROM approvals WHERE payload_sha256=? AND decision='pending' AND expires_at>?",
                (ph, iso(now))).fetchone()
            if row:
                a = Approval.from_row(row)
                a.again = True
                return a
            last = c.execute("SELECT decision FROM approvals WHERE payload_sha256=? ORDER BY rowid DESC LIMIT 1", (ph,)).fetchone()
            revision = 1
            if action_id:
                prev = c.execute("SELECT MAX(revision) m FROM approvals WHERE action_id=?", (action_id,)).fetchone()
                revision = (prev["m"] or 0) + 1
                c.execute("UPDATE approvals SET decision='revoked', decided_at=? "
                          "WHERE action_id=? AND decision='pending'", (iso(now), action_id))
            else:
                action_id = new_id("act")
            approval_id = new_id("apr")
            code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(5))
            c.execute(
                "INSERT INTO approvals(approval_id, action_id, revision, operation, summary, preview, payload, "
                "payload_sha256, target_state_sha256, scope, short_code, created_at, expires_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (approval_id, action_id, revision, operation, summary, preview,
                 json.dumps(payload, ensure_ascii=False), ph, target_state_sha256, scope, code,
                 iso(now), iso(now + (timedelta(minutes=UNATTENDED_TTL_MIN) if UNATTENDED.get() else self.ttl))))
            row = c.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
        if self.audit:
            self.audit.write(actor_role="system", operation="approval.request", scope=scope, status="ok",
                             target_ref=approval_id, after_hash=ph)
        a = Approval.from_row(row)
        a.again = bool(last) and last["decision"] == "denied"
        return a

    def get(self, approval_id: str) -> Approval | None:
        r = self.db.one("SELECT * FROM approvals WHERE approval_id=?", (approval_id,))
        return Approval.from_row(r) if r else None

    def by_code(self, code: str) -> Approval | None:
        for r in self.db.query("SELECT * FROM approvals WHERE short_code=? ORDER BY created_at DESC", (code.upper(),)):
            if r["decision"] == "pending" or r["approval_id"] in self.cut_off:
                return Approval.from_row(r)
        return None

    def reopen(self, since: str) -> None:
        """Nach einem Neustart: Entscheidungen, die in der unterbrochenen Nachricht schon gefallen sind, gelten beim zweiten Anlauf derselben Nachricht wieder als offen.
        Ausgeführt wird trotzdem nichts doppelt, das weiß der Executor."""
        self.cut_off |= {r["approval_id"] for r in self.db.query("SELECT approval_id FROM approvals WHERE decision IN ('approved','denied') AND decided_at>=?", (since,))}

    def resume_after(self, approval_id: str, foreign: bool = True, pc: bool = False) -> None:
        """Hinter dieser Freigabe wartet noch Arbeit: Nach dem „ja“ macht STAN dort weiter. foreign: Bis dahin wurde schon Fremdes gelesen. pc: So gefragt, dass das „ja“
        für alle weiteren Schritte des Auftrags auf dem PC gilt."""
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (f"weiter:{approval_id}", ("fremd" if foreign else "direkt") + ("+pc" if pc else "")))

    def resumes(self, approval_id: str) -> str | None:
        """„fremd“ oder „direkt“, wenn nach dem „ja“ weitergearbeitet wird, mit „+pc“, wenn es für den PC im ganzen Auftrag gilt. Sonst None."""
        r = self.db.one("SELECT value FROM meta WHERE key=?", (f"weiter:{approval_id}",))
        return r["value"] if r else None

    def withdraw(self, approval_ids: list[str], why: str) -> list[Approval]:
        """Offene Anfragen zurückziehen: Damit geschieht nichts mehr. Das darf auch STAN selbst, erteilen kann er eine Freigabe nie."""
        out = []
        for i in approval_ids:
            with self.db.tx() as c:
                if not c.execute("UPDATE approvals SET decision='revoked', decided_at=?, actor_id=? WHERE approval_id=? AND decision='pending'", (iso(), why[:80], i)).rowcount:
                    continue
            a = self.get(i)
            out.append(a)
            if self.audit:
                self.audit.write(actor_role="system", operation="approval.withdraw", scope=a.scope, status="ok", target_ref=i)
        return out

    def pending(self) -> list[Approval]:
        return [Approval.from_row(r) for r in self.db.query(
            "SELECT * FROM approvals WHERE (decision='pending' OR approval_id IN (SELECT value FROM json_each(?))) AND expires_at>? ORDER BY created_at", (json.dumps([*self.cut_off]), iso()))]

    def decide(self, approval_id: str, *, approve: bool, actor_id: str, channel: str,
               expected_payload_sha256: str | None = None) -> Approval:
        if channel not in OWNER_CHANNELS:
            raise ApprovalError(f"Kanal {channel!r} darf nicht freigeben")
        now = iso()
        with self.db.tx() as c:
            r = c.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
            if not r:
                raise ApprovalError("Freigabe unbekannt")
            if approval_id in self.cut_off and r["decision"] == ("approved" if approve else "denied"):
                self.cut_off.discard(approval_id)
                return Approval.from_row(r)
            if r["decision"] != "pending":
                raise ApprovalError(f"Freigabe bereits {r['decision']}")
            if r["expires_at"] <= now:
                raise ApprovalError("Freigabe abgelaufen")
            if expected_payload_sha256 and expected_payload_sha256 != r["payload_sha256"]:
                raise ApprovalError("Inhalt hat sich geändert – neue Prüfung nötig")
            c.execute("UPDATE approvals SET decision=?, actor_id=?, authenticated_channel=?, decided_at=? "
                      "WHERE approval_id=? AND decision='pending'",
                      ("approved" if approve else "denied", actor_id, channel, now, approval_id))
            r = c.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
        if self.audit:
            self.audit.write(actor_role="owner", operation="approval.decide", scope=r["scope"],
                             status=r["decision"], target_ref=approval_id, approval_ref=approval_id)
        return Approval.from_row(r)

    def claim(self, approval_id: str, *, operation: str, args: dict, scope: str, execution_id: str,
              current_target_sha256: str | None, resumed: bool = False) -> Approval:
        """Prüft Actor/Ablauf/Widerruf/Scope/Payload/Zielzustand und claimt atomar."""
        ph = payload_hash(action_payload(operation, args, scope))
        now = iso()
        with self.db.tx() as c:
            r = c.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
            if not r:
                raise ApprovalError("Freigabe unbekannt")
            if r["decision"] != "approved":
                raise ApprovalError(f"Freigabe nicht erteilt ({r['decision']})")
            if r["authenticated_channel"] not in OWNER_CHANNELS:
                raise ApprovalError("Freigabe stammt nicht aus einem Owner-Kanal")
            if r["expires_at"] <= now:
                raise ApprovalError("Freigabe abgelaufen")
            if r["payload_sha256"] != ph or r["scope"] != scope:
                raise ApprovalError("Payload/Scope weicht von der freigegebenen Revision ab")
            if r["target_state_sha256"] and r["target_state_sha256"] != current_target_sha256 and not resumed:  # beim zweiten Anlauf stammt die Änderung vom ersten
                raise ApprovalError("Zielzustand hat sich seit der Freigabe geändert")
            cur = c.execute("UPDATE approvals SET consumed_by_execution_id=? "
                            "WHERE approval_id=? AND consumed_by_execution_id IS NULL", (execution_id, approval_id))
            if cur.rowcount != 1:
                raise ApprovalError("Freigabe wurde bereits verwendet")
            r = c.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
        return Approval.from_row(r)
