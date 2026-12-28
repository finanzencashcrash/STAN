"""Aussehen: Gestaltung aus einer Vorlage ablesen oder als CSS vorgeben und auf neue Dateien anwenden.

Aus der Vorlage (PDF, Word und alles, was LibreOffice öffnet) werden Seitenränder, Schrift, Größe, Zeilenabstand, Farbe, Blocksatz und bei jedem Teil des Briefs Lage, Größe
und Abstand gemessen. Heraus kommt CSS, dasselbe, das man auch selbst angeben kann. Linien, Farbflächen und Logos kommen als Hintergrund dazu (page background: D…).

Klassen je Absatz: name (Name allein über der Anschrift), erster (Block ganz oben), empfaenger, datum (kurze Zeile mit Datum), betreff (ganz fette Zeile), anrede,
text (Fließtext), gruss, unterschrift, dazu b1, b2 … der Reihe nach. Ränder: @page {margin: oben rechts unten links}.
"""

from __future__ import annotations

import re
from collections import Counter

from . import apart
from .letter import CLOSING, OPENING, is_prose

DATE = re.compile(r"\b\d{1,2}\.\s?(\d{1,2}\.|januar|februar|märz|april|mai|juni|juli|august|september|oktober|november|dezember)\s?\d{2,4}\b", re.I)
MARGINS = (72.0, 72.0, 72.0, 78.0)  # oben, rechts, unten, links in Punkt
UNITS = {"pt": 1.0, "mm": 72 / 25.4, "cm": 72 / 2.54, "in": 72.0, "px": 0.75, "": 1.0}


class NoLook(ValueError):
    pass


def classes(n: int, text: str, bold: bool, before: str = "") -> list[str]:
    """Welche Rolle ein Absatz hat. Gilt für die Vorlage und für den neuen Text gleich, so findet jede Gestaltung ihren Platz. before: Rolle des Absatzes davor."""
    out, line = [f"b{n}"], text.strip().split("\n")[0]
    if n == 1:
        out.append("erster")
    elif len(text) < 60 and DATE.search(text):
        out.append("datum")
    elif CLOSING.match(line):
        out.append("gruss")
    elif before == "gruss" and len(text) < 90:
        out.append("unterschrift")
    elif OPENING.match(line):
        out.append("anrede")
    elif is_prose(text):
        out.append("text")
    elif bold and len(text) < 200:
        out.append("betreff")
    elif n <= 4 and before in ("erster", "datum"):
        out.append("empfaenger")
    return out


def roles(items: list[tuple[str, bool]], named: bool = False) -> list[str]:
    """Die Rolle jedes Absatzes, für die Vorlage und den neuen Text gleich. items: (Text, ganz fett). Einen Brief gliedern Anrede und Gruß: Davor stehen Absender, Empfänger,
    Datum und Betreff, dazwischen Fließtext, egal wie kurz, danach die Unterschrift. named: der erste Absatz ist der groß gesetzte Name."""
    first = [text.strip().split("\n")[0] for text, _ in items]
    start = next((n for n, x in enumerate(first) if n and OPENING.match(x)), None)
    end = next((n for n, x in enumerate(first) if start is not None and n > start and CLOSING.match(x)), None)
    if end is None:
        out, before = [], ""
        for n, (text, bold) in enumerate(items, 1):
            before = "name" if named and n == 1 else next(iter(classes(n - named, text, bold, before)[1:]), "")
            out.append(before)
        return out
    out = ["empfaenger"] * start + ["anrede"] + ["text"] * (end - start - 1) + ["gruss"] + ["unterschrift"] * (len(items) > end + 1) + [""] * (len(items) - end - 2)
    out[0] = "erster"
    if start > 1 and (named or "\n" not in items[0][0].strip() and len(items[0][0]) < 60 and re.search(r"@|\+?\d[\d /()-]{6,}", items[1][0])):
        out[:2] = ["name", "erster"]
    for n in range(1, start):
        if out[n] == "empfaenger" and len(items[n][0]) < 60 and DATE.search(items[n][0]):
            out[n] = "datum"
    last = next((n for n in range(start - 1, 0, -1) if out[n] != "datum"), 0)
    if out[last] == "empfaenger" and (items[last][1] or items[last][0].count("\n") < 2 and not re.search(r"\b\d{5}\b", items[last][0]) and out[:last].count("empfaenger")):
        out[last] = "betreff"
    return out


