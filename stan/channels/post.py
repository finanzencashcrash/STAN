"""Briefkasten: Nichts, was ankommt oder hinausgeht, hängt am Arbeitsspeicher.

Eingang: Jede Nachricht liegt hier, bis sie beantwortet ist. Startet STAN mittendrin neu (Update, Absturz, Stromausfall), nimmt er sie danach
wieder auf. Ausgang: Was sich gerade nicht zustellen lässt (WhatsApp getrennt), wird nachgereicht, in der richtigen Reihenfolge. Jede Sendung hat
eine Kennung, damit die Gegenstelle eine Wiederholung erkennt und nichts doppelt ankommt.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS eingang (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kanal TEXT NOT NULL, daten TEXT NOT NULL, angefangen REAL, versuche INTEGER NOT NULL DEFAULT 0, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ausgang (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kanal TEXT NOT NULL, ziel TEXT NOT NULL, art TEXT NOT NULL, text TEXT, name TEXT, mime TEXT, inhalt BLOB,
  versuche INTEGER NOT NULL DEFAULT 0, naechster REAL NOT NULL DEFAULT 0, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS anhang (eingang INTEGER NOT NULL, nr INTEGER NOT NULL, name TEXT NOT NULL, inhalt BLOB NOT NULL);
"""
KEEP_DAYS = 4


class Post:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def _do(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self._lock, self.conn:
            return self.conn.execute(sql, args).fetchall()

    # ---------- Eingang ----------
    def put(self, channel: str, data: dict, attachments: list[tuple[str, bytes]]) -> int:
        with self._lock, self.conn:
            i = self.conn.execute("INSERT INTO eingang(kanal, daten, ts) VALUES (?,?,?)", (channel, json.dumps(data, ensure_ascii=False), time.time())).lastrowid
            for nr, (name, blob) in enumerate(attachments):
                self.conn.execute("INSERT INTO anhang VALUES (?,?,?,?)", (i, nr, name, blob))
        return i

    def begin(self, ids: list[int]) -> None:
        for i in ids:
            self._do("UPDATE eingang SET angefangen=?, versuche=versuche+1 WHERE id=?", (time.time(), i))

    def done(self, ids: list[int]) -> None:
        for i in ids:
            self._do("DELETE FROM eingang WHERE id=?", (i,))
            self._do("DELETE FROM anhang WHERE eingang=?", (i,))

    def left(self) -> list[dict]:
        """Was beim letzten Mal nicht mehr beantwortet wurde, älteste zuerst."""
        return [{**dict(r), "daten": json.loads(r["daten"]),
                 "anhang": [(a["name"], a["inhalt"]) for a in self._do("SELECT * FROM anhang WHERE eingang=? ORDER BY nr", (r["id"],))]}
                for r in self._do("SELECT * FROM eingang ORDER BY id")]

    # ---------- Ausgang ----------
    def queue(self, channel: str, to: str, *, text: str | None = None, name: str | None = None, data: bytes | None = None, mime: str | None = None) -> int:
        with self._lock, self.conn:
            return self.conn.execute("INSERT INTO ausgang(kanal, ziel, art, text, name, mime, inhalt, ts) VALUES (?,?,?,?,?,?,?,?)",
                                     (channel, to, "datei" if data is not None else "text", text, name, mime, data, time.time())).lastrowid

    def waiting(self, channel: str | None = None, to: str | None = None) -> list[dict]:
        self._do("DELETE FROM ausgang WHERE ts<?", (time.time() - KEEP_DAYS * 86400,))
        return [dict(r) for r in self._do("SELECT id, kanal, ziel, art, versuche, naechster, ts FROM ausgang WHERE (? IS NULL OR kanal=?) AND (? IS NULL OR ziel=?) ORDER BY id",
                                          (channel, channel, to, to))]

    def move(self, channel: str, old: str, new: str) -> int:
        with self._lock, self.conn:
            return self.conn.execute("UPDATE ausgang SET ziel=?, naechster=0 WHERE kanal=? AND ziel=?", (new, channel, old)).rowcount

    def item(self, i: int) -> dict | None:
        r = self._do("SELECT * FROM ausgang WHERE id=?", (i,))
        return dict(r[0]) if r else None

    def sent(self, i: int) -> None:
        self._do("DELETE FROM ausgang WHERE id=?", (i,))

    def failed(self, i: int) -> None:
        self._do("UPDATE ausgang SET naechster=? + MIN(300, 5 * (1 << MIN(versuche, 6))), versuche=versuche+1 WHERE id=?", (time.time(), i))
