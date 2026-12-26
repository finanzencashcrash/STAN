"""Präsentationen (PowerPoint) aus Markdown: Jede Überschrift ist eine Folie, darunter Punkte, Text, Tabelle oder Bild. „Notiz:“ sind Sprechernotizen."""

from __future__ import annotations

import io
import re

from .make import Pictures, _inline, _plain, blocks

WIDE, HIGH, EDGE = 960, 540, 54  # Punkt, 16:9
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
ROOM = 13  # so viele Zeilen passen bei der kleinsten Schrift


def _slides(text: str) -> list[dict]:
    """Folien mit Überschrift, Zeilen (Einrückung nur bei Punkten), Tabellen, Bildern und Notizen."""
    out: list[dict] = []
    for kind, val in blocks(text):
        if kind[0] == "h" and (kind in ("h1", "h2") or not out):
            out.append({"title": _plain(val), "lines": [], "extra": [], "notes": [], "level": kind})
            continue
        if not out:
            out.append({"title": "", "lines": [], "extra": [], "notes": [], "level": "h2"})
        s = out[-1]
        if kind in ("table", "img"):
            s["extra"].append((kind, val))
        elif kind in ("ul", "ol"):
            s["lines"] += [(kind, x) for x in val]
        elif isinstance(val, str) and (m := re.match(r"(?is)\**(?:sprecher)?noti[tz]e?n?\**\s*:\**\s*(.+)", val)):
            s["notes"].append(m[1])
        else:
            s["lines"].append((f"b{kind}" if kind[0] == "h" else kind, val))
    return out


def _split(slides: list[dict]) -> list[dict]:
    """Zu volle Folien teilen: Was nicht lesbar wäre, kommt auf die nächste."""
    out = []
    for s in slides:
        rest, extra, first = s["lines"], s["extra"], True
        while first or rest or extra:
            take, used = 0, 0.0
            room = 5 if extra and rest else ROOM
            while take < len(rest) and (not take or used + max(1, len(rest[take][1]) / 75) <= room):
                used += max(1, len(rest[take][1]) / 75)
                take += 1
            out.append({**s, "title": s["title"] + ("" if first else " (weiter)"), "lines": rest[:take], "extra": extra[:1], "notes": s["notes"] if first else [], "used": used})
            rest, extra, first = rest[take:], extra[1:], False
    return out


def _write(par, text: str) -> None:
    """**fett** und *kursiv* innerhalb einer Zeile."""
    bold = italic = False
    for piece in re.split(r"(</?[bi]>|<br/>)", _inline(text)):
        if piece in ("<b>", "</b>"):
            bold = piece == "<b>"
        elif piece in ("<i>", "</i>"):
            italic = piece == "<i>"
        elif piece == "<br/>":
            par.add_line_break()
        elif piece:
            import html
            r = par.add_run()
            r.text, r.font.bold, r.font.italic = html.unescape(piece), bold or None, italic or None


