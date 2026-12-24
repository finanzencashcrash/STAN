"""Word- und Excel-Dateien des Owners ändern, ohne sie neu zu bauen: Nur die betroffene Stelle im Paket ändert sich. Gestaltung, Diagramme, Bilder, Kopfzeilen,
bedingte Formate und alles andere bleiben, wie sie sind.
"""

from __future__ import annotations

import copy
import io
import logging
import posixpath
import re
import zipfile
from datetime import date, datetime

log = logging.getLogger("stan.ooxml")
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


def _parse(data: bytes):
    from lxml import etree
    return etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True))


def _dump(root) -> bytes:
    from lxml import etree
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _repack(z: zipfile.ZipFile, changed: dict[str, bytes], drop: set[str] = frozenset()) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as n:
        for i in z.infolist():
            if i.filename not in drop:
                n.writestr(i, changed.get(i.filename, z.read(i.filename)), zipfile.ZIP_DEFLATED)
    return out.getvalue()


def _rels(z: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str]]:
    """Id -> (Art, Pfad im Paket) der Verweise eines Teils."""
    folder, name = posixpath.split(part)
    path = posixpath.join(folder, "_rels", f"{name}.rels")
    if path not in z.namelist():
        return {}
    return {r.get("Id"): (r.get("Type", "").rsplit("/", 1)[-1], r.get("Target", "").lstrip("/") if r.get("Target", "").startswith("/")
                          else posixpath.normpath(posixpath.join(folder, r.get("Target", "")))) for r in _parse(z.read(path)) if r.get("TargetMode") != "External"}


# ---------------- Excel ----------------
def _sheets(z: zipfile.ZipFile) -> tuple[str, object, dict[str, str]]:
    """(Pfad der Mappe, ihr Baum, Blattname -> Pfad)."""
    book = next(p for k, p in _rels(z, "").values() if k == "officeDocument") if "_rels/.rels" in z.namelist() else "xl/workbook.xml"
    root, rels = _parse(z.read(book)), _rels(z, book)
    return book, root, {s.get("name"): rels[s.get(RID)][1] for s in root.iter(f"{S}sheet") if s.get(RID) in rels}


def _split(ref: str) -> tuple[int, int]:
    from openpyxl.utils import column_index_from_string
    m = re.fullmatch(r"\$?([A-Z]+)\$?(\d+)", ref)
    return int(m.group(2)), column_index_from_string(m.group(1))


def _box(ref: str) -> tuple[int, int, int, int]:
    a, _, b = ref.partition(":")
    (r1, c1), (r2, c2) = _split(a), _split(b or a)
    return r1, c1, r2, c2


def _inside(ref: str, row: int, col: int) -> bool:
    r1, c1, r2, c2 = _box(ref)
    return r1 <= row <= r2 and c1 <= col <= c2


def plain_value(old, is_date: bool, value):
    """Neuer Wert in der Art, die in der Zelle schon steht: „24.12.2026“ in einer Datumsspalte ist ein Datum, „1,7“ in einer Zahlenspalte eine Zahl."""
    if not isinstance(value, str) or value.startswith("="):
        return value
    if is_date:
        for f in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"):
            try:
                return datetime.strptime(value.strip(), f)
            except ValueError:
                continue
    if isinstance(old, (int, float)) and not isinstance(old, bool):
        from .parsers import _parse_number
        new = _parse_number(value)
        return value if new is None else new
    return value


