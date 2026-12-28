"""Briefkasten: Nichts, was ankommt oder hinausgeht, hängt am Arbeitsspeicher.

Eingang: Jede Nachricht liegt hier, bis sie beantwortet ist. Startet STAN mittendrin neu (Update, Absturz, Stromausfall), nimmt er sie danach
wieder auf. Ausgang: Was sich gerade nicht zustellen lässt (WhatsApp getrennt), wird nachgereicht, in der richtigen Reihenfolge. Jede Sendung hat
eine Kennung, damit die Gegenstelle eine Wiederholung erkennt und nichts doppelt ankommt.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from ..sqlite import Connection
from ..util import cell

SCHEMA = """
CREATE TABLE IF NOT EXISTS eingang (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kanal TEXT NOT NULL, daten TEXT NOT NULL, angefangen REAL, versuche INTEGER NOT NULL DEFAULT 0, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ausgang (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kanal TEXT NOT NULL, ziel TEXT NOT NULL, art TEXT NOT NULL, text TEXT, name TEXT, mime TEXT, inhalt BLOB,
  versuche INTEGER NOT NULL DEFAULT 0, naechster REAL NOT NULL DEFAULT 0, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS gesehen (kennung TEXT PRIMARY KEY, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS anhang (eingang INTEGER NOT NULL, nr INTEGER NOT NULL, name TEXT NOT NULL, inhalt BLOB NOT NULL);
"""
KEEP_DAYS = 4


class Post:
    def __init__(self, path: Path):
        self.conn = Connection(path)
        self.conn.executescript(SCHEMA)

    def _do(self, sql: str, args=()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    # ---------- Eingang ----------
    def put(self, channel: str, data: dict, attachments: list[tuple[str, bytes]], key: str | None = None) -> int | None:
        """Aufheben, bis sie beantwortet ist. None = diese Nachricht (key) war schon einmal da. Beides zusammen oder gar nicht: Geht das Ablegen schief,
        gilt sie auch nicht als gesehen, und der WhatsApp-Helfer liefert sie noch einmal."""
        with self.conn:
            if key and not self.conn.execute("INSERT OR IGNORE INTO gesehen VALUES (?,?)", (key, time.time())).rowcount:
                return None
            i = self.conn.execute("INSERT INTO eingang(kanal, daten, ts) VALUES (?,?,?)", (channel, json.dumps(data, ensure_ascii=False), time.time())).lastrowid
            for nr, (name, blob) in enumerate(attachments):
                self.conn.execute("INSERT INTO anhang VALUES (?,?,?,?)", (i, nr, name, blob))
        return i

    def begin(self, ids: list[int]) -> None:
        for i in ids:
            self._do("UPDATE eingang SET angefangen=?, versuche=versuche+1 WHERE id=?", (time.time(), i))

    def done(self, ids: list[int], *, to: tuple[str, str] | None = None, text: str = "", files=()) -> None:
        """Beantwortet. Mit to liegt im selben Zug die Antwort im Ausgang: Stürzt STAN genau hier ab, geht sie weder verloren noch zweimal raus."""
        with self.conn:
            for i in ids:
                self.conn.execute("DELETE FROM eingang WHERE id=?", (i,))
                self.conn.execute("DELETE FROM anhang WHERE eingang=?", (i,))
            if to:
                self.queue(*to, text=text)
                for name, data, mime in files:
                    self.queue(*to, name=name, data=data, mime=mime)

    def left(self) -> list[dict]:
        """Was beim letzten Mal nicht mehr beantwortet wurde, älteste zuerst."""
        return [{**dict(r), "daten": cell(r["daten"], {}),
                 "anhang": [(a["name"], a["inhalt"]) for a in self._do("SELECT * FROM anhang WHERE eingang=? ORDER BY nr", (r["id"],))]}
                for r in self._do("SELECT * FROM eingang ORDER BY id")]

    # ---------- Ausgang ----------
    def queue(self, channel: str, to: str, *, text: str | None = None, name: str | None = None, data: bytes | None = None, mime: str | None = None) -> int:
        with self.conn:
            return self.conn.execute("INSERT INTO ausgang(kanal, ziel, art, text, name, mime, inhalt, ts) VALUES (?,?,?,?,?,?,?,?)",
                                     (channel, to, "datei" if data is not None else "text", text, name, mime, data, time.time())).lastrowid

    def queue_all(self, channel: str, to: str, text: str, files: list, key: str) -> bool:
        """Text und Dateien zusammen, unter einer Kennung. False = das lag hier schon einmal."""
        with self.conn:
            if not self.conn.execute("INSERT OR IGNORE INTO gesehen VALUES (?,?)", (key, time.time())).rowcount:
                return False
            self.queue(channel, to, text=text)
            for name, data, mime in files:
                self.queue(channel, to, name=name, data=data, mime=mime)
        return True

    def expired(self) -> list[dict]:
        """Was zu lange liegt, fliegt raus und wird hier genannt."""
        with self.conn:
            old = [dict(r) for r in self._do("SELECT id, ziel, text, name FROM ausgang WHERE ts<?", (time.time() - KEEP_DAYS * 86400,))]
            for x in old:
                self.sent(x["id"])
        return old

    def waiting(self, channel: str | None = None, to: str | None = None) -> list[dict]:
        self._do("DELETE FROM gesehen WHERE ts<?", (time.time() - 60 * 86400,))
        return [dict(r) for r in self._do("SELECT id, kanal, ziel, art, versuche, naechster, ts FROM ausgang WHERE (? IS NULL OR kanal=?) AND (? IS NULL OR ziel=?) ORDER BY id",
                                          (channel, channel, to, to))]

    def move(self, channel: str, old: str, new: str) -> int:
        with self.conn:
            return self.conn.execute("UPDATE ausgang SET ziel=?, naechster=0 WHERE kanal=? AND ziel=?", (new, channel, old)).rowcount

    def item(self, i: int) -> dict | None:
        r = self._do("SELECT * FROM ausgang WHERE id=?", (i,))
        return dict(r[0]) if r else None

    def sent(self, i: int) -> None:
        self._do("DELETE FROM ausgang WHERE id=?", (i,))

    def failed(self, i: int) -> None:
        self._do("UPDATE ausgang SET naechster=? + MIN(300, 5 * (1 << MIN(versuche, 6))), versuche=versuche+1 WHERE id=?", (time.time(), i))
