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


def _create(app, args, scope):
    """Datei erzeugen (PDF, Word, Excel, CSV, Text) und als Dokument ablegen."""
    from .make import make
    from .pipeline import safe_filename
    fmt = args["format"]
    stem = safe_filename(args["filename"])
    stem = stem.rsplit(".", 1)[0] if stem.lower().endswith((".pdf", ".docx", ".xlsx", ".csv", ".md", ".txt")) else stem
    try:
        data = make(fmt, args["content"])
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    q = app.documents.receive(scope, f"{stem}.{fmt}", data, {"channel": "erstellt"})
    try:
        r = app.documents.process(scope, q, title=stem.replace("_", " "))
    except ParseError as exc:
        raise OperationError(str(exc)) from exc
    return OpResult({"document_id": r.document_id, "datei": f"{stem}.{fmt}"}, target_ref=f"documents/manifests/{r.document_id}.yaml")


def _hide(app, args, scope):
    """Dokument aus Katalog und Suche nehmen. Das Original bleibt im Archiv."""
    m = app.documents.manifest(scope, args["document_id"])
    if not m:
        raise OperationError("Dokument nicht gefunden")
    m["hidden"] = True
    app.documents._write_manifest(scope, m)
    try:
        app.search(scope).set_document_status(m["document_id"], "superseded")
    except Exception:
        pass
    return OpResult({"document_id": m["document_id"], "title": m.get("title"), "status": "entfernt (Original bleibt im Archiv)"},
                    target_ref=f"documents/manifests/{m['document_id']}.yaml")


def register(ex) -> None:
    from ..memory.ops import _untrusted
    from .make import FORMATS
    ex.register(Operation("document.create", {
        "type": "object", "required": ["filename", "format", "content"], "additionalProperties": False,
        "properties": {"filename": {"type": "string", "minLength": 1, "maxLength": 100}, "format": {"enum": FORMATS},
                       "content": {"type": "string", "minLength": 1, "maxLength": 60000}}},
        _create, roles={"owner", "runtime", "system"}, side_effects=["documents/originals", "documents/manifests"]))
    ex.register(Operation("document.hide", {
        "type": "object", "required": ["document_id"], "additionalProperties": False,
        "properties": {"document_id": {"type": "string", "pattern": r"^D\d+$"}}},
        _hide, roles={"owner", "runtime"}, approval=_untrusted, side_effects=["documents/manifests"]))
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
