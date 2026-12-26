"""Word- und Excel-Dateien des Owners ändern, ohne sie neu zu bauen: Nur die betroffene Stelle im Paket ändert sich. Gestaltung, Diagramme, Bilder, Kopfzeilen,
bedingte Formate und alles andere bleiben, wie sie sind.
"""

from __future__ import annotations

import copy
import io
import itertools
import logging
import posixpath
import re
import zipfile
from datetime import date, datetime

from ..util import printable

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
                n.writestr(copy.copy(i), changed.get(i.filename) or z.read(i.filename), zipfile.ZIP_DEFLATED)  # Kopie: writestr trägt sonst die neue Stelle ins alte Verzeichnis ein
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
        for f in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M"):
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
    z = zipfile.ZipFile(io.BytesIO(data))
    book, wb, sheets = _sheets(z)
    s = _Sheet(z, sheets[sheet], wb)
    for e in edits:
        s.set(e["cell"], e["value"])
    s.resize()
    _recalculate(wb)
    drop = {n for n in z.namelist() if n.endswith("/calcChain.xml")}  # Rechenreihenfolge legt Excel beim Öffnen neu an
    return _repack(z, {**s.tables, s.path: _dump(s.root), book: _dump(wb), **(_without_chain(z, book) if drop else {})}, drop)


class _Sheet:
    """Ein Tabellenblatt, an dem Zellen geändert werden. Alles andere bleibt, wie es ist."""

    def __init__(self, z, path: str, wb):
        from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900
        self.z, self.path, self.root = z, path, _parse(z.read(path))
        self.body = self.root.find(f"{S}sheetData")
        self.rows = {int(r.get("r")): r for r in self.body if r.get("r")}
        self.merged = [m.get("ref") for m in self.root.iter(f"{S}mergeCell")]
        self.epoch = CALENDAR_MAC_1904 if (pr := wb.find(f"{S}workbookPr")) is not None and pr.get("date1904") in ("1", "true") else CALENDAR_WINDOWS_1900
        self.tables: dict[str, bytes] = {}

    def set(self, ref: str, value) -> None:
        r, c = _split(ref)
        if hit := next((m for m in self.merged if _inside(m, r, c) and m.split(":")[0].replace("$", "") != ref), None):
            raise ValueError(f"{ref} gehört zu den verbundenen Zellen {hit}. Der Inhalt steht in {hit.split(':')[0]}")
        node = self._cell(ref, r, c)
        self._free_shared(node)
        for x in list(node):
            node.remove(x)
        for k in ("t", "cm", "vm"):
            node.attrib.pop(k, None)
        if value is not None and value != "":
            self._write(node, value)
            self._rename_column(r, c, value)

    def _cell(self, ref: str, r: int, c: int):
        from lxml import etree
        from openpyxl.utils import get_column_letter
        if r not in self.rows:
            self.rows[r] = etree.Element(f"{S}row", r=str(r))
            self.body.insert(sum(1 for x in self.body if int(x.get("r") or 0) < r), self.rows[r])
        row = self.rows[r]
        cols = [_split(x.get("r"))[1] for x in row]
        if c in cols:
            return row[cols.index(c)]
        new = etree.Element(f"{S}c", r=ref)
        above = next((x for x in self.rows.get(r - 1, ()) if x.get("r") == f"{get_column_letter(c)}{r - 1}"), None)
        if above is not None and above.get("s") and r - 1 > 1:  # neue Zeile unter einer Tabelle sieht aus wie die darüber
            new.set("s", above.get("s"))
        row.insert(next((i for i, x in enumerate(cols) if x > c), len(cols)), new)
        return new

    def _free_shared(self, master) -> None:
        """Gemeinsame Formel: Hängen andere Zellen an dieser, bekommen sie ihre eigene, sonst wären sie kaputt."""
        from openpyxl.formula.translate import Translator
        f = master.find(f"{S}f")
        if f is None or f.get("t") != "shared" or not f.text:
            return
        for x in self.body.iter(f"{S}c"):
            g = x.find(f"{S}f")
            if g is not None and g is not f and g.get("t") == "shared" and g.get("si") == f.get("si") and not g.text:
                g.text = Translator(f"={f.text}", origin=master.get("r")).translate_formula(x.get("r"))[1:]
                for k in ("t", "si", "ref"):
                    g.attrib.pop(k, None)

    def _write(self, node, value) -> None:
        from lxml import etree
        from openpyxl.utils.datetime import to_excel
        if isinstance(value, str):
            value = printable(value)
        if isinstance(value, str) and not (value.startswith("=") and len(value) > 1):
            node.set("t", "inlineStr")
            t = etree.SubElement(etree.SubElement(node, f"{S}is"), f"{S}t")
            t.text = value
            t.set(XML_SPACE, "preserve")
            return
        tag, text = "v", None
        if isinstance(value, str):
            tag, text = "f", value[1:]
        elif isinstance(value, bool):
            node.set("t", "b")
            text = str(int(value))
        else:
            value = to_excel(value, self.epoch) if isinstance(value, (datetime, date)) else value
            text = str(int(value)) if isinstance(value, float) and value.is_integer() and abs(value) < 1e15 else repr(value)
        etree.SubElement(node, f"{S}{tag}").text = text

    def _rename_column(self, r: int, c: int, value) -> None:
        """Kopf einer formatierten Tabelle: Der Name steht zusätzlich in der Tabelle selbst."""
        for kind, part in _rels(self.z, self.path).values():
            if kind != "table" or part not in self.z.namelist():
                continue
            tab = _parse(self.tables.get(part) or self.z.read(part))
            r1, c1, _, c2 = _box(tab.get("ref"))
            if r == r1 and c1 <= c <= c2 and tab.get("headerRowCount") != "0":
                list(tab.iter(f"{S}tableColumn"))[c - c1].set("name", str(value))
                self.tables[part] = _dump(tab)

    def resize(self) -> None:
        """Leser verlassen sich auf die angegebene Größe und übersähen sonst neue Zeilen."""
        from openpyxl.utils import get_column_letter as letter
        dim, cells = self.root.find(f"{S}dimension"), [_split(x.get("r")) for x in self.body.iter(f"{S}c")]
        if dim is not None and cells:
            r, c = zip(*cells)
            dim.set("ref", f"{letter(min(c))}{min(r)}:{letter(max(c))}{max(r)}")


