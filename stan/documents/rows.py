"""Zeilen in einer Excel-Datei löschen und einfügen, ohne sie neu zu bauen.

Wandert eine Zeile, muss alles mitwandern, was auf sie zeigt: Formeln auf allen Blättern, Namen, verbundene Zellen, bedingte Formate, Auswahllisten, Filter,
formatierte Tabellen, Diagramme, Bilder, Kommentare und Pivot-Quellen. Ein Bereich, der bis zur letzten Datenzeile reicht (Summe, Diagramm), nimmt neue Zeilen mit auf.
"""

from __future__ import annotations

import bisect
import copy
import io
import posixpath
import re
import zipfile

from .ooxml import S, _dump, _parse, _recalculate, _rels, _repack, _sheets, _without_chain

REF = re.compile(r"(?:(?P<sheet>'(?:[^']|'')+'|[^'!:]+)!)?(?P<c1>\$?[A-Z]{1,3})?(?P<r1>\$?\d+)(?::(?P<c2>\$?[A-Z]{1,3})?(?P<r2>\$?\d+))?")
LAST = 1_048_576
DEAD = "#REF!"


class Shift:
    """Wohin jede Zeile wandert, wenn auf einem Blatt welche wegfallen (gone) oder nach einer Zeile neue dazukommen."""

    def __init__(self, sheet: str, gone=(), after: int = 0, new: int = 0):
        self.sheet, self.dead, self.after, self.new = sheet, set(gone), after, new
        self.gone = sorted(self.dead)

    def row(self, r: int) -> int | None:
        n = bisect.bisect_left(self.gone, r)
        if n < len(self.gone) and self.gone[n] == r:
            return None
        return min(LAST, r - n + (self.new if r > self.after else 0))

    def span(self, r1: int, r2: int, grows: bool = True) -> tuple[int, int] | None:
        """Bereich nach dem Verschieben. None: Alle seine Zeilen sind weg."""
        while r1 in self.dead and r1 <= r2:
            r1 += 1
        while r2 in self.dead and r2 >= r1:
            r2 -= 1
        if r1 > r2:
            return None
        end = self.row(r2)
        if self.new and grows and r2 == self.after:
            end += self.new
        return self.row(r1), end

    def _here(self, sheet: str | None, home: str | None) -> bool:
        """Meint der Bezug das geänderte Blatt?"""
        name = sheet[1:-1].replace("''", "'") if sheet and sheet.startswith("'") else sheet or home
        return name is not None and name.lower() == self.sheet.lower()

    def ref(self, text: str, home: str | None, at: int | None = None, grows: bool = True) -> str:
        """Einen Bezug umschreiben (B2, $A$1:B9, 'Etat & Co'!C3, 2:5). home = Blatt, auf dem er steht, at = Zeile der Formel."""
        m = REF.fullmatch(text)
        if not m or not (m["c1"] or m["r2"]) or bool(m["c1"]) != bool(m["c2"]) and m["r2"] or not self._here(m["sheet"], home):
            return text
        sheet, (c1, r1, c2, r2) = f"{m['sheet']}!" if m["sheet"] else "", (m[k] or "" for k in ("c1", "r1", "c2", "r2"))
        a = int(r1.strip("$"))
        b = int(r2.strip("$")) if r2 else a
        down = a != b or r2 and c1.strip("$") == c2.strip("$")  # B4:B4 ist eine Spalte mit nur einer Zeile, B4:D4 eine Zeile
        got = self.span(min(a, b), max(a, b), grows and down and b != at)  # laufende Summe bis zur eigenen Zeile: wächst nicht
        if got is None:
            return sheet + DEAD
        fixed = ["$" * x.startswith("$") for x in (r1, r2)]
        return f"{sheet}{c1}{fixed[0]}{got[0]}" + (f":{c2}{fixed[1]}{got[1]}" if r2 else "")

    def formula(self, text: str, home: str | None, at: int | None = None) -> str:
        from openpyxl.formula import Tokenizer
        if not re.search(r"\d", text):
            return text
        tok = Tokenizer(f"={text}")
        for t in tok.items:
            if t.type == t.OPERAND and t.subtype == t.RANGE:
                t.value = self.ref(t.value, home, at)
        return "".join(t.value for t in tok.items)

    def refs(self, text: str, grows: bool = True) -> str:
        """Mehrere Bereiche des eigenen Blatts, durch Leerzeichen getrennt. Leer: Keiner ist übrig."""
        return " ".join(x for x in (self.ref(x, self.sheet, grows=grows) for x in text.split()) if DEAD not in x)


