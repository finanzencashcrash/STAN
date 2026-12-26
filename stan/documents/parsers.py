"""Lokale Parser ohne Netzwerk, ohne Makro-/Codeausführung (Blueprint §11.2).

Jeder Parser liefert Segmente mit echtem Quellenanker (Seite, Abschnitt, Sheet/Zelle, Audiozeit)
und – für Tabellen – strukturierte Tabellen, die als SQL-Tabellen gespeichert werden.
Keine erfundenen Seitenzahlen: Formate ohne Seiten bekommen Abschnitts-/Absatzanker.
"""

from __future__ import annotations

import csv
import datetime as _dt
import html
import io
import logging
import re
import struct
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree as ET

from . import ocr, office

log = logging.getLogger("stan.documents")
MAX_PDF_PAGES = 2000
MAX_SHEET_ROWS = 200_000
MAX_ZIP_EXPANSION = 300 * 1024 * 1024


class ParseError(Exception):
    pass


@dataclass
class Segment:
    locator: str
    text: str
    heading: str = ""


@dataclass
class Table:
    name: str            # z. B. "Noten" (Sheetname) oder Dateiname
    columns: list[str]
    rows: list[list]
    origin: str          # z. B. "sheet:Noten!A1:F25"
    header_row: int = 1
    formulas: dict[str, str] = field(default_factory=dict)  # Zelle -> Formel


@dataclass
class Parsed:
    kind: str
    parser_name: str
    parser_version: str
    segments: list[Segment] = field(default_factory=list)
    tables: list[Table] = field(default_factory=list)
    title_hint: str | None = None
    warnings: list[str] = field(default_factory=list)
    needs_review: bool = False


# ---------------- Typerkennung über Inhalt ----------------
BY_NAME = {".eml": "mail", ".ics": "calendar", ".vcf": "contacts"}


