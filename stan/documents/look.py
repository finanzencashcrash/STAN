"""Aussehen: Gestaltung aus einer Vorlage ablesen oder als CSS vorgeben und auf neue Dateien anwenden.

Aus der Vorlage (PDF, Word und alles, was LibreOffice öffnet) werden Seitenränder, Schrift, Größe, Zeilenabstand, Farbe und die Anordnung oben im Brief
(Absender rechts, Datum rechts, Betreff fett …) gemessen. Heraus kommt CSS, dasselbe, das man auch selbst angeben kann. Bilder und Logos übernimmt es nicht.

Klassen je Absatz: erster (Block ganz oben), datum (kurze Zeile mit Datum), betreff (ganz fette Zeile), dazu b1, b2 … der Reihe nach. Ränder: @page {margin: oben rechts unten links}.
"""

from __future__ import annotations

import re
from collections import Counter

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
    import pymupdf
    from . import office
    ext = "." + filename.rsplit(".", 1)[-1].lower()
    if ext != ".pdf":
        if ext != ".docx" and office.TARGET.get(ext) != "docx":
            raise NoLook(f"{filename} hat selbst keine Gestaltung zum Übernehmen. Beschreibt der Text eine, lies ihn und gib sie mit aussehen (CSS) an")
        try:
            data = office.convert(data, ext, "pdf")[0]
        except OSError as exc:
            raise NoLook(f"Gestaltung von {filename} nicht lesbar: {exc}. Eine PDF-Fassung der Vorlage geht ohne LibreOffice") from exc
    doc = pymupdf.open("pdf", data)
    sizes, serif, colors, gaps = Counter(), Counter(), Counter(), Counter()
    blocks, rows, x0, x1, y0, y1 = [], [], [], [], [], []
    width, height = doc[0].rect.width, doc[0].rect.height
    for no, page in enumerate(doc):
        if no > 3:
            break
        for b in page.get_text("dict")["blocks"]:
            lines = [(ln["bbox"], [s for s in ln["spans"] if s["text"].strip()]) for ln in b.get("lines", [])]
            lines = [(box, spans) for box, spans in lines if spans]
            if not lines:
                continue
            for box, spans in lines:
                x0.append(box[0]), x1.append(box[2]), y0.append(box[1]), y1.append(box[3])
                for s in spans:
                    n = len(s["text"].strip())
                    sizes[round(s["size"] * 2) / 2] += n
                    serif["mono" if s["flags"] & 8 else "serif" if s["flags"] & 4 or re.search(r"times|serif|garamond|georgia|cambria|roman", s["font"].replace("SansSerif", ""), re.I)
                          and not re.search(r"sans", s["font"], re.I) else "sans-serif"] += n
                    colors[s["color"]] += n
            for (a, sp), (c, _) in zip(lines, lines[1:]):
                if 0 < c[3] - a[3] < 40:
                    gaps[round((c[3] - a[3]) / sp[0]["size"], 2)] += 1
            rows += [(no, box, sp[0]["size"]) for box, sp in lines]
            if no == 0:
                spans = [s for _, sp in lines for s in sp]
                blocks.append({"text": " ".join(s["text"] for s in spans), "x0": min(box[0] for box, _ in lines), "x1": max(box[2] for box, _ in lines), "y": lines[0][0][1],
                               "bold": all(s["flags"] & 16 or "bold" in s["font"].lower() for s in spans), "size": round(max(s["size"] for s in spans) * 2) / 2, "color": spans[0]["color"]})
    if not sizes or sum(sizes.values()) < 40:
        raise NoLook(f"{filename} enthält keinen Text, an dem sich die Gestaltung ablesen ließe (Scan oder Bild)")
    left, right = min(x0), width - max(x1)
    inner = width - left - right
    top, bottom = min(y0), height - max(y1)
    # Zeilenabstand: Zeilen, die bis zum Rand laufen, gehen in der nächsten weiter. Manche Programme legen jede Zeile einzeln ab, Blöcke allein genügen nicht
    rows.sort(key=lambda r: (r[0], r[1][1]))
    wrapped = Counter(round((c[3] - a[3]) / s, 2) for (n, a, s), (m, c, _) in zip(rows, rows[1:]) if n == m and a[2] > width - right - inner * 0.15 and a[0] < left + inner * 0.1 and 0 < c[3] - a[3] < 40)
    gaps = wrapped or gaps
    size, color = sizes.most_common(1)[0][0], colors.most_common(1)[0][0]
    space = min(1.8, max(1.0, gaps.most_common(1)[0][0])) if gaps else 1.35
    css = [f"@page {{margin: {top:.0f}pt {right:.0f}pt {min(bottom, 85):.0f}pt {left:.0f}pt}}",
           f"body {{font-family: {'monospace' if (f := serif.most_common(1)[0][0]) == 'mono' else f}; font-size: {size:g}pt; line-height: {space:g}; color: #{color:06x}}}"]
    got: set[str] = set()
    for n, b in enumerate(sorted(blocks, key=lambda b: b["y"]), 1):
        role = classes(n, b["text"], b["bold"])[1:]
        if not role or role[0] in got:
            continue
        got.add(role[0])
        l_gap, r_gap = b["x0"] - left, width - right - b["x1"]
        align = "left" if l_gap < inner * 0.08 else "right" if r_gap < inner * 0.08 or l_gap > inner * 0.45 else "center" if abs(l_gap - r_gap) < inner * 0.08 else "left"
        css.append(f".{role[0]} {{text-align: {align}; font-size: {b['size']:g}pt; color: #{b['color']:06x}; font-weight: {'bold' if b['bold'] else 'normal'}}}")
    return "\n".join(css)
