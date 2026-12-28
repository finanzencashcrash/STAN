"""Dateien erzeugen: Markdown -> PDF, Word, PowerPoint, Excel, CSV oder Text. Rein lokal, ohne Zusatzprogramme."""

from __future__ import annotations

import csv
import html
import io
import logging
import re
import zipfile
from pathlib import Path

from ..util import printable

log = logging.getLogger("stan.make")

FORMATS = ["pdf", "docx", "pptx", "xlsx", "csv", "md", "txt"]
_VIA = "Als {0} anlegen, mit pc_write aus=D… auf den PC legen und dort mit pc_shell umwandeln (soffice --headless --convert-to {1})"
OTHER = {**{f: _VIA.format("docx", f) for f in ("doc", "odt", "rtf", "epub")}, **{f: _VIA.format("xlsx", f) for f in ("xls", "ods")},
         **{f: _VIA.format("pptx", f) for f in ("ppt", "odp")},
         **dict.fromkeys(("zip", "png", "jpg", "jpeg", "gif", "webp", "mp3", "mp4", "exe"), "Das geht nur mit einem Programm auf dem PC (pc_shell), oder nimm pdf. Diagramme zeichnet das Werkzeug diagramm")}
MIME = {"html": "text/html", "ics": "text/calendar", "json": "application/json", "pdf": "application/pdf", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "csv": "text/csv",
        "md": "text/markdown", "txt": "text/plain", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


_PIC = re.compile(r"\s*!\[([^\]]*)\]\(\s*(D\d+)[^)]*\)\s*")


class Pictures:
    """Bilder im Text: ![Titel](D12). load holt die Datei zu einer Kennung."""

    def __init__(self, load=None):
        self.load, self.seen = load, {}

    def get(self, ref: str) -> tuple[bytes, str, float, float]:
        """(Datei, Endung, Breite, Höhe in Punkt), höchstens so groß, dass sie auf eine Seite passt."""
        if ref not in self.seen:
            import pymupdf
            from .ocr import plain
            if self.load is None:
                raise ValueError(f"Das Bild {ref} gibt es hier nicht")
            data, mime = plain(self.load(ref))
            try:
                p = pymupdf.Pixmap(data)
                w, h = p.width / 2, p.height / 2
            except Exception as exc:
                raise ValueError(f"{ref} ist kein Bild, das sich einsetzen lässt") from exc
            small = min(1, 440 / w, 430 / h)
            self.seen[ref] = data, "jpg" if mime == "image/jpeg" else "png", w * small, h * small
        return self.seen[ref]


def mime_of(filename: str) -> str:
    return MIME.get(filename.rsplit(".", 1)[-1].lower(), "application/octet-stream")


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


# „27. Dezember 2026“ ist ein Datum, kein Listenpunkt
ITEM = r"^\s*([-*•]|\d+[.)](?!\s*(?:Jan|Feb|Mär|Apr|Mai|Jun|Jul|Aug|Sep|Okt|Nov|Dez)[a-zä]*\.?\s+\d{4}))\s+(.*)"


def blocks(text: str) -> list[tuple[str, object]]:
    """Kleiner Markdown-Umfang: Überschriften, Absätze, Listen, Tabellen. Zeilenumbrüche im Absatz bleiben (Briefe)."""
    out: list[tuple[str, object]] = []
    lines = (text or "").replace("\r\n", "\n").strip().split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or re.fullmatch(r"\s*([-*_]\s*){3,}", line) or line.strip().startswith("```"):
            i += 1
            continue
        if m := _PIC.fullmatch(line):
            out.append(("img", (m[1].strip(), m[2])))
            i += 1
            continue
        m = re.match(r"^(#{1,4})\s+(.*)", line)
        if m:
            out.append((f"h{len(m.group(1))}", m.group(2).strip()))
            i += 1
            continue
        if "|" in line and i + 1 < len(lines) and _SEP.match(lines[i + 1]):
            rows = [_cells(line)]
            i += 2
            while i < len(lines) and "|" in lines[i]:
                rows.append(_cells(lines[i]))
                i += 1
            out.append(("table", rows))
            continue
        m = re.match(ITEM, line)
        if m:
            kind = "ul" if m.group(1) in "-*•" else "ol"
            items = []
            while i < len(lines) and (n := re.match(ITEM, lines[i])):
                items.append(n.group(2).strip())
                i += 1
            out.append((kind, items))
            continue
        para = []
        while i < len(lines) and lines[i].strip() and not re.match(r"^(#{1,4}\s|\s*[-*•]\s)", lines[i]) and not _PIC.fullmatch(lines[i]):
            para.append(lines[i].strip())
            i += 1
        out.append(("p", "\n".join(para)))
    return out


# Fett und kursiv nur, wo die Zeichen etwas einfassen: „5 * 3 * 2“, „Preis*“ und „Unterschrift: ______“ sind gewöhnlicher Text
BOLD = re.compile(r"\*\*(?=[^\s*])(.+?)(?<=[^\s*])\*\*|(?<!\w)__(?=[^\s_])(.+?)(?<=[^\s_])__(?!\w)", re.S)
ITALIC = re.compile(r"(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])")


def bold_parts(s: str) -> list[str]:
    """Abwechselnd normaler und fetter Text."""
    return BOLD.sub(lambda m: f"\0{m[1] or m[2]}\0", s).split("\0")


def _inline(s: str) -> str:
    s = "".join(f"<b>{x}</b>" if n % 2 else x for n, x in enumerate(bold_parts(html.escape(s))))
    return ITALIC.sub(r"<i>\1</i>", s).replace("\n", "<br/>")


def _plain(s: str) -> str:
    """Ohne die Zeichen für fett und kursiv."""
    return ITALIC.sub(r"\1", "".join(bold_parts(s)))


def _whole_bold(s: str) -> bool:
    return bool(re.fullmatch(r"\s*(\*\*|__)((?!\1).)+\1\s*", s, re.S))


LETTER = ("@page {margin: 25mm 20mm 20mm 25mm}\nbody {font-family: sans-serif; font-size: 11pt; line-height: 1.3}\n.empfaenger, .datum {margin-top: 12pt}\n"
          ".betreff {margin-top: 16pt; margin-bottom: 12pt}\n.unterschrift {margin-top: 22pt}\n")


def as_letter(text: str, css: str) -> tuple[str, str, bool]:
    """Ein Brief bekommt den Satz eines Briefs: saubere Zeilen, Blocksatz, ohne eigene Vorgabe die übliche Einteilung. Alles andere bleibt, wie es ist."""
    from .letter import parts, tidy
    from .look import rules
    if not parts(text):
        return text, css, False
    text = tidy(text)
    given = rules(css)
    block = "" if any("text-align" in given.get(k, {}) for k in ("text", "p")) else "\n.text {text-align: justify}"
    return text, (css or LETTER) + block, True


def _head(val: str, look: dict) -> tuple[str, str]:
    """Der Block ganz oben, wie ihn die Vorlage hat: Name für sich, Anschrift in ebenso vielen Zeilen. Gibt (Block, Name) zurück."""
    lines, name = val.split("\n"), ""
    if "name" in look and len(lines) > 1:
        name, lines = lines[0], lines[1:]
    mark, _, count = look.get("erster", {}).get("trenner", "").partition(" ")
    while mark and len(lines) > int(count or 1):  # das kürzeste Paar zuerst: „Straße · Ort“, „Telefon · Mail“
        k = min(range(len(lines) - 1), key=lambda i: len(lines[i]) + len(lines[i + 1]))
        lines[k:k + 2] = [f"{lines[k].strip()} {mark} {lines[k + 1].strip()}"]
    return "\n".join(lines), name


def _set(items: list, look: dict) -> list[tuple[str, object, list[str]]]:
    """Absätze mit ihren Klassen, Kopf und Empfänger so eingeteilt wie in der Vorlage. Gilt für PDF und Word."""
    from .look import roles
    out = []
    names = iter(roles([(_plain(v), k[0] == "h" or _whole_bold(v)) for k, v in items if isinstance(v, str)]))
    for n, (kind, val) in enumerate(items, 1):
        if not isinstance(val, str):
            out.append((kind, val, []))
            continue
        role = next(names)
        if role == "erster" and kind == "p" and "name" not in [c for _, _, cs in out for c in cs]:
            val, name = _head(val, look)
            out += [("p", name, ["name"])] if name else []
        elif role == "erster" and kind == "p":
            val = _head(val, {k: v for k, v in look.items() if k != "name"})[0]
        elif role == "empfaenger" and "kopfzeile" in look.get(role, {}) and "\n" in val and "**" not in val:
            val = f"**{val.split(chr(10))[0].strip()}**\n" + val.split("\n", 1)[1]
        if role == "name" and "name" in look or role == "betreff":
            kind = "p" if look.get(role) else kind  # sonst setzte die Überschrift ihre eigene Größe
        out.append((kind, val, [f"b{n}"] + ([role] if role else [])))
    return out


def _tighter(look: dict, by: float) -> str:
    """Zeilen und Abstände etwas enger, die Schrift erst zuletzt und nie unter 10 Punkt."""
    def num(v: str | None, default: float) -> float:
        m = re.match(r"[\d.]+", v or "")
        return float(m[0]) if m else default
    body = look.get("body", {})
    out = [f"body {{line-height: {max(1.1, num(body.get('line-height'), 1.35) * (by + 0.03)):.2f}; font-size: {max(min(10.0, num(body.get('font-size'), 10.5)), num(body.get('font-size'), 10.5) * (1 if by > 0.93 else by + 0.06)):.1f}pt}}",
           f"p {{margin-bottom: {num(look.get('p', {}).get('margin-bottom'), 9) * by * by:.1f}pt}}"]
    out += [f".{k} {{" + (f"margin-top: {num(v['margin-top'], 0) * by * by:.1f}pt;" if v.get("margin-top") else "") + (f"line-height: {max(1.1, num(v['line-height'], 1.3) * by):.2f}" if v.get("line-height") else "") + "}"
            for k, v in look.items() if (v.get("margin-top") or v.get("line-height")) and k not in ("body", "name", "erster")]
    return "\n" + "\n".join(out)


def to_pdf(text: str, css: str = "", pics: Pictures | None = None) -> bytes:
    """PDF, dessen Text sich auch wieder auslesen lässt: Manche Schriften ziehen „fl“ und „fi“ zu einem Zeichen zusammen, und Bewerberportale lesen dann „p?ege“ statt „pflege“."""
    data = _pdf(text, css, pics)
    if _swallowed(data, text):
        apart = _pdf(text, css, pics, joined=False)
        return data if _swallowed(apart, text) else apart
    return data


def _swallowed(data: bytes, text: str) -> bool:
    import pymupdf
    there = "".join(p.get_text() for p in pymupdf.open("pdf", data))
    return "f" in text and (re.search("[\ufb00-\ufb06]", there) is not None or any(there.count(x) < _plain(text).count(x) for x in ("fl", "fi", "ff")))


def _pdf(text: str, css: str, pics: Pictures | None, joined: bool = True) -> bytes:
    import pymupdf
    from . import fonts
    from .look import page_margins, page_size, paper, rules
    body, store = [], pymupdf.Archive()
    text, css, letter = as_letter(text, css)
    look = rules(css)
    for kind, val, names in _set(blocks(text), look):
        cls = f' class="{" ".join(names)}"' if names else ""
        if kind[0] == "h":
            body.append(f"<{kind}{cls}>{_inline(val)}</{kind}>")
        elif kind == "p":
            body.append(f"<p{cls}>{_inline(val)}</p>")
        elif kind == "img":
            data, ext, wide, high = (pics or Pictures()).get(val[1])
            store.add(data, f"{val[1]}.{ext}")
            body.append(f'<p><img src="{val[1]}.{ext}" width="{wide:.0f}" height="{high:.0f}"/></p>' + (f"<p><i>{_inline(val[0])}</i></p>" if val[0] else ""))
        elif kind in ("ul", "ol"):
            body.append(f"<{kind}>" + "".join(f"<li>{_inline(x)}</li>" for x in val) + f"</{kind}>")
        else:
            rows = "".join("<tr>" + "".join(f"<td>{'<b>' if r == 0 else ''}{_inline(c)}{'</b>' if r == 0 else ''}</td>"
                                            for c in row) + "</tr>" for r, row in enumerate(val))
            body.append(f"<table>{rows}</table>")
    top, right, bottom, left = page_margins(css)
    ref, css_given = paper(css), css
    css = ("body {margin: 0; font-family: sans-serif; font-size: 10.5pt; line-height: 1.35;} p {margin: 0 0 9pt 0;} "
           "h1 {font-size: 16pt; margin: 0 0 10pt 0;} h2 {font-size: 13pt; margin: 10pt 0 6pt 0;} "
           "h3, h4 {font-size: 11pt; margin: 8pt 0 4pt 0;} li {margin-bottom: 3pt;} td {padding: 2pt 8pt 2pt 0;}\n" + re.sub(r"@page\s*\{[^}]*\}|\.\w+ \{(trenner|kopfzeile)[^}]*\}", "", css))
    if m := re.match(r"\"([^\"]+)\"", look.get("body", {}).get("font-family", "")):
        for (weight, style), file in fonts.files(m[1]).items():
            name = f"{weight}-{style}{file[-4:]}"
            store.add(Path(file).read_bytes(), name)
            css += f'\n@font-face {{font-family: "{m[1]}"; font-weight: {weight}; font-style: {style}; src: url("{name}")}}'
    page = pymupdf.Rect(0, 0, *page_size(css_given))
    html_ = "".join(body) or "<p></p>"
    if not joined:
        html_ = re.sub(r"(<[^>]*>)|f(?=[fijltbhk])", lambda m: m[1] or "f<span></span>", html_)
    lang = "en" if len(re.findall(r"\b(?:the|and|for|with)\b", text)) > len(re.findall(r"\b(?:der|die|und|mit)\b", text)) else "de"  # für die Silbentrennung

    def pages(extra: str) -> pymupdf.Document:
        story = pymupdf.Story(html=f'<html lang="{lang}"><body>{html_}</body></html>', user_css=css + extra, archive=store)
        buf = io.BytesIO()
        writer = pymupdf.DocumentWriter(buf)
        for _ in range(3000):
            dev = writer.begin_page(page)
            more, _ = story.place(page + (left, top, -right, -bottom))
            story.draw(dev)
            writer.end_page()
            if not more:
                break
        writer.close()
        return pymupdf.open("pdf", buf.getvalue())
    doc = pages("")
    if letter and len(doc) == 2:  # läuft ein Brief knapp über, rückt er zusammen, statt mit dem Gruß auf Seite zwei zu enden
        doc = next((d for by in (0.95, 0.9, 0.85) if len(d := pages(_tighter(look, by))) == 1), doc)
    if ref and pics and pics.load:
        from .look import backdrop
        try:
            data = pics.load(ref)
            if behind := backdrop(data, "Vorlage.pdf" if data[:4] == b"%PDF" else "Vorlage.docx"):
                doc[0].show_pdf_page(doc[0].rect, pymupdf.open("pdf", behind), 0, overlay=False)
        except Exception as exc:
            log.warning("Hintergrund aus %s nicht übernommen: %s", ref, exc)
    try:
        doc.subset_fonts()
    except Exception:
        pass
    return doc.tobytes(garbage=3, deflate=True)


def to_docx(text: str, css: str = "", pics: Pictures | None = None) -> bytes:
    from .look import UNITS, page_margins, rules
    text, css, _ = as_letter(text, css)
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

    look = rules(css)
    base = look.get("body", {})

    def points(v: str | None, default: float) -> float:
        m = re.match(r"([\d.]+)(pt|mm|cm|in|px)?$", v or "")
        return min(72.0, max(5.0, float(m.group(1)) * UNITS[m.group(2) or ""])) if m else default

    def points_of(v: str) -> float:
        m = re.match(r"([\d.]+)(pt|mm|cm|in|px)?$", v)
        return min(120.0, float(m[1]) * UNITS[m[2] or ""]) if m else 0.0

    def color(v: str | None) -> str:
        return f'<w:color w:val="{v[1:].upper()}"/>' if re.fullmatch(r"#[0-9a-fA-F]{6}", v or "") else ""

    size = points(base.get("font-size"), 11)
    family = (base.get("font-family") or "").split(",")[0].strip(" '\"")
    font = html.escape({"sans-serif": "Arial" if css else "Calibri", "serif": "Times New Roman", "monospace": "Courier New", "": "Calibri"}.get(family, family))
    # CSS zählt den Zeilenabstand in Schriftgrößen, Word in eigenen Zeilenhöhen (etwa 1,15 Schriftgrößen)
    space = max(0.8, float(base["line-height"]) / 1.15) if re.fullmatch(r"\d+(\.\d+)?", base.get("line-height", "")) else 1.1
    top, right, bottom, left = (round(x * 20) for x in (page_margins(css) if css else (65, 65, 65, 65)))

    def run(s: str, props: dict | None = None) -> str:
        out = []
        own = (color((props or {}).get("color")) + (f'<w:sz w:val="{round(points(props["font-size"], size) * 2)}"/>' if (props or {}).get("font-size") else ""))
        for n, part in enumerate(bold_parts(s)):
            for j, line in enumerate(_plain(part).split("\n")):
                br = "<w:br/>" if j else ""
                heavy = n % 2 or (props or {}).get("font-weight") == "bold"
                bold = f"<w:rPr>{'<w:b/>' if heavy else ''}{own}</w:rPr>" if heavy or own else ""
                if line or br:
                    out.append(f'<w:r>{bold}{br}<w:t xml:space="preserve">{html.escape(line)}</w:t></w:r>')
        return "".join(out)

    def par(s: str, style: str = "", props: dict | None = None) -> str:
        align = {"right": "right", "center": "center", "justify": "both"}.get((props or {}).get("text-align", ""))
        gap = "".join(f' w:{side}="{round(points_of(props[key]) * 20)}"' for key, side in (("margin-top", "before"), ("margin-bottom", "after")) if (props or {}).get(key))
        if re.fullmatch(r"\d+(\.\d+)?", (props or {}).get("line-height", "")):
            gap += f' w:line="{round(max(0.8, float(props["line-height"]) / 1.15) * 240)}" w:lineRule="auto"'
        head = (f'<w:pStyle w:val="{style}"/>' if style else "") + (f"<w:spacing{gap}/>" if gap else "") + (f'<w:jc w:val="{align}"/>' if align else "")
        return f"<w:p>{f'<w:pPr>{head}</w:pPr>' if head else ''}{run(s, props)}</w:p>"

    body, media = [], {}
    for no, (kind, val, names) in enumerate(_set(blocks(text), look), 1):
        props: dict = {}
        for c in (kind, *names) if isinstance(val, str) else ():
            props.update(look.get(c, {}))
        if kind[0] == "h":
            body.append(par(val, f"Heading{kind[1]}", props))
        elif kind == "p":
            body.append(par(val, "", props))
        elif kind == "img":
            data, ext, wide, high = (pics or Pictures()).get(val[1])
            media[f"{val[1]}.{ext}"] = data
            body.append(_word_picture(f"img{val[1]}", no, val[0], wide, high) + (par(f"*{val[0]}*") if val[0] else ""))
        elif kind in ("ul", "ol"):
            body += [par(f"{'•' if kind == 'ul' else f'{n}.'} {x}") for n, x in enumerate(val, 1)]
        else:
            edge = "".join(f'<w:{e} w:val="single" w:sz="4" w:color="999999"/>'
                           for e in ("top", "left", "bottom", "right", "insideH", "insideV"))
            body.append(f"<w:tbl><w:tblPr><w:tblBorders>{edge}</w:tblBorders></w:tblPr>" + "".join(
                "<w:tr>" + "".join(f"<w:tc>{par(f'**{c}**' if n == 0 and c else c)}</w:tc>" for c in row) + "</w:tr>"
                for n, row in enumerate(val)) + "</w:tbl><w:p/>")
    heads = "".join(f'<w:style w:type="paragraph" w:styleId="Heading{n}"><w:name w:val="heading {n}"/><w:pPr>'
                    f'<w:spacing w:before="200" w:after="80"/></w:pPr><w:rPr><w:b/><w:sz w:val="{sz}"/></w:rPr></w:style>'
                    for n, sz in ((1, 32), (2, 26), (3, 23), (4, 22)))
    styles = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles xmlns:w="{w}"><w:docDefaults><w:rPrDefault>'
              f'<w:rPr><w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:cs="{font}"/>{color(base.get("color"))}<w:sz w:val="{round(size * 2)}"/></w:rPr></w:rPrDefault>'
              f'<w:pPrDefault><w:pPr><w:spacing w:after="160" w:line="{round(space * 240)}" w:lineRule="auto"/></w:pPr></w:pPrDefault>'
              f'</w:docDefaults>{heads}</w:styles>')
    doc = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="{w}"><w:body>{"".join(body)}'
           '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
           f'<w:pgMar w:top="{top}" w:right="{right}" w:bottom="{bottom}" w:left="{left}" '
           'w:header="700" w:footer="700" w:gutter="0"/></w:sectPr></w:body></w:document>')
    ct = "application/vnd.openxmlformats-officedocument.wordprocessingml"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pk = "http://schemas.openxmlformats.org/package/2006"
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", f'<?xml version="1.0" encoding="UTF-8"?><Types xmlns="{pk}/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/><Default Extension="jpg" ContentType="image/jpeg"/>'
                   f'<Override PartName="/word/document.xml" ContentType="{ct}.document.main+xml"/>'
                   f'<Override PartName="/word/styles.xml" ContentType="{ct}.styles+xml"/></Types>')
        z.writestr("_rels/.rels", f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{pk}/relationships">'
                   f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/_rels/document.xml.rels", f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{pk}/relationships">'
                   f'<Relationship Id="rId1" Type="{rel}/styles" Target="styles.xml"/>'
                   + "".join(f'<Relationship Id="img{n.split(".")[0]}" Type="{rel}/image" Target="media/{n}"/>' for n in media) + '</Relationships>')
        for n, data in media.items():
            z.writestr(f"word/media/{n}", data)
        z.writestr("word/document.xml", doc)
        z.writestr("word/styles.xml", styles)
    return b.getvalue()


