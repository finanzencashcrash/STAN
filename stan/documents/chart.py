"""Diagramme aus Zeilen: Linie, Säulen, Balken, gestapelt, Anteile, Punkte, Verteilung. Ergebnis ist ein Bild, das auch auf dem Handy lesbar ist.

Die Farben sind auf Verwechslung bei Farbenblindheit geprüft und haben eine feste Reihenfolge. Eine Achse, dünne Linien, Beschriftung in Textfarbe.
"""

from __future__ import annotations

import itertools
import math
import struct
import zlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .pen import Pen, font

KINDS = ["linie", "säulen", "balken", "gestapelt", "anteile", "punkte", "verteilung"]
COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
INK, SOFT, GRID = "#191919", "#666666", "#e4e4e4"
MONTHS = ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"]
W, H = 800, 500


def annotate(png: bytes, text: str) -> bytes:
    """Text unsichtbar in ein PNG schreiben (Textfeld „Description“, vor dem Bildende)."""
    body = b"iTXtDescription\0\1\0\0\0" + zlib.compress(text.encode())
    return png[:-12] + struct.pack(">I", len(body) - 4) + body + struct.pack(">I", zlib.crc32(body)) + png[-12:]


def annotation(png: bytes) -> str:
    """Der Text, den annotate hineingeschrieben hat."""
    at = png.find(b"iTXtDescription\0\1\0\0\0")
    if not png.startswith(b"\x89PNG") or at < 0:
        return ""
    size = struct.unpack(">I", png[at - 4:at])[0]
    try:
        return zlib.decompress(png[at + 20:at + 4 + size]).decode()
    except (zlib.error, UnicodeError):
        return ""


def rgb(c: str) -> tuple:
    return tuple(int(c[i:i + 2], 16) / 255 for i in (1, 3, 5))