def edit_cells(data: bytes, sheet: str, edits: list[dict]) -> bytes:
    """Zellen setzen (Zahl, Text, Formel mit „=“, None = leeren). ValueError, wenn es nicht geht."""
    from lxml import etree
    from openpyxl.formula.translate import Translator
    from openpyxl.utils import get_column_letter
    from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900, to_excel
    z = zipfile.ZipFile(io.BytesIO(data))
    book, wb, sheets = _sheets(z)
    path = sheets[sheet]
    root = _parse(z.read(path))
    body = root.find(f"{S}sheetData")
    rows = {int(r.get("r")): r for r in body if r.get("r")}
    epoch = CALENDAR_MAC_1904 if (pr := wb.find(f"{S}workbookPr")) is not None and pr.get("date1904") in ("1", "true") else CALENDAR_WINDOWS_1900
    merged = [m.get("ref") for m in root.iter(f"{S}mergeCell")]
    changed: dict[str, bytes] = {}

    def cell(ref: str):
        r, c = _split(ref)
        if r not in rows:
            rows[r] = etree.Element(f"{S}row", r=str(r))
            body.insert(sum(1 for x in body if int(x.get("r") or 0) < r), rows[r])
        row = rows[r]
        for i, x in enumerate(row):
            col = _split(x.get("r"))[1]
            if col == c:
                return x
            if col > c:
                break
        else:
            i = len(row)
        new = etree.Element(f"{S}c", r=ref)
        above = next((x for x in rows.get(r - 1, ()) if x.get("r") == f"{get_column_letter(c)}{r - 1}"), None)
        if above is not None and above.get("s") and r - 1 > 1:  # neue Zeile unter einer Tabelle sieht aus wie die darüber
            new.set("s", above.get("s"))
        row.insert(i, new)
        return new

    def free_shared(master) -> None:
        """Gemeinsame Formel: Hängen andere Zellen an dieser, bekommen sie ihre eigene, sonst wären sie kaputt."""
        f = master.find(f"{S}f")
        if f is None or f.get("t") != "shared" or not f.text:
            return
        for x in body.iter(f"{S}c"):
            g = x.find(f"{S}f")
            if g is not None and g is not f and g.get("t") == "shared" and g.get("si") == f.get("si") and not g.text:
                g.text = Translator(f"={f.text}", origin=master.get("r")).translate_formula(x.get("r"))[1:]
                for k in ("t", "si", "ref"):
                    g.attrib.pop(k, None)

    for e in edits:
        r, c = _split(e["cell"])
        if hit := next((m for m in merged if _inside(m, r, c) and m.split(":")[0].replace("$", "") != e["cell"]), None):
            raise ValueError(f"{e['cell']} gehört zu den verbundenen Zellen {hit}. Der Inhalt steht in {hit.split(':')[0]}")
        node, v = cell(e["cell"]), e["value"]
        free_shared(node)
        for x in list(node):
            node.remove(x)
        for k in ("t", "cm", "vm"):
            node.attrib.pop(k, None)
        if v is None or v == "":
            continue
        if isinstance(v, str) and v.startswith("=") and len(v) > 1:
            etree.SubElement(node, f"{S}f").text = v[1:]
        elif isinstance(v, bool):
            node.set("t", "b")
            etree.SubElement(node, f"{S}v").text = str(int(v))
        elif isinstance(v, (int, float)):
            etree.SubElement(node, f"{S}v").text = repr(v)
        elif isinstance(v, (datetime, date)):
            etree.SubElement(node, f"{S}v").text = repr(to_excel(v, epoch))
        else:
            node.set("t", "inlineStr")
            t = etree.SubElement(etree.SubElement(node, f"{S}is"), f"{S}t")
            t.text = v
            t.set(XML_SPACE, "preserve")
        for kind, part in _rels(z, path).values():  # Kopf einer formatierten Tabelle: Name steht zusätzlich in der Tabelle selbst
            if kind == "table" and part in z.namelist():
                tab = _parse(changed.get(part) or z.read(part))
                r1, c1, _, c2 = _box(tab.get("ref"))
                if r == r1 and c1 <= c <= c2 and tab.get("headerRowCount") != "0":
                    list(tab.iter(f"{S}tableColumn"))[c - c1].set("name", str(v))
                    changed[part] = _dump(tab)
    dim = root.find(f"{S}dimension")
    if dim is not None:  # Leser verlassen sich auf diese Angabe und übersähen sonst neue Zeilen
        cells = [_split(x.get("r")) for x in body.iter(f"{S}c")]
        if cells:
            dim.set("ref", f"{get_column_letter(min(c for _, c in cells))}{min(r for r, _ in cells)}:{get_column_letter(max(c for _, c in cells))}{max(r for r, _ in cells)}")
    calc = wb.find(f"{S}calcPr")
    if calc is None:
        calc = etree.Element(f"{S}calcPr")
        after = [x for x in wb if x.tag in (f"{S}{n}" for n in ("sheets", "functionGroups", "externalReferences", "definedNames"))]
        after[-1].addnext(calc)
    calc.set("fullCalcOnLoad", "1")
    changed |= {path: _dump(root), book: _dump(wb)}
    drop = {n for n in z.namelist() if n.endswith("/calcChain.xml")}  # Rechenreihenfolge legt Excel beim Öffnen neu an
    if drop:
        rel = posixpath.join(posixpath.dirname(book), "_rels", f"{posixpath.basename(book)}.rels")
        for part, key in ((rel, "Target"), ("[Content_Types].xml", "PartName")):
            tree = _parse(z.read(part))
            for x in list(tree):
                if (x.get(key) or "").endswith("calcChain.xml"):
                    tree.remove(x)
            changed[part] = _dump(tree)
    return _repack(z, changed, drop)


