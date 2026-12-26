"""Eine Tabelle mit einem SQL-Befehl ändern: UPDATE, DELETE oder INSERT, alle passenden Zeilen auf einmal.

Der Befehl läuft auf einer Kopie im Speicher. Was danach anders ist, wird in die Datei übertragen: geänderte Zellen, gelöschte und neue Zeilen.
So bleibt die Datei des Owners, wie sie ist, und das Modell muss keine Zellen abzählen.
"""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import time
from dataclasses import dataclass, field

from ..documents.parsers import Table, csv_rows, encoding, parse_csv, parse_xlsx
from .store import QUERY_TIMEOUT_S, Dataset, TableQueryError, named

WRITES = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}


@dataclass
class Change:
    """Was der Befehl geändert hat, in Zeilen und Spalten (ab 0) der Datei."""
    cells: dict[int, dict[int, object]] = field(default_factory=dict)
    gone: list[int] = field(default_factory=list)
    new: list[dict[int, object]] = field(default_factory=list)
    hit: int = 0  # wie viele Zeilen der Befehl getroffen hat, auch wenn der Wert schon stimmte

    def __bool__(self) -> bool:
        return bool(self.cells or self.gone or self.new)


def table_of(data: bytes, filename: str, kind: str, name: str) -> Table:
    p = parse_xlsx(data, filename) if kind == "xlsx" else parse_csv(data, filename)
    t = next((t for t in p.tables if t.name == name or kind == "csv"), None)
    if t is None:
        raise TableQueryError(f"Blatt {name!r} gibt es in der Datei nicht")
    t.lines = t.lines or list(range(t.header_row + 1, t.header_row + 1 + len(t.rows)))
    return t


def run(sql: str, ds: Dataset, table: Table, others: dict[str, tuple[str, str]]) -> Change:
    """Den Befehl ausführen. others: weitere Tabellen, die er lesen darf (Kennung -> (SQL-Name, Datenbankdatei))."""
    sql = sql.strip().rstrip(";")
    if not re.match(r"(?is)^\s*(update|delete|insert|with)\b", sql):
        raise TableQueryError("Hier geht ein UPDATE, DELETE oder INSERT. Lesen: table_query")
    sql, names = named(sql, ds.dataset_id, ds.sql_table), {ds.sql_table}
    conn = sqlite3.connect(":memory:", isolation_level=None, uri=True)
    try:
        for path in {p for _, p in others.values()}:
            conn.execute("ATTACH ? AS alle", (f"file:{path}?mode=ro",))
        for did, (name, _) in others.items():
            sql, names = named(sql, did, name), names | {name}
        cols = [c["sql"] for c in ds.columns]
        shape = ", ".join(['"_row" INTEGER', *(f'"{c["sql"]}" {c["type"]}' for c in ds.columns)])
        conn.execute(f'CREATE TABLE "{ds.sql_table}" ({shape})')
        fill = f'INSERT INTO "{ds.sql_table}" VALUES ({",".join("?" * (len(cols) + 1))})'
        conn.executemany(fill, [[line, *(r[j] if j < len(r) else None for j in range(len(cols)))] for line, r in zip(table.lines, table.rows)])
        read = f'SELECT rowid, * FROM "{ds.sql_table}" ORDER BY rowid'
        before = {r[0]: r[1:] for r in conn.execute(read)}
        deadline = time.monotonic() + QUERY_TIMEOUT_S

        def allowed(action, a, b, db, source):
            if action in WRITES:
                return sqlite3.SQLITE_OK if a == ds.sql_table and db == "main" else sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_READ:
                return sqlite3.SQLITE_OK if a in names else sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_FUNCTION:
                return sqlite3.SQLITE_DENY if (b or "").lower() == "load_extension" else sqlite3.SQLITE_OK
            return sqlite3.SQLITE_OK if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE) else sqlite3.SQLITE_DENY
        conn.set_authorizer(allowed)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
        hit = conn.execute(sql).rowcount
        conn.set_authorizer(None)
        after = {r[0]: r[1:] for r in conn.execute(read)}
    except (sqlite3.Error, sqlite3.Warning) as exc:
        msg = "erlaubt sind nur Änderungen an dieser einen Tabelle" if "not authorized" in str(exc) else "abgebrochen, das dauert zu lange" if "interrupted" in str(exc) else str(exc)
        raise TableQueryError(f"{msg}. Spalten: {', '.join(c['sql'] for c in ds.columns)}") from exc
    finally:
        conn.close()
    out = Change(hit=max(0, hit))
    for i, old in before.items():
        if i not in after:
            out.gone.append(old[0])
        elif diff := {j: v for j, (v, was) in enumerate(zip(after[i][1:], old[1:])) if v != was or type(v) is not type(was)}:
            out.cells[old[0]] = diff
    out.new = [{j: v for j, v in enumerate(r[1:]) if v is not None} for i, r in after.items() if i not in before]
    return out