def sniff_kind(data: bytes, filename: str) -> str:
    ext = Path(filename).suffix.lower()
    head = data[:16]
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except (zipfile.BadZipFile, ValueError, NotImplementedError, struct.error):  # beschädigt: parse holt heraus, was geht
            names = [m[1].decode("latin-1") for m in re.finditer(rb"PK\x03\x04.{26}([\w\[][ -~]{0,200})", data, re.S)]
        for folder, kind in (("xl/", "xlsx"), ("word/", "docx"), ("ppt/", "pptx")):
            if any(n.startswith(folder) for n in names):
                return kind
        return "office" if ext in office.TARGET else "epub" if ext == ".epub" or any(n.startswith("META-INF/container.xml") for n in names) else "archive"
    if head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "office" if office.old_kind(data) else "ole"
    if head.startswith(b"{\\rtf"):
        return "office"
    if head.startswith(b"\x89PNG") or head[:3] == b"\xff\xd8\xff" or head[:4] in (b"II*\x00", b"MM\x00*") \
            or head[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image"
    if head[:2] == b"\x1f\x8b" or data[257:262] == b"ustar":
        return "archive"
    if head[:4] in (b"OggS", b"fLaC", b"RIFF", b"\x1aE\xdf\xa3") or head[:3] == b"ID3" or head[4:8] == b"ftyp" \
            or ext in (".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aac"):
        return "audio"
    if ext in (".csv", ".tsv"):
        return "csv"
    if ext in (".html", ".htm"):
        return "html"
    if ext in BY_NAME or head.startswith((b"BEGIN:VCALENDAR", b"BEGIN:VCARD")):
        return BY_NAME.get(ext) or ("calendar" if head.startswith(b"BEGIN:VCAL") else "contacts")
    try:
        data[:65536].decode("utf-8")
        return "text"
    except UnicodeDecodeError:
        try:
            data[:65536].decode("cp1252")
            return "csv" if ext in (".csv", ".tsv") else "text"
        except UnicodeDecodeError:
            return "binary"


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


# ---------------- Text / Markdown / HTML ----------------
def _split_markdown(text: str) -> list[Segment]:
    segs: list[Segment] = []
    heading = ""
    buf: list[str] = []
    n = 0

    def flush():
        nonlocal n
        body = "\n".join(buf).strip()
        if body:
            n += 1
            segs.append(Segment(f"section:{heading or 'Anfang'}#{n}", body, heading))
        buf.clear()

    for line in text.splitlines():
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            flush()
            heading = m.group(2).strip()
            continue
        buf.append(line)
        size = sum(len(x) for x in buf)
        if (size > 2400 and not line.strip()) or size > 4000:  # auch Texte ohne Leerzeilen teilen
            flush()
    flush()
    return segs


def parse_text(data: bytes, filename: str) -> Parsed:
    text = _decode(data)
    p = Parsed("text", "stan-text", "1", _split_markdown(text))
    m = re.search(r"^#\s+(.+)$", text, re.M)
    p.title_hint = m.group(1).strip() if m else None
    return p


def parse_html(data: bytes, filename: str) -> Parsed:
    raw = _decode(data)
    raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    title = re.search(r"(?is)<title>(.*?)</title>", raw)
    for lvl in range(1, 7):
        raw = re.sub(rf"(?is)<h{lvl}[^>]*>(.*?)</h{lvl}>", lambda m: f"\n{'#' * lvl} {m.group(1)}\n", raw)
    raw = re.sub(r"(?is)<(br|/p|/div|/li|/tr)[^>]*>", "\n", raw)
    text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", raw))
    text = re.sub(r"[ \t]+", " ", text)
    p = Parsed("html", "stan-html", "1", _split_markdown(text))
    p.title_hint = html.unescape(title.group(1)).strip() if title else None
    return p


# ---------------- PDF ----------------
def parse_pdf(data: bytes, filename: str) -> Parsed:
    import pymupdf

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise ParseError(f"PDF nicht lesbar: {exc}") from exc
    if doc.needs_pass:
        raise ParseError("PDF ist passwortgeschützt")
    if doc.page_count > MAX_PDF_PAGES:
        raise ParseError(f"PDF hat {doc.page_count} Seiten (Limit {MAX_PDF_PAGES})")
    p = Parsed("pdf", "pymupdf", pymupdf.VersionBind)
    empty_pages = 0
    for i, page in enumerate(doc, start=1):
        text = page.get_text("text").strip()
        if len(text) < 20 or _is_scan(page, text):
            seen = _ocr_page(page)
            if len(text) < 20 or seen and len(seen) > len(text):
                empty_pages += 1
            if seen and len(seen) > len(text):
                p.segments.append(Segment(f"page:{i}", seen, "OCR"))
                p.needs_review = True
                continue
            if len(text) < 20:
                continue
        p.tables += _page_tables(page, i)
        p.segments.append(Segment(f"page:{i}", text))
    p.title_hint = ((doc.metadata or {}).get("title") or "").strip() or None
    if empty_pages and empty_pages == doc.page_count and not p.segments:
        p.warnings.append("Scan-PDF ohne Textlayer und ohne verfügbare OCR")
        p.needs_review = True
    elif empty_pages:
        p.warnings.append(f"{empty_pages} Seite(n) ohne Textlayer")
    return p


def _page_tables(page, no: int) -> list[Table]:
    """Tabellen einer Seite, zusätzlich zum Text. Neuere Fassungen von PyMuPDF sehen dafür jede Seite mit einem eigenen Modell an, das dauert auf der CPU
    Sekunden je Seite. Deshalb nur, wo überhaupt etwas nach Tabelle aussieht: Bei einem Buch sind das wenige Seiten."""
    if not _looks_tabular(page):
        return []
    try:
        found = [t.extract() for t in page.find_tables().tables]
    except Exception as exc:
        log.info("Tabellen auf Seite %d nicht gelesen: %s", no, exc)
        return []
    return [Table(f"Seite {no} Tabelle {k}", [str(c or f"spalte_{j}") for j, c in enumerate(rows[0], 1)], rows[1:], f"page:{no}/table:{k}")
            for k, rows in enumerate(found, 1) if rows and len(rows) > 1]


def _looks_tabular(page) -> bool:
    """Gezogene Linien, oder zwei Zeilen dicht beieinander, in denen kurze Angaben mit deutlichem Abstand nebeneinander stehen."""
    lines: dict[int, list] = {}
    for x0, y0, x1, y1, word, *_ in page.get_text("words"):
        lines.setdefault(round((y0 + y1) / 6), []).append((x0, x1, y1 - y0, word))
    last = None
    for n, key in enumerate(sorted(lines)):
        row, parts = sorted(lines[key]), [[]]
        for a, b in zip([None, *row], row):
            if a and b[0] - a[1] > max(a[2], b[2]) * 0.9:
                parts.append([])
            parts[-1].append(b[3])
        cells = [" ".join(x) for x in parts]
        if len(cells) == 2 and re.fullmatch(r"\W*\w{0,3}[.)]?|\W+", cells[0]):  # Aufzählung, keine Tabelle
            continue
        if len(cells) > 2 or len(cells) == 2 and min(map(len, cells)) <= 30:
            if last is not None and n - last <= 2:
                return True
            last = n
    drawn = 0
    for d in page.get_cdrawings():
        drawn += sum(item[0] in ("l", "re") for item in d["items"])
        if drawn >= 4:
            return True
    return False


def _is_scan(page, text: str) -> bool:
    """Seitengroßes Bild mit nur einer Kopf-/Fußzeile als Text: der eigentliche Inhalt steckt im Bild."""
    if len(text) > 200:
        return False
    try:
        area = abs(page.rect.width * page.rect.height) or 1
        return any((b["bbox"][2] - b["bbox"][0]) * (b["bbox"][3] - b["bbox"][1]) > 0.5 * area for b in page.get_image_info())
    except Exception:
        return False


def _ocr_page(page) -> str | None:
    if not ocr.engine():
        return None
    try:
        from PIL import Image
        pix = page.get_pixmap(dpi=250)
        return ocr.read(Image.open(io.BytesIO(pix.tobytes("png")))) or None
    except Exception:
        return None


# ---------------- DOCX / PPTX (ohne Zusatzpakete, ohne Makros) ----------------
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def _safe_zip(data: bytes) -> zipfile.ZipFile:
    z = zipfile.ZipFile(io.BytesIO(data))
    total = sum(i.file_size for i in z.infolist())
    if total > MAX_ZIP_EXPANSION:
        raise ParseError("Archiv expandiert zu stark (Zip-Bomb-Schutz)")
    for i in z.infolist():
        if i.filename.startswith("/") or ".." in i.filename.split("/"):
            raise ParseError("Archiv enthält unzulässige Pfade")
    return z


def parse_docx(data: bytes, filename: str) -> Parsed:
    z = _safe_zip(data)
    root = ET.fromstring(z.read("word/document.xml"))
    md_lines: list[str] = []
    p = Parsed("docx", "stan-docx", "1")
    t_count = 0
    body = root.find(f"{W}body")

    def para(node) -> str:
        """Text eines Absatzes mit Zeilenumbrüchen und Tabulatoren."""
        return "".join("\n" if t.tag in (f"{W}br", f"{W}cr") else "\t" if t.tag == f"{W}tab" and not t.attrib else (t.text or "")
                       for t in node.iter() if t.tag in (f"{W}t", f"{W}br", f"{W}cr", f"{W}tab")).strip()

    def flat(nodes):  # Inhaltssteuerelemente (Vorlagen) auspacken
        for n in nodes:
            if n.tag == f"{W}sdt":
                inner = n.find(f"{W}sdtContent")
                yield from flat(inner if inner is not None else [])
            else:
                yield n

    for el in flat(body if body is not None else []):
        if el.tag == f"{W}p":
            style = el.find(f"{W}pPr/{W}pStyle")
            sval = style.get(f"{W}val", "") if style is not None else ""
            text = para(el)
            if not text:
                md_lines.append("")
                continue
            m = re.match(r"(?i)(heading|überschrift|title)\s*(\d?)", sval)
            if m:
                lvl = int(m.group(2) or 1)
                md_lines.append(f"{'#' * min(lvl, 6)} {text}")
                if p.title_hint is None:
                    p.title_hint = text
            else:
                md_lines.append(text)
        elif el.tag == f"{W}tbl":
            t_count += 1
            rows = []
            for tr in el.iter(f"{W}tr"):
                rows.append(["\n".join(x for x in (para(q) for q in tc.iter(f"{W}p")) if x) for tc in tr.findall(f"{W}tc")])
            if len(rows) > 1:
                p.tables.append(Table(f"Tabelle {t_count}", rows[0], rows[1:], f"table:{t_count}"))
            # Inhalt auch als Text: Lebensläufe und Briefe sind oft mit Tabellen gesetzt
            for r in rows[:300]:
                line = " | ".join(c.replace("\n", "; ") for c in r if c)
                if line:
                    md_lines.append(line)
            if len(rows) > 300:
                md_lines.append(f"(… und {len(rows) - 300} weitere Zeilen, vollständig in Tabelle {t_count})")
            md_lines.append("")
    for n in sorted(x for x in z.namelist() if re.match(r"word/header\d*\.xml$", x))[:3]:  # Kontaktdaten im Briefkopf
        head = [t for t in (para(q) for q in ET.fromstring(z.read(n)).iter(f"{W}p")) if t]
        if head:
            md_lines[:0] = [*dict.fromkeys(head), ""]
    p.segments = _split_markdown("\n".join(md_lines))
    return p


def parse_pptx(data: bytes, filename: str) -> Parsed:
    z = _safe_zip(data)
    slides = sorted([n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)],
                    key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
    p = Parsed("pptx", "stan-pptx", "1")
    for n in slides:
        num = int(re.search(r"slide(\d+)", n).group(1))
        root = ET.fromstring(z.read(n))
        paras = []
        for para in root.iter(f"{A}p"):
            t = "".join(x.text or "" for x in para.iter(f"{A}t")).strip()
            if t:
                paras.append(t)
        rels = f"ppt/slides/_rels/slide{num}.xml.rels"
        if rels in z.namelist() and (m := re.search(rb"notesSlides/(notesSlide\d+\.xml)", z.read(rels))) and (note := f"ppt/notesSlides/{m[1].decode()}") in z.namelist():
            said = [t for para in ET.fromstring(z.read(note)).iter(f"{A}p") if len(t := "".join(x.text or "" for x in para.iter(f"{A}t")).strip()) > 3]
            if said:
                paras.append("Sprechernotiz: " + "\n".join(said))
        if paras:
            p.segments.append(Segment(f"slide:{num}", "\n".join(paras), paras[0][:80]))
            if p.title_hint is None:
                p.title_hint = paras[0][:120]
    return p


# ---------------- XLSX / CSV ----------------
def _cell_value(v):
    if isinstance(v, (_dt.datetime, _dt.date, _dt.time)):
        return v.isoformat()
    return v


def _detect_header(rows: list[list]) -> int:
    """Index der Kopfzeile: erste Zeile mit >=2 nichtleeren Textzellen innerhalb der ersten 15 Zeilen."""
    for i, r in enumerate(rows[:15]):
        texts = [c for c in r if isinstance(c, str) and c.strip()]
        filled = [c for c in r if c not in (None, "")]
        if len(texts) >= 2 and len(texts) >= 0.6 * len(filled):
            return i
    return 0


def parse_xlsx(data: bytes, filename: str) -> Parsed:
    import openpyxl
    from openpyxl.utils import get_column_letter

    _safe_zip(data)
    try:
        wb_v = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        wb_f = openpyxl.load_workbook(io.BytesIO(data), data_only=False, read_only=True)
    except Exception as exc:
        raise ParseError(f"Excel nicht lesbar: {exc}") from exc
    p = Parsed("xlsx", "openpyxl", openpyxl.__version__)
    try:  # von einem Programm geschrieben, nie in Excel geöffnet: Formeln ohne Ergebnis. Dann hier rechnen statt leere Spalten zeigen
        from .ooxml import formula_cells, recalc
        if formula_cells(data, empty_only=True):
            wb_v = openpyxl.load_workbook(io.BytesIO(recalc(data)[0]), data_only=True, read_only=True)
    except Exception as exc:
        p.warnings.append(f"Ergebnisse einiger Formeln fehlen in der Datei: {exc}")
    for ws in wb_v.worksheets:
        rows = []
        for i, r in enumerate(ws.iter_rows(values_only=True)):
            if i >= MAX_SHEET_ROWS:
                p.warnings.append(f"Blatt {ws.title}: auf {MAX_SHEET_ROWS} Zeilen gekürzt")
                break
            rows.append([_cell_value(v) for v in r])
        while rows and all(v in (None, "") for v in rows[-1]):
            rows.pop()
        if not rows:
            continue
        h = _detect_header(rows)
        header = rows[h]
        width = max(len(r) for r in rows)
        cols = [str(header[j]).strip() if j < len(header) and header[j] not in (None, "") else f"spalte_{get_column_letter(j+1)}"
                for j in range(width)]
        body = [r + [None] * (width - len(r)) for r in rows[h + 1:] if any(v not in (None, "") for v in r)]
        formulas: dict[str, str] = {}
        ws_f = wb_f[ws.title]
        for i, r in enumerate(ws_f.iter_rows(values_only=True)):
            if i >= MAX_SHEET_ROWS:
                break
            for j, v in enumerate(r):
                if isinstance(v, str) and v.startswith("="):
                    formulas[f"{get_column_letter(j+1)}{i+1}"] = v
        origin = f"sheet:{ws.title}!A{h+1}:{get_column_letter(width)}{len(rows)}"
        p.tables.append(Table(ws.title, cols, body, origin, header_row=h + 1, formulas=formulas))
        if h > 0:
            pre = " | ".join(str(v) for r in rows[:h] for v in r if v not in (None, ""))
            if pre:
                p.segments.append(Segment(f"sheet:{ws.title}!A1", pre, ws.title))
    if any(t.formulas for t in p.tables):
        p.warnings.append("Formeln vorhanden: Werte stammen aus dem Excel-Cache und können veraltet sein")
    return p


def _parse_number(s: str):
    t = s.strip().replace("\u00a0", "").replace(" ", "")
    if not t:
        return None
    if re.fullmatch(r"-?\d{1,3}(\.\d{3})+(,\d+)?", t) or re.fullmatch(r"-?\d+,\d+", t):
        t = t.replace(".", "").replace(",", ".")
    try:
        d = Decimal(t)
        return int(d) if d == d.to_integral_value() and "." not in t else float(d)
    except InvalidOperation:
        return s


def parse_csv(data: bytes, filename: str) -> Parsed:
    text = _decode(data)
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=";,\t|")
    except csv.Error:
        class dialect(csv.excel):  # noqa: N801 – lokale Variante, globales csv.excel bleibt unverändert
            delimiter = ";" if text.count(";") > text.count(",") else ","
    csv.field_size_limit(10**9)
    rows = list(csv.reader(io.StringIO(text.replace("\r\n", "\n").replace("\r", "\n")), dialect))
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        raise ParseError("leere CSV")
    width = max(len(r) for r in rows)
    header = [c.strip() or f"spalte_{j+1}" for j, c in enumerate(rows[0] + [""] * (width - len(rows[0])))]
    body = [[_parse_number(c) for c in r + [""] * (width - len(r))] for r in rows[1:MAX_SHEET_ROWS]]
    p = Parsed("csv", "stan-csv", "1")
    p.tables.append(Table(Path(filename).stem, header, body, f"csv:A1:{len(rows)}"))
    return p


