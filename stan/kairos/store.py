"""Getrennter Speicher für den Kairos-Stand und STANs Eingangs-Warteschlange.

Wie beim Lebensplan: eigene Datei (ROOT/kairos/kairos.sqlite, 0600), nicht im Gedächtnis, nicht in der Suche,
nicht im Chatverlauf. Nur der Besitzer (Selbstchat, Web, CLI) bekommt Inhalte zu sehen.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from pathlib import Path

from ..sqlite import Connection
from ..util import cell, iso, shaped, utcnow

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS snapshot (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL, received_at TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
         created_at TEXT NOT NULL, delivered_at TEXT, inbox_ids TEXT NOT NULL DEFAULT '[]')""",
    "CREATE TABLE IF NOT EXISTS notified (key TEXT PRIMARY KEY, at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS pending (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL, at TEXT NOT NULL)",
]


_ROW, _PLAN = {"from?": "", "to?": "", "title?": "", "why?": ""}, {"date": "", "workStart": "", "workEnd": "", "overbooked": True}
_PLAN |= {"events": [_ROW], "suggestions": [_ROW]}
SNAPSHOT = {  # so sieht der Stand aus, mit dem digest.py und service.py rechnen; ein Eintrag in anderer Form fällt allein heraus
    "version": 1, "tasks": [{"id?": "", "title?": "", "project?": "", "kind?": "", "dueDate?": "", "remindOn?": "", "waitingOn?": "", "status?": "", "wipSlot?": 0}],
    "milestones": [{"title?": "", "project?": "", "dueDate?": ""}], "dayPlan": _PLAN, "tomorrowPlan": _PLAN, "weekBriefing": "",
    "today": {"inbox": 0, "contracts": [{"id?": "", "title?": "", "level?": "", "daysToDeadline?": 0, "noticeDeadline?": ""}],
              "people": [{"id?": "", "name?": "", "kind?": "", "inDays?": 0}],
              "invoices": [{"number?": "", "company?": "", "amountCents?": 0, "dueOn?": "", "followUpOn?": ""}]}}


class KairosStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        self.conn = Connection(path)
        self.lock = self.conn.lock
        for s in SCHEMA:
            self.conn.execute(s)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    # ---------------- Stand von Kairos ----------------
    def put_snapshot(self, data: dict) -> None:
        with self.lock:
            self.conn.execute("INSERT INTO snapshot(id, data, received_at) VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE "
                              "SET data=excluded.data, received_at=excluded.received_at", (json.dumps(data, ensure_ascii=False), iso()))

    def snapshot(self) -> tuple[dict, datetime] | None:
        with self.lock:
            r = self.conn.execute("SELECT data, received_at FROM snapshot WHERE id=1").fetchone()
        if not r:
            return None
        data, _ = shaped(cell(r["data"], {}), SNAPSHOT)
        return (data, datetime.fromisoformat(r["received_at"])) if data else None

    def age_hours(self) -> float | None:
        s = self.snapshot()
        return None if not s else (utcnow() - s[1]).total_seconds() / 3600

    # ---------------- Warteschlange nach Kairos ----------------
    def enqueue(self, kind: str, payload: dict) -> str:
        oid = uuid.uuid4().hex[:12]
        with self.lock:
            self.conn.execute("INSERT INTO outbox(id, kind, payload, created_at) VALUES (?,?,?,?)",
                              (oid, kind, json.dumps(payload, ensure_ascii=False), iso()))
        return oid

    def pending_items(self) -> list[dict]:
        with self.lock:
            rows = self.conn.execute("SELECT id, kind, payload FROM outbox WHERE delivered_at IS NULL ORDER BY created_at").fetchall()
        return [{"id": r["id"], "kind": r["kind"], **cell(r["payload"], {})} for r in rows]

    def withdraw(self, item_id: str) -> bool:
        """Vorgemerktes zurücknehmen, solange Kairos es noch nicht geholt hat."""
        with self.lock:
            return bool(self.conn.execute("DELETE FROM outbox WHERE id=? AND delivered_at IS NULL", (item_id,)).rowcount)

    def ack(self, acks: list[dict]) -> int:
        n = 0
        with self.lock:
            for a in acks:
                n += self.conn.execute("UPDATE outbox SET delivered_at=?, inbox_ids=? WHERE id=? AND delivered_at IS NULL",
                                       (iso(), json.dumps(a.get("inboxIds") or []), str(a.get("id", "")))).rowcount
        return n

    def queued_count(self) -> int:
        with self.lock:
            return self.conn.execute("SELECT count(*) FROM outbox WHERE delivered_at IS NULL").fetchone()[0]

    # ---------------- Erinnerungen nur einmal ----------------
    def marked(self, key: str) -> bool:
        return self.conn.execute("SELECT 1 FROM notified WHERE key=?", (key,)).fetchone() is not None

    def mark(self, keys: list[str]) -> None:
        if keys:
            with self.conn:
                self.conn.executemany("INSERT OR IGNORE INTO notified(key, at) VALUES (?, ?)", [(k, iso()) for k in keys])
