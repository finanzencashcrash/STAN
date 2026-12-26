"""Was in Excel-, PowerPoint- und Word-Dateien und in PDFs neben dem eigentlichen Text steht: Kommentare, Textfelder, Schaubilder, Diagramme, ausgefüllte Felder und
eingebettete Dateien. Ohne das hieße eine Datei „leer“, in der nur ein Diagramm steckt, und die Anmerkungen des Dozenten gingen verloren.
"""

from __future__ import annotations

import logging
import posixpath
import re
import struct
from xml.etree import ElementTree as ET

from ..util import clip
from .parsers import A, Parsed, ParseError, Segment, Table, _safe_zip

log = logging.getLogger("stan.documents")
C = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
MAX_PICTURES = 20


def _tag(e) -> str:
    return e.tag.rsplit("}", 1)[-1]


def _all(root, name: str) -> list:
    return [e for e in root.iter() if _tag(e) == name]


def _text(e) -> str:
    return "".join(x.text or "" for x in e.iter() if _tag(x) == "t").strip()


def _said(comment, between: str = "") -> str:
    """Text eines Kommentars: Ältere Fassungen haben Läufe, neuere ein einziges Feld."""
    return _text(comment) or between.join(x.text or "" for x in _all(comment, "text"))


class Office:
    """Die übrigen Teile einer Office-Datei. Jeder steht für sich: Ein kaputter hält die anderen nicht auf."""

    def __init__(self, data: bytes, p: Parsed):
        self.z, self.p = _safe_zip(data), p
        self.names = self.z.namelist()
        self.charted: set[str] = set()  # die Tabelle hinter einem Diagramm ist schon als Diagramm gelesen

    def read(self) -> None:
        for step in (self.charts, self.drawn, self.comments, self.embedded, self.pictures):
            try:
                step()
            except Exception as exc:  # noqa: BLE001 – Beiwerk darf das Lesen nie verhindern
                log.info("%s übersprungen: %s", step.__name__, exc)

    def _xml(self, pattern: str) -> list[tuple[str, ET.Element]]:
        def key(n):
            return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", n)]
        return [(n, ET.fromstring(self.z.read(n))) for n in sorted((x for x in self.names if re.search(pattern, x)), key=key)[:200]]

    def _targets(self, name: str) -> dict[str, str]:
        rels = f"{posixpath.dirname(name)}/_rels/{posixpath.basename(name)}.rels"
        if rels not in self.names:
            return {}
        return {r.get("Id") or "": posixpath.normpath(posixpath.join(posixpath.dirname(name), r.get("Target") or "")).lstrip("/") for r in ET.fromstring(self.z.read(rels))
                if r.get("TargetMode") != "External"}

    def _add(self, at: str, lines: list[str], heading: str) -> None:
        if lines:
            self.p.segments.append(Segment(at, "\n".join(lines), heading))

    # ---------- Diagramme und Schaubilder ----------
    def charts(self) -> None:
        for i, (name, root) in enumerate(self._xml(r"/charts/chart\d*\.xml$"), 1):
            self.charted |= set(self._targets(name).values())
            title = next((_text(t) for t in root.iter(f"{C}title")), "") or f"Diagramm {i}"
            rows: dict[str, dict[int, str]] = {}
            series = []
            for k, s in enumerate(root.iter(f"{C}ser")):
                label = next((v.text for x in s.findall(f"{C}tx") for v in x.iter(f"{C}v") if v.text), f"Reihe {k + 1}")
                series.append(label)
                names = self._points(s, "cat", "xVal")
                for at, v in self._points(s, "val", "yVal").items():
                    rows.setdefault(names.get(at, at), {})[k] = v
            if not rows or self.p.kind == "xlsx":  # dort stehen die Zahlen schon im Blatt
                self._add(f"chart:{i}", [f"Diagramm: {title}"], title)
                continue
            self.p.tables.append(Table(clip(title, 60, ""), ["", *series], [[c, *(_number(v.get(k)) for k in range(len(series)))] for c, v in rows.items()], f"chart:{i}"))

    @staticmethod
    def _points(series, *kinds: str) -> dict[str, str]:
        return {pt.get("idx") or "": next((v.text or "" for v in pt.iter(f"{C}v")), "") for kind in kinds for x in series.findall(C + kind) for pt in x.iter(f"{C}pt")}

    def drawn(self) -> None:
        """Textfelder auf Excel-Blättern und Schaubilder (SmartArt)."""
        for i, (_, root) in enumerate(self._xml(r"^xl/drawings/drawing\d+\.xml$"), 1):
            self._add(f"drawing:{i}", [f"Textfeld: {t}" for para in root.iter(f"{A}p") if (t := _text(para))], "Textfelder")
        for i, (_, root) in enumerate(self._xml(r"/diagrams/data\d*\.xml$"), 1):
            self._add(f"diagram:{i}", [f"• {t}" for x in _all(root, "pt") if (t := _text(x))], "Schaubild")

    # ---------- Kommentare ----------
    def comments(self) -> None:
        who = {x.get("id"): x.get("displayName") or x.get("name") for _, root in self._xml(r"/(persons/person|authors|commentAuthors)\d*\.xml$") for x in root.iter() if x.get("id")}
        cells = [line for name, root in self._xml(r"^xl/threadedComments/\S+\.xml$") or self._xml(r"^xl/comments\S*\.xml$") for line in self._cell_notes(name, root, who)]
        slides = [f"{who.get(c.get('authorId')) or 'Kommentar'}: {_said(c, ' ')}" for _, root in self._xml(r"^ppt/comments/\S+\.xml$") for c in _all(root, "cm")]
        self._add("comments:1", [*cells, *slides][:2000], "Kommentare")

    def _cell_notes(self, part: str, root, who: dict) -> list[str]:
        """Kommentare an Zellen: Stelle, Verfasser, Text."""
        sheet, authors, out = self._sheet_of(part), [a.text or "" for a in _all(root, "author")], []
        for c in [*_all(root, "threadedComment"), *_all(root, "comment")]:
            by = who.get(c.get("personId")) or (authors[int(c.get("authorId") or 0)] if authors else "")
            out.append(f"{sheet}{c.get('ref')}{f', {by}' if by else ''}: {_said(c).removeprefix(f'{by}:').strip()}")
        return out

    def _sheet_of(self, part: str) -> str:
        """Name des Blatts, zu dem eine Kommentardatei gehört."""
        book = "xl/workbook.xml"
        files = {v: k for k, v in self._targets(book).items()}
        sheet = next((n for n in self.names if re.match(r"xl/worksheets/[^/]+\.xml$", n) and part in self._targets(n).values()), None)
        for s in _all(ET.fromstring(self.z.read(book)), "sheet") if sheet in files else []:
            if files[sheet] in s.attrib.values():
                return f"{s.get('name')}!"
        return ""

    # ---------- Eingebettetes ----------
    def embedded(self) -> None:
        files = []
        for n in self.names:
            if "/embeddings/" in n and n not in self.charted and not n.endswith("/"):
                files += unwrap(self.z.read(n), n.rsplit("/", 1)[-1])
        add_files(self.p, files)

    def pictures(self) -> None:
        """Steht sonst nichts darin, sind es wohl eingeklebte Fotos oder Scans."""
        from .parsers import parse_image
        if self.p.segments or self.p.tables:
            return
        shots = [n for n in self.names if re.search(r"/media/[^/]+\.(png|jpe?g|tiff?|bmp|webp)$", n, re.I)][:MAX_PICTURES]
        for n in shots:
            for s in parse_image(self.z.read(n), n).segments:
                self.p.segments.append(Segment(f"image:{n.rsplit('/', 1)[-1]}", s.text, "OCR"))
        if shots:
            self.p.warnings.append(f"Kein Text in der Datei, nur {len(shots)} Bild(er)")


