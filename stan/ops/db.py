"""Operations-DB (SQLite): Tasks, Executions, Leases, Approvals, Audit, Outbox, Projektionsstand.

Zugriff ausschließlich über die Methoden der Dienste in stan.ops.* – nie freie SQL-Queries
aus Agenten oder Tools.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  scope TEXT NOT NULL,
  status TEXT NOT NULL,
  payload TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 5,
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 3,
  not_before TEXT,
  dedupe_key TEXT UNIQUE,
  approval_id TEXT,
  last_error TEXT,
  result TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, priority, created_at);

CREATE TABLE IF NOT EXISTS leases (
  task_id TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  fencing_token INTEGER NOT NULL,
  expires_at TEXT NOT NULL,
  heartbeat_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fencing (id INTEGER PRIMARY KEY CHECK (id = 1), last INTEGER NOT NULL);
INSERT OR IGNORE INTO fencing(id, last) VALUES (1, 0);

CREATE TABLE IF NOT EXISTS executions (
  execution_id TEXT PRIMARY KEY,
  task_id TEXT,
  operation TEXT NOT NULL,
  scope TEXT NOT NULL,
  args_sha256 TEXT NOT NULL,
  args_json TEXT,
  target_ref TEXT,
  expected_before_sha256 TEXT,
  after_sha256 TEXT,
  approval_id TEXT,
  fencing_token INTEGER,
  state TEXT NOT NULL,  -- intent | committed | failed | outcome_unknown
  error TEXT,
  code_version TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS executions_state ON executions(state);

CREATE TABLE IF NOT EXISTS approvals (
  approval_id TEXT PRIMARY KEY,
  action_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  operation TEXT NOT NULL,
  summary TEXT NOT NULL,
  preview TEXT NOT NULL,
  payload TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL,
  target_state_sha256 TEXT,
  actor_id TEXT,
  authenticated_channel TEXT,
  scope TEXT NOT NULL,
  short_code TEXT NOT NULL,
  decision TEXT NOT NULL DEFAULT 'pending',
  use_limit INTEGER NOT NULL DEFAULT 1,
  consumed_by_execution_id TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  decided_at TEXT,
  UNIQUE(action_id, revision)
);

CREATE TABLE IF NOT EXISTS audit_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT UNIQUE NOT NULL,
  timestamp_utc TEXT NOT NULL,
  actor_role TEXT NOT NULL,
  task_id TEXT,
  execution_id TEXT,
  operation TEXT NOT NULL,
  scope TEXT NOT NULL,
  target_ref TEXT,
  before_hash TEXT,
  after_hash TEXT,
  approval_ref TEXT,
  status TEXT NOT NULL,
  error_class TEXT,
  code_version TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  scope TEXT NOT NULL,
  ref_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(kind, scope, ref_id, revision)
);

CREATE TABLE IF NOT EXISTS projection_state (
  projection TEXT NOT NULL,
  scope TEXT NOT NULL,
  ref_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  state TEXT NOT NULL,  -- fresh | stale
  updated_at TEXT NOT NULL,
  PRIMARY KEY(projection, scope, ref_id)
);

CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedupe_key TEXT UNIQUE,
  channel TEXT NOT NULL,
  body TEXT NOT NULL,
  created_at TEXT NOT NULL,
  delivered_at TEXT
);
"""


class Database:
    def __init__(self, path: Path, schema: str = SCHEMA):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            self.conn.executescript(schema)
            if schema is SCHEMA and "result_json" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(executions)")}:
                self.conn.execute("ALTER TABLE executions ADD COLUMN result_json TEXT")
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                              (str(SCHEMA_VERSION),))

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.conn.execute(sql, params))

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def backup_to(self, target: Path) -> None:
        """Konsistente Kopie über die SQLite-Backup-API (nicht blind DB+WAL kopieren)."""
        target.parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(target)
        with self._lock:
            self.conn.backup(dst)
        dst.close()

    def close(self) -> None:
        with self._lock:
            self.conn.close()