def number(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    from .parsers import _parse_number
    n = _parse_number(str(v).replace("€", "").replace("%", "").strip())
    return float(n) if isinstance(n, (int, float)) else None


def day(v) -> date | None:
    """Datum aus 2026-01-05, 05.01.2026, 2026-01 oder 01/2026."""
    for f in ("%Y-%m-%d", "%d.%m.%Y", "%Y-%m", "%m/%Y", "%m.%Y"):
        try:
            return datetime.strptime(str(v).strip()[:10], f).date()
        except ValueError:
            continue
    return None


def said(x: float, digits: int | None = None, unit: str = "") -> str:
    """1.234,5 oder 1,2 Mio."""
    big = abs(x) >= 1e6
    if big:
        x, digits = x / 1e6, None
    if digits is None:
        digits = 0 if abs(x) >= 1000 or float(x).is_integer() else 1 if abs(x) >= 10 else 2
    s = f"{x:,.{digits}f}"
    s = (s.rstrip("0").rstrip(".") if big and "." in s else s).replace(",", "X").replace(".", ",").replace("X", ".")
    return s + (" Mio." if big else "") + (f" {unit}" if unit else "")


def places(values, unit: str = "") -> int:
    """Nachkommastellen, die alle Werte eines Diagramms gleich bekommen. Geld hat keine oder zwei."""
    values = [abs(v) for v in values if v is not None]
    need = next((d for d in range(2) if all(abs(round(v, d) - v) < 0.005 for v in values)), 2)
    if need and unit in ("€", "$", "EUR", "USD", "CHF"):
        return 2 if max(values) < 1000 else 0
    return 0 if max(values, default=0) >= 10_000 else min(need, 1) if max(values, default=0) >= 1000 else need


def ticks(lo: float, hi: float, most: int = 6) -> list[float]:
    """Runde Schritte, die lo und hi einschließen."""
    span = (hi - lo) or abs(hi) or 1
    ten = 10 ** math.floor(math.log10(span / most))
    step = next(ten * m for m in (1, 2, 2.5, 5, 10) if span / (ten * m) <= most)
    a, b = math.floor(lo / step + 1e-9), math.ceil(hi / step - 1e-9)
    return [float(f"{i * step:.12g}") for i in range(a, max(b, a + 1) + 1)]


@dataclass
class Data:
    x: list                       # Beschriftung, Datum oder Zahl
    series: list[tuple[str, list]]  # (Name, Werte), None = keine Angabe

    @property
    def names(self) -> list[str]:
        return [n for n, _ in self.series]

    @property
    def every(self) -> list[float]:
        return [v for _, s in self.series for v in s if v is not None]

    @property
    def timed(self) -> bool:
        return all(day(v) for v in self.x)

    @property
    def measured(self) -> bool:
        """Tage oder Zahlen auf der Achse: Ihre Reihenfolge steht fest."""
        return all(day(v) or number(v) is not None for v in self.x)


def _one_column(columns: list[str], rows: list[list]) -> Data:
    """Für eine Verteilung zählt die erste Spalte, die überwiegend Zahlen enthält."""
    for j, name in enumerate(columns):
        found = [n for r in rows if (n := number(r[j])) is not None]
        if len(found) > len(rows) / 2:
            return Data([], [(name, found)])
    raise ValueError("Für eine Verteilung braucht es eine Spalte mit Zahlen")


def _by_name(rows: list[list]) -> Data:
    """Monat, Kategorie, Betrag: eine Reihe je Kategorie, Mehrfaches zusammengezählt."""
    xs, names = list(dict.fromkeys(r[0] for r in rows)), list(dict.fromkeys(str(r[1]) for r in rows))
    at: dict = {}
    for x, name, v in rows:
        at[x, str(name)] = at.get((x, str(name)), 0) + (number(v) or 0)
    return Data(xs, [(n, [at.get((x, n)) for x in xs]) for n in names])


def _fewer(d: Data) -> Data:
    """Mehr Reihen als Farben: Die kleinsten kommen zusammen."""
    ranked = sorted(d.series, key=lambda s: -sum(abs(v or 0) for v in s[1]))
    keep, rest = ranked[:len(COLORS) - 1], ranked[len(COLORS) - 1:]
    return Data(d.x, [*keep, (f"Andere ({len(rest)})", [sum(v[i] or 0 for _, v in rest) for i in range(len(d.x))])])


def shape(columns: list[str], rows: list[list], kind: str) -> Data:
    """Zeilen in Reihen ordnen: Erste Spalte ist die Achse, jede weitere eine Reihe. Drei Spalten mit Text in der Mitte (Monat, Kategorie, Betrag) werden zu Reihen je Kategorie."""
    rows = [list(r) for r in rows if any(v not in (None, "") for v in r)]
    if not rows:
        raise ValueError("Es gibt keine Werte zum Zeichnen")
    if kind == "verteilung":
        return _one_column(columns, rows)
    if len(columns) == 1:
        rows, columns = [[i, r[0]] for i, r in enumerate(rows, 1)], ["", *columns]
    if len(columns) == 3 and sum(number(r[1]) is None for r in rows) > len(rows) / 2 and any(number(r[2]) is not None for r in rows):
        d = _by_name(rows)
    else:
        numbers = [(c, [number(r[j]) for r in rows]) for j, c in enumerate(columns[1:], 1)]
        d = Data([r[0] for r in rows], [(n, v) for n, v in numbers if any(x is not None for x in v)])
    if not d.series:
        raise ValueError("Neben der ersten Spalte braucht es mindestens eine mit Zahlen")
    if len(d.series) > len(COLORS) and kind != "gestapelt":
        raise ValueError(f"{len(d.series)} Reihen sind zu viele für ein Diagramm, höchstens {len(COLORS)}. Die wichtigsten auswählen")
    return _fewer(d) if len(d.series) > len(COLORS) else d


class Canvas:
    """Seite mit Titel, Legende und einer Wertachse."""

    def __init__(self, title: str, unit: str, names: list[str]):
        import pymupdf
        self.doc = pymupdf.open()
        self.page = self.doc.new_page(width=W, height=H)
        self.page.draw_rect(self.page.rect, color=None, fill=(1, 1, 1))
        self.pen, self.unit, self.y = Pen(self.page), unit, 34
        for line in self.pen.wrap(title, 18, W - 48)[:2]:
            self.pen.text((24, self.y), line, 18, rgb(INK))
            self.y += 23
        if len(names) > 1:
            x, self.y = 24, self.y + 4
            for name, color in zip(names, COLORS):
                name = self.pen.fit(name, 12, 220)
                wide = self.pen.width(name, 12) + 34
                if x + wide > W - 24:
                    x, self.y = 24, self.y + 18
                self.box(x, self.y - 9, x + 10, self.y + 1, color)
                self.pen.text((x + 15, self.y), name, 12, rgb(INK))
                x += wide
            self.y += 12
        self.top, self.bottom, self.left, self.right = self.y + 12, H - 46, 24, W - 28

    def box(self, x0, y0, x1, y1, color: str) -> None:
        import pymupdf
        if x1 - x0 > 0.05 and y1 - y0 > 0.05:
            self.page.draw_rect(pymupdf.Rect(x0, y0, x1, y1), color=None, fill=rgb(color))

    def bar(self, x0, y0, x1, y1, color: str, tip: str) -> None:
        """Balken, am freien Ende (tip: oben, unten, rechts, links) leicht gerundet."""
        import pymupdf
        r = min(4, (x1 - x0) / 2, (y1 - y0) / 2)
        if r < 1:
            return self.box(x0, y0, x1, y1, color)
        self.page.draw_rect(pymupdf.Rect(x0, y0, x1, y1), color=None, fill=rgb(color), radius=r / min(x1 - x0, y1 - y0))
        self.box(*{"oben": (x0, y0 + r, x1, y1), "unten": (x0, y0, x1, y1 - r), "rechts": (x0, y0, x1 - r, y1), "links": (x0 + r, y0, x1, y1)}[tip], color)

    def line(self, a, b, color: str, width: float = 1) -> None:
        self.page.draw_line(a, b, color=rgb(color), width=width, lineCap=1, lineJoin=1)

    def dot(self, x, y, color: str, r: float = 4) -> None:
        self.page.draw_circle((x, y), r + 2, color=None, fill=(1, 1, 1))
        self.page.draw_circle((x, y), r, color=None, fill=rgb(color))

    def values(self, lo: float, hi: float) -> None:
        """Waagerechte Linien mit Werten. Danach rechnet self.at(wert) in Höhe um."""
        t = ticks(lo, hi)
        digits = next((d for d in range(12) if all(abs(round(v, d) - v) < 1e-9 * max(map(abs, t)) for v in t)), 12) if max(map(abs, t)) < 1e6 else None
        labels = [said(v, digits) for v in t]
        self.left = 34 + max(self.pen.width(x, 12) for x in labels)
        if self.unit:
            self.pen.text((24, self.top + 2), self.unit, 12, rgb(SOFT))
            self.top += 16
        self.at = lambda v: self.bottom - (v - t[0]) / (t[-1] - t[0]) * (self.bottom - self.top)
        for v, label in zip(t, labels):
            self.line((self.left, self.at(v)), (self.right, self.at(v)), "#a8a8a8" if v == 0 and lo < 0 else GRID, 0.8)
            self.pen.text((self.left - 8, self.at(v) + 4), label, 12, rgb(SOFT), "right")

    def under(self, x: float, label: str) -> None:
        self.pen.text((x, self.bottom + 20), label, 12, rgb(SOFT), "center")

    def png(self) -> bytes:
        out = self.page.get_pixmap(dpi=144).tobytes("png")
        self.doc.close()
        return out


# ---------------- Achse unten ----------------
def _dates(a: date, b: date) -> list[tuple[date, str]]:
    """Höchstens acht runde Marken zwischen zwei Tagen."""
    days = (b - a).days or 1
    for step in (1, 2, 7, 14):
        if days / step <= 8:
            return [(a + timedelta(days=i), f"{a + timedelta(days=i):%d.%m.}") for i in range(0, days + 1, step)]
    months = [date(y, m, 1) for y in range(a.year, b.year + 1) for m in range(1, 13) if a <= date(y, m, 1) <= b]
    for step in (1, 2, 3, 6):
        if len(months) / step <= 8:
            got = [m for m in months if (m.month - 1) % step == 0]
            return [(m, f"{MONTHS[m.month - 1]}" + (f" {m.year}" if m == got[0] or m.month == 1 else "")) for m in got]
    years = [m for m in months if m.month == 1]
    step = next(s for s in (1, 2, 5, 10, 20, 50, 100) if len(years) / s <= 8)
    return [(y, str(y.year)) for y in years if y.year % step == 0]


def _thin(c: Canvas, labels: list[str], xs: list[float]) -> None:
    """Beschriftungen, so viele wie nebeneinander passen."""
    room = (c.right - c.left) / max(1, len(labels))
    wide = max(c.pen.width(x, 12) for x in labels) + 10
    step = max(1, math.ceil(wide / room))
    for i in range(0, len(labels), step):
        c.under(xs[i], labels[i])


def _axis(c: Canvas, d: Data) -> list[float]:
    """Wo jeder Punkt waagerecht liegt: Tage und Zahlen maßstäblich, alles andere gleichmäßig."""
    a, b, x = c.left + 14, c.right - 14, d.x
    if len(x) > 1 and d.timed:
        days = [day(v) for v in x]
        lo, span = min(days), (max(days) - min(days)).days or 1
        for t, label in _dates(lo, max(days)):
            c.under(a + (t - lo).days / span * (b - a), label)
        return [a + (v - lo).days / span * (b - a) for v in days]
    nums = [number(v) for v in x]
    if len(x) > 1 and None not in nums and max(nums) > min(nums):
        return _scaled(c, nums, a, b)
    xs = [a + (i / (len(x) - 1) if len(x) > 1 else 0.5) * (b - a) for i in range(len(x))]
    _thin(c, [c.pen.fit(str(v), 12, 130) for v in x], xs)
    return xs


def _scaled(c: Canvas, nums: list[float], a: float, b: float) -> list[float]:
    lo, hi = min(nums), max(nums)
    years = all(n.is_integer() and 1800 <= n <= 2200 for n in nums)
    for t in ticks(lo, hi, 8):
        if lo <= t <= hi and (not years or float(t).is_integer()):
            c.under(a + (t - lo) / (hi - lo) * (b - a), str(int(t)) if years else said(t))
    return [a + (n - lo) / (hi - lo) * (b - a) for n in nums]


# ---------------- die Arten ----------------
def _range(values, zero: bool) -> tuple[float, float]:
    lo, hi = min(values), max(values)
    if zero or lo >= 0 and lo < 0.5 * hi or hi <= 0:
        lo, hi = min(lo, 0), max(hi, 0)
    return lo, hi if hi > lo else lo + 1


def _last_label(v: float, last: list, unit: str, alone: bool) -> str:
    """Der Endwert an der Linie, je größer, desto gröber."""
    digits = 0 if abs(v) >= 1000 else 1 if abs(v) >= 100 and unit != "€" else places(last, unit)
    return said(v, digits, unit if alone else "")


def _path(c: Canvas, spots: list, color: str) -> tuple[float, float]:
    """Eine Linie mit Lücken, wo Werte fehlen. Zurück kommt ihr Ende."""
    for a, b in itertools.pairwise(spots):
        if a and b:
            c.line(a, b, color, 2)
    around = [None, *spots, None]
    for i, p in enumerate(spots):
        if p and (len(spots) <= 12 or not (around[i] or around[i + 2])):
            c.dot(*p, color, 3)
    return next(p for p in reversed(spots) if p)


def _line(d: Data, title: str, unit: str) -> bytes:
    if d.timed or all(number(v) is not None for v in d.x):
        order = sorted(range(len(d.x)), key=lambda i: day(d.x[i]) or number(d.x[i]))
        d = Data([d.x[i] for i in order], [(n, [v[i] for i in order]) for n, v in d.series])
    c, few = Canvas(title, unit, d.names), len(d.series) <= 4
    last = [next(v for v in reversed(s) if v is not None) for _, s in d.series]
    labels = [_last_label(v, last, unit, len(d.series) == 1) for v in last]
    if few:
        c.right -= max(c.pen.width(x, 12) for x in labels)
    c.values(*_range(d.every, zero=False))
    xs = _axis(c, d)
    ends = [_path(c, [(x, c.at(v)) if v is not None else None for x, v in zip(xs, s)], color) for (_, s), color in zip(d.series, COLORS)]
    for p, color, label in zip(ends, COLORS, labels):
        c.dot(*p, color)
        if few and all(q is p or abs(q[1] - p[1]) >= 14 for q in ends):
            c.pen.text((p[0] + 9, p[1] + 4), label, 12, rgb(INK))
    return c.png()


def _names_below(d: Data) -> list[str]:
    """Was unter den Säulen steht."""
    if len(d.x) < 2 or not d.timed:
        return [str(int(v)) if isinstance(v, float) and v.is_integer() else str(v) for v in d.x]
    days = [day(v) for v in d.x]
    if any(v.day != 1 for v in days):
        return [f"{v:%d.%m.}" for v in days]
    return [MONTHS[v.month - 1] + (f" {v.year}" if i == 0 or v.month == 1 else "") for i, v in enumerate(days)]


def _slots(c: Canvas, d: Data, n: int) -> tuple[float, float, list[float]]:
    """Platz je Beschriftung, Dicke einer Säule bei n nebeneinander, Mitten."""
    slot = (c.right - c.left) / len(d.x)
    thick = min(24 if n > 1 or len(d.x) > 6 else 44, max(1.5, (slot * 0.8 - 2 * (n - 1)) / n))
    mids = [c.left + slot * (i + 0.5) for i in range(len(d.x))]
    _thin(c, [c.pen.fit(v, 12, max(slot - 6, 90)) for v in _names_below(d)], mids)
    return slot, thick, mids


def _columns(d: Data, title: str, unit: str) -> bytes:
    """Säulen, mehrere Reihen nebeneinander."""
    c, n = Canvas(title, unit, d.names), len(d.series)
    c.values(*_range(d.every, zero=True))
    slot, thick, mids = _slots(c, d, n)
    digits, room = places(d.every, unit), slot - 4 if n == 1 else thick + 2
    for i, mid in enumerate(mids):
        left = mid - (thick * n + 2 * (n - 1)) / 2
        there = [(v, color) for (_, s), color in zip(d.series, COLORS) if (v := s[i]) is not None]
        for k, (v, color) in enumerate(there):
            x = left + k * (thick + 2)
            if v:
                c.bar(x, min(c.at(v), c.at(0)), x + thick, max(c.at(v), c.at(0)), color, "oben" if v > 0 else "unten")
            if c.pen.width(label := said(v, digits), 12) < room:
                c.pen.text((x + thick / 2, c.at(v) + (-6 if v >= 0 else 15)), label, 12, rgb(INK), "center")
    return c.png()


def _stacked(d: Data, title: str, unit: str) -> bytes:
    """Eine Säule je Beschriftung, die Reihen übereinander, Negatives nach unten. Oben steht die Summe."""
    c, parts = Canvas(title, unit, d.names), range(len(d.x))
    up, down = ([sum(pick(0, s[i] or 0) for _, s in d.series) for i in parts] for pick in (max, min))
    c.values(*_range([*up, *down], zero=True))
    slot, thick, mids = _slots(c, d, 1)
    digits = places(d.every, unit)
    for i, mid in enumerate(mids):
        x, hi, lo = mid - thick / 2, 0.0, 0.0
        filled = [(s[i], color) for (_, s), color in zip(d.series, COLORS) if s[i]]
        for k, (v, color) in enumerate(filled):
            a, b = (hi, hi + v) if v > 0 else (lo + v, lo)
            hi, lo = max(hi, b), min(lo, a)
            top, bottom = c.at(b), max(c.at(b), c.at(a) - (2 if a else 0))
            if v > 0 and k == len(filled) - 1:
                c.bar(x, top, x + thick, bottom, color, "oben")
            else:
                c.box(x, top, x + thick, bottom, color)
        if hi and c.pen.width(said(hi, digits), 12) < slot - 4:
            c.pen.text((mid, c.at(hi) - 6), said(hi, digits), 12, rgb(INK), "center")
    return c.png()


def _shares(d: Data, title: str, unit: str) -> bytes:
    """Teile eines Ganzen in Prozent."""
    name, values = d.series[0][0], [v or 0 for v in d.series[0][1]]
    if sum(values) <= 0 or min(values) < 0:
        raise ValueError("Anteile gehen nur mit Werten ab null")
    return _bars(Data(d.x, [(name, [100 * v / sum(values) for v in values])]), title, "%", most=1)


def _bars(d: Data, title: str, unit: str, most: int = 9) -> bytes:
    """Waagerechte Balken: Platz für lange Namen, der größte oben (Tage und Zahlen behalten ihre Reihenfolge). most: höchstens so viele Nachkommastellen."""
    order, n = list(range(len(d.x))), len(d.series)
    if not d.measured:
        order.sort(key=lambda i: -(d.series[0][1][i] or 0))
    if len(order) > 25:
        raise ValueError(f"{len(order)} Balken sind zu viele, höchstens 25. Mit ORDER BY … LIMIT die größten nehmen")
    c = Canvas(title, "" if n == 1 else unit, d.names)
    names, digits = [c.pen.fit(str(d.x[i]), 12, 230) for i in order], min(most, places(d.every, unit))
    lo, hi = _range(d.every, zero=True)
    left = 36 + max(c.pen.width(x, 12) for x in names)
    room = max(c.pen.width(said(v, digits, unit), 12) for v in d.every) + 12
    zero = left + (room if lo < 0 else 0)
    scale = (c.right - room - zero) / ((hi - lo) or 1)
    zero -= lo * scale
    slot = (c.bottom + 24 - c.top) / len(order)
    thick = min(24, (slot * 0.75 - 2 * (n - 1)) / n)
    c.line((zero, c.top), (zero, c.bottom + 24), "#a8a8a8", 0.8)
    for row, i in enumerate(order):
        mid = c.top + slot * (row + 0.5)
        c.pen.text((left - 12, mid + 4), names[row], 12, rgb(INK), "right")
        first = mid - (thick * n + 2 * (n - 1)) / 2
        for k, (_, s) in enumerate(d.series):
            if s[i] is not None:
                _bar(c, zero, zero + s[i] * scale, first + k * (thick + 2), thick, COLORS[k], said(s[i], digits, unit), s[i] >= 0)
    return c.png()


def _bar(c: Canvas, zero: float, end: float, y: float, thick: float, color: str, label: str, plus: bool) -> None:
    c.bar(min(zero, end), y, max(zero, end), y + thick, color, "rechts" if plus else "links")
    if thick >= 9:
        c.pen.text((end + (6 if plus else -6), y + thick / 2 + 4), label, 12, rgb(INK), "left" if plus else "right")


def _scatter(d: Data, title: str, unit: str) -> bytes:
    if not d.measured:
        raise ValueError("Für Punkte braucht es in der ersten Spalte Zahlen oder Tage")
    if len(d.series) > 3:
        raise ValueError("Bei Punkten höchstens drei Reihen, mehr lassen sich nicht unterscheiden")
    c = Canvas(title, unit, d.names)
    c.values(*_range(d.every, zero=False))
    xs = _axis(c, d)
    for (_, s), color in zip(d.series, COLORS):
        for x, v in zip(xs, s):
            if v is not None:
                c.dot(x, c.at(v), color, 4 if len(xs) <= 150 else 2)
    return c.png()


def _spread(d: Data, title: str, unit: str) -> bytes:
    """Verteilung: wie oft welche Werte vorkommen."""
    values = d.series[0][1]
    lo, hi = min(values), max(values)
    edges = ticks(lo, hi, max(5, min(20, math.ceil(math.log2(len(values)) + 1) + 2))) if hi > lo else [lo, lo + 1]
    step = edges[1] - edges[0]
    counts = [0] * (len(edges) - 1)
    for v in values:
        counts[min(len(counts) - 1, int((v - edges[0]) / step + 1e-9))] += 1
    c = Canvas(title, "Anzahl", [""])
    c.values(0, max(counts))
    slot = (c.right - c.left) / len(counts)
    for i, n in enumerate(counts):
        if n:
            c.bar(c.left + slot * i + 1, c.at(n), c.left + slot * (i + 1) - 1, c.at(0), COLORS[0], "oben")
    _thin(c, [said(e, unit=unit) for e in edges], [c.left + slot * i for i in range(len(edges))])
    return c.png()


def draw(columns: list[str], rows: list[list], kind: str = "", title: str = "", unit: str = "") -> bytes:
    """Bild (PNG) zeichnen. Ohne kind entscheidet die erste Spalte: Tage und Zahlen werden eine Linie, alles andere Säulen oder Balken. ValueError, wenn es nicht geht."""
    d = shape(columns, rows, kind)
    if not kind:
        kind = "linie" if len(d.x) > 2 and d.measured else "säulen"
    named = not (len(d.x) > 1 and d.timed) and not all(number(v) is not None for v in d.x)
    if kind == "säulen" and named and len(d.x) <= 25 and max(font()[0].text_length(str(v), 12) for v in d.x) > (W - 90) / len(d.x) - 6:
        kind = "balken"  # Namen, die nebeneinander nicht passen
    return {"linie": _line, "säulen": _columns, "gestapelt": _stacked, "balken": _bars, "anteile": _shares, "punkte": _scatter, "verteilung": _spread}[kind](d, title, unit)