def page_size(css: str) -> tuple[float, float]:
    """Blattgröße der Vorlage, solange es A4 ist (manche Programme runden sie anders)."""
    m = re.search(r"@page\s*\{[^}]*size\s*:\s*([\d.]+)pt ([\d.]+)pt", css or "")
    w, h = (float(m[1]), float(m[2])) if m else (595.0, 842.0)
    return (w, h) if abs(w - 595) < 4 and abs(h - 842) < 4 else (595.0, 842.0)


def paper(css: str) -> str:
    """Kennung der Vorlage, deren Linien und Logos hinter dem Text liegen."""
    m = re.search(r"@page\s*\{[^}]*background\s*:\s*(D\d+)", css or "")
    return m[1] if m else ""


def backdrop(data: bytes, filename: str) -> bytes | None:
    """Die erste Seite der Vorlage ohne Text und ohne das, was zwischen Betreff und Unterschrift steht (etwa die eingescannte Unterschrift). None, wenn nichts Sichtbares bleibt."""
    return apart.run(_backdrop, data, filename)


def _backdrop(data: bytes, filename: str) -> bytes | None:
    import pymupdf
    doc = pymupdf.open("pdf", _as_pdf(data, filename))
    doc.select([0])
    page, lines = doc[0], _lines(doc[0], 0)
    paras = _paragraphs(lines)
    prose = [p for p in paras if is_prose(p["text"])]
    zone = pymupdf.Rect(page.rect.x0, min(p["box"][1] for p in prose), page.rect.x1, max(p["box"][3] for p in paras)) if prose else pymupdf.Rect()

    def inside(box) -> bool:
        return not zone.is_empty and pymupdf.Rect(box).y0 >= zone.y0 - 40 and pymupdf.Rect(box).y1 <= zone.y1 + 5
    for img in page.get_images(full=True):
        for box in page.get_image_rects(img[0]):
            if inside(box):
                page.delete_image(img[0])
                break
    drawn = [d["rect"] for d in page.get_drawings()]
    inner = [r for r in drawn if inside(r)]
    if not (len(drawn) > len(inner) or page.get_images()):
        return None
    for ln in lines:
        page.add_redact_annot(ln["box"])
    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
    for r in inner:
        page.add_redact_annot(r + (-1, -1, 1, 1))
    if inner:
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
    return doc.tobytes(garbage=4, deflate=True)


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
            count.update({("size", round(s["size"], 2)): n, ("font", _family(s)): n, ("color", s["color"]): n, "alles": n})
    if count["alles"] < 40:
        raise NoLook(f"{filename} enthält keinen Text, an dem sich die Gestaltung ablesen ließe (Scan oder Bild)")

    def usual(kind: str):
        return max((k for k in count if k[0] == kind), key=count.get)[1]
    own = _parts([ln for ln in lines if ln["page"] == 0], *(pick(ln["box"][i] for ln in lines) for i, pick in ((0, min), (2, max))))
    face = Counter(_face(s["font"]) for ln in lines for s in ln["spans"] for _ in s["text"]).most_common(1)[0][0]
    x0, y0, x1, y1 = (pick(ln["box"][i] for ln in lines) for i, pick in enumerate((min, min, max, max)))
    page = doc[0].rect
    if top := re.search(r"^/\* oben ([\d.]+) \*/$", own[0] if own else ""):
        y0 = max(15.0, y0 - float(top[1]))
        own = own[1:]
    family = (f'"{face}", ' if face else "") + usual("font")
    css = [f"@page {{size: {page.width:.2f}pt {page.height:.2f}pt; margin: {y0:.2f}pt {page.width - x1 - 0.02:.2f}pt {min(page.height - y1, 85):.2f}pt {x0:.2f}pt}}",
           f"body {{font-family: {family}; font-size: {usual('size'):g}pt; line-height: {_spacing(lines, x0, x1):g}; color: #{usual('color'):06x}}}"]
    return "\n".join(css + own)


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
    """Alle sichtbaren Zeilen: Seite, Block, Lage, Schriftstücke. Bei Blocksatz liegt oft jedes Wort einzeln in der Datei: Was auf einer Höhe nah beieinander steht, gehört zusammen."""
    def box(ln: dict, last: dict) -> tuple:  # ein Leerzeichen am Zeilenende zählt nicht zum Rand
        return (*ln["bbox"][:2], ln["bbox"][2] - (last["size"] * 0.25 if last["text"].endswith(" ") else 0), ln["bbox"][3])
    raw = [{"page": no, "block": k, "box": box(ln, spans[-1]), "spans": spans} for k, b in enumerate(page.get_text("dict")["blocks"])
           for ln in b.get("lines", []) if (spans := [s for s in ln["spans"] if s["text"].strip()])]
    out: list[dict] = []
    for ln in sorted(raw, key=lambda x: (round(x["box"][3]), x["box"][0])):
        size, a = ln["spans"][0]["size"], out[-1] if out else None
        if a and abs(a["box"][3] - ln["box"][3]) < size * 0.3 and -2 < ln["box"][0] - a["box"][2] < size * 2.5:
            a["spans"] += ln["spans"]
            a["box"] = (a["box"][0], min(a["box"][1], ln["box"][1]), ln["box"][2], max(a["box"][3], ln["box"][3]))
        else:
            out.append({**ln, "spans": list(ln["spans"])})
    return out


