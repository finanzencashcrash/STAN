"""Tabellen ändern als Executor-Operation: einzelne Zellen (edits) oder viele Zeilen mit einem SQL-Befehl (sql, tables/change.py).

1. Originalhash prüfen, Snapshot anlegen und unverändert behalten.
2. Nur das Betroffene in der Datei ändern (documents/ooxml.py, documents/rows.py): Gestaltung, Diagramme und Bilder bleiben. Formeln rechnet LibreOffice neu durch.
3. Ergebnis prüfen und als NEUE Dokumentversion importieren (Original bleibt byteidentisch archiviert).
"""

from __future__ import annotations

import io
import logging

from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import ORDERED, below
from ..paths import safe_read_bytes, safe_write_bytes
from ..util import clip, new_id, sha256_bytes

log = logging.getLogger("stan.tables")
CELL_RE = r"^[A-Z]{1,3}[1-9]\d{0,6}$"


def _load_original(app, scope, document_id, kinds=("xlsx",)):
    m = app.documents.manifest(scope, document_id)
    if not m or m.get("source_kind") not in kinds:
        raise OperationError("nur Excel- und CSV-Tabellen lassen sich ändern, einzelne Zellen nur in .xlsx")
    if m.get("superseded_by"):
        raise OperationError(f"{document_id} ist veraltet, aktuelle Version: {m['superseded_by']}")
    data = safe_read_bytes(app.layout.scope_root(scope), m["original_path"])
    if sha256_bytes(data) != m["original_sha256"]:
        raise OperationError("Original weicht vom Manifest-Hash ab – Abbruch")
    return m, data


def _dataset(app, scope, args):
    ds = app.tables.latest(scope, args["dataset_id"])
    if ds is None:
        raise OperationError(f"Tabelle {args['dataset_id']} gibt es nicht")
    return ds


# ---------------- viele Zeilen: SQL ----------------
def _change(app, args, scope):
    """(Manifest, Datei, Tabelle, Änderung), noch nichts geschrieben."""
    from ..documents.parsers import ParseError
    from . import change
    from .store import TableQueryError, named
    ds = _dataset(app, scope, args)
    m, data = _load_original(app, scope, ds.document_id, ("xlsx", "csv"))
    db = app.layout.tables_db(scope)
    try:
        table = change.table_of(data, m["filename"], m["source_kind"], ds.name)
        old, sql = app.tables.get(scope, args["dataset_id"]), args["sql"]
        for name in (old.dataset_id, old.sql_table):  # die Kennung von vor der letzten Änderung meint dieselbe Tabelle
            sql = named(sql, name, ds.sql_table)
        ch = change.run(sql, ds, table, {x.dataset_id: (x.sql_table, db) for x in app.tables.list(scope) if x.dataset_id != ds.dataset_id})
    except (TableQueryError, ParseError) as exc:
        raise OperationError(str(exc)) from exc
    if not ch and not ch.hit:
        raise OperationError("Keine Zeile passt, geändert ist nichts. Mit table_query nachsehen, wie die Werte genau heißen")
    return m, data, ds, table, ch


def _said(ds, table, ch, most: int = 8) -> list[str]:
    """Was sich ändert, in Worten."""
    where = {line: r for line, r in zip(table.lines, table.rows)}
    name = [c["label"] for c in ds.columns]

    def who(r) -> str:
        return clip(" | ".join(str(x) for x in r if x not in (None, "")), 100)
    lines = [f"Zeile {n} ({who(where[n])}): " + ", ".join(f"{name[j]} {where[n][j] if j < len(where[n]) else None!r} -> {v!r}" for j, v in c.items()) for n, c in ch.cells.items()]
    lines += [f"Zeile {n} gelöscht: {who(where[n])}" for n in ch.gone] + [f"neu: {who(r.values())}" for r in ch.new]
    return lines[:most] + ([f"… und {len(lines) - most} weitere"] if len(lines) > most else [])


def _run_sql(app, args, scope):
    from . import change
    m, data, ds, table, ch = _change(app, args, scope)
    if not ch:
        return OpResult({"document_id": m["document_id"], "unverändert": f"{ch.hit} passende Zeilen, dort steht das schon so"}, target_ref=f"documents/manifests/{m['document_id']}.yaml")
    count = {k: n for k, n in (("geänderte_zeilen", len(ch.cells)), ("gelöschte_zeilen", len(ch.gone)), ("neue_zeilen", len(ch.new))) if n}
    said, note = _said(ds, table, ch), {}
    try:
        if m["source_kind"] == "csv":
            new = change.in_csv(data, table, ch)
        else:
            new, note = change.in_xlsx(data, table, ch)
            new = _recalc(new, note)
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    return _store(app, scope, m, data, new, {**count, "zeilen": said, **note})


# ---------------- einzelne Zellen ----------------
def _delta(app, args, scope):
    import openpyxl
    m, data = _load_original(app, scope, args["document_id"])
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
    if args["sheet"] not in wb.sheetnames:
        raise OperationError(f"Blatt {args['sheet']!r} nicht vorhanden ({', '.join(wb.sheetnames)})")
    ws = wb[args["sheet"]]
    lines = []
    for e in args["edits"]:
        old = ws[e["cell"]].value
        flag = "  (überschreibt Formel)" if isinstance(old, str) and old.startswith("=") else ""
        lines.append(f"{args['sheet']}!{e['cell']}: {old!r} -> {e['value']!r}{flag}")
    return m, lines