def _recalculate(wb) -> None:
    """Excel und LibreOffice rechnen beim nächsten Öffnen alles neu."""
    from lxml import etree
    calc = wb.find(f"{S}calcPr")
    if calc is None:
        calc = etree.Element(f"{S}calcPr")
        [x for x in wb if x.tag in (f"{S}{n}" for n in ("sheets", "functionGroups", "externalReferences", "definedNames"))][-1].addnext(calc)
    calc.set("fullCalcOnLoad", "1")


def _without_chain(z, book: str) -> dict[str, bytes]:
    """Verweise auf die gelöschte Rechenreihenfolge entfernen."""
    out, rel = {}, posixpath.join(posixpath.dirname(book), "_rels", f"{posixpath.basename(book)}.rels")
    for part, key in ((rel, "Target"), ("[Content_Types].xml", "PartName")):
        tree = _parse(z.read(part))
        for x in list(tree):
            if (x.get(key) or "").endswith("calcChain.xml"):
                tree.remove(x)
        out[part] = _dump(tree)
    return out


def formula_cells(data: bytes, empty_only: bool = False) -> int:
    """Wie viele Zellen eine Formel haben (empty_only: ohne gespeichertes Ergebnis)."""
    z, n = zipfile.ZipFile(io.BytesIO(data)), 0
    for part in _sheets(z)[2].values():
        if part in z.namelist() and b"<f" in (raw := z.read(part)):
            n += sum(1 for c in _parse(raw).iter(f"{S}c") if c.find(f"{S}f") is not None and not (empty_only and (c.findtext(f"{S}v") or "")))
    return n