def formula_cells(data: bytes, empty_only: bool = False) -> int:
    """Wie viele Zellen eine Formel haben (empty_only: ohne gespeichertes Ergebnis)."""
    z, n = zipfile.ZipFile(io.BytesIO(data)), 0
    for part in _sheets(z)[2].values():
        if part in z.namelist() and b"<f" in (raw := z.read(part)):
            n += sum(1 for c in _parse(raw).iter(f"{S}c") if c.find(f"{S}f") is not None and not (empty_only and (c.findtext(f"{S}v") or "")))
    return n


def recalc(data: bytes) -> tuple[bytes, list[str]]:
    """Formeln mit LibreOffice durchrechnen und die Ergebnisse in die Datei schreiben: Vorschau auf dem Handy und STAN selbst lesen nur gespeicherte Werte.
    Zweiter Wert: Zellen, deren Formel LibreOffice nicht kennt (dort bleibt der alte Wert). OSError, wenn LibreOffice fehlt oder nicht mag."""
    from . import office
    from lxml import etree
    if not formula_cells(data):
        return data, []
    new = zipfile.ZipFile(io.BytesIO(office.convert(data, ".xlsx", "xlsx")[0]))
    fresh = _sheets(new)[2]
    z = zipfile.ZipFile(io.BytesIO(data))
    changed, unknown = {}, []
    for name, part in _sheets(z)[2].items():
        if name not in fresh or part not in z.namelist() or b"<f" not in (raw := z.read(part)):
            continue
        got = {c.get("r"): c for c in _parse(new.read(fresh[name])).iter(f"{S}c") if c.find(f"{S}f") is not None}
        root = _parse(raw)
        for c in root.iter(f"{S}c"):
            g = got.get(c.get("r"))
            if c.find(f"{S}f") is None or g is None:
                continue
            old, value = c.find(f"{S}v"), g.findtext(f"{S}v")
            if g.get("t") == "e" and value != "#DIV/0!" and c.get("t") != "e":
                unknown.append(f"{name}!{c.get('r')}")
                continue
            c.attrib.pop("t", None)
            if g.get("t"):
                c.set("t", g.get("t"))
            if old is None:
                old = etree.SubElement(c, f"{S}v")
            old.text = value
        changed[part] = _dump(root)
    return _repack(z, changed), unknown


# ---------------- Word ----------------
def _own_nodes(p):
    """Text, Umbrüche und Tabulatoren dieses Absatzes, ohne die Absätze eines darin verankerten Textfelds."""
    for n in p.iter(f"{W}t", f"{W}br", f"{W}cr", f"{W}tab"):
        if n.tag == f"{W}tab" and n.getparent().tag != f"{W}r":
            continue
        if next(a for a in n.iterancestors(f"{W}p")) is p:
            yield n


def _text(n) -> str:
    return (n.text or "") if n.tag == f"{W}t" else "\t" if n.tag == f"{W}tab" else "\n"


