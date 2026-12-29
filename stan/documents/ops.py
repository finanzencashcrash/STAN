"""Executor-Operationen für Dokumente."""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import datetime

from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import ORDERED, below
from ..util import BERLIN, clip, payload_hash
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
    from . import fonts
    from .look import backdrop, read
    if kept := app.documents.source_look(scope, ref):  # selbst erstellt: das genaue Aussehen ist bekannt
        return kept
    name, data = app.documents.original(scope, ref)
    css = read(data, name)
    fonts.provide(app, css)
    try:
        if page and backdrop(data, name):
            css += f"\n@page {{background: {ref}}}"
    except Exception as exc:
        log.info("Kein Hintergrund aus %s: %s", ref, exc)
    return css


def made_here(m: dict) -> bool:
    return any((p.get("source") or {}).get("channel") in ("erstellt", "skill") for p in m.get("provenance") or [])


def text_of(app, doc_id: str, scope: str = "owner") -> str:
    """Der Text eines Dokuments, wie das Modell ihn bearbeiten kann. Von einem Brief, den nur noch das PDF kennt: mit Absätzen statt Zeilen."""
    docs, m = app.documents, app.documents.manifest(scope, doc_id) or {}
    if docs.has_source(scope, doc_id):
        return docs.source(scope, doc_id)
    if m.get("source_kind") == "pdf" and made_here(m):
        from . import apart, brief
        from .look import as_text
        try:
            text = apart.run(as_text, docs.original(scope, doc_id)[1])
            if brief.split(text):
                return text
        except Exception as exc:
            log.info("%s nicht als Brief gelesen: %s", doc_id, exc)
    return "\n\n".join(s["text"] for s in docs.segments(scope, doc_id))


def written_here(m: dict | None) -> bool:
    """Von STAN geschrieben, und nicht ausdrücklich ein Muster mit Lücken."""
    return bool(m) and made_here(m) and m.get("source_kind") in ("pdf", "docx", "xlsx", "pptx", "csv", "md", "txt") and not any((p.get("source") or {}).get("muster") for p in m.get("provenance") or [])


def unfit(app, scope: str, doc_id: str) -> list[str]:
    """Das letzte Tor, bevor etwas rausgeht, egal auf welchem Weg es entstanden ist: Woran eine hier gebaute Datei sicher scheitert. Gewollte Muster und eigene Dateien des Owners bleiben unberührt."""
    from ..services.quality import hard
    from .brief import split, wrong
    m = app.documents.manifest(scope, doc_id)
    if not written_here(m):
        return []
    text = text_of(app, doc_id, scope)
    b = split(text) if m["source_kind"] in ("pdf", "docx") else None
    return wrong(b) if b else hard(text)


def own_letter(app, scope: str) -> str | None:
    """Das Anschreiben, das in diesem Bereich selbst geschickt wurde: So sollen die Briefe dort aussehen. Ausdrücklich als Vorlage Benanntes zuerst, dann das neueste.
    Was STAN gebaut hat, ist nie Vorbild, auch wenn es zurückgeschickt wird: Sonst würde ein misslungener Brief zum Muster für alle folgenden."""
    from .letter import CLOSING, OPENING
    found, made = [], None
    for m in app.documents.list(scope):
        names = " ".join([m.get("title") or "", m.get("filename") or "", *(m.get("aliases") or [])]).lower()
        if not re.search(r"anschreiben|bewerbung|motivation|cover.?letter|briefvorlage|formatierung", names) or re.search(r"automat|regel|pipeline|humanizer", names):
            continue
        channels = {(p.get("source") or {}).get("channel") for p in m.get("provenance") or []}
        if channels & {"erstellt", "skill", "gmail"}:
            continue
        try:
            lines = "\n".join(s["text"] for s in app.documents.segments(scope, m["document_id"])).splitlines()
        except Exception:
            continue
        opens = next((n for n, x in enumerate(lines) if OPENING.match(x.strip())), None)
        if opens is None or len(lines) >= 160 or not any(CLOSING.match(x.strip()) for x in lines[opens:]):
            continue
        made = _made_here(app, scope) if made is None else made
        mine, nr = _body_words(lines[opens:]), int(m["document_id"][1:])
        if m.get("original_sha256") in made[0] or any(n < nr and _alike(mine, w) for n, w in made[1]):  # zurückgeschickt ist nur, was nach STANs Brief kam: Der eigene ist älter und ihnen natürlich ähnlich
            continue
        found.append((bool(re.search(r"vorlage|referenz|muster|formatierung", names)), not channels & {"pc", "bearbeitet"}, m["document_id"]))
    return max(found, key=lambda x: (*x[:2], int(x[2][1:])))[2] if found else None


