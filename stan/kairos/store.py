"""Getrennter Speicher für den Kairos-Stand und STANs Eingangs-Warteschlange.

Wie beim Lebensplan: eigene Datei (ROOT/kairos/kairos.sqlite, 0600), nicht im Gedächtnis, nicht in der Suche,
nicht im Chatverlauf. Nur der Besitzer (Selbstchat, Web, CLI) bekommt Inhalte zu sehen.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path

from ..util import iso, utcnow

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS snapshot (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL, received_at TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
         created_at TEXT NOT NULL, delivered_at TEXT, inbox_ids TEXT NOT NULL DEFAULT '[]')""",
    "CREATE TABLE IF NOT EXISTS notified (key TEXT PRIMARY KEY, at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS pending (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL, at TEXT NOT NULL)",
]


class KairosStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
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
        return json.loads(r["data"]), datetime.fromisoformat(r["received_at"])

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
        return [{"id": r["id"], "kind": r["kind"], **json.loads(r["payload"])} for r in rows]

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
    def mark_once(self, key: str) -> bool:
        with self.lock:
            try:
                self.conn.execute("INSERT INTO notified(key, at) VALUES (?, ?)", (key, iso()))
                return True
            except sqlite3.IntegrityError:
                return False

    # ---------------- Offener Planvorschlag (wartet auf „ja“) ----------------
    def set_pending(self, data: dict | None) -> None:
        with self.lock:
            if data is None:
                self.conn.execute("DELETE FROM pending WHERE id=1")
            else:
                self.conn.execute("INSERT INTO pending(id, data, at) VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE "
                                  "SET data=excluded.data, at=excluded.at", (json.dumps(data, ensure_ascii=False), iso()))

    def pending(self) -> dict | None:
        with self.lock:
            r = self.conn.execute("SELECT data, at FROM pending WHERE id=1").fetchone()
        if not r:
            return None
        if (utcnow() - datetime.fromisoformat(r["at"])).total_seconds() > 3600:
            return None
        return json.loads(r["data"])
