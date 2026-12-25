"""Dateien erzeugen: Markdown -> PDF, Word, Excel, CSV oder Text. Rein lokal, ohne Zusatzprogramme."""

from __future__ import annotations

import csv
import html
import io
import re
import zipfile

FORMATS = ["pdf", "docx", "xlsx", "csv", "md", "txt"]
_VIA = "Als {0} anlegen, mit pc_write aus=D… auf den PC legen und dort mit pc_shell umwandeln (soffice --headless --convert-to {1})"
OTHER = {**{f: _VIA.format("docx", f) for f in ("doc", "odt", "rtf", "epub")}, **{f: _VIA.format("xlsx", f) for f in ("xls", "ods")},
         **dict.fromkeys(("pptx", "ppt", "odp", "zip", "png", "jpg", "jpeg", "gif", "webp", "mp3", "mp4", "exe"), "Das geht nur mit einem Programm auf dem PC (pc_shell), oder nimm pdf")}
MIME = {"html": "text/html", "ics": "text/calendar", "json": "application/json", "pdf": "application/pdf", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "csv": "text/csv",
        "md": "text/markdown", "txt": "text/plain", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def mime_of(filename: str) -> str:
    return MIME.get(filename.rsplit(".", 1)[-1].lower(), "application/octet-stream")


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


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
        m = re.match(r"^\s*([-*•]|\d+[.)])\s+(.*)", line)
        if m:
            kind = "ul" if m.group(1) in "-*•" else "ol"
            items = []
            while i < len(lines) and (n := re.match(r"^\s*([-*•]|\d+[.)])\s+(.*)", lines[i])):
                items.append(n.group(2).strip())
                i += 1
            out.append((kind, items))
            continue
        para = []
        while i < len(lines) and lines[i].strip() and not re.match(r"^(#{1,4}\s|\s*[-*•]\s)", lines[i]):
            para.append(lines[i].strip())
            i += 1
        out.append(("p", "\n".join(para)))
    return out


def _inline(s: str) -> str:
    s = html.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: f"<b>{m.group(1) or m.group(2)}</b>", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", s)
    return s.replace("\n", "<br/>")


def _plain(s: str) -> str:
    return re.sub(r"\*\*|__|(?<!\w)\*|\*(?!\w)", "", s)


def _whole_bold(s: str) -> bool:
    return bool(re.fullmatch(r"\s*(\*\*|__)((?!\1).)+\1\s*", s, re.S))


def to_pdf(text: str, css: str = "") -> bytes:
    import pymupdf
    from .look import classes, page_margins
    body = []
    for n, (kind, val) in enumerate(blocks(text), 1):
        cls = f' class="{" ".join(classes(n, _plain(val), kind[0] == "h" or _whole_bold(val)))}"' if isinstance(val, str) else ""
        if kind[0] == "h":
            body.append(f"<{kind}{cls}>{_inline(val)}</{kind}>")
        elif kind == "p":
            body.append(f"<p{cls}>{_inline(val)}</p>")
        elif kind in ("ul", "ol"):
            body.append(f"<{kind}>" + "".join(f"<li>{_inline(x)}</li>" for x in val) + f"</{kind}>")
        else:
            rows = "".join("<tr>" + "".join(f"<td>{'<b>' if r == 0 else ''}{_inline(c)}{'</b>' if r == 0 else ''}</td>"
                                            for c in row) + "</tr>" for r, row in enumerate(val))
            body.append(f"<table>{rows}</table>")
    top, right, bottom, left = page_margins(css)
    css = ("body {margin: 0; font-family: sans-serif; font-size: 10.5pt; line-height: 1.35;} p {margin: 0 0 9pt 0;} "
           "h1 {font-size: 16pt; margin: 0 0 10pt 0;} h2 {font-size: 13pt; margin: 10pt 0 6pt 0;} "
           "h3, h4 {font-size: 11pt; margin: 8pt 0 4pt 0;} li {margin-bottom: 3pt;} td {padding: 2pt 8pt 2pt 0;}\n" + re.sub(r"@page\s*\{[^}]*\}", "", css))
    story = pymupdf.Story(html="".join(body) or "<p></p>", user_css=css)
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    page = pymupdf.paper_rect("a4")
    where = page + (left, top, -right, -bottom)
    more = 1
    for _ in range(3000):
        dev = writer.begin_page(page)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
        if not more:
            break
    writer.close()
    doc = pymupdf.open("pdf", buf.getvalue())
    try:
        doc.subset_fonts()
    except Exception:
        pass
    return doc.tobytes(garbage=3, deflate=True)


def to_docx(text: str, css: str = "") -> bytes:
    from .look import UNITS, classes, page_margins, rules
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

    look = rules(css)
    base = look.get("body", {})

    def points(v: str | None, default: float) -> float:
        m = re.match(r"([\d.]+)(pt|mm|cm|in|px)?$", v or "")
        return min(72.0, max(5.0, float(m.group(1)) * UNITS[m.group(2) or ""])) if m else default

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
        for n, part in enumerate(re.split(r"\*\*(.+?)\*\*", s)):
            for j, line in enumerate(_plain(part).split("\n")):
                br = "<w:br/>" if j else ""
                heavy = n % 2 or (props or {}).get("font-weight") == "bold"
                bold = f"<w:rPr>{'<w:b/>' if heavy else ''}{own}</w:rPr>" if heavy or own else ""
                if line or br:
                    out.append(f'<w:r>{bold}{br}<w:t xml:space="preserve">{html.escape(line)}</w:t></w:r>')
        return "".join(out)

    def par(s: str, style: str = "", props: dict | None = None) -> str:
        align = {"right": "right", "center": "center", "justify": "both"}.get((props or {}).get("text-align", ""))
        head = (f'<w:pStyle w:val="{style}"/>' if style else "") + (f'<w:jc w:val="{align}"/>' if align else "")
        return f"<w:p>{f'<w:pPr>{head}</w:pPr>' if head else ''}{run(s, props)}</w:p>"

    body = []
    for no, (kind, val) in enumerate(blocks(text), 1):
        props: dict = {}
        if isinstance(val, str):
            for c in (kind, *classes(no, _plain(val), kind[0] == "h" or _whole_bold(val))):
                props.update(look.get(c, {}))
        if kind[0] == "h":
            body.append(par(val, f"Heading{kind[1]}", props))
        elif kind == "p":
            body.append(par(val, "", props))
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
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   f'<Override PartName="/word/document.xml" ContentType="{ct}.document.main+xml"/>'
                   f'<Override PartName="/word/styles.xml" ContentType="{ct}.styles+xml"/></Types>')
        z.writestr("_rels/.rels", f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{pk}/relationships">'
                   f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/_rels/document.xml.rels", f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{pk}/relationships">'
                   f'<Relationship Id="rId1" Type="{rel}/styles" Target="styles.xml"/></Relationships>')
        z.writestr("word/document.xml", doc)
        z.writestr("word/styles.xml", styles)
    return b.getvalue()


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


def make(fmt: str, text: str, css: str = "") -> bytes:
    """css: Aussehen für PDF und Word (look.py)."""
    if fmt in OTHER:
        raise ValueError(f"{fmt} lässt sich nicht direkt schreiben. " + OTHER[fmt])
    if fmt not in FORMATS:  # html, ics, json, svg, py …: der Inhalt ist die Datei
        m = re.fullmatch(r"\s*```[\w+-]*\n(.*?)\n?```\s*", text, re.S)
        return ((m[1] if m else text).strip("\n") + "\n").encode()
    if fmt in ("md", "txt"):
        return ((text if fmt == "md" else _plain(re.sub(r"(?m)^#{1,4}\s+", "", text))).strip() + "\n").encode()
    if fmt in ("pdf", "docx"):
        return (to_pdf if fmt == "pdf" else to_docx)(text, css)
    return {"xlsx": to_xlsx, "csv": to_csv}[fmt](text)
