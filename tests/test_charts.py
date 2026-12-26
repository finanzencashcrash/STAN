"""Diagramme, Bilder in Dokumenten und Präsentationen."""

from __future__ import annotations

import io
import json
import zipfile

import pymupdf
import pytest
from conftest import FakeLLM

from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.documents.chart import KINDS, annotate, annotation, draw, said, shape, ticks
from stan.documents.make import make


@pytest.fixture()
def e(tmp_path):
    return evaluate.Env(tmp_path, llm=FakeLLM())


def call(e, tool, **a):
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], actions=[], ordered=True)
    return json.loads(run_tool(c, tool, a)), c


def colors(png: bytes) -> set:
    p = pymupdf.Pixmap(png)
    return {p.pixel(x, y) for x in range(0, p.width, 3) for y in range(0, p.height, 3)}


@pytest.mark.parametrize("kind", ["", *KINDS])
def test_every_kind_draws(kind):
    rows = [[i, i * 1.5, 40 - i] for i in range(1, 21)]
    png = draw(["x", "a", "b"], rows, kind, "Titel mit Umlauten: Übersicht", "€")
    p = pymupdf.Pixmap(png)
    assert (p.width, p.height) == (1600, 1000) and (0x25, 0x7d, 0xe0) in colors(png)


@pytest.mark.parametrize("rows", [
    [["a", 0]], [["a", None], ["b", 3]], [["a", -5], ["b", -1]], [["2026-01-01", 1]], [["2026-01-01", 5], ["2026-01-01", 5]], [["a", 1e12], ["b", 1]], [["a", 1e-9]], [["", "1.234,50 €"], [None, "7 %"]],
    [["x" * 300, 3]], [[i, 1] for i in range(300)], [["2020-01-01", 1], ["2090-01-01", 2]]])
def test_odd_values_still_draw(rows):
    for kind in ["", *KINDS]:
        try:
            assert draw(["x", "y"], rows, kind, "t").startswith(b"\x89PNG")
        except ValueError as exc:
            assert len(str(exc)) > 15  # ein Satz, mit dem das Modell etwas anfangen kann


def test_scales_and_german_numbers():
    assert ticks(0, 97) == [0, 20, 40, 60, 80, 100] and ticks(-80, 210) == [-100, -50, 0, 50, 100, 150, 200, 250] and ticks(5, 5)[0] <= 5 <= ticks(5, 5)[-1]
    assert [said(x) for x in (1234, 1234567, 2.5, 0, 17.5)] == ["1.234", "1,23 Mio.", "2,50", "0", "17,5"]


def test_long_tables_become_one_series_per_category():
    d = shape(["Monat", "Art", "Betrag"], [["Jan", "Essen", 10], ["Jan", "Miete", 5], ["Feb", "Essen", 7], ["Feb", "Essen", 1]], "")
    assert d.x == ["Jan", "Feb"] and d.series == [("Essen", [10, 8]), ("Miete", [5, None])]
    d = shape(["m", *"abcdefghijk"], [["Jan", *range(1, 12)]], "gestapelt")
    assert len(d.series) == 8 and d.series[-1] == ("Andere (4)", [10])
    with pytest.raises(ValueError, match="zu viele"):
        shape(["m", *"abcdefghijk"], [["Jan", *range(1, 12)]], "linie")


def test_the_numbers_travel_with_the_picture(e):
    csv = e.app.documents.process("owner", e.app.documents.receive("owner", "ausgaben.csv", "Monat;Betrag\n2026-01;100\n2026-02;250,5\n".encode(), {"channel": "whatsapp"}))
    t = csv.dataset_ids[0]
    r, c = call(e, "diagramm", titel="Ausgaben 2026", art="säulen", einheit="€", dataset_id=t, sql=f"SELECT monat, betrag FROM {t} ORDER BY monat")
    doc = r["ergebnis"]["document_id"]
    assert r["ergebnis"]["werte"] == 2 and c.files[0][0] == "Ausgaben 2026.png" and c.files[0][2] == "image/png"
    assert "2026-02 | 250.5" in annotation(c.files[0][1]) and "2026-02 | 250.5" in call(e, "read_document", document_id=doc)[0]["text"]
    pdf, c = call(e, "create_file", filename="Bericht", format="pdf", content=f"# Bericht\n\nSo lief es:\n![Ausgaben]({doc})\n\nEnde.")
    page = pymupdf.open("pdf", c.files[0][1])[0]
    assert len(page.get_images()) == 1 and "Ausgaben" in page.get_text() and "Ende." in page.get_text() and "![" not in page.get_text()
    word, c = call(e, "create_file", filename="Bericht", format="docx", content=f"# Bericht\n![Ausgaben]({doc})\nEnde.")
    assert f"word/media/{doc}.png" in zipfile.ZipFile(io.BytesIO(c.files[0][1])).namelist()
    assert "D99" in call(e, "create_file", filename="x", format="pdf", content="![a](D99)")[0]["fehler"]


def test_values_can_be_typed_in(e):
    r, _ = call(e, "diagramm", titel="Noten", daten="| Fach | Note |\n|---|---|\n| BWL | 1,7 |\n| Mathe | 2,3 |")
    assert r["ergebnis"]["werte"] == 2
    r, _ = call(e, "diagramm", titel="Noten", daten="Fach,Note\nBWL,1.7\n")
    assert r["ergebnis"]["werte"] == 1
    assert "Es fehlen die Werte" in call(e, "diagramm", titel="Leer")[0]["fehler"]


def test_annotation_survives_and_foreign_pictures_have_none():
    png = draw(["a", "b"], [["x", 1]])
    assert annotation(png) == "" and annotation(annotate(png, "äöü €")) == "äöü €" and annotation(b"kein bild") == ""


SLIDES = """# Lernpsychologie
Timo, Dezember 2026

## Warum wir vergessen
- **Ebbinghaus**: Kurve fällt schnell
- Wiederholen hilft
Notiz: hier die Geschichte erzählen

## Zahlen
| Tag | Behalten |
|---|---|
| 1 | 33 % |
| 7 | 21 % |

## Viel Text
""" + "\n".join(f"- Punkt {i}" for i in range(20))


def test_slides_are_real_slides(e):
    from pptx import Presentation
    r, c = call(e, "create_file", filename="Vortrag", format="pptx", content=SLIDES)
    assert r["ergebnis"]["datei"] == "Vortrag.pptx"
    s = list(Presentation(io.BytesIO(c.files[0][1])).slides)
    assert [x.shapes.title.text_frame.text for x in s] == ["Lernpsychologie", "Warum wir vergessen", "Zahlen", "Viel Text", "Viel Text (weiter)"]
    assert s[1].notes_slide.notes_text_frame.text == "hier die Geschichte erzählen" and s[1].placeholders[1].text_frame.paragraphs[0].runs[0].font.bold
    assert [sh.table.cell(1, 1).text for sh in s[2].shapes if sh.has_table] == ["33 %"]
    assert "Ebbinghaus" in call(e, "read_document", document_id=r["ergebnis"]["document_id"])[0]["text"]
    new, _ = call(e, "edit_document", document_id=r["ergebnis"]["document_id"], ersetzen=[{"alt": "Wiederholen hilft", "neu": "Abfragen hilft mehr"}])
    assert "Abfragen hilft mehr" in call(e, "read_document", document_id=new["ergebnis"]["document_id"])[0]["text"]


def test_slides_need_something_to_show():
    with pytest.raises(ValueError):
        make("pptx", "")