def _made_here(app, scope: str) -> tuple[set, list[tuple[int, set]]]:
    """Prüfsummen und (Nummer, Wörter) aller Briefe, die STAN hier geschrieben hat, auch der überholten."""
    from .letter import OPENING
    sums, words = set(), []
    for m in app.documents.list(scope, include_superseded=True):
        if {(p.get("source") or {}).get("channel") for p in m.get("provenance") or []} & {"erstellt", "skill"}:
            sums.add(m.get("original_sha256"))
            if app.documents.has_source(scope, m["document_id"]):
                lines = app.documents.source(scope, m["document_id"]).splitlines()
                if (n := next((n for n, x in enumerate(lines) if OPENING.match(x.strip())), None)) is not None:
                    words.append((int(m["document_id"][1:]), _body_words(lines[n:])))
    return sums, words


def _body_words(lines: list[str]) -> set[str]:
    return set(re.findall(r"\w{4,}", " ".join(lines).lower()))


def _alike(a: set, b: set) -> bool:
    return len(a & b) >= 0.8 * max(len(a), len(b), 1)


HOW_ON = ". Behebe das und ruf es noch einmal auf. Nur für ein Muster mit gewollten Lücken: muster=true"  # nur für das Modell
BY_CHOICE = "/* bewusst gewählt */\n"  # steht vor einer Gestaltung, die sich der Owner anders gewünscht hat als sein eigener Brief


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


def _fitted(app, scope: str, mine) -> str:
    """Den eigenen Brief zur Probe selbst setzen und die Abstände nachstellen, bis er dem Original gleicht."""
    from . import apart
    from .brief import compose, split
    from .look import as_text, marks, tuned
    from .make import to_pdf
    name, data = app.documents.original(scope, mine.doc)
    try:
        if not name.lower().endswith(".pdf") or not (b := split(apart.run(as_text, data), mine)):
            return mine.css
        text = compose(b, mine, _today(), fixed=True)
        return tuned(mine.css, apart.run(marks, data), lambda look: to_pdf(text, look))
    except Exception as exc:  # dann bleibt es bei dem, was gemessen ist
        log.info("Gestaltung von %s nicht nachgestellt: %s", mine.doc, exc)
        return mine.css


def letter_home(app, scope: str, ref: str | None = None):
    """Der eigene Brief als Vorbild (brief.Home), einmal gemessen und dann gemerkt. ref: dieses Dokument statt des üblichen, wirft NoLook, wenn es kein Aussehen hat. None: Es gibt keinen."""
    from .brief import home
    from .look import NoLook
    named = ref is not None
    ref = ref or own_letter(app, scope)
    if not ref:
        return None
    known = app.documents.__dict__.setdefault("_homes", {})
    if (scope, ref) not in known:
        try:
            css = _look_of(app, scope, ref, True) + "\n.text {text-align: justify}"
        except NoLook as exc:
            log.info("Gestaltung von %s nicht übernommen: %s", ref, exc)
            if named:
                raise
            return None
        mine = home(_letter_text(app, scope, ref).split("\n"), css, ref, (app.documents.manifest(scope, ref) or {}).get("title", ""))
        known[scope, ref] = replace(mine, css=_fitted(app, scope, mine))
    return known[scope, ref]


