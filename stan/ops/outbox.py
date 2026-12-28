"""Outbox für idempotente Projektions-Updates (Suchindex) und Reconciliation (Blueprint §8.3)."""

from __future__ import annotations

from typing import Callable

from ..util import iso
from .db import Database


class Outbox:
    def __init__(self, db: Database):
        self.db = db
        self.handlers: dict[str, Callable[[str, str, int], None]] = {}

    def enqueue(self, kind: str, scope: str, ref_id: str, revision: int) -> None:
        with self.db.tx() as c:
            c.execute("INSERT OR IGNORE INTO outbox(kind, scope, ref_id, revision, created_at) VALUES (?,?,?,?,?)",
                      (kind, scope, ref_id, revision, iso()))
            c.execute("INSERT INTO projection_state(projection, scope, ref_id, revision, state, updated_at) "
                      "VALUES (?,?,?,?, 'stale', ?) ON CONFLICT(projection, scope, ref_id) DO UPDATE SET "
                      "state='stale', revision=excluded.revision, updated_at=excluded.updated_at",
                      (kind, scope, ref_id, revision, iso()))

    def process(self, limit: int = 50) -> int:
        done = 0
        rows = self.db.query("SELECT * FROM outbox WHERE state='pending' AND attempts<5 ORDER BY id LIMIT ?", (limit,))
        for r in rows:
            handler = self.handlers.get(r["kind"])
            if not handler:
                continue
            try:
                handler(r["scope"], r["ref_id"], r["revision"])
            except Exception as exc:  # Indexfehler zerstört nie kanonische Daten
                with self.db.tx() as c:
                    c.execute("UPDATE outbox SET attempts=attempts+1, last_error=? WHERE id=?", (str(exc)[:500], r["id"]))
                continue
            with self.db.tx() as c:
                c.execute("UPDATE outbox SET state='done' WHERE id=?", (r["id"],))
                c.execute("UPDATE projection_state SET state='fresh', updated_at=? WHERE projection=? AND scope=? AND "
                          "ref_id=? AND revision<=?", (iso(), r["kind"], r["scope"], r["ref_id"], r["revision"]))
            done += 1
        return done

    def revive(self) -> int:
        """Beim Start: Was fünfmal nicht ging, noch einmal versuchen. Sonst bliebe ein Dokument für immer unauffindbar, weil einmal die Platte voll war."""
        with self.db.tx() as c:
            return c.execute("UPDATE outbox SET attempts=0 WHERE state='pending' AND attempts>=5").rowcount

    def pending_count(self) -> int:
        r = self.db.one("SELECT COUNT(*) n FROM outbox WHERE state='pending'")
        return r["n"] if r else 0

    def failed(self) -> list[dict]:
        return [dict(r) for r in self.db.query("SELECT * FROM outbox WHERE state='pending' AND attempts>=5")]