def first_lines(data: bytes) -> list[str]:
    import pymupdf
    return ["".join(s["text"] + (" " if len(ln["spans"]) > 1 and not s["text"].endswith(" ") else "") for s in ln["spans"]).strip() for ln in _lines(pymupdf.open("pdf", data)[0], 0)]


def as_text(data: bytes) -> str:
    """Der Text eines PDFs als Markdown: Absätze statt Zeilen, Hervorgehobenes fett. Für Dateien, deren Ausgangstext niemand aufgehoben hat."""
    import pymupdf
    from .letter import is_prose
    out, doc = [], pymupdf.open("pdf", data)
    for no in range(min(len(doc), 12)):
        for p in _paragraphs(_lines(doc[no], no)):
            lines = [x.strip() for x in p["text"].split("\n") if x.strip()]
            if len(lines) > 1 and (is_prose(" ".join(lines)) and max(map(len, lines)) > 60):  # Fließtext: Zeilen verbinden, Trennungen am Zeilenende auflösen
                text = re.sub(r"(?<=[a-zäöüß])[-\u00ad] (?!(?:und|oder|bzw|sowie|noch|wie|als)\b)(?=[a-zäöüß])", "", " ".join(lines))
            else:
                text = "\n".join(lines)
            out.append(f"**{text}**" if text and "\n" not in text and _bold(p["spans"]) else text)
    return "\n\n".join(x for x in out if x)


def _bold(spans: list[dict]) -> bool:
    return all(s["flags"] & 16 or "bold" in s["font"].lower() for s in spans)


def _paragraphs(lines: list[dict]) -> list[dict]:
    """Zeilen einer Seite zu Absätzen: Ein neuer beginnt, wo der Abstand größer wird oder Größe, Schnitt oder Spalte wechseln. gap = Abstand davor."""
    order = sorted(lines, key=lambda ln: (ln["box"][3], ln["box"][0]))
    steps = Counter(round((b["box"][3] - a["box"][3]) / a["spans"][0]["size"], 1) for a, b in zip(order, order[1:]) if 0.8 < (b["box"][3] - a["box"][3]) / a["spans"][0]["size"] < 2)
    usual, out = steps.most_common(1)[0][0] if steps else 1.3, []
    for ln in order:
        size, last = ln["spans"][0]["size"], out[-1] if out else None
        prev = last["lines"][-1] if last else None
        step = ln["box"][3] - prev["box"][3] if prev else 0
        same = prev and 0 < step <= usual * size * 1.18 and abs(prev["spans"][0]["size"] - size) < 0.6 and _bold(prev["spans"]) == _bold(ln["spans"]) and (
            abs(prev["box"][0] - ln["box"][0]) < 3 or abs(prev["box"][2] - ln["box"][2]) < 3 or abs(sum(prev["box"][::2]) - sum(ln["box"][::2])) < 6)
        if same:
            last["lines"].append(ln)
        else:
            out.append({"lines": [ln], "gap": max(0.0, step - usual * size) if prev else 0.0})
    for p in out:
        boxes = [ln["box"] for ln in p["lines"]]
        p |= {"text": "\n".join("".join(s["text"] + (" " if len(ln["spans"]) > 1 and not s["text"].endswith(" ") else "") for s in ln["spans"]).strip() for ln in p["lines"]),
              "box": (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)), "spans": [s for ln in p["lines"] for s in ln["spans"]]}
    return out


