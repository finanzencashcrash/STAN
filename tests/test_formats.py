"""Dateiformate, die STAN ohne fremdes Programm liest, und was neben dem Text steht."""

from __future__ import annotations

import bz2
import io
import sys

import pytest
import samples

from stan.documents import office
from stan.documents.parsers import ParseError, encoding, parse, sniff_kind


def text(p) -> str:
    return "\n".join(s.text for s in p.segments)


def test_an_outlook_mail_is_read_with_people_attachments_and_the_mail_inside():
    p = parse(samples.msg(), "Angebot.msg")
    t = text(p)
    assert "Von: Lena Muster <lena@example.org>" in t and "An: Timon <t@example.org>" in t and "Betreff: Angebot Übergabe" in t and "1.250 €" in t and "Datum: " in t
    assert "Anhänge: preise.csv, Angehängte Mail" in t and "Der innere Text." in t and p.tables[0].rows == [["Montage", 1250]] and p.title_hint == "Angebot Übergabe"


def test_an_attached_office_file_does_not_change_what_a_mail_is():
    inner = samples.ole({"WordDocument": bytes(600)})
    assert office.old_kind(samples.ole({"__properties_version1.0": bytes(40), "__attach_version1.0_#00000000": {"__substg1.0_37010102": inner}})) == ".msg"
    assert office.old_kind(samples.ole({"WORKBOOK": bytes(600)})) == ".xls" and office.old_kind(samples.ole({"Unbekannt": b"x"})) is None


def test_onenote_text_is_read_in_every_encoding():
    t = text(parse(samples.onenote(), "Skript.one"))
    assert "Vorlesung 3" in t and "Der kritische Pfad ist der längste Weg." in t and "Klausur am 12. Februar" in t


@pytest.mark.parametrize("how", [1, 2, 17480])
def test_kindle_books_are_read_however_they_are_packed(how):
    p = parse(samples.kindle(how), "buch.mobi")
    assert "Das Haus lag still am See, und der See lag still am Haus." in text(p) and p.title_hint == "Das Haus am See" and p.segments[0].heading == "Kapitel Eins"


def test_a_protected_kindle_book_says_so():
    raw = bytearray(samples.kindle(1))
    at = int.from_bytes(raw[78:82], "big")
    raw[at + 12:at + 14] = b"\0\2"
    with pytest.raises(ParseError, match="Kopierschutz"):
        parse(bytes(raw), "buch.azw")


def test_databases_become_tables():
    p = parse(samples.sqlite(), "haushalt.db")
    assert [t.name for t in p.tables] == ["ausgaben", "leer"] and p.tables[0].columns == ["id", "wofür", "betrag", "beleg"] and p.tables[0].rows[1] == [2, "Bücher", 89.0, "(2 Byte)"]
    d = parse(samples.dbf(), "kunden.dbf").tables[0]
    assert d.columns == ["NAME", "GEBURT", "PUNKTE", "AKTIV"] and d.rows == [["Jörg", "2001-03-04", 12.5, "ja"], ["Ada", "1999-12-31", 40, "nein"]]


def test_other_archives_are_unpacked_even_when_python_lives_in_the_home_folder(monkeypatch, read_here):
    seen = []
    real = office.boxed
    monkeypatch.setattr(office, "boxed", lambda d, *show: seen.append(show) or real(d, *show))
    p = parse(samples.ar(), "paket.deb")
    assert "Grüße aus dem Archiv" in text(p) and p.tables[0].rows == [[1, 2]]
    assert seen == [(sys.base_prefix,)]  # sonst fehlt dem abgeschirmten Prozess sein Python
    assert "Kurze Notiz" in text(parse(bz2.compress(b"Kurze Notiz"), "notiz.txt.bz2"))
    with pytest.raises(ParseError, match="beschädigt"):
        parse(b"7z\xbc\xaf\x27\x1c\0\4" + b"\xaa" * 60, "kaputt.7z")
    with pytest.raises(ParseError, match="beschädigt"):
        parse(b"Rar!\x1a\x07\x00" + b"\xaa" * 90, "kaputt.rar")


def test_a_mailbox_export_and_other_books():
    p = parse(samples.MBOX, "Alle Mails.mbox")
    assert [s.heading for s in p.segments] == ["Eins", "Zwei"] and "Zweite Mail." in p.segments[1].text
    b = parse(samples.FB2, "buch.fb2")
    assert b.title_hint == "Дом" and "Тихий дом." in text(b) and "AAAA" not in text(b)


def test_word_comments_footnotes_and_tracked_changes_stand_where_they_belong():
    t = text(parse(samples.docx(), "arbeit.docx"))
    assert "[Kommentar von Prof. Ott zu „sind immer schlecht“: Chancen fehlen hier.]" in t and "[Fußnote 2: Vgl. Meier 2024, S. 12.]" in t
    assert "Das kostet 120 Euro." in t and "gelöscht „100“" in t and "eingefügt „120“" in t
    assert t.index("Euro.") < t.index("Eingefügter Abschnitt.") < t.index("Schluss.")


def test_a_slide_with_nothing_but_a_chart_is_not_empty():
    p = parse(samples.pptx(), "folien.pptx")
    assert p.tables[0].name == "Umsatz" and p.tables[0].columns == ["", "2026"] and p.tables[0].rows == [["Q1", 10], ["Q2", 12.5]]
    assert "• Start\n• Ziel" in text(p) and "Ada: Quelle?" in text(p) and "Geheim: nichts" in text(p) and "plan.txt" in text(p)


