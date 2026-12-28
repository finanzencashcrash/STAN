"""Eine SQLite-Verbindung, die mehrere Fäden gefahrlos teilen.

Python gibt beim Zugriff auf SQLite nicht überall die eigene Sperre ab. Ruft SQLite dabei eine Python-Funktion auf (fold im Suchverzeichnis) und liest ein
zweiter Faden auf derselben Verbindung, warten beide für immer aufeinander: STAN stünde still. Deshalb ist hier jeder Zugriff gesperrt, und Ergebnisse
sind fertig gelesen, bevor die Sperre fällt. Eine Transaktion (with conn:) hält die Sperre bis zum Schluss.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def _disk():
    try:
        yield
    except sqlite3.OperationalError as exc:
        from .ops.work import disk
        disk(exc)  # einer Hintergrundarbeit wird daraus eine Pause
        raise


class Rows:
    """Fertig gelesenes Ergebnis, bedient sich wie ein Cursor."""
    __slots__ = ("rows", "rowcount", "lastrowid", "_at")

    def __init__(self, cur: sqlite3.Cursor):
        self.rows = cur.fetchall() if cur.description else []
        self.rowcount, self.lastrowid, self._at = cur.rowcount, cur.lastrowid, 0

    def fetchone(self):
        self._at += 1
        return self.rows[self._at - 1] if self._at <= len(self.rows) else None

    def fetchall(self) -> list:
        rest, self._at = self.rows[self._at:], len(self.rows)
        return rest

    def __iter__(self):
        return iter(self.fetchall())


class Connection:
    """WAL: Lesen und Schreiben behindern sich nicht. Ein einzelner Befehl gilt sofort, mehrere zusammen mit „with conn:“."""

    def __init__(self, path: Path | str, *, sync: str = "FULL"):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.raw = sqlite3.connect(path, check_same_thread=False, timeout=30, isolation_level=None)
        self.raw.row_factory = sqlite3.Row
        self._depth = 0
        self.execute("PRAGMA journal_mode=WAL")
        self.execute(f"PRAGMA synchronous={sync}")

    def execute(self, sql: str, params=()) -> Rows:
        with self.lock, _disk():
            return Rows(self.raw.execute(sql, params))

    def executemany(self, sql: str, params) -> Rows:
        with self.lock, _disk():
            return Rows(self.raw.executemany(sql, params))

    def executescript(self, sql: str) -> None:
        with self.lock:
            self.raw.executescript(sql)

    def create_function(self, *a, **kw) -> None:
        with self.lock:
            self.raw.create_function(*a, **kw)

    def backup(self, target: sqlite3.Connection) -> None:
        with self.lock:
            self.raw.backup(target)

    def close(self) -> None:
        with self.lock:
            self.raw.close()

    @property
    def open(self) -> bool:
        """Läuft gerade eine Transaktion?"""
        return self._depth > 0

    # ---------- with conn: alles oder nichts ----------
    def __enter__(self) -> "Connection":
        self.lock.acquire()
        try:
            if not self._depth:
                with _disk():
                    self.raw.execute("BEGIN IMMEDIATE")  # gleich schreiben dürfen, nicht erst mittendrin merken, dass jemand anders schreibt
        except BaseException:
            self.lock.release()
            raise
        self._depth += 1
        return self

    def __exit__(self, kind, exc, tb) -> None:
        try:
            self._depth -= 1
            if self._depth:  # verschachtelt: Das Ende gehört dem äußeren
                return
            if kind is None:
                try:
                    if self.raw.in_transaction:
                        with _disk():
                            self.raw.execute("COMMIT")
                except BaseException:  # etwa Platte voll: Bliebe die Transaktion offen, ginge danach gar nichts mehr
                    self._undo()
                    raise
            else:
                self._undo()
        finally:
            self.lock.release()

    def _undo(self) -> None:
        try:
            if self.raw.in_transaction:
                self.raw.execute("ROLLBACK")
        except sqlite3.Error:
            pass
