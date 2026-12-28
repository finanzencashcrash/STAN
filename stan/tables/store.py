"""Tabellen als echte SQL-Tabellen (Blueprint §15).

Warum: Ein Sprachmodell soll eine Notenübersicht nicht als Fließtext im Kontext "lesen" und dabei mit
einer anderen Excel verwechseln. Jede Tabelle wird ein Datensatz mit eindeutiger ID (z. B. T3), eigener
SQL-Tabelle, Spaltenbeschreibung und Herkunftsanker (Sheet/Zeile). Fragen werden mit read-only SQL
beantwortet; Python/SQLite rechnet, nicht das LLM.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass

from ..util import iso

REGISTRY_SQL = """
CREATE TABLE IF NOT EXISTS datasets (
  dataset_id TEXT PRIMARY KEY,
  document_id TEXT NOT NULL,
  name TEXT NOT NULL,
  sql_table TEXT UNIQUE NOT NULL,
  columns TEXT NOT NULL,
  row_count INTEGER NOT NULL,
  origin TEXT NOT NULL,
  header_row INTEGER NOT NULL,
  formulas INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
"""

ALLOWED_FUNCS = None  # SQLite-Builtins sind erlaubt; Erweiterungen werden nie geladen
MAX_RESULT_ROWS = 200
QUERY_TIMEOUT_S = 5.0


class TableQueryError(Exception):
    pass


def sql_ident(label: str, used: set[str]) -> str:
    s = unicodedata.normalize("NFKD", str(label)).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").lower() or "spalte"
    if s[0].isdigit():
        s = "c_" + s
    if s in {"select", "from", "where", "group", "order", "table", "index", "by", "and", "or", "not", "rowid", "_row"}:
        s = s + "_"
    base, i = s, 2
    while s in used:
        s = f"{base}_{i}"
        i += 1
    used.add(s)
    return s


def named(sql: str, dataset_id: str, table: str) -> str:
    """Die Kennung (T3) gilt in einer Abfrage auch als Tabellenname, nur nicht innerhalb von Texten."""
    return "".join(x if x.startswith("'") else re.sub(rf"(?i)(?<![\w\"`]){dataset_id}(?![\w\"`])", table, x) for x in re.split(r"('(?:[^']|'')*')", sql))


def _infer_type(values: list) -> str:
    vals = [v for v in values if v not in (None, "")]
    if not vals:
        return "TEXT"
    nums = sum(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals)
    if nums >= 0.9 * len(vals):
        return "INTEGER" if all(isinstance(v, int) for v in vals if isinstance(v, (int, float))) else "REAL"
    return "TEXT"


@dataclass
class Dataset:
    dataset_id: str
    document_id: str
    name: str
    sql_table: str
    columns: list[dict]
    row_count: int
    origin: str
    header_row: int
    formulas: int

    def describe(self, sample: list[dict] | None = None) -> str:
        cols = ", ".join(f"{c['sql']} ({c['type']}{'' if c['label'] == c['sql'] else ', „' + c['label'] + '“'})"
                         for c in self.columns)
        s = f"[{self.dataset_id}] Tabelle `{self.sql_table}` – „{self.name}“, {self.row_count} Zeilen, Quelle {self.origin}\n  Spalten: {cols}"
        if self.formulas:
            s += f"\n  Hinweis: {self.formulas} Formelzellen, Werte aus Excel-Cache"
        if sample:
            s += "\n  Beispielzeilen: " + json.dumps(sample, ensure_ascii=False, default=str)
        return s


class TableStore:
    def __init__(self, app):
        self.app = app

    def _conn(self, scope: str, readonly: bool = False) -> sqlite3.Connection:
        path = self.app.layout.tables_db(scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        if readonly:
            if not path.exists():
                self._conn(scope).close()
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        else:
            conn = sqlite3.connect(path, timeout=30)
            conn.executescript(REGISTRY_SQL)
        conn.row_factory = sqlite3.Row
        return conn

    def _next_id(self, conn) -> str:
        conn.execute("INSERT INTO counters(name, value) VALUES ('dataset', 1) "
                     "ON CONFLICT(name) DO UPDATE SET value=value+1")
        n = conn.execute("SELECT value FROM counters WHERE name='dataset'").fetchone()[0]
        return f"T{n}"

    def import_table(self, scope: str, document_id: str, table) -> Dataset:
        conn = self._conn(scope)
        try:
            with conn:
                existing = conn.execute("SELECT * FROM datasets WHERE document_id=? AND name=? AND status='active'",
                                        (document_id, table.name)).fetchone()
                if existing:
                    return self._ds(existing)
                ds_id = self._next_id(conn)
                used: set[str] = set()
                cols = []
                for j, label in enumerate(table.columns):
                    col_vals = [r[j] if j < len(r) else None for r in table.rows]
                    cols.append({"label": str(label), "sql": sql_ident(label, used), "type": _infer_type(col_vals)})
                sql_table = f"{ds_id.lower()}_{sql_ident(table.name, set())}"[:60]
                defs = ", ".join(f'"{c["sql"]}" {c["type"]}' for c in cols)
                conn.execute(f'CREATE TABLE "{sql_table}" ("_row" INTEGER, {defs})')
                start_row = table.header_row + 1
                ph = ",".join("?" * (len(cols) + 1))
                for i, r in enumerate(table.rows):
                    vals = []
                    for j, c in enumerate(cols):
                        v = r[j] if j < len(r) else None
                        if c["type"] in ("INTEGER", "REAL") and isinstance(v, str):
                            v = v.strip() or None
                        vals.append(v if not isinstance(v, (list, dict)) else json.dumps(v))
                    conn.execute(f'INSERT INTO "{sql_table}" VALUES ({ph})', [table.lines[i] if table.lines else start_row + i] + vals)
                conn.execute("INSERT INTO datasets(dataset_id, document_id, name, sql_table, columns, row_count, origin, "
                             "header_row, formulas, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                             (ds_id, document_id, table.name, sql_table, json.dumps(cols, ensure_ascii=False),
                              len(table.rows), table.origin, table.header_row, len(table.formulas), iso()))
                row = conn.execute("SELECT * FROM datasets WHERE dataset_id=?", (ds_id,)).fetchone()
                return self._ds(row)
        finally:
            conn.close()

    @staticmethod
    def _ds(r) -> Dataset:
        return Dataset(r["dataset_id"], r["document_id"], r["name"], r["sql_table"], json.loads(r["columns"]),
                       r["row_count"], r["origin"], r["header_row"], r["formulas"])

    def list(self, scope: str, document_id: str | None = None) -> list[Dataset]:
        conn = self._conn(scope)
        try:
            if document_id:
                rows = conn.execute("SELECT * FROM datasets WHERE status='active' AND document_id=? ORDER BY created_at",
                                    (document_id,))
            else:
                rows = conn.execute("SELECT * FROM datasets WHERE status='active' ORDER BY created_at")
            return [self._ds(r) for r in rows]
        finally:
            conn.close()

    def get(self, scope: str, dataset_id: str) -> Dataset | None:
        conn = self._conn(scope)
        try:
            r = conn.execute("SELECT * FROM datasets WHERE dataset_id=?", (dataset_id.upper(),)).fetchone()
            return self._ds(r) if r else None
        finally:
            conn.close()

    def latest(self, scope: str, dataset_id: str) -> Dataset | None:
        """Dieselbe Tabelle in der neuesten Fassung ihres Dokuments: Nach jeder Änderung bekommt sie eine neue Kennung."""
        ds = self.get(scope, dataset_id)
        m = self.app.documents.manifest(scope, ds.document_id) if ds else None
        while m and m.get("superseded_by"):
            m = self.app.documents.manifest(scope, m["superseded_by"])
        if not m or m["document_id"] == ds.document_id:
            return ds
        return next((x for x in self.list(scope, m["document_id"]) if x.name == ds.name), None)

    def set_document_status(self, scope: str, document_id: str, status: str) -> None:
        conn = self._conn(scope)
        with conn:
            conn.execute("UPDATE datasets SET status=? WHERE document_id=?", (status, document_id))
        conn.close()

    def follow_document(self, scope: str, document_id: str, m: dict | None) -> None:
        """Tabellen eines Dokuments, wie es seine Karteikarte sagt. Gibt es sie nicht mehr, gehen auch die Tabellen."""
        conn = self._conn(scope)
        try:
            with conn:
                for r in conn.execute("SELECT dataset_id, sql_table FROM datasets WHERE document_id=?", (document_id,)).fetchall():
                    if not m or r["dataset_id"] not in (m.get("dataset_ids") or []):
                        conn.execute("DELETE FROM datasets WHERE dataset_id=?", (r["dataset_id"],))
                        conn.execute(f'DROP TABLE IF EXISTS "{r["sql_table"]}"')
                if m:
                    conn.execute("UPDATE datasets SET status=? WHERE document_id=?", ("superseded" if m.get("superseded_by") else "active", document_id))
        finally:
            conn.close()

    def sample(self, scope: str, ds: Dataset, n: int = 3) -> list[dict]:
        res = self.query(scope, [ds.dataset_id], f'SELECT * FROM "{ds.sql_table}" LIMIT {int(n)}')
        return res["rows"]

    def query(self, scope: str, dataset_ids: list[str], sql: str, most: int = MAX_RESULT_ROWS) -> dict:
        """Read-only SELECT nur auf freigegebene Datensätze, mit Zeit- und Zeilenlimit."""
        sql = sql.strip().rstrip(";")
        if ";" in sql:
            raise TableQueryError("nur eine einzelne SELECT-Anweisung erlaubt")
        if not re.match(r"(?is)^\s*(select|with)\b", sql):
            raise TableQueryError("nur SELECT ist erlaubt")
        allowed = set()
        for did in dataset_ids:
            ds = self.get(scope, did)
            if not ds:
                raise TableQueryError(f"Datensatz {did} existiert nicht")
            allowed.add(ds.sql_table)
            sql = named(sql, did, ds.sql_table)
        conn = self._conn(scope, readonly=True)

        def authorizer(action, arg1, arg2, dbname, source):
            if action == sqlite3.SQLITE_SELECT:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ:
                return sqlite3.SQLITE_OK if arg1 in allowed else sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_FUNCTION:
                return sqlite3.SQLITE_DENY if (arg2 or "").lower() in {"load_extension", "readfile", "writefile"} \
                    else sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_RECURSIVE:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        deadline = time.monotonic() + QUERY_TIMEOUT_S
        conn.set_authorizer(authorizer)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
        try:
            cur = conn.execute(sql)
            cols = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(most + 1)
        except sqlite3.DatabaseError as exc:
            msg = str(exc)
            if "not authorized" in msg:
                msg = "Zugriff verweigert – nur die angegebenen Tabellen sind lesbar"
            elif "interrupted" in msg:
                msg = "Abfrage abgebrochen (Zeitlimit)"
            raise TableQueryError(msg) from exc
        finally:
            conn.close()
        truncated = len(rows) > most
        out = [dict(zip(cols, r)) for r in rows[:most]]
        return {"columns": cols, "rows": out, "row_count": len(out), "truncated": truncated}