def _describe(app, args, scope):
    if args.get("sql"):
        m, _, ds, table, ch = _change(app, args, scope)
        lines = [args["sql"], "", *_said(ds, table, ch, 30)]
    else:
        m, lines = _delta(app, args, scope)
    head = f"Tabelle bearbeiten: {m['title']} ({m['document_id']})"
    note = f"\nZweck: {args['note']}" if args.get("note") else ""
    return head, "\n".join(lines) + note + "\nErgebnis wird als neue Version gespeichert, Original bleibt archiviert."


def _target(app, args, scope):
    m = app.documents.manifest(scope, _dataset(app, scope, args).document_id if args.get("sql") else args["document_id"])
    return (m["original_path"], m["original_sha256"]) if m else (None, None)


def _edit(app, args, scope):
    """Auf einer Arbeitskopie ändern und als neue Dokumentversion importieren."""
    if args.get("sql"):
        return _run_sql(app, args, scope)
    import openpyxl
    from ..documents import ooxml
    m, data = _load_original(app, scope, args["document_id"])
    before = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
    if args["sheet"] not in before.sheetnames:
        raise OperationError(f"Blatt {args['sheet']!r} nicht vorhanden ({', '.join(before.sheetnames)})")
    ws = before[args["sheet"]]
    edits, lost = [], []
    for e in args["edits"]:
        c = ws[e["cell"]]
        near = c if c.value is not None else next((x for r in range(c.row - 1, max(1, c.row - 4), -1) if (x := ws.cell(r, c.column)).value is not None), c)
        like = 0 if isinstance(near.value, str) and near.value.startswith("=") else near.value  # leere Zelle: so wie die darüber
        edits.append({"cell": e["cell"], "value": ooxml.plain_value(like, bool(getattr(near, "is_date", False)), e["value"])})
        if isinstance(c.value, str) and c.value.startswith("="):
            lost.append(f"{e['cell']} ({c.value})")
    try:
        new_bytes = ooxml.edit_cells(data, args["sheet"], edits)
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    note = {"überschriebene_formeln": lost} if lost else {}
    new_bytes = _recalc(new_bytes, note)
    # Prüfung: Arbeitskopie enthält die gewünschten Werte
    check = openpyxl.load_workbook(io.BytesIO(new_bytes), data_only=False)[args["sheet"]]
    for e in edits:
        if check[e["cell"]].value != (None if e["value"] == "" else e["value"]):
            raise OperationError(f"Prüfung fehlgeschlagen bei {e['cell']}")
    return _store(app, scope, m, data, new_bytes, {"geändert": [f"{e['cell']}: {e['value']}" for e in edits][:20], **note})


def _recalc(data: bytes, note: dict) -> bytes:
    """Formeln durchrechnen. Was dabei offen bleibt, steht danach in note."""
    from ..documents import ooxml
    try:
        data, unknown = ooxml.recalc(data)
        if unknown:
            note["nicht_neu_gerechnet"] = f"{', '.join(unknown[:10])}: rechnet Excel beim Öffnen"
    except (OSError, KeyError, ValueError) as exc:
        log.warning("Formeln nicht neu gerechnet: %s", exc)
        note["nicht_neu_gerechnet"] = "Formeln zeigen hier noch die alten Ergebnisse, Excel rechnet sie beim Öffnen neu"
    return data


def _store(app, scope, m: dict, old: bytes, new: bytes, said: dict) -> OpResult:
    """Die alte Fassung beiseitelegen, die neue als nächste Version aufnehmen."""
    snap_rel = f"documents/snapshots/{new_id('edit')}/{m['filename']}"
    safe_write_bytes(app.layout.scope_root(scope), snap_rel, old, exclusive=True, mode=0o440)
    qref = app.documents.receive(scope, m["filename"], new, {"kind": "table_edit", "derived_from": m["document_id"], "snapshot": snap_rel})
    r = app.documents.process(scope, qref, title=m["title"], aliases=m.get("aliases"), replaces=m["document_id"])
    return OpResult({"document_id": r.document_id, "ersetzt": m["document_id"], "tabellen": r.dataset_ids, "snapshot": snap_rel, **said},
                    target_ref=f"documents/manifests/{r.document_id}.yaml", after_hash=sha256_bytes(new))


def register(ex) -> None:
    ex.register(Operation("table.edit", {
        "type": "object", "additionalProperties": False, "oneOf": [{"required": ["document_id", "sheet", "edits"]}, {"required": ["dataset_id", "sql"]}],
        "properties": {
            "document_id": {"type": "string", "pattern": r"^D\d+$"},
            "sheet": {"type": "string", "minLength": 1},
            "dataset_id": {"type": "string", "pattern": r"^T\d+$"},
            "sql": {"type": "string", "minLength": 8, "maxLength": 4000},
            "note": {"type": "string"},
            "edits": {"type": "array", "minItems": 1, "maxItems": 200, "items": {
                "type": "object", "required": ["cell", "value"], "additionalProperties": False,
                "properties": {"cell": {"type": "string", "pattern": CELL_RE},
                               "value": {"type": ["string", "number", "null", "boolean"]}}}}}},
        _edit, roles={"owner", "runtime"}, approval=below(ORDERED), describe=_describe, target_state=_target,
        repeatable=True, side_effects=["documents/snapshots", "neue Dokumentversion"]))
