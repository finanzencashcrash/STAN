"""Executor-Operationen für Dokumente."""

from __future__ import annotations

import logging

from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import ORDERED, below
from .parsers import ParseError


log = logging.getLogger("stan.documents")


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


def _current(app, scope: str, document_id: str) -> dict:
    """Die neueste Fassung eines Dokuments."""
    m = app.documents.manifest(scope, document_id)
    while m and m.get("superseded_by"):
        m = app.documents.manifest(scope, m["superseded_by"])
    if not m:
        raise OperationError(f"Dokument {document_id} nicht gefunden")
    return m


def _create(app, args, scope):
    """Datei erzeugen (PDF, Word, Excel, CSV, Text) und als Dokument ablegen."""
    from .make import make
    from .pipeline import safe_filename
    fmt = args["format"]
    stem = safe_filename(args["filename"])
    stem = stem.rsplit(".", 1)[0] if stem.lower().endswith((".pdf", ".docx", ".xlsx", ".csv", ".md", ".txt")) else stem
    if args.get("aus"):  # vorhandenes Dokument in ein anderes Format bringen, ohne dass das Modell den Text abschreibt
        content = app.documents.source(scope, _current(app, scope, args["aus"])["document_id"])
    else:
        content = args.get("content") or ""
    if not content.strip():
        raise OperationError("Es fehlt der Inhalt: content oder aus (vorhandenes Dokument)")
    look = args.get("aussehen") or ""
    try:
        if args.get("vorlage") and fmt in ("pdf", "docx"):
            from .look import read
            model = _current(app, scope, args["vorlage"])["document_id"]
            kept = app.documents.source_look(scope, model)  # selbst erstellt: das genaue Aussehen ist bekannt
            look = (kept or read(*reversed(app.documents.original(scope, model)))) + "\n" + look
        data = make(fmt, content, look)
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    if fmt == "xlsx":  # Ergebnisse der Formeln gleich mitspeichern, sonst zeigt die Vorschau auf dem Handy leere Zellen
        from .ooxml import recalc
        try:
            data = recalc(data)[0]
        except OSError as exc:
            log.info("Formeln nicht vorgerechnet: %s", exc)
    q = app.documents.receive(scope, f"{stem}.{fmt}", data, {"channel": "erstellt"})
    try:
        r = app.documents.process(scope, q, title=stem.replace("_", " "), replaces=args.get("ersetzt", "" if args.get("eigenes") else None))
    except ParseError as exc:
        raise OperationError(str(exc)) from exc
    app.documents.keep_source(scope, r.document_id, content, look)
    new = app.documents.manifest(scope, r.document_id) or {}
    pages = {}
    if fmt == "pdf":  # ein Brief, der gerade so auf die zweite Seite läuft, fällt sonst erst dem Owner auf
        import pymupdf
        pages = {"seiten": pymupdf.open("pdf", data).page_count}
    return OpResult({"document_id": r.document_id, "datei": f"{stem}.{fmt}", **pages, **({"ersetzt": new["supersedes"]} if new.get("supersedes") else {})}, target_ref=f"documents/manifests/{r.document_id}.yaml")


def _edit(app, args, scope):
    """Dokument ändern: neue Version, die alte bleibt im Archiv. Textdateien und Word immer, PDF nur eigene: Fremde ließen sich nur nachbauen."""
    m = _current(app, scope, args["document_id"])
    fmt = m["filename"].rsplit(".", 1)[-1].lower()
    from .make import FORMATS
    own = any((p.get("source") or {}).get("channel") in ("erstellt", "skill") for p in m.get("provenance") or [])
    if fmt == "docx" and not own and not args.get("neuer_inhalt"):
        return _edit_word(app, args, scope, m)
    if fmt not in FORMATS or not (own or fmt in ("md", "txt", "csv")):
        raise OperationError("Diese Datei kommt vom Owner, beim Ändern ginge ihre Gestaltung verloren. "
                             + {"xlsx": "Zellen ändert edit_table", "docx": "Einzelne Stellen gehen mit ersetzen und anhaengen, dabei bleibt sie"}.get(
                                 fmt, "Lies sie und leg mit create_file eine eigene Fassung an (vorlage übernimmt das Aussehen)"))
    old = app.documents.source(scope, m["document_id"])
    text = apply_edits(args.get("neuer_inhalt") or old, args)
    if text.strip() == old.strip():
        raise OperationError("Keine Änderung angegeben")
    return _create(app, {"filename": m["filename"], "format": fmt, "content": text, "aussehen": app.documents.source_look(scope, m["document_id"]), "ersetzt": m["document_id"]}, scope)