def _word_picture(rel: str, no: int, name: str, wide: float, high: float) -> str:
    d = "http://schemas.openxmlformats.org/drawingml/2006"
    size, name = f'cx="{round(wide * 12700)}" cy="{round(high * 12700)}"', html.escape(name or f"Bild {no}", quote=True)
    return (f'<w:p><w:r><w:drawing><wp:inline xmlns:wp="{d}/wordprocessingDrawing" distT="0" distB="0" distL="0" distR="0"><wp:extent {size}/><wp:docPr id="{no}" name="{name}" descr="{name}"/>'
            f'<a:graphic xmlns:a="{d}/main"><a:graphicData uri="{d}/picture"><pic:pic xmlns:pic="{d}/picture"><pic:nvPicPr><pic:cNvPr id="{no}" name="{name}"/><pic:cNvPicPr/></pic:nvPicPr>'
            f'<pic:blipFill><a:blip r:embed="{rel}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
            f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext {size}/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>')


def _tables(text: str) -> list[tuple[str, list[list[str]]]]:
    found, title = [], ""
    for kind, val in blocks(text):
        if kind[0] == "h":
            title = str(val)
        elif kind == "table":
            found.append((title, val))
            title = ""
    if not found:  # auch reines CSV annehmen
        first = (text or "").strip().split("\n")[0]
        delim = ";" if first.count(";") >= first.count(",") and ";" in first else ","
        rows = [r for r in csv.reader(io.StringIO((text or "").strip()), delimiter=delim) if r]
        if rows and max(len(r) for r in rows) > 1:
            found = [("", rows)]
    found = [(title, rows) for title, rows in found if any(c.strip() for r in rows for c in r)]
    if not found:
        raise ValueError("Für eine Tabelle braucht content eine Markdown-Tabelle (| A | B |) oder CSV")
    return found


def beside_tables(text: str, fmt: str) -> str:
    """Was beim Umwandeln in eine Tabelle wegfällt: Text neben den Tabellen, bei csv auch jede weitere Tabelle."""
    bl = blocks(text)
    if not any(k == "table" for k, _ in bl):
        return ""
    seen, out = 0, []
    for kind, val in bl:
        seen += kind == "table"
        if kind == "table" and fmt == "csv" and seen > 1:
            out.append(f"Tabelle {seen}")
        elif kind != "table" and kind[0] != "h" and str(val).strip():
            out.append(" ".join(str(val).split()))
    return " / ".join(out)


def _value(s: str):
    from .parsers import _parse_number
    s = _plain(str(s)).strip()
    if s.startswith("="):
        return s
    v = _parse_number(s) if re.fullmatch(r"-?[\d.,\s]+", s) and not re.match(r"0\d", s) else s
    return v if v is not None else ""


def to_xlsx(text: str) -> bytes:
    import openpyxl
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for n, (title, rows) in enumerate(_tables(text), 1):
        ws = wb.create_sheet((re.sub(r"[\[\]:*?/\\]", " ", title).strip() or f"Tabelle {n}")[:31])
        for r in rows:
            ws.append([_value(c) for c in r])
        for c in ws[1]:
            c.font = Font(bold=True)
        ws.freeze_panes = "A2"
        for j in range(1, max(len(r) for r in rows) + 1):
            width = max((len(str(r[j - 1])) for r in rows if len(r) >= j), default=8)
            ws.column_dimensions[get_column_letter(j)].width = min(60, max(9, width + 2))
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def to_csv(text: str) -> bytes:
    b = io.StringIO()
    csv.writer(b, delimiter=";").writerows([[_plain(c) for c in r] for r in _tables(text)[0][1]])
    return b.getvalue().encode("utf-8-sig")


def make(fmt: str, text: str, css: str = "", load=None) -> bytes:
    """css: Aussehen für PDF und Word (look.py). load: holt zu einer Kennung (D12) die Bilddatei."""
    if fmt in OTHER:
        raise ValueError(f"{fmt} lässt sich nicht direkt schreiben. " + OTHER[fmt])
    text = printable(text)
    if fmt not in FORMATS:  # html, ics, json, svg, py …: der Inhalt ist die Datei
        m = re.fullmatch(r"\s*```[\w+-]*\n(.*?)\n?```\s*", text, re.S)
        return ((m[1] if m else text).strip("\n") + "\n").encode()
    if not text.strip():
        raise ValueError("Es gibt keinen Inhalt, den die Datei haben könnte")
    if fmt in ("md", "txt"):
        return ((text if fmt == "md" else _plain(re.sub(r"(?m)^#{1,4}\s+", "", text))).strip() + "\n").encode()
    if fmt in ("pdf", "docx"):
        return (to_pdf if fmt == "pdf" else to_docx)(text, css, Pictures(load))
    if fmt == "pptx":
        from .slides import to_pptx
        return to_pptx(text, Pictures(load))
    return {"xlsx": to_xlsx, "csv": to_csv}[fmt](text)