def _face(font: str) -> str:
    """Name der Schriftart ohne Zusätze: „ABCDEF+Calibri-Bold“ -> „Calibri“, „ArialMT“ -> „Arial“, „TimesNewRomanPSMT“ -> „Times New Roman“."""
    name = re.sub(r"(PS)?(MT)?$", "", re.split(r"[-,]", font.split("+")[-1])[0])
    name = re.sub(r"\s+(Regular|Roman|Book|Bold|Italic|Oblique)\b.*$", "", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).strip())
    return name if re.fullmatch(r"[A-Za-z][A-Za-z0-9 ]{2,40}", name) else ""


def _family(span: dict) -> str:
    font = span["font"].lower()
    if span["flags"] & 8:
        return "monospace"
    if re.search(r"sans|arial|arimo|helvet|calibri|carlito|roboto|inter\b|lato|segoe|verdana|tahoma|ubuntu|montserrat|poppins|aptos", font):
        return "sans-serif"  # das Merkmal in der Datei stimmt bei eingebetteten Teilschriften oft nicht
    return "serif" if span["flags"] & 4 or re.search(r"times|serif|garamond|georgia|cambria|roman|tinos", font) else "sans-serif"


def _spacing(lines: list[dict], left: float, right: float) -> float:
    """Zeilenabstand. Am sichersten sind Zeilen, die bis zum Rand laufen und in der nächsten weitergehen: Manche Programme legen jede Zeile einzeln ab,
    Blöcke allein genügen dann nicht. Ohne solche zählen die Zeilen innerhalb eines Blocks."""
    def gaps(pairs) -> Counter:
        return Counter(round((b["box"][3] - a["box"][3]) / a["spans"][0]["size"], 2) for a, b in pairs if a["page"] == b["page"] and 0 < b["box"][3] - a["box"][3] < 40)
    inner, order = right - left, sorted(lines, key=lambda ln: (ln["page"], ln["box"][1]))
    found = (gaps((a, b) for a, b in zip(order, order[1:]) if a["box"][2] > right - inner * 0.15 and a["box"][0] < left + inner * 0.1)
             or gaps((a, b) for a, b in zip(lines, lines[1:]) if a["block"] == b["block"]))
    return min(1.8, max(1.0, found.most_common(1)[0][0])) if found else 1.35


def _said(ln: dict) -> str:
    return "".join(s["text"] for s in ln["spans"]).strip()


def marks(data: bytes) -> list[tuple[str, float]]:
    """Grundlinie der ersten Zeile jedes Briefteils auf Seite eins, von oben nach unten."""
    import pymupdf
    return [(p["role"], round(p["lines"][0]["spans"][0]["origin"][1], 2)) for p in _roled(_paragraphs(_lines(pymupdf.open("pdf", data)[0], 0)))]


def tuned(css: str, target: list[tuple[str, float]], render) -> str:
    """Die gemessene Gestaltung einmal setzen, nachmessen und nachstellen, bis jede Zeile da sitzt, wo sie im Vorbild sitzt. Jede Schrift bringt etwas andere Höhen mit, das lässt sich
    vorher nicht ausrechnen. render: Gestaltung -> PDF desselben Textes."""
    best, off = css, 1e9
    for _ in range(4):
        now = marks(render(css))
        if [x[0] for x in now] != [x[0] for x in target]:
            return best
        far = max(abs(a[1] - b[1]) for a, b in zip(target, now))
        if far >= off or off > 1e8 and far > 12:  # so weit daneben ist kein Feinschliff mehr, sondern anders gelesen
            return best
        best, off = css, far
        if far < 0.15:
            return best
        seen: set[str] = set()
        for k, ((role, y), (_, is_)) in enumerate(zip(target, now)):
            if not k:
                css = re.sub(r"(@page \{[^}]*margin: )([\d.]+)pt", lambda m: f"{m[1]}{max(15.0, float(m[2]) + y - is_):.2f}pt", css, count=1)
            elif role and role not in seen:
                more = (y - target[k - 1][1]) - (is_ - now[k - 1][1])
                css = re.sub(rf"(\.{role} \{{text-align[^}}]*margin-top: )([\d.]+)pt", lambda m: f"{m[1]}{max(0.0, float(m[2]) + more):.2f}pt", css, count=1)
            seen.add(role)
    return best