# ---------------- in die Datei ----------------
def _totals(table: Table) -> int:
    """Wie viele Zeilen am Ende zusammenrechnen, was darüber steht (Summe, Schnitt)."""
    n = 0
    for line in reversed(table.lines):
        sums = [f for cell, f in table.formulas.items() if cell.endswith(str(line)) and re.fullmatch(rf"[A-Z]+{line}", cell)
                if any(int(a) < int(b) < line for a, b in re.findall(r"[A-Z]\$?(\d+):\$?[A-Z]+\$?(\d+)", f))]
        if not sums:
            break
        n += 1
    return n if n < len(table.lines) or n == 1 and len(table.lines) == 1 else 0


def in_xlsx(data: bytes, table: Table, ch: Change) -> tuple[bytes, dict]:
    """(neue Datei, was überschrieben wurde). ValueError, wenn es nicht geht."""
    import openpyxl
    from openpyxl.utils import get_column_letter as letter
    from ..documents import ooxml, rows
    ws = openpyxl.load_workbook(io.BytesIO(data))[table.name]
    kept = [x for x in table.lines if x not in set(ch.gone)]
    if ch.gone and not kept and ws.tables:  # eine formatierte Tabelle braucht mindestens eine Zeile
        first = min(ch.gone)
        ch.gone.remove(first)
        ch.cells[first] = dict.fromkeys(range(len(table.columns)))
    body = table.lines[:len(table.lines) - _totals(table)] if ch.new else []
    after = body[-1] if body else table.header_row

    def like(line: int, j: int):
        """Eine Zelle der Spalte, an der sich die Art ablesen lässt (Datum, Zahl)."""
        near = [ws.cell(x, j + 1) for x in ([line] if line else []) + body[-3:][::-1] + table.lines[:3]]
        c = next((c for c in near if c.value is not None and not str(c.value).startswith("=")), near[0] if near else None)
        return (c.value, c.is_date) if c is not None else (None, False)
    edits, lost = [], []
    for line, cells in ch.cells.items():
        for j, v in cells.items():
            ref = f"{letter(j + 1)}{line}"
            if isinstance(old := ws[ref].value, str) and old.startswith("="):
                lost.append(f"{ref} ({old})")
            edits.append({"cell": ref, "value": ooxml.plain_value(*like(line, j), v)})
    if edits:
        data = ooxml.edit_cells(data, table.name, edits)
    if ch.gone:
        data = rows.move(data, table.name, gone=ch.gone)
    if ch.new:
        data = rows.move(data, table.name, after=after, new=len(ch.new))
        data = ooxml.edit_cells(data, table.name, [{"cell": f"{letter(j + 1)}{after + n}", "value": ooxml.plain_value(*like(0, j), v)}
                                                   for n, r in enumerate(ch.new, 1) for j, v in r.items()])
    return data, {"überschriebene_formeln": lost[:20]} if lost else {}


def in_csv(data: bytes, table: Table, ch: Change) -> bytes:
    """Nur die betroffenen Zeilen ändern sich. Trennzeichen, Zeichensatz und Zahlenschreibweise bleiben."""
    lines, look = csv_rows(data)
    code = encoding(data) or "utf-8"
    comma = look.delimiter != "," and any(re.fullmatch(r"-?[\d.]*\d,\d+", c.strip()) for r in lines[1:200] for c in r)

    def said(v) -> str:
        if comma and isinstance(v, str) and re.fullmatch(r"-?\d+\.\d+", v):
            v = float(v)
        if isinstance(v, float):
            return str(int(v)) if v.is_integer() else str(v).replace(".", ",") if comma else str(v)
        return "" if v is None else str(v)
    for line, cells in ch.cells.items():
        row = lines[line - 1]
        row += [""] * (max(cells) + 1 - len(row))
        for j, v in cells.items():
            row[j] = said(v)
    gone = set(ch.gone)
    lines = [r for i, r in enumerate(lines, 1) if i not in gone] + [[said(r.get(j)) for j in range(len(table.columns))] for r in ch.new]
    out = io.StringIO()
    csv.writer(out, delimiter=look.delimiter, lineterminator="\r\n" if b"\r\n" in data or b"\r\0\n" in data else "\n").writerows(lines)
    try:
        return out.getvalue().encode(code)
    except UnicodeEncodeError:  # ein Zeichen, das der alte Zeichensatz nicht kennt
        return out.getvalue().encode("utf-8-sig")
