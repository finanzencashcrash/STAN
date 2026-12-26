"""Datenbanken und E-Books, die aus einer einzigen Datei bestehen: SQLite, dBase (.dbf), Kindle (.mobi, .azw3), FictionBook (.fb2) und XPS."""

from __future__ import annotations

import logging
import re
import sqlite3
import struct
from pathlib import Path

from .parsers import MAX_SHEET_ROWS, Parsed, ParseError, Segment, Table, _decode, parse_html

log = logging.getLogger("stan.documents")
MAX_TABLES = 60


# ---------------- Datenbanken ----------------
def parse_sqlite(data: bytes, filename: str) -> Parsed:
    """Nur im Arbeitsspeicher und nur lesend. Jede Tabelle wird eine Tabelle, Ansichten bleiben weg."""
    db = sqlite3.connect(":memory:")
    try:
        db.deserialize(data)
        db.execute("PRAGMA trusted_schema=OFF")
        db.text_factory = lambda b: b.decode("utf-8", "replace")
        names = [n for n, sql in db.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid") if "VIRTUAL TABLE" not in (sql or "").upper()]
        p = Parsed("sqlite", "sqlite3", sqlite3.sqlite_version)
        for n in names[:MAX_TABLES]:
            try:
                cur = db.execute(f'SELECT * FROM "{n.replace(chr(34), chr(34) * 2)}" LIMIT {MAX_SHEET_ROWS}')
                rows = [[f"({len(v)} Byte)" if isinstance(v, bytes) else v for v in r] for r in cur]
            except sqlite3.Error as exc:
                p.warnings.append(f"Tabelle {n}: {exc}")
                continue
            p.tables.append(Table(n, [d[0] for d in cur.description], rows, f"table:{n}"))
    except sqlite3.Error as exc:
        raise ParseError(f"Datenbank nicht lesbar: {exc}") from exc
    finally:
        db.close()
    p.segments.append(Segment("section:Inhalt#1", f"Datenbank mit {len(names)} Tabellen:\n" + "\n".join(f"- {t.name}: {len(t.rows)} Zeilen ({', '.join(t.columns)})" for t in p.tables), "Inhalt"))
    if len(names) > MAX_TABLES:
        p.warnings.append(f"Nur die ersten {MAX_TABLES} von {len(names)} Tabellen gelesen")
    return p


DBF_PAGES = {0x01: "cp437", 0x02: "cp850", 0x03: "cp1252", 0x57: "cp1252", 0x64: "cp852", 0x65: "cp866", 0xC8: "cp1250", 0xC9: "cp1251", 0x4D: "gbk", 0x7B: "cp932"}


def is_dbf(data: bytes) -> bool:
    if len(data) < 65 or data[0] not in (0x02, 0x03, 0x04, 0x05, 0x30, 0x31, 0x32, 0x43, 0x63, 0x83, 0x8B, 0x8E, 0xF5, 0xFB) or not 0 < data[2] < 13 or not 0 < data[3] < 32:
        return False
    head, width = struct.unpack_from("<HH", data, 8)
    return 64 < head <= len(data) and width > 1


def parse_dbf(data: bytes, filename: str) -> Parsed:
    if not is_dbf(data):
        raise ParseError("Keine lesbare dBase-Datei")
    count, head, width = struct.unpack_from("<IHH", data, 4)
    page = DBF_PAGES.get(data[29], "cp1252")
    fields, at = [], 32
    while at + 32 <= head and data[at] != 0x0D:
        name = data[at:at + 11].split(b"\0")[0].decode(page, "replace").strip()
        fields.append((name or f"spalte_{len(fields) + 1}", chr(data[at + 11]), data[at + 16]))
        at += 32

    def value(kind: str, raw: bytes):
        text = raw.decode(page, "replace").replace("\0", "").strip()
        if kind == "D" and re.fullmatch(r"\d{8}", text):
            return f"{text[:4]}-{text[4:6]}-{text[6:]}"
        if kind in "NF" and text:
            try:
                return int(text) if re.fullmatch(r"[+-]?\d+", text) else float(text.replace(",", "."))
            except ValueError:
                return text
        if kind == "I" and len(raw) == 4:
            return struct.unpack("<i", raw)[0]
        return {"T": "ja", "Y": "ja", "J": "ja", "F": "nein", "N": "nein"}.get(text.upper(), None) if kind == "L" else text or None
    rows = []
    for i in range(min(count, MAX_SHEET_ROWS, (len(data) - head) // width + 1)):
        rec = data[head + i * width:head + (i + 1) * width]
        if len(rec) < 2 or rec[:1] == b"*":  # gelöscht
            continue
        at, row = 1, []
        for _, kind, n in fields:
            row.append(value(kind, rec[at:at + n]))
            at += n
        rows.append(row)
    if not fields:
        raise ParseError("Keine lesbare dBase-Datei")
    return Parsed("dbf", "stan-dbf", "1", tables=[Table(Path(filename).stem, [f[0] for f in fields], rows, "table:1")])


# ---------------- E-Books ----------------
def _palmdoc(raw: bytes) -> bytes:
    """PalmDOC: einzelne Zeichen, Verweise auf die letzten 2047 Zeichen und „Leerzeichen plus Buchstabe“ in einem Byte."""
    out, i = bytearray(), 0
    while i < len(raw):
        c = raw[i]
        i += 1
        if 1 <= c <= 8:
            out += raw[i:i + c]
            i += c
        elif c < 0x80:
            out.append(c)
        elif c < 0xC0:
            if i >= len(raw):
                break
            pair = c << 8 | raw[i]
            i += 1
            back = pair >> 3 & 0x7FF
            if not 0 < back <= len(out):
                break
            for _ in range((pair & 7) + 3):
                out.append(out[-back])
        else:
            out += bytes((0x20, c ^ 0x80))
    return bytes(out)


class _Huffman:
    """HUFF/CDIC, die dichtere Packung vieler Kindle-Bücher: Codes verweisen auf Wörterbucheinträge, die selbst wieder gepackt sein können."""

    def __init__(self, huff: bytes, books: list[bytes]):
        if huff[:4] != b"HUFF" or any(b[:4] != b"CDIC" for b in books):
            raise ParseError("Dieses E-Book ist beschädigt")
        one, two = struct.unpack_from(">II", huff, 8)
        self.quick = [(v & 31, v & 0x80, ((v >> 8) + 1 << 32 - (v & 31)) - 1) for v in struct.unpack_from(">256I", huff, one)]
        pairs = struct.unpack_from(">64I", huff, two)
        self.low = [0, *(v << 32 - n for n, v in enumerate(pairs[0::2], 1))]
        self.high = [0, *((v + 1 << 32 - n) - 1 for n, v in enumerate(pairs[1::2], 1))]
        self.words: list = []
        for b in books:
            total, bits = struct.unpack_from(">II", b, 8)
            for off in struct.unpack_from(f">{min(1 << bits, total - len(self.words))}H", b, 16):
                size = struct.unpack_from(">H", b, 16 + off)[0]
                self.words.append((b[18 + off:18 + off + (size & 0x7FFF)], size & 0x8000))

    def unpack(self, raw: bytes, depth: int = 0) -> bytes:
        if depth > 32:
            raise ParseError("Dieses E-Book ist beschädigt")
        left, padded, at, out = len(raw) * 8, raw + b"\0" * 8, 0, bytearray()
        while True:
            window = int.from_bytes(padded[at >> 3:(at >> 3) + 8], "big") >> 32 - (at & 7) & 0xFFFFFFFF
            size, done, top = self.quick[window >> 24]
            if not size:
                raise ParseError("Dieses E-Book ist beschädigt")
            if not done:
                while size < 32 and window < self.low[size]:
                    size += 1
                top = self.high[size]
            at += size
            left -= size
            if left < 0:
                return bytes(out)
            i = top - window >> 32 - size
            if not 0 <= i < len(self.words):
                raise ParseError("Dieses E-Book ist beschädigt")
            word, plain = self.words[i]
            if not plain:
                self.words[i] = (b"", 1)  # ein Eintrag, der auf sich selbst verweist, endet hier
                word = self.unpack(word, depth + 1)
                self.words[i] = (word, 1)
            out += word
            if len(out) > 1 << 20:
                raise ParseError("Dieses E-Book ist beschädigt")


def _trailing(rec: bytes, flags: int) -> bytes:
    """Hinter dem Text jedes Stücks stehen Zusätze (Stichwortverzeichnis, angefangene Zeichen), deren Länge am Ende steht."""
    for bit in range(1, 16):
        if flags >> bit & 1:
            size = shift = 0
            for b in reversed(rec[-4:]):
                size |= (b & 0x7F) << shift
                shift += 7
                if b & 0x80:
                    break
            rec = rec[:len(rec) - size]
    return rec[:len(rec) - ((rec[-1] & 3) + 1)] if flags & 1 and rec else rec


def parse_kindle(data: bytes, filename: str) -> Parsed:
    count = struct.unpack_from(">H", data, 76)[0]
    starts = [struct.unpack_from(">I", data, 78 + 8 * i)[0] for i in range(count)] + [len(data)]
    records = [data[a:b] for a, b in zip(starts, starts[1:])]
    head = records[0]
    packing, _, _, texts, _, secret = struct.unpack_from(">HHIHHH", head)
    if secret:
        raise ParseError("Dieses E-Book hat einen Kopierschutz und lässt sich deshalb nicht lesen")
    long = head[16:20] == b"MOBI"
    size = struct.unpack_from(">I", head, 20)[0] if long else 0
    code = "utf-8" if long and struct.unpack_from(">I", head, 28)[0] == 65001 else "cp1252"
    flags = struct.unpack_from(">H", head, 242)[0] if size >= 228 and len(head) > 243 else 0
    if packing == 17480:
        first, n = struct.unpack_from(">II", head, 112)
        unpack = _Huffman(records[first], records[first + 1:first + n]).unpack
    elif packing in (1, 2):
        unpack = _palmdoc if packing == 2 else bytes
    else:
        raise ParseError("Dieses E-Book ist auf eine unbekannte Art gepackt")
    text = b"".join(unpack(_trailing(r, flags)) for r in records[1:texts + 1]).decode(code, "replace")
    p = parse_html(re.sub(r"(?is)<guide>.*?</guide>|</?mbp:pagebreak[^>]*>|<\?xml[^>]*\?>|<style.*?</style>", "\n", text).encode(), filename)
    if long:
        at, n = struct.unpack_from(">II", head, 84)
        p.title_hint = head[at:at + n].decode(code, "replace").strip() or p.title_hint
    return _book(p, "stan-kindle")


def parse_fb2(data: bytes, filename: str) -> Parsed:
    m = re.match(rb"""\s*(?:\xef\xbb\xbf)?<\?xml[^>]*encoding=["']([\w-]+)""", data)
    try:
        text = data.decode(m[1].decode() if m else "utf-8", "replace")
    except LookupError:
        text = _decode(data)
    title = re.search(r"(?is)<book-title>(.*?)</book-title>", text)
    text = re.sub(r"(?is)<(binary|stylesheet|description)\b.*?</\1>", " ", text)
    text = re.sub(r"(?is)<title>(.*?)</title>", lambda x: f"<h2>{' '.join(re.sub('<[^>]+>', ' ', x[1]).split())}</h2>", text)
    p = parse_html(text.encode(), filename)
    p.title_hint = title[1].strip() if title else None
    return _book(p, "stan-fb2")


def _book(p: Parsed, by: str) -> Parsed:
    if not p.segments:
        raise ParseError("In diesem E-Book steht kein lesbarer Text")
    for i, s in enumerate(p.segments, 1):
        s.locator = f"chapter:{i}"
    p.kind, p.parser_name = "epub", by
    return p


def parse_xps(data: bytes, filename: str) -> Parsed:
    import pymupdf
    p = Parsed("xps", "pymupdf", pymupdf.VersionBind)
    for i, page in enumerate(pymupdf.open(stream=data, filetype="xps"), 1):
        if text := page.get_text().strip():
            p.segments.append(Segment(f"page:{i}", text))
    return p
