"""Kleine, selbst gebaute Dateien aller Formate, für die es kein Schreibprogramm gibt. Für die Tests und für bench/beschuss.py."""

from __future__ import annotations

import io
import sqlite3
import struct
import tempfile
import zipfile
from pathlib import Path

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
FREE, LAST = 0xFFFFFFFF, 0xFFFFFFFE


def packed(parts: dict[str, str | bytes]) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return b.getvalue()


def ole(tree: dict) -> bytes:
    """Alte Office-Hülle (MS-CFB) aus {Name: Bytes oder Unterordner}. Alles liegt in normalen Sektoren."""
    entries, blobs = [["Root Entry", 5, FREE, FREE, LAST, 0]], []

    def add(folder: dict) -> int:
        first = before = FREE
        for name, what in folder.items():
            at = len(entries)
            entries.append([name, 2 if isinstance(what, bytes) else 1, FREE, FREE, LAST, 0])
            if before == FREE:
                first = at
            else:
                entries[before][2] = at  # rechts daneben
            before = at
            if isinstance(what, bytes):
                blobs.append((at, what))
            else:
                entries[at][3] = add(what)
        return first
    entries[0][3] = add(tree)
    sectors, fat = [], []

    def put(raw: bytes) -> int:
        n = max(1, -(-len(raw) // 512))
        start = len(sectors)
        sectors.extend(raw[i * 512:i * 512 + 512].ljust(512, b"\0") for i in range(n))
        fat.extend([*range(start + 1, start + n), LAST])
        return start
    for at, raw in blobs:
        entries[at][4], entries[at][5] = put(raw), len(raw)
    folder = b"".join((n.encode("utf-16-le") + b"\0\0").ljust(64, b"\0") + struct.pack("<HBBIII", len(n) * 2 + 2, kind, 1, FREE, right, child) + bytes(36) + struct.pack("<IQ", start, size)
                      for n, kind, right, child, start, size in entries)
    where = put(folder)
    count = -(-(len(fat) + 2) // 128)
    table = [len(sectors) + i for i in range(count)]
    fat.extend([0xFFFFFFFD] * count)
    raw = struct.pack(f"<{len(fat)}I", *fat).ljust(512 * count, b"\xff")
    head = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(16) + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6) + bytes(6) + struct.pack("<IIIIIIIII", 0, count, where, 0, 0, LAST, 0, LAST, 0)
    return head + struct.pack("<109I", *table, *[FREE] * (109 - count)) + b"".join(sectors) + raw


def msg() -> bytes:
    def text(tag: str, value: str) -> dict:
        return {f"__substg1.0_{tag}001F": value.encode("utf-16-le")}

    def fixed(room: int, *values: tuple[int, int, int]) -> dict:
        return {"__properties_version1.0": bytes(room) + b"".join(struct.pack("<HHIQ", kind, tag, 6, v) for tag, kind, v in values)}
    when = (0x0039, 0x40, 134_500_000_000_000_000)
    inner = {**text("0037", "Angehängte Mail"), **text("1000", "Der innere Text."), **text("0C1A", "Kim"), **fixed(24, when)}
    return ole({
        **text("0037", "Angebot Übergabe"), **text("1000", "Hallo Timon,\r\nanbei das Angebot über 1.250 €."), **text("0C1A", "Lena Muster"), **text("0C1F", "lena@example.org"),
        **fixed(32, when),
        "__recip_version1.0_#00000000": {**text("3001", "Timon"), **text("39FE", "t@example.org"), **fixed(8, (0x0C15, 3, 1))},
        "__attach_version1.0_#00000000": {**text("3707", "preise.csv"), "__substg1.0_37010102": "Posten;Preis\nMontage;1250\n".encode(), **fixed(8)},
        "__attach_version1.0_#00000001": {"__substg1.0_3701000D": inner, **fixed(8)}})


def onenote() -> bytes:
    def said(tag: int, raw: bytes) -> bytes:
        return struct.pack("<HII", 2, 0x14001C06, tag) + struct.pack("<I", 7) + struct.pack("<I", len(raw)) + raw
    return bytes.fromhex("e4525c7b8cd8a74daeb15378d02996d3") + bytes(200) + said(0x1C001CF3, "Vorlesung 3\0".encode("utf-16-le")) + bytes(9) \
        + said(0x1C001C22, "Der kritische Pfad ist der längste Weg.\0".encode("utf-16-le")) + bytes(5) + said(0x1C003498, "Klausur am 12. Februar".encode("cp1252"))


BOOK = "<html><head><guide></guide></head><body><h1>Kapitel Eins</h1><p>Das Haus lag still am See, und der See lag still am Haus.</p></body></html>"


def kindle(how: int = 2) -> bytes:
    """how: 1 ungepackt, 2 PalmDOC, 17480 HUFF/CDIC (hier mit einem Wort je Byte)."""
    raw = BOOK.encode()
    extra = []
    if how == 2:  # „lag still am“ steht zweimal darin: einmal ausgeschrieben, einmal als Verweis
        again, first = raw.rindex(b"lag still "), raw.index(b"lag still ")
        text = raw[:again].replace(b" s", bytes((ord("s") ^ 0x80,)))
        back = len(raw[:again]) - first
        text += struct.pack(">H", 0x8000 | back << 3 | 10 - 3) + raw[again + 10:]
    elif how == 17480:
        text = bytes(255 - c for c in raw)
        quick = struct.pack(">256I", *[0xFF << 8 | 0x80 | 8] * 256)
        words = b"".join(struct.pack(">H", 0x8001) + bytes((c,)) for c in range(256))
        extra = [b"HUFF" + struct.pack(">III", 24, 24, 24 + 1024) + bytes(8) + quick + bytes(256),
                 b"CDIC" + struct.pack(">III", 16, 256, 8) + struct.pack(">256H", *(512 + 3 * c for c in range(256))) + words]
    else:
        text = raw
    title = "Das Haus am See".encode()
    mobi = bytearray(232)
    mobi[0:4] = b"MOBI"
    struct.pack_into(">II", mobi, 4, 232, 2)
    struct.pack_into(">I", mobi, 12, 65001)
    struct.pack_into(">II", mobi, 68, 248, len(title))
    struct.pack_into(">II", mobi, 96, 2, len(extra))
    records = [struct.pack(">HHIHHHH", how, 0, len(raw), 1, 4096, 0, 0) + bytes(mobi) + title, text, *extra]
    head, at = b"Haus".ljust(60, b"\0") + b"BOOKMOBI" + bytes(8) + struct.pack(">H", len(records)), 78 + 8 * len(records)
    for r in records:
        head += struct.pack(">II", at, 0)
        at += len(r)
    return head + b"".join(records)


def sqlite() -> bytes:
    with tempfile.TemporaryDirectory() as d:
        db = sqlite3.connect(Path(d, "x.db"))
        db.executescript("CREATE TABLE ausgaben(id INTEGER PRIMARY KEY, wofür TEXT, betrag REAL, beleg BLOB); INSERT INTO ausgaben VALUES (1,'Miete',640.5,NULL),(2,'Bücher',89.0,x'0102');"
                         "CREATE TABLE leer(a); CREATE VIEW sicht AS SELECT * FROM ausgaben;")
        db.close()
        return Path(d, "x.db").read_bytes()


def dbf() -> bytes:
    fields = [("NAME", "C", 10), ("GEBURT", "D", 8), ("PUNKTE", "N", 6), ("AKTIV", "L", 1)]
    rows = [("Jörg", "20010304", "  12.5", "T"), ("Weg", "20000101", "     1", "F"), ("Ada", "19991231", "    40", "F")]
    head = struct.pack("<4BIHH", 3, 126, 12, 26, 3, 32 + 32 * 4 + 1, 26) + bytes(17) + b"\x03" + bytes(2)
    head += b"".join(n.encode().ljust(11, b"\0") + t.encode() + bytes(4) + bytes((size,)) + bytes(15) for n, t, size in fields) + b"\r"
    return head + b"".join((b"*" if r[0] == "Weg" else b" ") + b"".join(v.encode("cp1252").ljust(f[2]) for v, f in zip(r, fields)) for r in rows) + b"\x1a"


def ar() -> bytes:
    """Unix-Archiv, wie es in jedem .deb steckt: Das liest nur libarchive."""
    out = b"!<arch>\n"
    for name, raw in (("notiz.txt", "Grüße aus dem Archiv".encode()), ("t.csv", b"a;b\n1;2\n")):
        out += f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(raw):<10}`\n".encode() + raw + b"\n" * (len(raw) % 2)
    return out


def docx() -> bytes:
    """Alles, was in Word neben dem Fließtext steht."""
    body = (f'<w:document {W}><w:body><w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Hausarbeit</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Risiken </w:t></w:r><w:commentRangeStart w:id="0"/><w:r><w:t>sind immer schlecht</w:t></w:r><w:commentRangeEnd w:id="0"/><w:r><w:commentReference w:id="0"/></w:r>'
            '<w:r><w:t>.</w:t></w:r><w:r><w:footnoteReference w:id="2"/></w:r></w:p>'
            '<w:p><w:r><w:t>Das kostet </w:t></w:r><w:del w:id="5" w:author="Prof. Ott"><w:r><w:delText>100</w:delText></w:r></w:del><w:ins w:id="6" w:author="Prof. Ott"><w:r><w:t>120</w:t></w:r></w:ins>'
            '<w:r><w:t> Euro.</w:t></w:r></w:p><w:altChunk r:id="rId9"/><w:p><w:r><w:t>Schluss.</w:t></w:r></w:p></w:body></w:document>')
    return packed({
        "word/document.xml": body, "word/teil.html": "<html><body><p>Eingefügter Abschnitt.</p></body></html>",
        "word/_rels/document.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId9" Target="teil.html"/></Relationships>',
        "word/comments.xml": f'<w:comments {W}><w:comment w:id="0" w:author="Prof. Ott"><w:p><w:r><w:t>Chancen fehlen hier.</w:t></w:r></w:p></w:comment></w:comments>',
        "word/footnotes.xml": f'<w:footnotes {W}><w:footnote w:type="separator" w:id="0"><w:p/></w:footnote><w:footnote w:id="2"><w:p><w:r><w:t>Vgl. Meier 2024, S. 12.</w:t></w:r></w:p></w:footnote></w:footnotes>'})


def pptx() -> bytes:
    """Eine Folie nur mit Diagramm und Schaubild, dazu ein Kommentar und eine verpackte Datei."""
    a, c = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"', 'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"'

    def points(tag: str, *values) -> str:
        cells = "".join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>' for i, v in enumerate(values))
        return f"<c:{tag}><c:strRef><c:strCache>{cells}</c:strCache></c:strRef></c:{tag}>"
    note = b"Geheim: nichts"
    native = b"\x02\0plan.txt\0C:\\plan.txt\0" + bytes(4) + struct.pack("<I", 12) + b"C:\\plan.txt\0" + struct.pack("<I", len(note)) + note
    return packed({
        "ppt/presentation.xml": "<p/>", "ppt/slides/slide1.xml": f"<s {a}/>",
        "ppt/charts/chart1.xml": f'<c:chartSpace {c} {a}><c:title><a:t>Umsatz</a:t></c:title><c:ser>{points("tx", "2026")}{points("cat", "Q1", "Q2")}{points("val", 10, 12.5)}</c:ser></c:chartSpace>',
        "ppt/diagrams/data1.xml": f'<d {a}><pt><a:t>Start</a:t></pt><pt><a:t>Ziel</a:t></pt></d>',
        "ppt/commentAuthors.xml": '<l><cmAuthor id="1" name="Ada"/></l>', "ppt/comments/comment1.xml": '<l><cm authorId="1"><text>Quelle?</text></cm></l>',
        "ppt/embeddings/oleObject1.bin": ole({"\x01Ole10Native": struct.pack("<I", len(native)) + native})})


def pdf() -> bytes:
    """Kurzer Text, Kommentar, Markierung, ausgefülltes Feld und eine angehängte Rechnung."""
    import pymupdf
    d = pymupdf.open()
    page = d.new_page()
    page.insert_text((72, 100), "Bezahlt.")
    a = page.add_highlight_annot(page.search_for("Bezahlt")[0])
    a.set_info(content="Beleg fehlt", title="Steuerbüro")
    a.update()
    w = pymupdf.Widget()
    w.field_name, w.field_type, w.field_value, w.rect = "Kundennummer", pymupdf.PDF_WIDGET_TYPE_TEXT, "K-4711", pymupdf.Rect(72, 150, 300, 170)
    page.add_widget(w)
    d.embfile_add("rechnung.csv", b"Posten;Preis\nStrom;80\n", filename="rechnung.csv")
    return d.tobytes()


MBOX = (b"From a@b Thu Jan  1 00:00:00 2026\nFrom: Ada <a@example.org>\nSubject: Eins\nContent-Type: text/plain; charset=utf-8\n\nErste Mail.\n\n"
        b"From c@d Thu Jan  1 00:00:00 2026\nFrom: Bo <b@example.org>\nSubject: Zwei\n\nZweite Mail.\n")
FB2 = ('<?xml version="1.0" encoding="windows-1251"?><FictionBook><stylesheet>p{x}</stylesheet><description><book-title>Дом</book-title></description><body><section><title><p>Глава</p></title>'
       '<p>Тихий дом.</p></section></body><binary id="x">AAAA</binary></FictionBook>').encode("cp1251")
RTF = rb"{\rtf1\ansi\ansicpg1252{\fonttbl{\f0\fcharset0 Arial;}{\f1\fnil\fcharset238 Arial CE;}}\f0 Gr\'fc\'dfe\par {\*\generator X;}{\f1 \'e8} \u8364?5\par}"
ALL = {"mail.msg": msg, "notiz.one": onenote, "buch.mobi": kindle, "buch.azw3": lambda: kindle(17480), "daten.db": sqlite, "kunden.dbf": dbf, "paket.deb": ar, "arbeit.docx": docx, "folien.pptx": pptx,
       "rechnung.pdf": pdf, "post.mbox": lambda: MBOX, "buch.fb2": lambda: FB2}