def _unsolved(z: zipfile.ZipFile) -> bytes:
    """Dieselbe Mappe ohne gespeicherte Ergebnisse: LibreOffice glaubt denen von Excel sonst und rechnet nichts neu."""
    out = {}
    for part in _sheets(z)[2].values():
        if part in z.namelist() and b"<f" in (raw := z.read(part)):
            root = _parse(raw)
            for c in root.iter(f"{S}c"):
                if c.find(f"{S}f") is not None and (v := c.find(f"{S}v")) is not None:
                    c.remove(v)
                    c.attrib.pop("t", None)
            out[part] = _dump(root)
    return _repack(z, out)


def recalc(data: bytes) -> tuple[bytes, list[str]]:
    """Formeln mit LibreOffice durchrechnen und die Ergebnisse in die Datei schreiben: Vorschau auf dem Handy und STAN selbst lesen nur gespeicherte Werte.
    Zweiter Wert: Zellen, deren Formel LibreOffice nicht kennt (dort bleibt der alte Wert). OSError, wenn LibreOffice fehlt oder nicht mag."""
    from . import office
    from lxml import etree
    if not formula_cells(data):
        return data, []
    z = zipfile.ZipFile(io.BytesIO(data))
    new = zipfile.ZipFile(io.BytesIO(office.convert(_unsolved(z), ".xlsx", "xlsx")[0]))
    fresh = _sheets(new)[2]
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


def _spot(whole: str, old: str) -> tuple[re.Match, bool] | None:
    """Wo die Stelle steht, notfalls ohne Auszeichnung gesucht (dann True)."""
    for want in dict.fromkeys((old, MARK.sub("", old))):
        words = [re.escape(w) for w in want.split()]
        if words and (m := re.search(r"[\s|;]+".join(words), whole)):
            return m, want != old
    return None


def _swap(root, old: str, new: str) -> bool:
    """Eine Stelle ersetzen, auch über Absatzgrenzen und über mehrere Schriftschnitte hinweg."""
    paras = [p for p in root.iter(f"{W}p") if not any(a.tag == f"{MC}Fallback" for a in p.iterancestors())]
    texts = ["".join(map(_text, _own_nodes(p))) for p in paras]
    starts = [0, *itertools.accumulate(len(t) + 1 for t in texts)][:-1]
    found = _spot("".join(t + "\n" for t in texts), old)
    if not found:
        return False
    m, bare = found
    hit = [i for i, s in enumerate(starts) if s < m.end() and s + len(texts[i]) >= m.start()]
    lines = [x for x in (MARK.sub("", x) if bare else x for x in new.split("\n")) if x.strip()] or [""]
    first = hit[0]
    if len(hit) == 1 and ("\n" in old or m.start() > starts[first] or m.end() < starts[first] + len(texts[first])):
        lines = ["\n".join(lines)]  # Teil eines Absatzes: Zeilenumbruch statt neuer Absatz
    _fallback(root, texts[first] if len(hit) == 1 else None, m.start() - starts[first], m.end() - starts[first], " ".join(lines))
    for n, i in enumerate(hit):
        a, b, whole = max(0, m.start() - starts[i]), min(len(texts[i]), m.end() - starts[i]), len(texts[i])
        if n >= len(lines) and a == 0 and b == whole:
            _drop(paras[i])
            continue
        if n == len(hit) - 1:
            for extra in reversed(lines[n + 1:]):  # mehr Zeilen als vorher Absätze: Zwillinge dahinter
                twin = copy.deepcopy(paras[i])
                _put(twin, 0, whole, extra)
                paras[i].addnext(twin)
        _put(paras[i], a, b, lines[n] if n < len(lines) else "")
    return True


