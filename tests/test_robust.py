"""Was beim Dauerbeschuss (bench/beschuss.py) auffiel: kaputte Dateien, unsinnige Angaben, unverständliche Meldungen. Dazu die neuen Dateiarten."""

import io
import json
import re
import zipfile

import pytest

from conftest import FakeLLM
from stan import evaluate
from stan.agent.inputs import InputError, check_dates, clean, date_fields
from stan.agent.tools import TOOLS, TurnContext, run_tool
from stan.calc import finance
from stan.documents.make import make
from stan.documents.parsers import ParseError, parse, sniff_kind
from stan.retrieval.search import ranking
from stan.util import reason


@pytest.fixture()
def e(tmp_path):
    return evaluate.Env(tmp_path, llm=FakeLLM())


def ctx(e):
    return TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], actions=[])


def text_of(data: bytes, name: str) -> str:
    d = parse(data, name)
    return "\n".join([s.text for s in d.segments] + [str(t.rows) for t in d.tables])


def packed(files: dict[str, bytes | str]) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()


# ---------------- Dateien ----------------
def test_new_kinds_of_files():
    mail = b"From: Keller <k@uni.example>\r\nTo: ich@example.org\r\nSubject: =?utf-8?q?Pr=C3=BCfung?=\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nRaum 204 um 9 Uhr.\r\n"
    assert "Prüfung" in text_of(mail, "a.eml") and "Raum 204" in text_of(mail, "a.eml")
    ics = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nSUMMARY:Zahnarzt\r\nDTSTART:20270115T090000\r\nLOCATION:Kiel\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    assert re.search(r"Zahnarzt[\s\S]*Kiel|Kiel[\s\S]*Zahnarzt", text_of(ics, "t.ics"))
    assert "+49 431 1234" in text_of(b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Anna Muster\r\nTEL:+49 431 1234\r\nEND:VCARD\r\n", "k.vcf")
    epub = packed({"mimetype": "application/epub+zip", "META-INF/container.xml": '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="o.opf"/></rootfiles></container>',
                   "o.opf": '<package xmlns="http://www.idpf.org/2007/opf"><manifest><item id="a" href="k1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="a"/></spine></package>',
                   "k1.xhtml": "<html><body><h1>Kapitel 1</h1><p>Der Anfang.</p></body></html>"})
    assert "Der Anfang." in text_of(epub, "buch.epub")
    z = packed({"brief.txt": "Hallo aus dem Archiv", "tabelle.csv": "a;b\n1;2\n", "bild.png": b"\x89PNG\r\n\x1a\n"})
    assert sniff_kind(z, "x.zip") == "archive" and "Hallo aus dem Archiv" in text_of(z, "x.zip") and "bild.png" in text_of(z, "x.zip")


@pytest.mark.parametrize("kind", ["docx", "xlsx"])
def test_what_is_left_of_a_broken_file_is_read(kind):
    whole = make(kind, "\n\n".join(f"Absatz {i} mit eigenem Inhalt Nummer {i * 7}" for i in range(400)) if kind == "docx" else "| A | B |\n|---|---|\n" + "\n".join(f"| Zeile {i} | {i * 7} |" for i in range(400)))
    assert "eile 3" in text_of(whole[:int(len(whole) * .8)], f"x.{kind}") or "Absatz 3" in text_of(whole[:int(len(whole) * .8)], f"x.{kind}")


@pytest.mark.parametrize("data, name", [(b"%PDF-1.7\nkaputt", "a.pdf"), (b"PK\x03\x04 kaputt", "a.docx"), (b"PK\x03\x04 kaputt", "a.xlsx"), (b"PK\x03\x04", "a.zip")])
def test_a_hopeless_file_says_so_in_words(data, name):
    with pytest.raises(ParseError) as x:
        parse(data, name)
    assert re.search("beschädigt|unvollständig|lesbar|kein", str(x.value)) and "Error" not in str(x.value)


def test_odd_line_ends_in_a_table():
    assert "1" in text_of(b"a;b\r1;2\r3;4\r", "x.csv")


# ---------------- Angaben ----------------
def test_dates_that_do_not_exist():
    fields = date_fields(TOOLS["set_reminder"].schema(type("C", (), {"app": None})()))
    assert "date" in fields and "text" not in fields
    check_dates({"date": "2028-02-29", "text": "2027-02-30"}, fields)
    with pytest.raises(InputError, match="28 Tage"):
        check_dates({"date": "2027-02-29"}, fields)
    assert clean({"a": ["x\x00y\ud800z"]}) == {"a": ["xyz"]}


def test_every_tool_explains_a_bad_date(e):
    r = json.loads(run_tool(ctx(e), "calendar_list", {"from": "2027-02-31"}))
    assert "Februar 2027" in r["fehler"] and "ValueError" not in r["fehler"]


def test_causes_are_readable():
    assert "Error" not in reason(finance.CalcError("Geht nicht")) and reason(FileNotFoundError(2, "No such file or directory", "/x/y")).count("/x/y") == 1
    with pytest.raises(finance.CalcError):
        finance.run("npv", {"rate": "zehn", "cashflows": None})


def test_line_breaks_cannot_break_a_mail(e):
    m = e.app.google.build_mime("a@b.example", "Betreff\r\nX: y", "Text")
    assert m["Subject"] == "Betreff X: y" and m["X"] is None


def test_forgetting_a_lesson_on_a_fresh_install(e):
    assert "no such table" not in run_tool(ctx(e), "selbstkontrolle", {"was": "lehre_loeschen", "nr": 5})


# ---------------- Suche ----------------
def test_search_finds_compounds_and_prefers_what_covers_the_question(e):
    s = e.app.search("owner")
    rows = {"D91": "Die Schmalspurbahn wurde 1903 eröffnet und fuhr bis 1950.", "D92": "Bahn, Bahn, Bahn: Der Bahnhof liegt an der Bahn.", "D93": "Die Kaution beträgt 900 Euro."}
    for k, v in rows.items():
        s._replace(k, [(f"{k}:1", "segment", k, k, "page:1", "Text", v, "active")])
    hit = s.search("Wann wurde die Schmalspurbahn eröffnet?")[0]
    assert hit.document_id == "D91" and hit.covers > 0.9 and "1903" in hit.excerpt(60)
    assert s.search("Schmalspur Eröffnung")[0].document_id == "D91" and s.search("Bahn 1903")[0].document_id == "D91"
    assert ranking([], {}, 0) == {}