def _edit_word(app, args, scope, m: dict):
    """Word-Datei des Owners: nur die genannten Stellen ändern, alles andere bleibt."""
    from .ooxml import edit_text
    data, missing = edit_text(app.documents.original(scope, m["document_id"])[1], args.get("ersetzen") or [], args.get("anhaengen") or "")
    if missing:
        raise OperationError("Nichts geändert. Diese Stellen stehen so nicht im Dokument: " + " | ".join(missing) + ". Erst lesen, dann wörtlich abschreiben")
    q = app.documents.receive(scope, m["filename"], data, {"channel": "bearbeitet", "derived_from": m["document_id"]})
    r = app.documents.process(scope, q, title=m["title"], replaces=m["document_id"])
    if r.document_id == m["document_id"]:
        raise OperationError("Keine Änderung angegeben")
    return OpResult({"document_id": r.document_id, "datei": m["filename"], "ersetzt": m["document_id"]}, target_ref=f"documents/manifests/{r.document_id}.yaml")


def apply_edits(text: str, args: dict, gap: str = "\n\n") -> str:
    """Stellen wörtlich ersetzen und anhängen. Passt eine Stelle nicht, wird gar nichts geändert."""
    missing = []
    for e in args.get("ersetzen") or []:
        if e["alt"] not in text:
            missing.append(e["alt"][:120])
        text = text.replace(e["alt"], e["neu"], 1)
    if missing:
        raise OperationError("Nichts geändert. Diese Stellen stehen so nicht im Dokument: " + " | ".join(missing) + ". Erst lesen, dann wörtlich abschreiben")
    if args.get("anhaengen"):
        text = text.rstrip() + ("\n" if args["anhaengen"].lstrip().startswith("|") and text.rstrip().endswith("|") else gap) + args["anhaengen"].strip("\n") + "\n"
    return text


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
    from .make import FORMATS
    ex.register(Operation("document.create", {
        "type": "object", "required": ["filename", "format"], "additionalProperties": False,
        "properties": {"filename": {"type": "string", "minLength": 1, "maxLength": 100}, "format": {"enum": FORMATS},
                       "content": {"type": "string", "minLength": 1, "maxLength": 60000}, "aus": {"type": "string", "pattern": r"^D\d+$"},
                       "vorlage": {"type": "string", "pattern": r"^D\d+$"}, "eigenes": {"type": "boolean"}, "aussehen": {"type": "string", "maxLength": 3000}}},
        _create, roles={"owner", "runtime", "system"}, repeatable=True, side_effects=["documents/originals", "documents/manifests"]))
    ex.register(Operation("document.edit", {
        "type": "object", "required": ["document_id"], "additionalProperties": False,
        "properties": {"document_id": {"type": "string", "pattern": r"^D\d+$"}, "neuer_inhalt": {"type": "string", "maxLength": 60000},
                       "anhaengen": {"type": "string", "maxLength": 20000},
                       "ersetzen": {"type": "array", "maxItems": 20, "items": {
                           "type": "object", "additionalProperties": False, "required": ["alt", "neu"], "properties": {
                               "alt": {"type": "string", "minLength": 2, "maxLength": 4000}, "neu": {"type": "string", "maxLength": 4000}}}}}},
        _edit, roles={"owner", "runtime", "system"}, repeatable=True, side_effects=["documents/originals", "documents/manifests"]))
    ex.register(Operation("document.hide", {
        "type": "object", "required": ["document_id"], "additionalProperties": False,
        "properties": {"document_id": {"type": "string", "pattern": r"^D\d+$"}}},
        _hide, roles={"owner", "runtime"}, approval=below(ORDERED), repeatable=True, side_effects=["documents/manifests"]))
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
