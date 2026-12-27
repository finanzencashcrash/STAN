"""Lokale Parser ohne Netzwerk, ohne Makro-/Codeausführung (Blueprint §11.2).

Jeder Parser liefert Segmente mit echtem Quellenanker (Seite, Abschnitt, Sheet/Zelle, Audiozeit)
und – für Tabellen – strukturierte Tabellen, die als SQL-Tabellen gespeichert werden.
Keine erfundenen Seitenzahlen: Formate ohne Seiten bekommen Abschnitts-/Absatzanker.
"""

from __future__ import annotations

import codecs
import csv
import datetime as _dt
import html
import io
import logging
import re
import struct
import time
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree as ET

from ..util import unwrapped
from . import apart, ocr, office

log = logging.getLogger("stan.documents")
MAX_PDF_PAGES = 2000
MAX_SHEET_ROWS = 200_000
TABLE_SECONDS = 20  # so lange je Datei gründlich nach Tabellen suchen, danach nur noch schnell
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
    lines: list[int] = field(default_factory=list)  # in welcher Zeile der Datei jede Datenzeile steht (leere dazwischen zählen dort mit)

    def __post_init__(self):
        wide = max(map(len, self.rows), default=0)  # Zeilen mit mehr Zellen als Überschriften gibt es in echten Dateien
        self.columns = [*self.columns, *(f"spalte_{j}" for j in range(len(self.columns) + 1, wide + 1))]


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
BY_NAME = {".eml": "mail", ".emlx": "mail", ".mht": "mail", ".mhtml": "mail", ".mbox": "mbox", ".ics": "calendar", ".vcs": "calendar", ".vcf": "contacts", ".csv": "csv", ".tsv": "csv",
           ".html": "html", ".htm": "html", ".xhtml": "html", ".fb2": "fb2"}
