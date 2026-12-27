"""Executor-Operationen für Dokumente."""

from __future__ import annotations

import logging
import re
from datetime import datetime

from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import ORDERED, below
from ..util import BERLIN, clip
from .chart import KINDS
from .parsers import ParseError


MONTHS = ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember")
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
    if args.get("weg"):
        if args["weg"] not in (m.get("aliases") or []):
            raise OperationError(f"Diesen Alias hat {m['document_id']} nicht. Vorhanden: {', '.join(m.get('aliases') or []) or 'keiner'}")
        m["aliases"] = [x for x in m["aliases"] if x != args["weg"]]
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


def _look_of(app, scope: str, ref: str, page: bool) -> str:
    """Aussehen eines Dokuments als CSS. page: Linien und Logos als Hintergrund dazu."""
    from .look import backdrop, read
    if kept := app.documents.source_look(scope, ref):  # selbst erstellt: das genaue Aussehen ist bekannt
        return kept
    name, data = app.documents.original(scope, ref)
    css = read(data, name)
    try:
        if page and backdrop(data, name):
            css += f"\n@page {{background: {ref}}}"
    except Exception as exc:
        log.info("Kein Hintergrund aus %s: %s", ref, exc)
    return css


def own_letter(app, scope: str) -> str | None:
    """Das Anschreiben, das in diesem Bereich selbst geschickt wurde: So sollen die Briefe dort aussehen. Ausdrücklich als Vorlage Benanntes zuerst, dann das neueste."""
    from .letter import CLOSING, OPENING
    found = []
    for m in app.documents.list(scope):
        names = " ".join([m.get("title") or "", m.get("filename") or "", *(m.get("aliases") or [])]).lower()
        if not re.search(r"anschreiben|bewerbung|motivation|cover.?letter|briefvorlage|formatierung", names) or re.search(r"automat|regel|pipeline|humanizer", names):
            continue
        if any((p.get("source") or {}).get("channel") in ("erstellt", "skill", "gmail") for p in m.get("provenance") or []):
            continue
        try:
            lines = "\n".join(s["text"] for s in app.documents.segments(scope, m["document_id"])).splitlines()
        except Exception:
            continue
        opens = next((n for n, x in enumerate(lines) if OPENING.match(x.strip())), None)
        if opens is not None and len(lines) < 160 and any(CLOSING.match(x.strip()) for x in lines[opens:]):
            found.append((bool(re.search(r"vorlage|referenz|muster|formatierung", names)), m["document_id"]))
    return max(found, key=lambda x: (x[0], int(x[1][1:])))[1] if found else None


def _today() -> str:
    now = datetime.now(BERLIN)
    return f"{now.day}. {MONTHS[now.month - 1]} {now.year}"


def _letter_text(app, scope: str, ref: str) -> str:
    """Der Text der ersten Seite, Zeile für Zeile wie gesetzt."""
    name, data = app.documents.original(scope, ref)
    if not name.lower().endswith(".pdf"):
        return app.documents.source(scope, ref)
    from . import apart
    from .look import first_lines
    return "\n".join(apart.run(first_lines, data))