def _letter(app, args: dict, scope: str, fmt: str, content: str, load):
    """Einen Brief setzen: (Datei, Text, Gestaltung, Hinweise). None: Es ist keiner. Die Gestaltung kommt aus dem eigenen Brief und nur dann aus aussehen, wenn das jemand bewusst so wollte."""
    from . import brief, fonts
    from .make import Pictures, make
    from .look import NoLook, page_margins
    own, told = letter_home(app, scope), {}
    b = brief.split(content, own)
    if not b:
        return None
    mine, given, wish = own, args.get("aussehen") or "", args.get("eigene_gestaltung")
    if args.get("vorlage") and (ref := _current(app, scope, args["vorlage"])["document_id"]) != (own.doc if own else ""):
        try:
            other = letter_home(app, scope, ref)
        except NoLook:
            if not own:
                raise  # sagt, was stattdessen geht
            other = None
        if other and (other.absender or not own):
            mine = brief.Home(own.absender or other.absender, own.ort or other.ort, other.folge, other.css, ref, other.titel) if own else other
        else:  # ein Lebenslauf ist kein Vorbild für einen Brief, auch wenn das Modell ihn nennt
            told["gestaltung"] = f"{ref} ist kein Brief, gesetzt ist er wie der eigene Brief {own.doc}"
    if given.startswith(BY_CHOICE):
        css, given = given, ""
    else:
        css = mine.css if mine else ""
        if given and css and not wish:  # sonst sucht sich das Modell bei jedem Brief eine andere Schrift aus
            given, told["gestaltung"] = "", f"Gesetzt wie der eigene Brief {mine.doc}, ohne aussehen. Hat der Owner das andere Aussehen ausdrücklich verlangt: noch einmal mit eigene_gestaltung=true"
        css = f"{css}\n{given}" if given else css
    text = brief.compose(b, mine, _today(), bool(b.datum) and args.get("datum") == b.datum)
    if (bad := brief.wrong(b)) and not args.get("muster"):
        raise OperationError("Nicht angelegt, so könnte der Brief nicht rausgehen: " + "; ".join(bad[:6]) + HOW_ON)
    if fmt == "pdf":
        fonts.provide(app, css)
        look = css
        data, css, found = brief.typeset(text, css, Pictures(load), letter=True)
        if look and css != look:  # nie stillschweigend anders aussehen
            log.warning("%s ließ sich nicht wie vorgesehen setzen", args.get("filename"))
            told["prüfen"] = ["Die Gestaltung ließ sich so nicht setzen, der Brief sieht etwas anders aus als das Vorbild"]
        if found["satz"]:
            raise OperationError("Nicht angelegt, das Blatt ist nicht in Ordnung: " + "; ".join(found["satz"]))
        if found["seiten"] > 1:
            told["prüfen"] = [*told.get("prüfen", []), f"{found['seiten']} Seiten, für eine sind es etwa {found['zuviel']} Zeichen zu viel"]
    else:
        data = make(fmt, text, css or f"@page {{margin: {' '.join(f'{x:.0f}pt' for x in page_margins(''))}}}", load)
    told |= {"aussehen_wie": f"{mine.doc} {mine.titel}".strip()} if mine and css.startswith(mine.css.split("\n")[0]) else {}
    if b.daneben:
        told["weggelassen"] = f"Das gehört nicht in den Brief und steht nicht drin: {clip(b.daneben, 300)}"
    if gone := brief.missing(b):
        told["prüfen"] = [*told.get("prüfen", []), *gone]
    chosen = (args.get("aussehen") or "").startswith(BY_CHOICE) or bool(given and mine)
    return data, text, (BY_CHOICE if chosen and not css.startswith(BY_CHOICE) else "") + css, told