SOUND = (".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".amr", ".wma")
# Die ersten Bytes verraten das Format zuverlässiger als der Name
MAGIC = ((b"%PDF", "pdf"), (b"\x89PNG", "image"), (b"\xff\xd8\xff", "image"), (b"II*\0", "image"), (b"MM\0*", "image"), (b"GIF8", "image"), (b"OggS", "audio"), (b"fLaC", "audio"),
         (b"\x1aE\xdf\xa3", "audio"), (b"ID3", "audio"), (b"#!AMR", "audio"), (b"\x30\x26\xb2\x75", "audio"), (b"SQLite format 3\0", "sqlite"), (b"MZ\x90\0", "binary"), (b"\x7fELF", "binary"),
         (bytes.fromhex("e4525c7b8cd8a74daeb15378d02996d3"), "onenote"), (b"BEGIN:VCALENDAR", "calendar"), (b"BEGIN:VCARD", "contacts"),
         *((m, "archive") for m in (b"\x1f\x8b", b"\x1f\x9d", b"BZh", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"\xfd7zXZ\0", b"\x28\xb5\x2f\xfd", b"\x04\x22\x4d\x18", b"MSCF\0", b"LZIP",
                                    b"!<arch>\n", b"xar!")))
PHOTO = (b"heic", b"heix", b"hevc", b"mif1", b"msf1", b"avif")


def sniff_kind(data: bytes, filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if data.startswith(b"PK\x03\x04"):
        return _zipped(data, ext)
    if kind := next((k for start, k in MAGIC if data.startswith(start)), None):
        return kind
    if old := office.old_kind(data):
        return "msg" if old == ".msg" else "office"
    if data[:8] == office.OLE:
        return "ole"
    if data[:4] == b"RIFF" or data[4:8] == b"ftyp":
        return "image" if data[8:12] in (b"WEBP", *PHOTO) else "audio"
    if data[:2] == b"BM" and len(data) > 30 and struct.unpack_from("<I", data, 14)[0] in (12, 40, 52, 56, 64, 108, 124):
        return "image"
    if data[60:68] in (b"BOOKMOBI", b"TEXtREAd"):
        return "kindle"
    if data[257:262] == b"ustar" or data[32769:32774] == b"CD001":
        return "archive"
    if b"%PDF-" in data[:1024]:  # manche Programme schreiben etwas davor
        return "pdf"
    if ext in SOUND:
        return "audio"
    if ext == ".dbf":
        return "dbf"
    if ext in BY_NAME:
        return BY_NAME[ext]
    if encoding(data[:65536]) is None:
        return "binary"
    return "office" if ext in office.TARGET else "text"


def _zipped(data: bytes, ext: str) -> str:
    try:
        names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    except (zipfile.BadZipFile, ValueError, NotImplementedError, struct.error):  # beschädigt: parse holt heraus, was geht
        names = [m[1].decode("latin-1") for m in re.finditer(rb"PK\x03\x04.{26}([\w\[][ -~]{0,200})", data, re.S)]
    if "xl/workbook.bin" in names:
        return "office"
    for folder, kind in (("xl/", "xlsx"), ("word/", "docx"), ("ppt/", "pptx")):
        if any(n.startswith(folder) for n in names):
            return kind
    if ext in office.TARGET:
        return "office"
    if ext in (".docx", ".xlsx", ".pptx") and "[Content_Types].xml" in names:  # abgeschnitten, bevor der Inhalt kam
        return ext[1:]
    if ext == ".epub" or any(n.startswith("META-INF/container.xml") for n in names):
        return "epub"
    return "xps" if any(n.startswith("FixedDocSeq") or n.endswith(".fdseq") for n in names) else "archive"


def encoding(data: bytes) -> str | None:
    """Womit sich diese Bytes als Text lesen lassen. None: Das ist kein Text."""
    for mark, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(mark):
            return enc
    if data.count(0) > len(data) // 50:  # viele Nullen: Windows-Text ohne Kennung am Anfang, sonst gar keiner
        even, odd = data[0::2].count(0), data[1::2].count(0)
        return "utf-16-le" if odd > 20 * even and odd > len(data) // 5 else "utf-16-be" if even > 20 * odd and even > len(data) // 5 else None
    said = re.search(rb"""(?i)(?:charset|encoding)\s*=\s*["']?\s*([\w-]{3,20})""", data[:2048])
    for enc in ("utf-8", said[1].decode() if said else None, "cp1252"):
        try:
            if enc:
                codecs.getincrementaldecoder(enc)().decode(data)  # ein am Ende angeschnittenes Zeichen ist kein Fehler
                return enc
        except (UnicodeError, LookupError):
            continue
    return None


def _decode(data: bytes) -> str:
    return data.decode(encoding(data) or "latin-1", "replace")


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

    pymupdf.TOOLS.mupdf_display_errors(False)  # was nicht zu lesen war, steht in den Hinweisen, nicht zu Tausenden im Protokoll
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise ParseError(f"PDF nicht lesbar: {exc}") from exc
    if doc.needs_pass:
        raise ParseError("PDF ist passwortgeschützt")
    if doc.page_count > MAX_PDF_PAGES:
        raise ParseError(f"PDF hat {doc.page_count} Seiten (Limit {MAX_PDF_PAGES})")
    from . import beside
    p = Parsed("pdf", "pymupdf", pymupdf.VersionBind)
    without, spent = 0, 0.0
    for i, page in enumerate(doc, start=1):
        apart.alive()
        text, heading = unwrapped(page.get_text("text")).strip(), ""
        if len(text) < 20 or _is_scan(page, text):
            seen = _ocr_page(page) or ""
            if len(seen) > len(text):
                text, heading, p.needs_review = seen, "OCR", True
            without += bool(heading or not text)
        if not heading and text:
            began = time.monotonic()
            p.tables += _page_tables(page, i, quick=spent > TABLE_SECONDS)
            spent += time.monotonic() - began
        if text := "\n\n".join(filter(None, (text, beside.pdf_page(page)))):
            p.segments.append(Segment(f"page:{i}", text, heading))
    p.title_hint = ((doc.metadata or {}).get("title") or "").strip() or None
    beside.add_files(p, beside.pdf_files(doc))
    if without and not p.segments:
        p.warnings.append("Auf den Seiten ist kein Text zu erkennen" if ocr.engine() else "Scan-PDF ohne Textlayer und ohne verfügbare OCR")
        p.needs_review = True
    elif without:
        p.warnings.append(f"{without} Seite(n) ohne Textlayer")
    return p


def pdf_contents(data: bytes) -> list[tuple[int, str, int]]:
    """Inhaltsverzeichnis: (Ebene, Überschrift, Seite)."""
    import pymupdf
    return [(level, " ".join(t.split())[:120], page) for level, t, page in pymupdf.open(stream=data, filetype="pdf").get_toc() if page > 0 and t.strip()]


def _page_tables(page, no: int, quick: bool = False) -> list[Table]:
    """Tabellen einer Seite, zusätzlich zum Text. Neuere Fassungen von PyMuPDF sehen dafür jede Seite mit einem eigenen Modell an, das dauert auf der CPU
    Sekunden je Seite. Deshalb nur, wo überhaupt etwas nach Tabelle aussieht: Bei einem Buch sind das wenige Seiten. quick lässt das Modell weg und findet
    nur noch Tabellen mit gezogenen Linien, zehnmal so schnell."""
    if not _looks_tabular(page):
        return []
    try:
        found = [t.extract() for t in page.find_tables(**({"use_layout": False} if quick else {})).tables]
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


# ---------------- PPTX (ohne Zusatzpakete, ohne Makros) ----------------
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
    if isinstance(v, _dt.datetime) and v.time() == _dt.time():  # Excel kennt keinen Tag ohne Uhrzeit. Ein Datum bleibt ein Datum, sonst findet es keine Abfrage
        return v.date().isoformat()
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


def _usual(data: bytes) -> bytes:
    """„Strict Open XML“, eine Speicheroption von Excel, benennt dieselben Dinge anders. Umbenannt liest sie jedes Programm."""
    z = _safe_zip(data)
    if b"purl.oclc.org/ooxml" not in z.read("xl/workbook.xml"):
        return data
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as n:
        for i in z.infolist():
            part = z.read(i)
            if i.filename.endswith((".xml", ".rels")):
                part = re.sub(rb"http://purl\.oclc\.org/ooxml/(\w+)/", lambda m: b"http://schemas.openxmlformats.org/" + m[1] + b"/2006/", part)
            n.writestr(i.filename, part)
    return out.getvalue()


def parse_xlsx(data: bytes, filename: str) -> Parsed:
    import openpyxl
    from openpyxl.utils import get_column_letter

    data = _usual(data)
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
        lines = [i for i, r in enumerate(rows[h + 1:], h + 2) if any(v not in (None, "") for v in r)]
        body = [rows[i - 1] + [None] * (width - len(rows[i - 1])) for i in lines]
        formulas: dict[str, str] = {}
        ws_f = wb_f[ws.title]
        for i, r in enumerate(ws_f.iter_rows(values_only=True)):
            if i >= MAX_SHEET_ROWS:
                break
            for j, v in enumerate(r):
                if isinstance(v, str) and v.startswith("="):
                    formulas[f"{get_column_letter(j+1)}{i+1}"] = v
        origin = f"sheet:{ws.title}!A{h+1}:{get_column_letter(width)}{len(rows)}"
        p.tables.append(Table(ws.title, cols, body, origin, header_row=h + 1, formulas=formulas, lines=lines))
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
    if re.match(r"-?0\d", t) or not re.fullmatch(r"-?(\d+\.?\d*|\.\d+)", t):  # Postleitzahl, Telefon- oder Kundennummer: Die Null vorn gehört dazu
        return s
    try:
        d = Decimal(t)
        return int(d) if d == d.to_integral_value() and "." not in t else float(d)
    except InvalidOperation:
        return s


def csv_rows(data: bytes) -> tuple[list[list[str]], type[csv.Dialect]]:
    """Alle nicht leeren Zeilen und wie die Datei geschrieben ist (Trennzeichen, Anführungszeichen)."""
    text = _decode(data)
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=";,\t|")
    except csv.Error:
        class dialect(csv.excel):  # noqa: N801 – lokale Variante, globales csv.excel bleibt unverändert
            delimiter = ";" if text.count(";") > text.count(",") else ","
    csv.field_size_limit(10**9)
    rows = csv.reader(io.StringIO(text.replace("\r\n", "\n").replace("\r", "\n")), dialect)
    return [r for r in rows if any(c.strip() for c in r)], dialect


def parse_csv(data: bytes, filename: str) -> Parsed:
    rows, _ = csv_rows(data)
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
    from .chart import annotation
    if said := annotation(data):  # selbst gezeichnet: Die Zahlen dahinter stehen drin
        p = Parsed("image", "stan-chart", "1")
        p.segments.append(Segment("image:data", said, "Diagramm"))
        return p
    p = Parsed("image", "tesseract", "n/a", needs_review=True)
    if not ocr.engine():
        p.warnings.append("Keine OCR installiert (deploy/ocr.sh ausführen)")
        return p
    try:
        text = ocr.read(ocr.picture(data))
        if text:
            p.segments.append(Segment("image:ocr", text, "OCR"))
        p.warnings.append("OCR-Text: Zahlen vor Verwendung prüfen" if text else "Auf dem Bild steht kein Text")
        p.needs_review = False  # ein Foto ohne Schrift ist in Ordnung
    except ImportError:
        p.warnings.append("Für iPhone-Fotos (HEIC) fehlt ein Baustein: bash ~/stan/deploy/ocr.sh")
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
    "text": parse_text, "html": parse_html, "pdf": parse_pdf, "pptx": parse_pptx,
    "xlsx": parse_xlsx, "csv": parse_csv, "image": parse_image, "audio": parse_audio,
}


