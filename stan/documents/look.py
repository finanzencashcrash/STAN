"""Aussehen: Gestaltung aus einer Vorlage ablesen oder als CSS vorgeben und auf neue Dateien anwenden.

Aus der Vorlage (PDF, Word und alles, was LibreOffice öffnet) werden Seitenränder, Schrift, Größe, Zeilenabstand, Farbe und die Anordnung oben im Brief
(Absender rechts, Datum rechts, Betreff fett …) gemessen. Heraus kommt CSS, dasselbe, das man auch selbst angeben kann. Bilder und Logos übernimmt es nicht.

Klassen je Absatz: erster (Block ganz oben), datum (kurze Zeile mit Datum), betreff (ganz fette Zeile), dazu b1, b2 … der Reihe nach. Ränder: @page {margin: oben rechts unten links}.
"""

from __future__ import annotations

import itertools
import re
from collections import Counter

from . import apart

DATE = re.compile(r"\b\d{1,2}\.\s?(\d{1,2}\.|januar|februar|märz|april|mai|juni|juli|august|september|oktober|november|dezember)\s?\d{2,4}\b", re.I)
MARGINS = (72.0, 72.0, 72.0, 78.0)  # oben, rechts, unten, links in Punkt
UNITS = {"pt": 1.0, "mm": 72 / 25.4, "cm": 72 / 2.54, "in": 72.0, "px": 0.75, "": 1.0}


class NoLook(ValueError):
    pass


def classes(n: int, text: str, bold: bool) -> list[str]:
    """Welche Rolle ein Absatz hat. Gilt für die Vorlage und für den neuen Text gleich, so findet jede Gestaltung ihren Platz."""
    out = [f"b{n}"]
    if n == 1:
        out.append("erster")
    elif len(text) < 60 and DATE.search(text):
        out.append("datum")
    elif bold and len(text) < 200:
        out.append("betreff")
    return out


def page_margins(css: str) -> tuple[float, float, float, float]:
    m = re.search(r"@page\s*\{[^}]*margin\s*:\s*([^;}]+)", css or "")
    vals = [float(v) * UNITS[u] for v, u in re.findall(r"([\d.]+)(pt|mm|cm|in|px)?", m.group(1))] if m else []
    if not vals:
        return MARGINS
    t = vals[0]
    r = vals[1] if len(vals) > 1 else t
    b = vals[2] if len(vals) > 2 else t
    left = vals[3] if len(vals) > 3 else r
    return tuple(min(200.0, max(15.0, x)) for x in (t, r, b, left))


def rules(css: str) -> dict[str, dict[str, str]]:
    """CSS in Regeln zerlegen (für Word, das kein CSS kennt)."""
    out: dict[str, dict[str, str]] = {}
    for sel, body in re.findall(r"([^{}]+)\{([^}]*)\}", css or ""):
        props = {k.strip().lower(): v.strip() for k, _, v in (p.partition(":") for p in body.split(";")) if v.strip()}
        for s in sel.split(","):
            out.setdefault(s.strip().lstrip("."), {}).update(props)
    return out


def read(data: bytes, filename: str) -> str:
    """CSS aus einer Vorlage. Wirft NoLook, wenn die Datei keine Gestaltung hat."""
    try:
        return apart.run(_measured, data, filename)
    except apart.GaveUp as exc:
        raise NoLook(str(exc)) from exc


def _measured(data: bytes, filename: str) -> str:
    import pymupdf
    doc = pymupdf.open("pdf", _as_pdf(data, filename))
    lines = [ln for no in range(min(4, len(doc))) for ln in _lines(doc[no], no)]
    count = Counter()
    for ln in lines:
        for s in ln["spans"]:
            n = len(s["text"].strip())
            count.update({("size", round(s["size"] * 2) / 2): n, ("font", _family(s)): n, ("color", s["color"]): n, "alles": n})
    if count["alles"] < 40:
        raise NoLook(f"{filename} enthält keinen Text, an dem sich die Gestaltung ablesen ließe (Scan oder Bild)")

    def usual(kind: str):
        return max((k for k in count if k[0] == kind), key=count.get)[1]
    x0, y0, x1, y1 = (pick(ln["box"][i] for ln in lines) for i, pick in enumerate((min, min, max, max)))
    page = doc[0].rect
    css = [f"@page {{margin: {y0:.0f}pt {page.width - x1:.0f}pt {min(page.height - y1, 85):.0f}pt {x0:.0f}pt}}",
           f"body {{font-family: {usual('font')}; font-size: {usual('size'):g}pt; line-height: {_spacing(lines, x0, x1):g}; color: #{usual('color'):06x}}}"]
    return "\n".join(css + _parts([ln for ln in lines if ln["page"] == 0], x0, x1))