def _printed(app, args: dict, scope: str, fmt: str, content: str, load):
    """Jede andere PDF- oder Word-Datei: (Datei, Text, Gestaltung, Hinweise)."""
    from . import brief, fonts
    from .make import Pictures, make
    from ..util import printable
    look, told = args.get("aussehen") or "", {}
    if args.get("vorlage"):
        look = _look_of(app, scope, _current(app, scope, args["vorlage"])["document_id"], fmt == "pdf") + "\n" + look
    if fmt != "pdf":
        return make(fmt, content, look, load), content, look, told
    content = printable(content)
    fonts.provide(app, look)
    data, used, found = brief.typeset(content, look, Pictures(load))
    if used != look:
        told["gestaltung"] = "Die gewünschte Gestaltung war so nicht lesbar zu setzen, sie ist jetzt einfacher"
    if found["satz"]:
        told["prüfen"] = found["satz"]
    return data, content, used, told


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

    def load(ref: str) -> bytes:
        return app.documents.original(scope, _current(app, scope, ref)["document_id"])[1]
    try:
        if fmt in ("pdf", "docx"):
            data, content, look, told = _letter(app, args, scope, fmt, content, load) or _printed(app, args, scope, fmt, content, load)
        else:
            data = make(fmt, content, look, load)
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    if fmt == "xlsx":  # Ergebnisse der Formeln gleich mitspeichern, sonst zeigt die Vorschau auf dem Handy leere Zellen
        from .ooxml import recalc
        try:
            data = recalc(data)[0]
        except OSError as exc:
            log.info("Formeln nicht vorgerechnet: %s", exc)
    if args.get("gleicht") and fmt == "pdf" and _same_sheet(args["gleicht"], data):  # nur neu gesetzt, und es kam dasselbe heraus: keine neue Fassung
        return OpResult({"document_id": args["ersetzt"], "datei": f"{stem}.{fmt}", "unverändert": True, **{k: v for k, v in told.items() if k == "prüfen"}}, target_ref=f"documents/manifests/{args['ersetzt']}.yaml")
    if not args.get("muster") and (odd := app.quality.form(content, kind="datei")):
        told["prüfen"] = list(dict.fromkeys([*told.get("prüfen", []), *odd]))
    q = app.documents.receive(scope, f"{stem}.{fmt}", data, {"channel": "erstellt", **({"muster": True} if args.get("muster") else {})})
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


def _same_sheet(a: bytes, b: bytes) -> bool:
    """Sehen zwei PDFs gleich aus?"""
    import pymupdf
    x, y = pymupdf.open("pdf", a), pymupdf.open("pdf", b)
    return len(x) == len(y) and all(p.get_text() == q.get_text() and p.get_pixmap(dpi=60).samples == q.get_pixmap(dpi=60).samples for p, q in zip(x, y))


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
    text, again = apply_edits(args.get("neuer_inhalt") or old, args), bool(args.get("neu_setzen"))
    if text.strip() == old.strip() and not again:
        raise OperationError("Keine Änderung angegeben. Nur neu setzen: neu_setzen=true")
    from .brief import split
    look, more = app.documents.source_look(scope, m["document_id"]), {}
    if args.get("aussehen"):
        look, more = args["aussehen"], {"eigene_gestaltung": True}
    elif fmt in ("pdf", "docx") and (home := letter_home(app, scope)) and (b := split(text, home)):
        look = look if look.startswith(BY_CHOICE) else ""  # Briefe folgen dem eigenen Brief: Eine früher misslungene Gestaltung wird nicht weitergereicht
        more = {"datum": b.datum} if b.datum and (was := split(old, home)) and was.datum != b.datum else {}  # ausdrücklich so geändert
    new = {"filename": m["filename"], "format": fmt, "content": text, "ersetzt": m["document_id"], "muster": bool(args.get("muster")), **({"aussehen": look} if look else {}), **more}
    res = _create(app, {**new, "gleicht": data} if again else new, scope)
    if res.data["document_id"] == m["document_id"]:
        if again:
            return res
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


def _same_place(text: str, want: str) -> tuple[int, int] | None:
    """Dieselbe Stelle, nur anders umbrochen: Wer ein PDF liest, sieht Zeilenenden, getrennte Wörter und keine Auszeichnung. Nur, wenn sie eindeutig ist."""
    letters = [(c, i) for i, c in enumerate(text) if not (c.isspace() or c in "-\u00ad\u2010\u2011*_")]
    flat, look = "".join(c for c, _ in letters), "".join(c for c in want if not (c.isspace() or c in "-\u00ad\u2010\u2011*_"))
    if len(look) < 12 or flat.count(look) != 1:
        return None
    k = flat.index(look)
    return letters[k][1], letters[k + len(look) - 1][1] + 1