def _converted(data: bytes, filename: str) -> Parsed:
    """Über LibreOffice. Geht das nicht oder kommt nichts dabei heraus, gibt es bei manchen Formaten noch einen eigenen Weg."""
    ext = office.old_kind(data) or (".xlsb" if data[:2] == b"PK" and b"xl/workbook.bin" in data else Path(filename).suffix.lower())
    p, why = None, None
    try:
        new, to = office.convert(data, ext)
        p = parse(new, f"{Path(filename).stem}.{to}", to)
    except OSError as exc:
        why = ParseError(f"{ext} ließ sich nicht öffnen: {exc}. Als .docx, .xlsx oder PDF geht es")
    except ParseError as exc:
        why = exc
    if p is None or not (p.segments or p.tables):
        p = _otherwise(data, ext) or p
    if p is None:
        raise why
    p.warnings.append(f"aus {ext} umgewandelt")
    return p


def _otherwise(data: bytes, ext: str) -> Parsed | None:
    if ext == ".rtf":
        from .outlook import rtf_text
        text = rtf_text(data)
        return Parsed("docx", "stan-rtf", "1", _split_markdown(text)) if text else None
    if data[:2] == b"PK":  # Pages, Numbers und Keynote legen oft eine Vorschau als PDF bei
        try:
            return parse_pdf(_safe_zip(data).read("QuickLook/Preview.pdf"), "vorschau.pdf")
        except (KeyError, ParseError, zipfile.BadZipFile):
            pass
    return None