def _create(app, args, scope):
    """Datei erzeugen (PDF, Word, Excel, CSV, Text) und als Dokument ablegen."""
    from .make import beside_tables, make
    from .pipeline import safe_filename
    fmt = args["format"]
    stem = safe_filename(args["filename"])
    stem = stem.rsplit(".", 1)[0] if stem.lower().endswith((".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".md", ".txt", f".{fmt}")) else stem
    if args.get("aus"):  # vorhandenes Dokument in ein anderes Format bringen, ohne dass das Modell den Text abschreibt
        content = app.documents.source(scope, _current(app, scope, args["aus"])["document_id"])
    else:
        content = args.get("content") or ""
    if not content.strip():
        raise OperationError("Es fehlt der Inhalt: content oder aus (vorhandenes Dokument)")
    look, told = args.get("aussehen") or "", {}
    try:
        if fmt in ("pdf", "docx"):
            from .letter import complete, faults, gaps, parts, without_remarks
            from .look import NoLook
            letter, model = bool(parts(content)), _current(app, scope, args["vorlage"])["document_id"] if args.get("vorlage") else None
            if letter:
                content, dropped = without_remarks(content)
                told = ({"weggelassen": f"Hinter der Unterschrift stand noch etwas, das nicht in den Brief gehört: {clip(dropped, 300)}"} if dropped else {})
            if model:
                look = _look_of(app, scope, model, fmt == "pdf") + ("\n.text {text-align: justify}" if letter else "") + "\n" + look
                if letter and not args.get("aus") and model == own_letter(app, scope):
                    content = complete(content, _letter_text(app, scope, model), _today())
            elif letter and (mine := own_letter(app, scope)):
                try:
                    look = _look_of(app, scope, mine, fmt == "pdf") + "\n.text {text-align: justify}\n" + look
                    if not args.get("aus"):
                        content = complete(content, _letter_text(app, scope, mine), _today())
                    told["aussehen_wie"] = f"{mine} {(app.documents.manifest(scope, mine) or {}).get('title', '')}".strip()
                except NoLook as exc:
                    log.info("Gestaltung von %s nicht übernommen: %s", mine, exc)
            if letter and (bad := faults(content) + (gaps(content) if "aussehen_wie" in told else [])):
                told["prüfen"] = bad
        data = make(fmt, content, look, lambda ref: app.documents.original(scope, _current(app, scope, ref)["document_id"])[1])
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
    if fmt in ("xlsx", "csv") and (left := beside_tables(content, fmt)):
        pages = {"nicht_übernommen": f"In die Datei kamen nur Tabellen{', bei csv nur die erste' if fmt == 'csv' else ''}. Es fehlt: {clip(left, 300)}"}
    if fmt == "pdf":  # ein Brief, der gerade so auf die zweite Seite läuft, fällt sonst erst dem Owner auf
        import pymupdf
        pages = {"seiten": pymupdf.open("pdf", data).page_count}
    pages |= told
    return OpResult({"document_id": r.document_id, "datei": f"{stem}.{fmt}", **pages, **({"ersetzt": new["supersedes"]} if new.get("supersedes") else {})}, target_ref=f"documents/manifests/{r.document_id}.yaml")


def _typed(text: str) -> tuple[list, list[list]]:
    """Werte aus dem Gespräch: | Tabelle | oder Zeilen mit Semikolon, Tabulator oder Komma. Die erste Zeile nennt die Spalten."""
    import csv
    import io
    if "|" in text:
        lines = [[c.strip() for c in x.strip().strip("|").split("|")] for x in text.splitlines() if x.strip(" |-:")]
    else:
        lines = [r for r in csv.reader(io.StringIO(text), delimiter=next((d for d in ";\t" if d in text), ",")) if any(c.strip() for c in r)]
    return (lines[0], [r + [None] * (len(lines[0]) - len(r)) for r in lines[1:]]) if lines else ([], [])


def _queried(app, args, scope) -> tuple[list, list[list]]:
    from ..tables.store import TableQueryError
    try:
        r = app.tables.query(scope, args.get("dataset_ids") or [], args["sql"], most=5000)
    except TableQueryError as exc:
        raise OperationError(str(exc)) from exc
    return r["columns"], [[x[c] for c in r["columns"]] for x in r["rows"]]


def _chart(app, args, scope):
    """Diagramm zeichnen und als Bild ablegen. Die Zahlen dahinter stehen als Text im Bild und bleiben so lesbar und auffindbar."""
    from . import chart
    from .pipeline import safe_filename
    cols, rows = _queried(app, args, scope) if args.get("sql") else _typed((args.get("daten") or "").strip())
    try:
        if not rows:
            raise ValueError("Es fehlen die Werte: sql mit dataset_id, oder daten (erste Zeile Namen, dann je Zeile Beschriftung;Wert)")
        data = chart.draw(cols, rows, args.get("art", ""), args["titel"], args.get("einheit", ""))
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    text = "\n".join([f"Diagramm: {args['titel']}" + (f" (in {args['einheit']})" if args.get("einheit") else ""), " | ".join(map(str, cols)), *(" | ".join("" if v is None else str(v) for v in r) for r in rows[:400])])
    name = safe_filename(args["titel"])[:60].rstrip(". ") + ".png"
    r = app.documents.process(scope, app.documents.receive(scope, name, chart.annotate(data, text), {"channel": "erstellt"}), title=args["titel"], replaces=None)
    return OpResult({"document_id": r.document_id, "datei": name, "werte": len(rows)}, target_ref=f"documents/manifests/{r.document_id}.yaml")


def _edit(app, args, scope):
    """Dokument ändern: neue Version, die alte bleibt im Archiv. Textdateien und Word immer, PDF nur eigene: Fremde ließen sich nur nachbauen."""
    m = _current(app, scope, args["document_id"])
    fmt = m["filename"].rsplit(".", 1)[-1].lower()
    from .make import FORMATS
    from .parsers import sniff_kind
    own = any((p.get("source") or {}).get("channel") in ("erstellt", "skill") for p in m.get("provenance") or [])
    if fmt == "docx" and not own and not args.get("neuer_inhalt"):
        return _edit_word(app, args, scope, m)
    data = app.documents.original(scope, m["document_id"])[1]
    if fmt == "csv" or (not own or fmt not in FORMATS) and sniff_kind(data, m["filename"]) in ("text", "html", "csv", "mail", "calendar", "contacts"):
        return _edit_raw(app, args, scope, m, data, own)
    if fmt == "xlsx" and own and not app.documents.has_source(scope, m["document_id"]):  # inzwischen mit edit_table geändert: neu bauen würde das verlieren
        raise OperationError("Diese Tabelle ändert edit_table, auch neue Zeilen darunter")
    if fmt not in FORMATS or not own:
        raise OperationError("Diese Datei kommt vom Owner, beim Ändern ginge ihre Gestaltung verloren. "
                             + {"xlsx": "Zellen ändert edit_table", "docx": "Einzelne Stellen gehen mit ersetzen und anhaengen, dabei bleibt sie"}.get(
                                 fmt, "Lies sie und leg mit create_file eine eigene Fassung an (vorlage übernimmt das Aussehen)"))
    old = app.documents.source(scope, m["document_id"])
    if fmt == "xlsx" and args.get("anhaengen") and any(x.strip() and not x.lstrip().startswith("|") for x in args["anhaengen"].splitlines()):
        raise OperationError("In eine Tabelle passen nur Zeilen der Form | A | B |, anderer Text ginge verloren")
    text = apply_edits(args.get("neuer_inhalt") or old, args)
    if text.strip() == old.strip():
        raise OperationError("Keine Änderung angegeben")
    res = _create(app, {"filename": m["filename"], "format": fmt, "content": text, "aussehen": app.documents.source_look(scope, m["document_id"]), "ersetzt": m["document_id"]}, scope)
    if res.data["document_id"] == m["document_id"]:
        raise OperationError("Die Datei sieht danach genauso aus wie vorher, geändert ist nichts")
    return res


def _edit_raw(app, args, scope, m: dict, data: bytes, own: bool):
    """Textdatei jeder Art (md, txt, csv, json, html, log, ics …): Zeichen für Zeichen, Kodierung und Zeilenenden bleiben."""
    import csv
    import io
    from .make import make
    from .pipeline import decode
    text, enc = decode(data)
    crlf = "\r\n" in text
    text = text.replace("\r\n", "\n")
    args = {**args}
    if m["filename"].lower().endswith((".csv", ".tsv")):  # Zeilen in der Schreibweise | A | B | bekommen das Trennzeichen der Datei
        first = text.split("\n", 1)[0]
        mark = max(";,\t", key=first.count)
        for k in ("anhaengen", "neuer_inhalt"):
            if (args.get(k) or "").lstrip().startswith("|"):
                head = "" if k == "neuer_inhalt" else "| " + " | ".join("x" * (first.count(mark) + 1)) + " |\n|" + "---|" * (first.count(mark) + 1) + "\n"
                rows = list(csv.reader(io.StringIO(make("csv", head + args[k]).decode("utf-8-sig")), delimiter=";"))[bool(head):]
                out = io.StringIO()
                csv.writer(out, delimiter=mark, lineterminator="\n").writerows(rows)
                args[k] = out.getvalue()
    new = apply_edits(args.get("neuer_inhalt") or text, args, "\n\n" if m["filename"].lower().endswith((".md", ".txt")) else "\n")
    if new.strip() == text.strip():
        raise OperationError("Keine Änderung angegeben")
    new = new.replace("\n", "\r\n") if crlf else new
    try:
        data = new.encode(enc)
    except UnicodeEncodeError:
        data = new.encode()
    q = app.documents.receive(scope, m["filename"], data, {"channel": "erstellt" if own else "bearbeitet", "derived_from": m["document_id"]})
    try:
        r = app.documents.process(scope, q, title=m["title"], replaces=m["document_id"])
    except ParseError as exc:
        raise OperationError(str(exc)) from exc
    return OpResult({"document_id": r.document_id, "datei": m["filename"], "ersetzt": m["document_id"]}, target_ref=f"documents/manifests/{r.document_id}.yaml")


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
    """Dokument aus Katalog und Suche nehmen oder wieder aufnehmen (zurueck). Das Original bleibt im Archiv."""
    m = app.documents.manifest(scope, args["document_id"])
    if not m:
        raise OperationError("Dokument nicht gefunden")
    back = bool(args.get("zurueck"))
    if back and not m.get("hidden"):
        raise OperationError(f"{m['document_id']} ist nicht entfernt" + (f", es wurde durch {m['superseded_by']} ersetzt" if m.get("superseded_by") else ""))
    if back:
        m.pop("hidden")
    else:
        m["hidden"] = True
    app.documents._write_manifest(scope, m)
    try:
        app.search(scope).set_document_status(m["document_id"], "active" if back and not m.get("superseded_by") else "superseded")
    except Exception:
        pass
    if back:
        return OpResult({"document_id": m["document_id"], "title": m.get("title"), "status": "wieder da"}, target_ref=f"documents/manifests/{m['document_id']}.yaml")
    return OpResult({"document_id": m["document_id"], "title": m.get("title"), "status": "entfernt (Original bleibt im Archiv)"},
                    target_ref=f"documents/manifests/{m['document_id']}.yaml")


def register(ex) -> None:
    ex.register(Operation("document.create", {
        "type": "object", "required": ["filename", "format"], "additionalProperties": False,
        "properties": {"filename": {"type": "string", "minLength": 1, "maxLength": 100}, "format": {"type": "string", "pattern": r"^[a-z0-9]{1,8}$"},
                       "content": {"type": "string", "minLength": 1, "maxLength": 60000}, "aus": {"type": "string", "pattern": r"^D\d+$"},
                       "vorlage": {"type": "string", "pattern": r"^D\d+$"}, "eigenes": {"type": "boolean"}, "aussehen": {"type": "string", "maxLength": 3000}}},
        _create, roles={"owner", "runtime", "system", "shared"}, repeatable=True, side_effects=["documents/originals", "documents/manifests"]))
    ex.register(Operation("document.chart", {
        "type": "object", "required": ["titel"], "additionalProperties": False,
        "properties": {"titel": {"type": "string", "minLength": 1, "maxLength": 160}, "art": {"enum": KINDS}, "daten": {"type": "string", "maxLength": 20000}, "einheit": {"type": "string", "maxLength": 20},
                       "dataset_ids": {"type": "array", "maxItems": 4, "items": {"type": "string", "pattern": r"^T\d+$"}}, "sql": {"type": "string", "maxLength": 4000}}},
        _chart, roles={"owner", "runtime", "system", "shared"}, repeatable=True, side_effects=["documents/originals", "documents/manifests"]))
    ex.register(Operation("document.edit", {
        "type": "object", "required": ["document_id"], "additionalProperties": False,
        "properties": {"document_id": {"type": "string", "pattern": r"^D\d+$"}, "neuer_inhalt": {"type": "string", "maxLength": 60000},
                       "anhaengen": {"type": "string", "maxLength": 20000},
                       "ersetzen": {"type": "array", "maxItems": 20, "items": {
                           "type": "object", "additionalProperties": False, "required": ["alt", "neu"], "properties": {
                               "alt": {"type": "string", "minLength": 2, "maxLength": 4000}, "neu": {"type": "string", "maxLength": 4000}}}}}},
        _edit, roles={"owner", "runtime", "system", "shared"}, repeatable=True, side_effects=["documents/originals", "documents/manifests"]))
    ex.register(Operation("document.hide", {
        "type": "object", "required": ["document_id"], "additionalProperties": False,
        "properties": {"document_id": {"type": "string", "pattern": r"^D\d+$"}, "zurueck": {"type": "boolean"}}},
        _hide, roles={"owner", "runtime", "shared"}, approval=below(ORDERED), repeatable=True, side_effects=["documents/manifests"]))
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
                       "weg": {"type": "string", "maxLength": 80}, "doc_type": {"type": "string", "minLength": 2, "maxLength": 60}}},
        _set_meta, roles={"owner", "runtime", "shared"}, side_effects=["documents/manifests"]))