class Deck:
    """Schreibt eine Folie nach der anderen. top: wie weit die Folie von oben schon gefüllt ist."""

    def __init__(self, pics: Pictures):
        from pptx import Presentation
        from pptx.util import Pt
        self.pt, self.pics, self.doc = Pt, pics, Presentation()
        self.doc.slide_width, self.doc.slide_height = Pt(WIDE), Pt(HIGH)

    def add(self, s: dict, cover: bool) -> None:
        self.page = self.doc.slides.add_slide(self.doc.slide_layouts[0 if cover else 1 if s["lines"] else 5])
        self.title(s["title"], cover)
        self.top = 290 if cover else 112
        if s["lines"]:
            self.body(s, cover)
        for kind, val in s["extra"]:
            self.picture(*val[:2], s["title"]) if kind == "img" else self.table(val)
        if s["notes"]:
            self.page.notes_slide.notes_text_frame.text = "\n".join(map(_plain, s["notes"]))

    def place(self, shape, x, y, w, h):
        shape.left, shape.top, shape.width, shape.height = map(self.pt, (x, y, w, h))
        return shape.text_frame

    def title(self, text: str, cover: bool) -> None:
        from pptx.enum.text import MSO_ANCHOR
        frame = self.place(self.page.shapes.title, EDGE, 170 if cover else 28, WIDE - 2 * EDGE, 110 if cover else 70)
        frame.word_wrap, frame.vertical_anchor = True, MSO_ANCHOR.BOTTOM if cover else MSO_ANCHOR.MIDDLE
        par = frame.paragraphs[0]
        _write(par, text)
        for r in par.runs:
            r.font.size, r.font.bold = self.pt(40 if cover else 28 if len(text) < 60 else 22), True
        par.alignment = 1

    def body(self, s: dict, cover: bool) -> None:
        """Punkte und Absätze. Steht darunter noch eine Tabelle oder ein Bild, nehmen sie nur den Platz, den sie brauchen."""
        half, used = bool(s["extra"]), s["used"]
        size = 22 if cover else 24 if used <= 6 and not half else 20 if used <= 9 else 16
        high = min(HIGH - self.top - 30, max(1, used) * size * 1.7 + 10) if half else HIGH - self.top - 36
        body = self.place(self.page.placeholders[1], EDGE, self.top, WIDE - 2 * EDGE, high)
        body.word_wrap = True
        for i, (kind, line) in enumerate(s["lines"]):
            par = body.paragraphs[0] if i == 0 else body.add_paragraph()
            _write(par, line)
            par.alignment, par.space_after = 1, self.pt(size * 0.35)
            for r in par.runs:
                r.font.size, r.font.bold = self.pt(size), True if kind[0] == "b" else r.font.bold
            _bullet(par, kind)
        self.top += high + 6

    def picture(self, name: str, ref: str, title: str) -> None:
        data, _, w, h = self.pics.get(ref)
        scale = min((WIDE - 2 * EDGE) / w, (HIGH - self.top - 30) / h)
        pic = self.page.shapes.add_picture(io.BytesIO(data), *map(self.pt, ((WIDE - w * scale) / 2, self.top, w * scale, h * scale)))
        pic._element.nvPicPr.cNvPr.set("descr", name or title)

    def table(self, rows: list[list[str]]) -> None:
        cols, room = max(len(r) for r in rows), HIGH - self.top - 30
        size = max(9, min(16, room / len(rows) / 1.9))
        table = self.page.shapes.add_table(len(rows), cols, *map(self.pt, (EDGE, self.top, WIDE - 2 * EDGE, min(room, len(rows) * size * 1.9)))).table
        for i, r in enumerate(rows):
            for j, text in enumerate(r):
                par = table.cell(i, j).text_frame.paragraphs[0]
                _write(par, text)
                for x in par.runs:
                    x.font.size = self.pt(size)


def _bullet(par, kind: str) -> None:
    """Nummer, Punkt oder keins von beidem vor einer Zeile."""
    props = par._p.get_or_add_pPr()
    if kind == "ol":
        props.insert(0, props.makeelement(f"{A}buAutoNum", {"type": "arabicPeriod"}))
    elif kind != "ul":
        props.set("marL", "0")
        props.set("indent", "0")
        props.append(props.makeelement(f"{A}buNone", {}))


def to_pptx(text: str, pics: Pictures) -> bytes:
    slides = _split(_slides(text))
    if not slides:
        raise ValueError("Für eine Präsentation braucht content Überschriften: jede ist eine Folie")
    deck, first = Deck(pics), slides[0]
    cover = len(slides) > 1 and first["level"] == "h1" and not first["extra"] and len(first["lines"]) <= 3
    for n, s in enumerate(slides):
        deck.add(s, cover and n == 0)
    out = io.BytesIO()
    deck.doc.save(out)
    return out.getvalue()