def apply_edits(text: str, args: dict, gap: str = "\n\n", every: bool = False) -> str:
    """Stellen wörtlich ersetzen und anhängen. Passt eine Stelle nicht, wird gar nichts geändert. every: überall, wo sie vorkommt, nicht nur beim ersten Mal."""
    missing = []
    for e in args.get("ersetzen") or []:
        if e["alt"] in text:
            text = text.replace(e["alt"], e["neu"], -1 if every else 1)
        elif at := _same_place(text, e["alt"]):
            text = text[:at[0]] + e["neu"] + text[at[1]:]
        else:
            missing.append(e["alt"][:120])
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


def _there(app, args, scope, since):
    """Nach einem Absturz mitten im Schreiben: Steht die Datei, die aus genau diesem Aufruf entstand, schon da?"""
    mark = payload_hash(args)
    for m in sorted(app.documents.list(scope), key=lambda m: int(m["document_id"][1:]), reverse=True)[:20]:
        if any((p.get("source") or {}).get("aufruf") == mark and p.get("received_at", "") >= since for p in m.get("provenance") or []):
            return {"document_id": m["document_id"], "datei": m["filename"], **({"ersetzt": m["supersedes"]} if m.get("supersedes") else {})}
    return None


def _steps(args, r):
    """Zurückdrehen heißt hier: ausblenden, und die Fassung davor gilt wieder."""
    return [{"art": "dokument", "id": r["document_id"], "vorher": None, "nachher": {"superseded_by": None}}]


def register(ex) -> None:
    ex.register(Operation("document.create", {
        "type": "object", "required": ["filename", "format"], "additionalProperties": False,
        "properties": {"filename": {"type": "string", "minLength": 1, "maxLength": 100}, "format": {"type": "string", "pattern": r"^[a-z0-9]{1,8}$"},
                       "content": {"type": "string", "minLength": 1, "maxLength": 60000}, "aus": {"type": "string", "pattern": r"^D\d+$"},
                       "vorlage": {"type": "string", "pattern": r"^D\d+$"}, "eigenes": {"type": "boolean"}, "ersetzt": {"type": "string", "pattern": r"^D\d+$"}, "eigene_gestaltung": {"type": "boolean"}, "muster": {"type": "boolean"}, "aussehen": {"type": "string", "maxLength": 3000}}},
        _create, roles={"owner", "runtime", "system", "shared"}, repeatable=True, applied=_there, steps_of=_steps,
        side_effects=["documents/originals", "documents/manifests"]))
    ex.register(Operation("document.chart", {
        "type": "object", "required": ["titel"], "additionalProperties": False,
        "properties": {"titel": {"type": "string", "minLength": 1, "maxLength": 160}, "art": {"enum": KINDS}, "daten": {"type": "string", "maxLength": 20000}, "einheit": {"type": "string", "maxLength": 20},
                       "dataset_ids": {"type": "array", "maxItems": 4, "items": {"type": "string", "pattern": r"^T\d+$"}}, "sql": {"type": "string", "maxLength": 4000}}},
        _chart, roles={"owner", "runtime", "system", "shared"}, repeatable=True, applied=_there, steps_of=_steps, side_effects=["documents/originals", "documents/manifests"]))
    ex.register(Operation("document.edit", {
        "type": "object", "required": ["document_id"], "additionalProperties": False,
        "properties": {"document_id": {"type": "string", "pattern": r"^D\d+$"}, "neuer_inhalt": {"type": "string", "maxLength": 60000},
                       "anhaengen": {"type": "string", "maxLength": 20000}, "neu_setzen": {"type": "boolean"}, "muster": {"type": "boolean"}, "aussehen": {"type": "string", "maxLength": 3000}, "eigene_gestaltung": {"type": "boolean"},
                       "ersetzen": {"type": "array", "maxItems": 20, "items": {
                           "type": "object", "additionalProperties": False, "required": ["alt", "neu"], "properties": {
                               "alt": {"type": "string", "minLength": 2, "maxLength": 4000}, "neu": {"type": "string", "maxLength": 4000}}}}}},
        _edit, roles={"owner", "runtime", "system", "shared"}, repeatable=True, applied=_there, side_effects=["documents/originals", "documents/manifests"]))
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