def _fallback(root, text: str | None, start: int, end: int, new: str) -> None:
    """Textfelder stehen für ältere Programme doppelt in der Datei."""
    for p in [p for fb in root.iter(f"{MC}Fallback") for p in fb.iter(f"{W}p")] if text is not None else []:
        if "".join(map(_text, _own_nodes(p))) == text:
            _put(p, start, end, new)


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
    z = zipfile.ZipFile(io.BytesIO(data))
    parts = ["word/document.xml", *(n for n in z.namelist() if re.fullmatch(r"word/(header|footer|footnotes|endnotes)\d*\.xml", n))]
    trees = {n: _parse(z.read(n)) for n in parts}
    where = [next((n for n, t in trees.items() if _swap(t, s["alt"], s["neu"])), None) for s in swaps]
    if missing := [s["alt"][:120] for s, n in zip(swaps, where) if n is None]:
        return data, missing
    touched = set(where)
    if append.strip():
        _append(trees[parts[0]].find(f"{W}body"), append, _styles(z))
        touched.add(parts[0])
    for n in touched:
        _breaks(trees[n])
    return _repack(z, {n: _dump(trees[n]) for n in touched}), []


def _styles(z: zipfile.ZipFile) -> dict[str, str]:
    """Name jeder Formatvorlage (klein geschrieben) -> ihre Kennung."""
    out = {}
    if "word/styles.xml" in z.namelist():
        for st in _parse(z.read("word/styles.xml")).iter(f"{W}style"):
            name = st.find(f"{W}name")
            out[(name.get(f"{W}val") if name is not None else "").lower()] = st.get(f"{W}styleId")
    return out


def _append(body, text: str, styles: dict) -> None:
    """Absätze ans Ende, so gestaltet wie der letzte normale Absatz; # wird eine Überschrift, **fett** bleibt fett."""
    model = next((p for p in reversed(body.findall(f"{W}p")) if "".join(map(_text, _own_nodes(p))).strip() and not _heading(p, styles)), None)
    end = body.find(f"{W}sectPr")
    for line in filter(str.strip, text.split("\n")):
        head = re.match(r"(#{1,6})\s+(.*)", line)
        p = _title(head[2], styles.get(f"heading {len(head[1])}")) if head else _paragraph(line, model)
        body.append(p) if end is None else end.addprevious(p)


def _title(text: str, style: str | None):
    from lxml import etree
    p = etree.Element(f"{W}p")
    if style:
        etree.SubElement(etree.SubElement(p, f"{W}pPr"), f"{W}pStyle").set(f"{W}val", style)
    _runs(p, text, None, all_bold=not style)
    return p


def _paragraph(text: str, model):
    from lxml import etree
    p, look = etree.Element(f"{W}p"), model.find(f"{W}pPr") if model is not None else None
    if look is not None:
        p.append(copy.deepcopy(look))
        for x in p[0].findall(f"{W}sectPr"):
            p[0].remove(x)
    _runs(p, text, next((x.find(f"{W}rPr") for x in model.iter(f"{W}r")), None) if model is not None else None)
    return p


def _runs(p, text: str, font, all_bold: bool = False) -> None:
    from lxml import etree
    for n, piece in enumerate(text.split("**")):
        if not piece:
            continue
        r = etree.SubElement(p, f"{W}r")
        if font is not None:
            r.append(copy.deepcopy(font))
        if n % 2 or all_bold:
            rpr = r.find(f"{W}rPr")
            rpr = etree.SubElement(r, f"{W}rPr") if rpr is None else rpr
            if rpr.find(f"{W}b") is None:  # Word achtet auf die Reihenfolge: fett steht hinter Vorlage und Schriftart
                rpr.insert(sum(1 for x in rpr if x.tag in (f"{W}rStyle", f"{W}rFonts")), etree.Element(f"{W}b"))
        t = etree.SubElement(r, f"{W}t")
        t.text = piece
        t.set(XML_SPACE, "preserve")


def _heading(p, styles: dict) -> bool:
    st = p.find(f"{W}pPr/{W}pStyle")
    return st is not None and st.get(f"{W}val") in {v for k, v in styles.items() if k.startswith(("heading", "title"))}
