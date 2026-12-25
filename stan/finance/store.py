"""Getrennter Speicher für Lebenspläne.

Bewusst NICHT Teil von Gedächtnis, Wissen, Suche oder Chatverlauf: eigene Datei (ROOT/finance/plans.sqlite, 0600),
jede Abfrage ist an genau einen Scope gebunden (owner bzw. person_…). Es gibt keine Methode, die Scopes
auflistet oder übergreifend liest – STAN kann die Ergebnisse anderer Personen nicht sehen, auch nicht deine.
Fortschritt und Ergebnis überleben /neu. Gesichert wird die Datei mit dem (verschlüsselten) Borg-Backup.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path

from ..util import iso

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS plans (
         scope TEXT NOT NULL, name TEXT NOT NULL, plan TEXT NOT NULL, meta TEXT NOT NULL DEFAULT '{}',
         created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (scope, name))""",
    """CREATE TABLE IF NOT EXISTS flow (
         scope TEXT PRIMARY KEY, plan_name TEXT NOT NULL, mode TEXT NOT NULL, state TEXT NOT NULL DEFAULT '{}',
         updated_at TEXT NOT NULL)""",
]
MAIN = "Mein Lebensplan"


class FinanceStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        self.path = path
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

    @staticmethod
    def _check(scope: str) -> str:
        if not scope or not isinstance(scope, str):
            raise ValueError("Scope fehlt")
        return scope

    # ---------------- Pläne ----------------
    def get(self, scope: str, name: str = MAIN) -> tuple[dict, dict] | None:
        with self.lock:
            r = self.conn.execute("SELECT plan, meta FROM plans WHERE scope=? AND name=?",
                                  (self._check(scope), name)).fetchone()
        if not r:
            return None
        from .intake import upgrade
        return upgrade(json.loads(r["plan"])), json.loads(r["meta"])

    def save(self, scope: str, plan: dict, meta: dict, name: str = MAIN) -> None:
        now = iso()
        with self.lock:
            self.conn.execute(
                "INSERT INTO plans(scope, name, plan, meta, created_at, updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(scope, name) DO UPDATE SET plan=excluded.plan, meta=excluded.meta, updated_at=excluded.updated_at",
                (self._check(scope), name, json.dumps(plan, ensure_ascii=False), json.dumps(meta, ensure_ascii=False), now, now))

    def names(self, scope: str) -> list[str]:
        with self.lock:
            return [r["name"] for r in self.conn.execute(
                "SELECT name FROM plans WHERE scope=? ORDER BY updated_at DESC", (self._check(scope),))]

    def delete(self, scope: str, name: str | None = None) -> int:
        with self.lock:
            if name is None:
                n = self.conn.execute("DELETE FROM plans WHERE scope=?", (self._check(scope),)).rowcount
                self.conn.execute("DELETE FROM flow WHERE scope=?", (scope,))
            else:
                n = self.conn.execute("DELETE FROM plans WHERE scope=? AND name=?", (self._check(scope), name)).rowcount
        return n

    # ---------------- Gesprächszustand (Datenaufnahme / Fragen) ----------------
    def flow(self, scope: str) -> dict | None:
        with self.lock:
            r = self.conn.execute("SELECT plan_name, mode, state, updated_at FROM flow WHERE scope=?",
                                  (self._check(scope),)).fetchone()
        if not r:
            return None
        return {"plan_name": r["plan_name"], "mode": r["mode"], "state": json.loads(r["state"]), "updated_at": r["updated_at"]}

    def set_flow(self, scope: str, mode: str, state: dict, plan_name: str = MAIN) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO flow(scope, plan_name, mode, state, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(scope) DO UPDATE SET plan_name=excluded.plan_name, mode=excluded.mode, "
                "state=excluded.state, updated_at=excluded.updated_at",
                (self._check(scope), plan_name, mode, json.dumps(state, ensure_ascii=False), iso()))

    def clear_flow(self, scope: str) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM flow WHERE scope=?", (self._check(scope),))