# ---------------- Bild / Audio ----------------
def parse_image(data: bytes, filename: str) -> Parsed:
    p = Parsed("image", "tesseract", "n/a", needs_review=True)
    if not ocr.engine():
        p.warnings.append("Keine OCR installiert (deploy/ocr.sh ausführen)")
        return p
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.load()
        if img.width * img.height > 80_000_000:
            raise ParseError("Bild zu groß")
        text = ocr.read(img)
        if text:
            p.segments.append(Segment("image:ocr", text, "OCR"))
        p.warnings.append("OCR-Text: Zahlen vor Verwendung prüfen" if text else "Auf dem Bild steht kein Text")
        p.needs_review = False  # ein Foto ohne Schrift ist in Ordnung
    except ParseError:
        raise
    except Exception as exc:
        p.warnings.append(f"OCR fehlgeschlagen: {exc}")
    return p


WHISPER_MODEL = "small"  # die App setzt hier voice.whisper_model ein


def parse_audio(data: bytes, filename: str, tmp_dir: Path | None = None) -> Parsed:
    p = Parsed("audio", "faster-whisper", "n/a")
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        p.warnings.append("Keine lokale Transkription installiert (pip install stan[stt])")
        p.needs_review = True
        return p
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=Path(filename).suffix or ".audio", dir=tmp_dir) as fh:
        fh.write(data)
        fh.flush()
        model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        segments, info = model.transcribe(fh.name, vad_filter=True)
        for s in segments:
            mm, ss = divmod(int(s.start), 60)
            p.segments.append(Segment(f"time:{mm:02d}:{ss:02d}", s.text.strip()))
        p.parser_version = f"{WHISPER_MODEL}/{info.language}"
    return p