def parse(data: bytes, filename: str, kind: str | None = None) -> Parsed:
    """Text und Tabellen einer Datei. ParseError mit einem verständlichen Grund, wenn es nicht geht. Alles außer schlichtem Text liest ein eigener Prozess, siehe apart.py."""
    kind = kind or sniff_kind(data, filename)
    try:
        return read_here(data, filename, kind) if kind in ("text", "html", "csv", "calendar", "contacts") else apart.run(read_here, data, filename, kind)
    except apart.GaveUp as exc:
        raise ParseError(str(exc)) from exc


def read_here(data: bytes, filename: str, kind: str) -> Parsed:
    apart.alive()
    if kind in ("office", "ole") and office.encrypted(data):
        raise ParseError("Die Datei ist mit einem Passwort geschützt")
    if kind == "office":
        return _converted(data, filename)
    if kind == "ole":
        raise ParseError("Format nicht unterstützt oder Datei beschädigt: keine Word-, Excel- oder PowerPoint-Datei darin")
    from .more import MORE
    fn = PARSERS.get(kind) or MORE.get(kind)
    if not fn:
        raise ParseError(f"Format nicht unterstützt: {kind}")
    try:
        p = fn(data, filename)
        if kind in ("docx", "xlsx", "pptx"):
            from .beside import Office
            Office(data, p).read()
        return p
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
