"""Auditwriter mit Hashkette.

Jede Zeile enthält den Hash der vorherigen; Manipulation wird damit erkennbar (nicht unmöglich).
Zusätzlich wird jede Zeile als JSONL nach ROOT/audit/<YYYY-MM>.jsonl gespiegelt. Es gilt die Datenbank: Geht das Spiegeln einmal nicht, holt es die nächste Zeile nach.
Keine Secrets oder vollständigen privaten Payloads – nur Referenzen und Hashes.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

from ..util import iso, new_id, sha256_bytes, canonical_json
from .db import Database

log = logging.getLogger("stan.audit")
GENESIS = "0" * 64
FIELDS = ("event_id", "timestamp_utc", "actor_role", "task_id", "execution_id", "operation", "scope",
          "target_ref", "before_hash", "after_hash", "approval_ref", "status", "error_class", "code_version")


class AuditError(Exception):
    pass


class Audit:
    def __init__(self, db: Database, mirror_dir: Path, code_version: str):
        self.db = db
        self.mirror_dir = Path(mirror_dir)
        self.code_version = code_version
        self._mirrored: int | None = None  # bis zu dieser Zeile steht alles im Spiegel

    def write(self, *, actor_role: str, operation: str, scope: str, status: str, task_id: str | None = None,
              execution_id: str | None = None, target_ref: str | None = None, before_hash: str | None = None,
              after_hash: str | None = None, approval_ref: str | None = None,
              error_class: str | None = None) -> str:
        rec = {
            "event_id": new_id("aud"), "timestamp_utc": iso(), "actor_role": actor_role, "task_id": task_id,
            "execution_id": execution_id, "operation": operation, "scope": scope, "target_ref": target_ref,
            "before_hash": before_hash, "after_hash": after_hash, "approval_ref": approval_ref,
            "status": status, "error_class": error_class, "code_version": self.code_version,
        }
        try:
            with self.db.tx() as c:
                row = c.execute("SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1").fetchone()
                prev = row["hash"] if row else GENESIS
                h = sha256_bytes((prev + canonical_json(rec)).encode())
                c.execute(
                    f"INSERT INTO audit_events({','.join(FIELDS)}, prev_hash, hash) "
                    f"VALUES ({','.join('?' * len(FIELDS))}, ?, ?)",
                    tuple(rec[f] for f in FIELDS) + (prev, h),
                )
        except Exception as exc:  # Audit nicht möglich => Aufrufer muss blockieren
            raise AuditError(str(exc)) from exc
        if not self.db.conn.open:  # gehört die Zeile zu einer größeren Transaktion, wird nach deren Ende gespiegelt
            self.mirror()
        return rec["event_id"]

    def mirror(self) -> None:
        """Alles, was in der Datenbank steht und im Spiegel noch fehlt."""
        try:
            with self.db.conn.lock:
                if self._mirrored is None:
                    self._mirrored = self._last_mirrored()
                self.mirror_dir.mkdir(parents=True, exist_ok=True)
                for r in self.db.query("SELECT * FROM audit_events WHERE seq>? ORDER BY seq", (self._mirrored,)):
                    with open(self.mirror_dir / f"{r['timestamp_utc'][:7]}.jsonl", "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({f: r[f] for f in (*FIELDS, "prev_hash", "hash")}, ensure_ascii=False) + "\n")
                    self._mirrored = r["seq"]
        except (OSError, sqlite3.Error) as exc:
            log.warning("Audit-Spiegel später: %s", exc)

    def _last_mirrored(self) -> int:
        for f in sorted(self.mirror_dir.glob("*.jsonl"), reverse=True):
            for line in reversed(f.read_text(encoding="utf-8", errors="replace").splitlines()):
                try:
                    row = self.db.one("SELECT seq FROM audit_events WHERE event_id=?", (json.loads(line)["event_id"],))
                except (ValueError, KeyError, TypeError):  # beim Schreiben abgerissen
                    continue
                if row:
                    return row["seq"]
        return 0

    def verify_chain(self) -> tuple[bool, int | None]:
        prev = GENESIS
        for row in self.db.query("SELECT * FROM audit_events ORDER BY seq"):
            rec = {f: row[f] for f in FIELDS}
            h = sha256_bytes((prev + canonical_json(rec)).encode())
            if row["prev_hash"] != prev or row["hash"] != h:
                return False, row["seq"]
            prev = h
        return True, None

    def recent(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self.db.query("SELECT * FROM audit_events ORDER BY seq DESC LIMIT ?", (limit,))]
