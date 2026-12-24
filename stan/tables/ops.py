"""Tabellen-Bearbeitungsworkflow (Blueprint §15) als Executor-Operation.

1. Aufgabe wird als Freigabe mit vollständigem Delta (alt -> neu je Zelle) angefragt.
2. Nach Freigabe: Originalhash erneut prüfen (target_state), Snapshot anlegen und unverändert behalten,
   separate Arbeitskopie bearbeiten, prüfen.
3. Ergebnis wird als NEUE Dokumentversion importiert (Original bleibt byteidentisch archiviert).
openpyxl berechnet keine Formeln neu – Formelzellen werden im Delta markiert.
"""

from __future__ import annotations

import io

from ..memory.ops import _untrusted
from ..ops.executor import Operation, OperationError, OpResult
from ..paths import safe_read_bytes, safe_write_bytes
from ..util import new_id, sha256_bytes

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
    m, data = _load_original(app, scope, args["document_id"])
    task_ref = new_id("edit")
    snap_rel = f"documents/snapshots/{task_ref}/{m['filename']}"
    safe_write_bytes(app.layout.scope_root(scope), snap_rel, data, exclusive=True, mode=0o440)
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=False, keep_vba=False)
    ws = wb[args["sheet"]]
    for e in args["edits"]:
        ws[e["cell"]].value = e["value"]
    out = io.BytesIO()
    wb.save(out)
    new_bytes = out.getvalue()
    # Prüfung: Arbeitskopie enthält die gewünschten Werte
    check = openpyxl.load_workbook(io.BytesIO(new_bytes), data_only=False)[args["sheet"]]
    for e in args["edits"]:
        if check[e["cell"]].value != e["value"]:
            raise OperationError(f"Prüfung fehlgeschlagen bei {e['cell']}")
    qref = app.documents.receive(scope, m["filename"], new_bytes,
                                 {"kind": "table_edit", "derived_from": m["document_id"], "snapshot": snap_rel})
    r = app.documents.process(scope, qref, aliases=m.get("aliases"))
    return OpResult({"new_document_id": r.document_id, "snapshot": snap_rel, "dataset_ids": r.dataset_ids},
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
        _edit, roles={"owner", "runtime"}, approval=_untrusted, describe=_describe, target_state=_target,
        side_effects=["documents/snapshots", "neue Dokumentversion"]))