def _roled(paras: list[dict]) -> list[dict]:
    """Absätze mit ihrer Rolle, Zusammengehöriges verbunden (Firma fett, Ort normal: beides Empfänger)."""
    body = Counter(round(s["size"], 2) for p in paras if is_prose(p["text"]) for s in p["spans"])
    named = bool(body and len(paras) > 3 and len(paras[0]["lines"]) == 1 and paras[0]["spans"][0]["size"] > max(body) + 1)
    found: list[dict] = []
    for p, role in zip(paras, roles([(p["text"], _bold(p["spans"])) for p in paras], named)):
        if found and found[-1]["role"] == role and role != "text":
            found[-1]["lines"] += p["lines"]
        else:
            found.append({"role": role, "lines": list(p["lines"])})
    return found


def _parts(lines: list[dict], left: float, right: float) -> list[str]:
    """Wie Absender, Datum, Betreff und die anderen festen Teile auf der ersten Seite gesetzt sind."""
    inner, paras = right - left, _paragraphs(lines)
    body = Counter(round(s["size"], 2) for p in paras if is_prose(p["text"]) for s in p["spans"])
    found = _roled(paras)
    texts = [q for q in found if q["role"] == "text"]
    steps = [b["box"][3] - a["box"][3] for q in texts for a, b in zip(q["lines"], q["lines"][1:])]
    usual = sorted(steps)[len(steps) // 2] if steps else 0.0
    css, got, prev = [], {}, None
    for p in found:
        role, first = p["role"], p["lines"][0]
        spans = [s for ln in p["lines"] for s in ln["spans"]]
        size, high = max(s["size"] for s in spans), first["box"][3] - first["box"][1]
        own = sorted(b["box"][3] - a["box"][3] for a, b in zip(p["lines"], p["lines"][1:]))
        lead = max(size, own[len(own) // 2] if own else usual if usual and (role == "text" or abs(size - max(body)) < 0.3) else size * 1.3)
        # Der Abstand zählt von Zeile zu Zeile; was die Zeilenhöhen schon mitbringen, geht ab
        gap = first["box"][3] - prev[0] - prev[1] - (lead + high) / 2 if prev else (lead - high) / 2
        prev = (p["lines"][-1]["box"][3], (lead - (p["lines"][-1]["box"][3] - p["lines"][-1]["box"][1])) / 2)
        if not css:
            css.append(f"/* oben {max(0.0, gap):.1f} */")
            gap = 0.0
        if not role or role in got:
            continue
        got[role] = True
        box = (min(ln["box"][0] for ln in p["lines"]), max(ln["box"][2] for ln in p["lines"]))
        before, behind = box[0] - left, right - box[1]
        align = ("left" if before < inner * 0.08 else "right" if behind < inner * 0.08 or before > inner * 0.45 else "center" if abs(before - behind) < inner * 0.08 else "left")
        full = [ln["box"][2] for q in texts for ln in q["lines"][:-1]] if role == "text" else []
        if len(full) >= 3 and sum(abs(x - max(full)) < 2 for x in full) >= 0.8 * len(full):
            align = "justify"
        bold = [_bold(ln["spans"]) for ln in p["lines"]]
        head = role == "empfaenger" and len(bold) > 1 and bold[0] and not any(bold[1:])
        torn = role == "text" and any(re.search(r"[a-zäöüß][-\u00ad]$", _said(a)) and re.match(r"[a-zäöüß]", _said(b)) for q in texts for a, b in zip(q["lines"], q["lines"][1:]))
        # Leerraum gibt es im Brief nur einmal: über dem Absatz
        css.append(f".{role} {{text-align: {align}; font-size: {size:.4g}pt; color: #{spans[0]['color']:06x}; font-weight: {'bold' if all(bold) else 'normal'}; "
                   f"line-height: {lead / size:.3f}; margin-top: {min(max(gap, 0.0), 90):.1f}pt; margin-bottom: 0pt{'; hyphens: auto' if torn else ''}}}")
        if head:
            css.append(".empfaenger {kopfzeile: fett}")
        if role == "erster" and (m := re.search(r"\S ?([|•·]) ?\S", "\n".join("".join(s["text"] for s in ln["spans"]) for ln in p["lines"]))):
            css.append(f".erster {{trenner: {m[1]} {len(p['lines'])}}}")
    return css