def _as_pdf(data: bytes, filename: str) -> bytes:
    from . import office
    ext = "." + filename.rsplit(".", 1)[-1].lower()
    if ext == ".pdf":
        return data
    if ext != ".docx" and office.TARGET.get(ext) != "docx":
        raise NoLook(f"{filename} hat selbst keine Gestaltung zum Übernehmen. Beschreibt der Text eine, lies ihn und gib sie mit aussehen (CSS) an")
    try:
        return office.convert(data, ext, "pdf")[0]
    except OSError as exc:
        raise NoLook(f"Gestaltung von {filename} nicht lesbar: {exc}. Eine PDF-Fassung der Vorlage geht ohne LibreOffice") from exc


def _lines(page, no: int) -> list[dict]:
    """Alle Zeilen mit Text: Seite, Block, Lage, Schriftstücke."""
    return [{"page": no, "block": k, "box": ln["bbox"], "spans": spans} for k, b in enumerate(page.get_text("dict")["blocks"])
            for ln in b.get("lines", []) if (spans := [s for s in ln["spans"] if s["text"].strip()])]


def _family(span: dict) -> str:
    font = span["font"].lower()
    if span["flags"] & 8:
        return "monospace"
    return "serif" if span["flags"] & 4 or "sans" not in font and re.search(r"times|serif|garamond|georgia|cambria|roman", font) else "sans-serif"


def _spacing(lines: list[dict], left: float, right: float) -> float:
    """Zeilenabstand. Am sichersten sind Zeilen, die bis zum Rand laufen und in der nächsten weitergehen: Manche Programme legen jede Zeile einzeln ab,
    Blöcke allein genügen dann nicht. Ohne solche zählen die Zeilen innerhalb eines Blocks."""
    def gaps(pairs) -> Counter:
        return Counter(round((b["box"][3] - a["box"][3]) / a["spans"][0]["size"], 2) for a, b in pairs if a["page"] == b["page"] and 0 < b["box"][3] - a["box"][3] < 40)
    inner, order = right - left, sorted(lines, key=lambda ln: (ln["page"], ln["box"][1]))
    found = (gaps((a, b) for a, b in zip(order, order[1:]) if a["box"][2] > right - inner * 0.15 and a["box"][0] < left + inner * 0.1)
             or gaps((a, b) for a, b in zip(lines, lines[1:]) if a["block"] == b["block"]))
    return min(1.8, max(1.0, found.most_common(1)[0][0])) if found else 1.35


def _parts(lines: list[dict], left: float, right: float) -> list[str]:
    """Wie Absender, Datum, Betreff und die anderen festen Teile auf der ersten Seite gesetzt sind."""
    blocks = [list(g) for _, g in itertools.groupby(lines, key=lambda ln: ln["block"])]
    css, got, inner = [], set(), right - left
    for n, block in enumerate(sorted(blocks, key=lambda b: b[0]["box"][1]), 1):
        spans = [s for ln in block for s in ln["spans"]]
        bold = all(s["flags"] & 16 or "bold" in s["font"].lower() for s in spans)
        role = classes(n, " ".join(s["text"] for s in spans), bold)[1:]
        if not role or role[0] in got:
            continue
        got.add(role[0])
        before, behind = min(ln["box"][0] for ln in block) - left, right - max(ln["box"][2] for ln in block)
        align = ("left" if before < inner * 0.08 else "right" if behind < inner * 0.08 or before > inner * 0.45 else "center" if abs(before - behind) < inner * 0.08 else "left")
        css.append(f".{role[0]} {{text-align: {align}; font-size: {round(max(s['size'] for s in spans) * 2) / 2:g}pt; color: #{spans[0]['color']:06x}; font-weight: {'bold' if bold else 'normal'}}}")
    return css