def test_excel_comments_and_strict_files():
    import openpyxl
    from openpyxl.comments import Comment
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Noten"
    ws.append(["Fach", "Note"])
    ws.append(["Mathe", 1.7])
    ws["B2"].comment = Comment("Einspruch bis Freitag", "Lena")
    b = io.BytesIO()
    wb.save(b)
    assert "Noten!B2, Lena: Einspruch bis Freitag" in text(parse(b.getvalue(), "noten.xlsx"))
    import zipfile
    z = zipfile.ZipFile(b)
    strict = samples.packed({n: z.read(n).replace(b"http://schemas.openxmlformats.org/spreadsheetml/2006/main", b"http://purl.oclc.org/ooxml/spreadsheetml/main")
                             .replace(b"http://schemas.openxmlformats.org/officeDocument/2006/relationships", b"http://purl.oclc.org/ooxml/officeDocument/relationships") for n in z.namelist()})
    assert parse(strict, "noten.xlsx").tables[0].rows == [["Mathe", 1.7]]


def test_short_pdf_text_notes_fields_and_attached_files_are_kept():
    p = parse(samples.pdf(), "rechnung.pdf")
    t = text(p)
    assert "Bezahlt." in t and "[Kommentar von Steuerbüro zu „Bezahlt" in t and "Beleg fehlt" in t and "[Feld Kundennummer: K-4711]" in t
    assert "rechnung.csv" in t and p.tables[0].rows == [["Strom", 80]] and not p.needs_review


def test_rtf_without_libreoffice(monkeypatch):
    monkeypatch.setattr(office, "find", lambda: None)
    assert text(parse(samples.RTF, "brief.rtf")) == "Grüße\nč €5"


def test_text_from_windows_programs_is_not_garbage():
    assert text(parse("Größe".encode("utf-16"), "a.txt")) == "Größe" and text(parse("Übung macht den Meister".encode("utf-16-le"), "a.txt")) == "Übung macht den Meister"
    assert "Привет" in text(parse('<html><head><meta charset="windows-1251"></head><p>Привет</p></html>'.encode("cp1251"), "a.html"))
    assert encoding(b"\0\1\2" * 40) is None and encoding("Straße".encode()[:-2]) == "utf-8"  # ein angeschnittenes Zeichen am Ende ist kein Fehler
    assert sniff_kind(b"MZ\x90\0\3" + b"\0\xff" * 200, "setup.exe") == "binary"


def test_locked_files_say_what_is_wrong():
    for raw, name in ((samples.ole({"EncryptedPackage": bytes(40), "EncryptionInfo": b"x"}), "a.docx"), (samples.ole({"WordDocument": bytes(10) + b"\0\1" + bytes(600)}), "a.doc"),
                      (samples.packed({"META-INF/manifest.xml": "<m><encryption-data/></m>", "content.xml": "x"}), "a.odt")):
        with pytest.raises(ParseError, match="Passwort"):
            parse(raw, name)


def test_pictures_reach_the_model_upright_and_in_a_format_it_knows():
    Image = pytest.importorskip("PIL.Image")
    from stan.documents.ocr import plain
    img = Image.new("RGB", (40, 20), "red")
    exif = Image.Exif()
    exif[0x0112] = 6  # gedreht aufgenommen
    b, w, p = io.BytesIO(), io.BytesIO(), io.BytesIO()
    img.save(b, "JPEG", exif=exif)
    img.save(w, "WEBP")
    img.save(p, "PNG")
    data, mime = plain(b.getvalue())
    assert mime == "image/jpeg" and Image.open(io.BytesIO(data)).size == (20, 40)
    assert plain(w.getvalue())[1] == "image/jpeg" and plain(p.getvalue()) == (p.getvalue(), "image/png") and plain(b"kaputt") == (b"kaputt", "image/jpeg")


def test_a_heading_across_the_whole_word_table_keeps_the_columns():
    def cell(text, over=""):
        return f"<w:tc><w:tcPr>{over}</w:tcPr><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:tc>"
    rows = [cell("Preisliste 2027", '<w:gridSpan w:val="3"/>'), cell("Name") + cell("Preis") + cell("Ort"), cell("Stuhl") + cell("49") + cell("Kiel") + cell("nur hier")]
    body = "".join(f"<w:tr>{r}</w:tr>" for r in rows)
    data = samples.packed({"[Content_Types].xml": "<Types/>", "word/document.xml": f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:tbl>{body}</w:tbl></w:body></w:document>'})
    got = parse(data, "preise.docx").tables[0]
    assert got.columns == ["Preisliste 2027", "", "", "spalte_4"] and got.rows[1] == ["Stuhl", "49", "Kiel", "nur hier"]


def test_a_table_without_content_is_refused():
    from stan.documents.make import make
    for fmt in ("csv", "xlsx"):
        with pytest.raises(ValueError):
            make(fmt, "|  |  |\n|---|---|")


@pytest.mark.parametrize("fmt", ["pdf", "docx", "pptx", "xlsx", "csv", "txt"])
def test_stars_and_lines_that_are_no_formatting_stay(fmt):
    from stan.documents.make import make
    cells = ["5 * 3 * 2 = 30", "Preis*", "Unterschrift: ________", "**fett** und *schräg*"]
    text = "| Text | Zahl |\n|---|---|\n" + "\n".join(f"| {c} | {i} |" for i, c in enumerate(cells)) if fmt in ("xlsx", "csv") else "# Titel\n\n" + "\n\n".join(cells)
    got = parse(make(fmt, text), f"a.{fmt}")
    all_ = "\n".join([s.text for s in got.segments] + [str(r[0]) for t in got.tables for r in t.rows]).replace("\xa0", " ")
    assert all(x in all_ for x in ["5 * 3 * 2 = 30", "Preis*", "Unterschrift: ________", "fett und schräg"]), all_
