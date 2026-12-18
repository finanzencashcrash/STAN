"""Executor-Operationen für Dokumente."""

from __future__ import annotations

from ..ops.executor import Operation, OperationError, OpResult
from .parsers import ParseError


def _ingest(app, args, scope):
    """Quarantänedatei validieren, archivieren, parsen, indexieren; Knowledge-Kompilierung einplanen."""
    try:
        r = app.documents.process(scope, args["quarantine_ref"], title=args.get("title"), aliases=args.get("aliases"))
    except ParseError as exc:
        raise OperationError(str(exc)) from exc
    return OpResult(r.__dict__, target_ref=f"documents/manifests/{r.document_id}.yaml")


def _set_meta(app, args, scope):
    """Titel/Aliase/Dokumenttyp eines Dokuments setzen (z. B. „Notenübersicht“)."""
    m = app.documents.manifest(scope, args["document_id"])
    if not m:
        raise OperationError("Dokument nicht gefunden")
    if "title" in args:
        m["title"] = args["title"]
    if "aliases" in args:
        m["aliases"] = sorted(set((m.get("aliases") or []) + args["aliases"]))
    if "doc_type" in args:
        m["doc_type"] = args["doc_type"]
    app.documents._write_manifest(scope, m)
    return OpResult({"document_id": m["document_id"]}, target_ref=f"documents/manifests/{m['document_id']}.yaml")


def register(ex) -> None:
    ex.register(Operation("document.ingest", {
        "type": "object", "required": ["quarantine_ref"], "additionalProperties": False,
        "properties": {"quarantine_ref": {"type": "string", "pattern": r"^q_\d{8}_[0-9a-f]{8}$"},
                       "title": {"type": "string", "minLength": 1, "maxLength": 200},
                       "aliases": {"type": "array", "items": {"type": "string", "minLength": 2, "maxLength": 80}}}},
        _ingest, roles={"owner", "runtime", "shared", "system"},
        side_effects=["documents/originals", "documents/manifests", "documents/derived", "db/tables", "db/search"]))
    ex.register(Operation("document.set_meta", {
        "type": "object", "required": ["document_id"], "additionalProperties": False,
        "properties": {"document_id": {"type": "string", "pattern": r"^[Dd]\d+$"},
                       "title": {"type": "string", "minLength": 1, "maxLength": 200},
                       "aliases": {"type": "array", "items": {"type": "string", "minLength": 2, "maxLength": 80}},
                       "doc_type": {"type": "string", "minLength": 2, "maxLength": 60}}},
        _set_meta, roles={"owner", "runtime", "shared"}, side_effects=["documents/manifests"]))