def _local(node) -> str:
    return node.tag.rsplit("}", 1)[-1] if isinstance(node.tag, str) else ""


def _own_formulas(root) -> None:
    """Gemeinsame Formeln in einzelne auflösen: Jede Zelle bekommt ihre eigene."""
    from openpyxl.formula.translate import Translator
    masters = {}
    for c in root.iter(f"{S}c"):
        f = c.find(f"{S}f")
        if f is not None and f.get("t") == "shared" and f.text:
            masters[f.get("si")] = (f.text, c.get("r"))
    for c in root.iter(f"{S}c"):
        f = c.find(f"{S}f")
        if f is not None and f.get("t") == "shared" and f.get("si") in masters:
            text, origin = masters[f.get("si")]
            f.text = f.text or Translator(f"={text}", origin=origin).translate_formula(c.get("r"))[1:]
            for k in ("t", "si", "ref"):
                f.attrib.pop(k, None)


def _cells(root, s: Shift, name: str) -> None:
    """Formeln eines Blatts, und auf dem geänderten auch die Zeilen selbst."""
    home = name.lower() == s.sheet.lower()
    body = root.find(f"{S}sheetData")
    for row in list(body):
        at = int(row.get("r"))
        to = s.row(at) if home else at
        if to is None:
            body.remove(row)
            continue
        for c in row:
            f = c.find(f"{S}f")
            if f is not None:
                if f.text:
                    f.text = s.formula(f.text, name, at if home else None)
                if home and f.get("ref"):
                    f.set("ref", s.refs(f.get("ref")) or c.get("r"))
            if to != at:
                c.set("r", re.sub(r"\d+", str(to), c.get("r")))
        row.set("r", str(to))


def _around(root, s: Shift, name: str) -> None:
    """Alles auf einem Blatt außer den Zellen: verbundene Zellen, Formate, Auswahllisten, Filter, Links."""
    nodes = [x for part in root if part.tag != f"{S}sheetData" for x in part.iter() if isinstance(x.tag, str)]
    for x in nodes:
        if _local(x) in ("formula", "formula1", "formula2", "f") and x.text:
            x.text = s.formula(x.text, name)
    if name.lower() != s.sheet.lower():
        return
    for x in nodes:
        _placed(x, s)
    for x in [x for x in root if _local(x) in ("mergeCells", "conditionalFormatting", "dataValidations", "hyperlinks") and len(x) == 0]:
        root.remove(x)
    for box in root.iter(f"{S}mergeCells", f"{S}dataValidations"):
        box.set("count", str(len(box)))


def _placed(x, s: Shift) -> None:
    """Ein Element, das für bestimmte Zeilen gilt. Sind alle weg, geht es mit."""
    kind = _local(x)
    if kind == "sqref" and x.text:
        x.text = s.refs(x.text) or "A1"
    for key in ("ref", "sqref") if kind not in ("dimension", "f") else ():
        if x.get(key):
            new = s.refs(x.get(key), grows=kind != "mergeCell")
            if not new or kind == "mergeCell" and len({*new.split(":")}) == 1:
                x.getparent().remove(x)
                return
            x.set(key, new)
    if kind == "brk" and _local(x.getparent()) == "rowBreaks" and (to := s.row(int(x.get("id")))):
        x.set("id", str(to))


def _anchors(root, s: Shift) -> None:
    """Bilder und Diagramme hängen an Zeilen, gezählt ab 0."""
    for x in root.iter():
        if _local(x) == "row" and (x.text or "").isdigit():
            r = int(x.text) + 1
            while (to := s.row(r)) is None:
                r += 1
            x.text = str(to - 1)