def _put(p, start: int, end: int, new: str) -> None:
    """Zeichen start bis end dieses Absatzes ersetzen. Der neue Text bekommt die Schrift der ersten ersetzten Stelle."""
    pos, first = 0, None
    for n in list(_own_nodes(p)):
        text = _text(n)
        a, b = max(start, pos), min(end, pos + len(text))
        pos += len(text)
        if n.tag == f"{W}t" and first is None and (a < b or start == end and pos - len(text) <= start <= pos):
            first = n
            n.text = text[:a - pos + len(text)] + new + text[b - pos + len(text):] if a < b else text[:start - pos + len(text)] + new + text[start - pos + len(text):]
            n.set(XML_SPACE, "preserve")
        elif a < b:
            if n.tag == f"{W}t":
                n.text = text[:a - pos + len(text)] + text[b - pos + len(text):]
                n.set(XML_SPACE, "preserve")
            else:
                n.getparent().remove(n)
    if first is None and new:
        from lxml import etree
        r = etree.SubElement(p, f"{W}r")
        t = etree.SubElement(r, f"{W}t")
        t.text = new
        t.set(XML_SPACE, "preserve")


def _drop(p) -> None:
    cell = p.getparent()
    if cell.tag == f"{W}tc" and len(cell.findall(f"{W}p")) == 1 or p.find(f"{W}pPr/{W}sectPr") is not None:  # eine Zelle braucht einen Absatz
        for r in p.findall(f"{W}r"):
            p.remove(r)
    else:
        cell.remove(p)


MARK = re.compile(r"(?m)^\s*(#{1,6}\s+|[-*•]\s+|\|\s*)|\*\*|\s*\|\s*$")  # Auszeichnung, die beim Lesen dazukommt, in der Datei aber nicht steht


def _swap(root, old: str, new: str) -> bool:
    """Eine Stelle ersetzen, auch über Absatzgrenzen und über mehrere Schriftschnitte hinweg."""
    paras = [p for p in root.iter(f"{W}p") if not any(a.tag == f"{MC}Fallback" for a in p.iterancestors())]
    texts = ["".join(map(_text, _own_nodes(p))) for p in paras]
    whole, starts = "", []
    for t in texts:
        starts.append(len(whole))
        whole += t + "\n"
    for want in dict.fromkeys((old, MARK.sub("", old))):
        words = [re.escape(w) for w in want.split()]
        m = re.search(r"[\s|;]+".join(words), whole) if words else None
        if m:
            break
    else:
        return False
    hit = [i for i, s in enumerate(starts) if s < m.end() and s + len(texts[i]) >= m.start()]
    lines = [MARK.sub("", x) if want != old else x for x in new.split("\n")]
    if len(hit) == 1:
        whole_para = m.start() <= starts[hit[0]] and m.end() >= starts[hit[0]] + len(texts[hit[0]])
        lines = [x for x in lines if x.strip()] or [""]
        if not whole_para or "\n" in old:  # Teil eines Absatzes: Zeilenumbruch statt neuer Absatz
            lines = ["\n".join(lines)]
    else:
        lines = [x for x in lines if x.strip()] or [""]
    for n, i in enumerate(hit):
        a, b = max(0, m.start() - starts[i]), min(len(texts[i]), m.end() - starts[i])
        last = n == len(hit) - 1
        if n >= len(lines) and a == 0 and b == len(texts[i]):
            _drop(paras[i])
            continue
        if last and len(lines) > n + 1:
            anchor = paras[i]
            for extra in lines[n + 1:]:
                twin = copy.deepcopy(paras[i])
                _put(twin, 0, len(texts[i]), extra)
                anchor.addnext(twin)
                anchor = twin
        _put(paras[i], a, b, lines[n] if n < len(lines) else "")
    for fb in root.iter(f"{MC}Fallback"):  # Textfelder stehen für ältere Programme doppelt in der Datei
        for p in fb.iter(f"{W}p"):
            t = "".join(map(_text, _own_nodes(p)))
            if len(hit) == 1 and t == texts[hit[0]]:
                _put(p, m.start() - starts[hit[0]], m.end() - starts[hit[0]], " ".join(lines))
    return True