PARSERS = {
    "text": parse_text, "html": parse_html, "pdf": parse_pdf, "docx": parse_docx, "pptx": parse_pptx,
    "xlsx": parse_xlsx, "csv": parse_csv, "image": parse_image, "audio": parse_audio,
}


def parse(data: bytes, filename: str, kind: str | None = None) -> Parsed:
    kind = kind or sniff_kind(data, filename)
    if kind == "office":
        ext = ".rtf" if data[:5] == b"{\\rtf" else office.old_kind(data) or Path(filename).suffix.lower()
        try:
            data, to = office.convert(data, ext)
        except OSError as exc:
            raise ParseError(f"{ext} ließ sich nicht öffnen: {exc}. Als .docx, .xlsx oder PDF geht es") from exc
        p = parse(data, f"{Path(filename).stem}.{to}", to)
        p.warnings.append(f"aus {ext} umgewandelt")
        return p
    if kind == "ole":
        raise ParseError("Format nicht unterstützt oder Datei beschädigt: keine Word-, Excel- oder PowerPoint-Datei darin")
    from .more import MORE
    fn = PARSERS.get(kind) or MORE.get(kind)
    if not fn:
        raise ParseError(f"Format nicht unterstützt: {kind}")
    try:
        return fn(data, filename)
    except ParseError as exc:
        why = exc
    except Exception as exc:  # Die Bibliotheken werfen bei kaputten Dateien alles Mögliche. Nach außen gibt es nur „gelesen“ oder einen verständlichen Grund
        why = ParseError("Die Datei ist beschädigt oder unvollständig (vielleicht brach das Übertragen ab)")
        why.__cause__ = exc
    from .rescue import office as rescued
    left = rescued(data, kind)
    if not left:
        raise why
    segments = _split_markdown(left[0][1]) if kind == "docx" else [Segment(at, text) for at, text in left]
    return Parsed(kind, "stan-rettung", "1", segments, needs_review=True,
                  warnings=["Die Datei ist beschädigt: Das hier ist der noch lesbare Teil, es kann etwas fehlen"])