def _notes(root, s: Shift) -> None:
    for x in [x for x in root.iter() if _local(x) in ("comment", "threadedComment") and x.get("ref")]:
        new = s.refs(x.get("ref"))
        if new:
            x.set("ref", new)
        else:
            x.getparent().remove(x)


def _note_boxes(root, s: Shift) -> None:
    """Die Kästchen der Kommentare stehen in einer alten Zeichnungsart (VML) mit eigener Zeilenangabe, gezählt ab 0."""
    for x in [x for x in root.iter() if _local(x) == "Row" and (x.text or "").strip().isdigit()]:
        to = s.row(int(x.text) + 1)
        if to is None:
            shape = next(a for a in x.iterancestors() if _local(a) == "shape")
            shape.getparent().remove(shape)
        else:
            x.text = str(to - 1)


def _formatted(root, s: Shift) -> None:
    """Eine formatierte Tabelle samt Filter."""
    for x in root.iter():
        if isinstance(x.tag, str) and x.get("ref"):
            x.set("ref", s.refs(x.get("ref")) or x.get("ref"))


def _twins(root, s: Shift) -> None:
    """Neue Zeilen sehen aus wie die letzte Datenzeile und rechnen wie sie: Berechnete Spalten setzen sich fort."""
    from openpyxl.formula.translate import Translator
    body = root.find(f"{S}sheetData")
    row = next((r for r in body if r.get("r") == str(s.after)), None)
    if row is None:
        return
    for n in range(s.new, 0, -1):
        twin, at = copy.deepcopy(row), str(s.after + n)
        twin.set("r", at)
        for c in twin:
            origin = c.get("r")
            c.set("r", re.sub(r"\d+", at, origin))
            f = c.find(f"{S}f")
            text = f.text if f is not None and f.get("t") != "array" else None
            for x in list(c):
                c.remove(x)
            for k in ("t", "cm", "vm"):
                c.attrib.pop(k, None)
            if text:
                f.text = Translator(f"={text}", origin=origin).translate_formula(c.get("r"))[1:]
                c.append(f)
        row.addnext(twin)


def move(data: bytes, sheet: str, gone=(), after: int = 0, new: int = 0) -> bytes:
    """Zeilen löschen (gone) oder nach der Zeile after leere einfügen (new). Die Rechenergebnisse stimmen erst nach ooxml.recalc wieder."""
    z = zipfile.ZipFile(io.BytesIO(data))
    book, wb, sheets = _sheets(z)
    s, names, out = Shift(sheet, gone, after, new), set(z.namelist()), {}

    def change(part: str, how, *more) -> None:
        if part in names:
            root = _parse(out.get(part) or z.read(part))
            how(root, s, *more)
            out[part] = _dump(root)
    for name, part in sheets.items():
        if part not in names:
            continue
        root = _parse(z.read(part))
        if name != sheet and b"<f" not in z.read(part) and b"ormula" not in z.read(part):
            continue
        _own_formulas(root)
        _cells(root, s, name)
        _around(root, s, name)
        if name == sheet and new:
            _twins(root, s)
        out[part] = _dump(root)
    for kind, part in _rels(z, sheets[sheet]).values():
        if how := {"table": _formatted, "comments": _notes, "threadedComment": _notes, "vmlDrawing": _note_boxes, "drawing": _anchors}.get(kind):
            change(part, how)
    for part in names:
        folder = posixpath.dirname(part)
        if part.endswith(".xml") and folder == "xl/charts" and posixpath.basename(part).startswith("chart"):
            change(part, lambda root, s: [setattr(x, "text", s.formula(x.text, None)) for x in root.iter() if _local(x) == "f" and x.text])
        elif folder == "xl/pivotCache" and "Definition" in part:
            change(part, lambda root, s: [x.set("ref", s.ref(x.get("ref"), x.get("sheet"))) for x in root.iter() if _local(x) == "worksheetSource" and x.get("ref")])
    for x in wb.iter(f"{S}definedName"):
        if x.text:
            x.text = s.formula(x.text, None)
    _recalculate(wb)
    drop = {n for n in names if n.endswith("/calcChain.xml")}
    return _repack(z, {**out, book: _dump(wb), **(_without_chain(z, book) if drop else {})}, drop)