def _breaks(root) -> None:
    """Zeilenumbrüche im Text sind in Word eigene Elemente."""
    from lxml import etree
    for t in [t for t in root.iter(f"{W}t") if "\n" in (t.text or "")]:
        first, *rest = t.text.split("\n")
        t.text, at = first, t
        for x in rest:
            br = etree.Element(f"{W}br")
            at.addnext(br)
            at = etree.Element(f"{W}t")
            at.text = x
            at.set(XML_SPACE, "preserve")
            br.addnext(at)


def edit_text(data: bytes, swaps: list[dict], append: str = "") -> tuple[bytes, list[str]]:
    """Textstellen in einer Word-Datei ersetzen und Absätze anhängen. Zweiter Wert: Stellen, die nicht gefunden wurden (dann ist nichts geändert)."""
    from lxml import etree
    z = zipfile.ZipFile(io.BytesIO(data))
    parts = ["word/document.xml", *(n for n in z.namelist() if re.fullmatch(r"word/(header|footer|footnotes|endnotes)\d*\.xml", n))]
    trees = {n: _parse(z.read(n)) for n in parts}
    missing, touched = [], set()
    for s in swaps:
        where = next((n for n, t in trees.items() if _swap(t, s["alt"], s["neu"])), None)
        if where:
            touched.add(where)
        else:
            missing.append(s["alt"][:120])
    if missing:
        return data, missing
    if append.strip():
        body = trees[parts[0]].find(f"{W}body")
        styles = {}
        if "word/styles.xml" in z.namelist():
            for st in _parse(z.read("word/styles.xml")).iter(f"{W}style"):
                name = st.find(f"{W}name")
                styles[(name.get(f"{W}val") if name is not None else "").lower()] = st.get(f"{W}styleId")
        plain = next((p for p in reversed(body.findall(f"{W}p")) if "".join(map(_text, _own_nodes(p))).strip() and not _heading(p, styles)), None)
        end = body.find(f"{W}sectPr")
        for line in append.strip("\n").split("\n"):
            if not line.strip():
                continue
            head = re.match(r"(#{1,6})\s+(.*)", line)
            p = etree.Element(f"{W}p")
            look = plain.find(f"{W}pPr") if plain is not None and not head else None
            if look is not None:
                p.append(copy.deepcopy(look))
                for x in p[0].findall(f"{W}sectPr"):
                    p[0].remove(x)
            if head and (style := styles.get(f"heading {len(head.group(1))}")):
                etree.SubElement(etree.SubElement(p, f"{W}pPr"), f"{W}pStyle").set(f"{W}val", style)
            for n, piece in enumerate(re.split(r"\*\*", head.group(2) if head else line)):
                if not piece:
                    continue
                r = etree.SubElement(p, f"{W}r")
                font = next((x.find(f"{W}rPr") for x in plain.iter(f"{W}r")), None) if plain is not None and not head else None
                if font is not None:
                    r.append(copy.deepcopy(font))
                if n % 2 or head and not styles.get(f"heading {len(head.group(1))}"):
                    rpr = r.find(f"{W}rPr")
                    rpr = etree.SubElement(r, f"{W}rPr") if rpr is None else rpr
                    if rpr.find(f"{W}b") is None:  # Word achtet auf die Reihenfolge: fett steht hinter Vorlage und Schriftart
                        rpr.insert(sum(1 for x in rpr if x.tag in (f"{W}rStyle", f"{W}rFonts")), etree.Element(f"{W}b"))
                t = etree.SubElement(r, f"{W}t")
                t.text = piece
                t.set(XML_SPACE, "preserve")
            body.append(p) if end is None else end.addprevious(p)
        touched.add(parts[0])
    for n in touched:
        _breaks(trees[n])
    return _repack(z, {n: _dump(trees[n]) for n in touched}), []


def _heading(p, styles: dict) -> bool:
    st = p.find(f"{W}pPr/{W}pStyle")
    return st is not None and st.get(f"{W}val") in {v for k, v in styles.items() if k.startswith(("heading", "title"))}