def _number(v: str | None):
    try:
        return round(float(v), 10) if v not in (None, "") else None
    except ValueError:
        return v


def unwrap(raw: bytes, name: str) -> list[tuple[str, bytes]]:
    """Eingebettete Objekte stecken oft in einer alten Hülle (OLE). Heraus kommt die Datei selbst."""
    if raw[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return [(name, raw)]
    from .outlook import streams
    try:
        got = streams(raw)
    except (ParseError, struct.error, IndexError):
        return []
    if pack := got.get("\x01Ole10Native"):
        return _native(pack)
    for key in ("Package", "CONTENTS", "EmbeddedOdf"):
        if len(got.get(key, b"")) > 100:
            data = got[key]
            return [(f"{name}{'.pdf' if b'%PDF' in data[:1024] else ''}", data[max(0, data[:1024].find(b"%PDF")):])]
    return [(name, raw)]


def _native(pack: bytes) -> list[tuple[str, bytes]]:
    """Beliebige Datei, von Windows verpackt: Länge, Kennzahl, Name, Pfad, noch ein Pfad, Länge, Inhalt."""
    try:
        end = pack.index(b"\0", 6)
        label = pack[6:end].decode("cp1252", "replace")
        at = pack.index(b"\0", end + 1) + 1 + 4  # alter Pfad, zwei Kennzahlen
        at += 4 + struct.unpack_from("<I", pack, at)[0]
        n = struct.unpack_from("<I", pack, at)[0]
    except (ValueError, struct.error):
        return []
    return [(re.split(r"[\\/]", label)[-1] or "Datei", pack[at + 4:at + 4 + n])]


def add_files(p: Parsed, files: list[tuple[str, bytes]]) -> None:
    """Dateien in einer Datei: nennen und, wenn lesbar, mitlesen."""
    from .more import _inside
    if files:
        p.segments.append(Segment("section:Dateien#1", f"Eingebettete Dateien: {', '.join(n for n, _ in files)}", "Eingebettete Dateien"))
        _inside(p, files)


# ---------------- PDF ----------------
MARKS = {"Highlight": "Markiert", "Underline": "Unterstrichen", "Squiggly": "Unterstrichen", "StrikeOut": "Durchgestrichen"}


def _circular(page) -> bool:
    """Zeigt ein Formularfeld auf sich selbst? Daran bliebe MuPDF für immer hängen."""
    from pymupdf import PDF_ANNOT_WIDGET
    for field, kind, _ in page.annot_xrefs():
        seen = set()
        while kind == PDF_ANNOT_WIDGET and field:
            if field in seen:
                return True
            seen.add(field)
            form, kids = page.parent.xref_get_key(field, "Kids")
            first = re.match(r"\s*\[\s*(\d+) \d+ R", page.parent.xref_object(int(kids.split()[0])) if form == "xref" else kids)
            field = int(first[1]) if first else 0
    return False


def pdf_page(page) -> str:
    """Anmerkungen und ausgefüllte Felder einer Seite."""
    out = []
    for w in [] if _circular(page) else page.widgets() or []:
        value = str(w.field_value or "").strip()
        if value and value not in ("Off", "None") and w.field_type_string not in ("Button", "Signature"):
            out.append(f"[Feld {w.field_label or w.field_name}: {value}]")
    for a in page.annots() or []:
        info, kind = a.info, a.type[1]
        by, note = (info.get("title") or "").strip(), (info.get("content") or "").strip()
        spot = " ".join(page.get_textbox(a.rect + (-1, -1, 1, 1)).split()) if kind in MARKS else ""
        if note:
            out.append(f"[Kommentar{f' von {by}' if by else ''}{f' zu „{clip(spot, 200)}“' if spot else ''}: {note}]")
        elif spot:
            out.append(f"[{MARKS[kind]}: „{clip(spot, 300)}“]")
    return "\n".join(dict.fromkeys(out))


def pdf_files(doc) -> list[tuple[str, bytes]]:
    """Angehängte Dateien, zum Beispiel die maschinenlesbare Fassung einer E-Rechnung."""
    out = [(doc.embfile_info(i).get("filename") or n, doc.embfile_get(i)) for i, n in enumerate(doc.embfile_names())]
    for page in doc:
        for a in page.annots(types=[17]) or []:  # 17 = angeheftete Datei
            out.append((a.file_info.get("filename") or "Anhang", a.get_file()))
    return out
