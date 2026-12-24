"""Tabellen-Bearbeitungsworkflow (Blueprint §15) als Executor-Operation.

1. Originalhash prüfen, Snapshot anlegen und unverändert behalten.
2. Nur die genannten Zellen in der Datei ändern (documents/ooxml.py): Gestaltung, Diagramme und Bilder bleiben. Formeln rechnet LibreOffice neu durch.
3. Ergebnis prüfen und als NEUE Dokumentversion importieren (Original bleibt byteidentisch archiviert).
"""

from __future__ import annotations

import io
import logging

from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import ORDERED, below
from ..paths import safe_read_bytes, safe_write_bytes
from ..util import new_id, sha256_bytes

log = logging.getLogger("stan.tables")
CELL_RE = r"^[A-Z]{1,3}[1-9]\d{0,6}$"


def _load_original(app, scope, document_id):
    m = app.documents.manifest(scope, document_id)
    if not m or m.get("source_kind") != "xlsx":
        raise OperationError("nur .xlsx-Dokumente können bearbeitet werden")
    if m.get("superseded_by"):
        raise OperationError(f"{document_id} ist veraltet, aktuelle Version: {m['superseded_by']}")
    data = safe_read_bytes(app.layout.scope_root(scope), m["original_path"])
    if sha256_bytes(data) != m["original_sha256"]:
        raise OperationError("Original weicht vom Manifest-Hash ab – Abbruch")
    return m, data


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
    m, lines = _delta(app, args, scope)
    head = f"Tabelle bearbeiten: {m['title']} ({m['document_id']})"
    note = f"\nZweck: {args['note']}" if args.get("note") else ""
    return head, "\n".join(lines) + note + "\nErgebnis wird als neue Version gespeichert, Original bleibt archiviert."


def _target(app, args, scope):
    m = app.documents.manifest(scope, args["document_id"])
    return (m["original_path"], m["original_sha256"]) if m else (None, None)


def _edit(app, args, scope):
    """Delta auf Arbeitskopie anwenden und als neue Dokumentversion importieren."""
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
    task_ref = new_id("edit")
    snap_rel = f"documents/snapshots/{task_ref}/{m['filename']}"
    safe_write_bytes(app.layout.scope_root(scope), snap_rel, data, exclusive=True, mode=0o440)
    try:
        new_bytes = ooxml.edit_cells(data, args["sheet"], edits)
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    note = {"überschriebene_formeln": lost} if lost else {}
    try:
        new_bytes, unknown = ooxml.recalc(new_bytes)
        if unknown:
            note["nicht_neu_gerechnet"] = f"{', '.join(unknown[:10])}: rechnet Excel beim Öffnen"
    except (OSError, KeyError, ValueError) as exc:
        log.warning("Formeln nicht neu gerechnet: %s", exc)
        note["nicht_neu_gerechnet"] = "Formeln zeigen hier noch die alten Ergebnisse, Excel rechnet sie beim Öffnen neu"
    # Prüfung: Arbeitskopie enthält die gewünschten Werte
    check = openpyxl.load_workbook(io.BytesIO(new_bytes), data_only=False)[args["sheet"]]
    for e in edits:
        if check[e["cell"]].value != (None if e["value"] == "" else e["value"]):
            raise OperationError(f"Prüfung fehlgeschlagen bei {e['cell']}")
    qref = app.documents.receive(scope, m["filename"], new_bytes,
                                 {"kind": "table_edit", "derived_from": m["document_id"], "snapshot": snap_rel})
    r = app.documents.process(scope, qref, title=m["title"], aliases=m.get("aliases"), replaces=m["document_id"])
    return OpResult({"document_id": r.document_id, "ersetzt": m["document_id"], "tabellen": r.dataset_ids, "snapshot": snap_rel, "geändert": [f"{e['cell']}: {e['value']}" for e in edits][:20], **note},
                    target_ref=f"documents/manifests/{r.document_id}.yaml", after_hash=sha256_bytes(new_bytes))


def register(ex) -> None:
    ex.register(Operation("table.edit", {
        "type": "object", "required": ["document_id", "sheet", "edits"], "additionalProperties": False,
        "properties": {
            "document_id": {"type": "string", "pattern": r"^D\d+$"},
            "sheet": {"type": "string", "minLength": 1},
            "note": {"type": "string"},
            "edits": {"type": "array", "minItems": 1, "maxItems": 200, "items": {
                "type": "object", "required": ["cell", "value"], "additionalProperties": False,
                "properties": {"cell": {"type": "string", "pattern": CELL_RE},
                               "value": {"type": ["string", "number", "null", "boolean"]}}}}}},
        _edit, roles={"owner", "runtime"}, approval=below(ORDERED), describe=_describe, target_state=_target,
        repeatable=True, side_effects=["documents/snapshots", "neue Dokumentversion"]))

