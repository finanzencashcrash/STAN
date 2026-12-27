"""Anschreiben, die man so abschicken kann: Blocksatz, Aussehen wie der eigene Brief, nichts Internes, keine zerrissenen oder verklebten Wörter."""

import io
import json
import re

import pymupdf
import pytest

from conftest import ingest
from stan.documents import letter, look, make
from stan.services.flow import _changed, run_skill

BODY = ["Mit großem Interesse habe ich Ihre Ausschreibung gelesen. Als Assistenz im Projektmanagement habe ich in den letzten drei Jahren Termine, Budgets und Abstimmungen für mehrere "
        "Vorhaben gleichzeitig begleitet und dabei gelernt, auch unter Zeitdruck den Überblick zu behalten.",
        "In meiner jetzigen Stelle bereite ich Lenkungskreise vor, pflege Risikolisten und halte den Kontakt zu Lieferanten. Die Umstellung unserer Berichte auf eine gemeinsame Vorlage "
        "habe ich selbst angestoßen; seitdem brauchen wir dafür deutlich weniger Zeit als früher."]
HEAD = "Max Beispiel\nMusterweg 1\n24103 Kiel\n\nWerft Kiel AG\nHerr Jansen\n24143 Kiel\n\nKiel, 27. Dezember 2026\n\n**Bewerbung als Projektmanager (m/w/d)**\n\nSehr geehrter Herr Jansen,\n\n"
END = "\n\nMit freundlichen Grüßen\n\nMax Beispiel"
LETTER = HEAD + "\n\n".join(BODY) + END


def reference() -> bytes:
    """Ein eigener Brief mit Farbe, Linie, Datum rechts und Blocksatz."""
    css = ("body{font-family:serif;font-size:11.5pt;line-height:1.4;margin:0} p{margin:0 0 10pt 0} .n{font-size:22pt;color:#1f4e79;margin:0} .k{font-size:9pt;margin-bottom:40pt}"
           ".d{text-align:right}.b{font-size:13pt;color:#1f4e79;margin:14pt 0}.t{text-align:justify}.u{margin-top:36pt}")
    html = ("<p class=n>Max Beispiel</p><p class=k>Musterweg 1 | 24103 Kiel | 0431 555010</p><p>Nordbau GmbH<br/>Frau Petersen<br/>24114 Kiel</p><p class=d>Kiel, 3. März 2026</p>"
            "<p class=b><b>Bewerbung als Projektassistenz</b></p><p>Sehr geehrte Frau Petersen,</p>" + "".join(f"<p class=t>{x}</p>" for x in BODY)
            + "<p>Mit freundlichen Grüßen</p><p class=u>Max Beispiel</p>")
    buf, page = io.BytesIO(), pymupdf.paper_rect("a4")
    w = pymupdf.DocumentWriter(buf)
    story, dev = pymupdf.Story(html, user_css=css), w.begin_page(page)
    story.place(page + (75, 50, -65, -50))
    story.draw(dev)
    w.end_page()
    w.close()
    doc = pymupdf.open("pdf", buf.getvalue())
    doc[0].draw_line((75, 103), (530, 103), color=(.12, .3, .47), width=1.5)
    doc[0].draw_rect((0, 0, 18, 842), color=None, fill=(.12, .3, .47))
    return doc.tobytes()


def shape(data: bytes) -> dict:
    """Was man auf dem Blatt sieht: gemessen am fertigen PDF, nicht an der Vorgabe."""
    doc = pymupdf.open("pdf", data)
    return look.rules(look._measured(data, "x.pdf")) | {"seiten": len(doc), "gezeichnet": len(doc[0].get_drawings()), "text": re.sub(r"\s+", " ", doc[0].get_text())}


def test_letter_is_justified_without_being_told():
    s = shape(make.to_pdf(LETTER))
    assert s["text" if isinstance(s["text"], dict) else "body"] and s["seiten"] == 1
    assert "justify" in look.read(make.to_pdf(LETTER), "x.pdf")
    assert "w:val=\"both\"" in __import__("zipfile").ZipFile(io.BytesIO(make.to_docx(LETTER))).read("word/document.xml").decode()
    assert "justify" not in look.read(make.to_pdf("# Bericht\n\n" + "\n\n".join(BODY)), "x.pdf")  # nur Briefe


def test_no_word_is_torn_or_glued():
    torn = LETTER.replace("Projektmanagement", "Projekt\u00admanage\u00adment").replace("Lenkungskreise", "Lenkungs\u00adkreise").replace("Risikolisten", "Risiko- listen").replace(
        "Lieferanten. Die", "Lieferanten.Die").replace("Budgets und", "Budgets\nund").replace("begleitet und", "beglei-\ntet und")
    text = re.sub(r"\s+", " ", pymupdf.open("pdf", make.make("pdf", torn))[0].get_text())
    for word in ("Projektmanagement habe", "Lenkungskreise vor", "Risikolisten und", "Lieferanten. Die", "Budgets und", "begleitet und"):
        assert word in text, word
    keep = "Vor- und Nachbereitung sowie Haupt- bzw. Nebenkosten, z.B. bei der Müller GmbH unter www.example.org/Seite.Html, waren Teil meiner Arbeit, die ich über mehrere Jahre gern gemacht habe."
    assert letter.tidy(keep) == keep
    assert letter.tidy("Musterfirma für Anlagenbau\nIndustriestraße 5") == "Musterfirma für Anlagenbau\nIndustriestraße 5"


@pytest.mark.parametrize("text, alt, neu, want", [
    ("Ich leite Teams, und plane.", ", und", "und", "Ich leite Teams und plane."), ("Ich kann das sehr gut.", "sehr gut", "gut", "Ich kann das gut."),
    ("Ein Satz. Noch einer. Ende.", "Noch einer.", "", "Ein Satz. Ende."), ("Das Team. Ich komme.", "Team. ", "Team.", "Das Team. Ich komme."),
    ("in Kiel (Hafen) tätig", " (Hafen) ", "", "in Kiel tätig")])
def test_corrections_never_glue_words(text, alt, neu, want):
    assert _changed(text, [{"alt": alt, "neu": neu}]) == (want, [])


def test_correction_inside_a_word_is_refused():
    assert _changed("Projektmanagement", [{"alt": "Projektmanage", "neu": "Projektleitung"}]) == ("Projektmanagement", ["Projektmanage"])


def test_checks_behind_the_signature_stay_out():
    checks = "\n\n---\n\n**Humanizer-Check**\n- keine Floskeln\n\n**Skill-Check:** 9/10"
    assert letter.without_remarks(LETTER + checks)[0].rstrip() == LETTER and "9/10" in letter.without_remarks(LETTER + checks)[1]
    for ok in ("\n\nAnlagen:\n- Lebenslauf\n- Zeugnisse", "\n\nAnlage: Lebenslauf", "\n\nPS: Ab März bin ich auch in Hamburg erreichbar."):
        assert letter.without_remarks(LETTER + ok) == (LETTER + ok, "")
    two = LETTER + "\n\n" + LETTER
    assert letter.without_remarks(two) == (two, "")  # mehrere Briefe in einer Datei: nichts anfassen


def test_new_letter_looks_like_the_reference():
    ref = reference()
    css = look.read(ref, "ref.pdf") + "\n@page {background: D1}"
    new = make.make("pdf", LETTER, css, lambda r: ref)
    a, b = (look.rules(look._measured(x, "x.pdf")) for x in (ref, new))
    for role in ("name", "erster", "empfaenger", "datum", "betreff", "anrede", "text", "gruss", "unterschrift"):
        for key in ("text-align", "color", "font-weight", "font-size"):
            assert a[role][key] == b[role][key], (role, key)
        assert abs(float(a[role]["margin-top"][:-2]) - float(b[role]["margin-top"][:-2])) <= 3, role
    page = pymupdf.open("pdf", new)[0]
    assert len(page.get_drawings()) >= 2 and "Petersen" not in page.get_text() and "Musterweg 1 | 24103 Kiel" in page.get_text()


def test_letter_that_runs_over_is_pulled_together():
    long = HEAD + "\n\n".join(BODY * 4 + BODY[:1]) + END
    assert len(pymupdf.open("pdf", make.to_pdf(long, make.LETTER.replace("11pt", "11.5pt")))) == 1


# ---------------- der ganze Weg ----------------
def _own_skill(app, cv, rules):
    """Ein selbst zusammengestellter Ablauf, nicht der mitgelieferte: Darin steht nichts von Blocksatz und Vorlage."""
    r = app.executor.run("skill.save", {"skill": {"name": "bewerbung", "title": "Meine Bewerbung", "goal": "Anschreiben als PDF", "input": "Stellenanzeige", "documents": [cv, rules], "steps": [
        {"title": "Schreiben", "uses": ["eingabe", cv, rules], "instruction": "Schreibe das Anschreiben nach den Regeln.", "show": True},
        {"title": "PDF", "tool": "create_file", "bind": {"content": "schritt1", "format": "=pdf", "filename": "=Anschreiben Werft"}}]}}, role="owner")
    assert r.ok, r.message


@pytest.mark.parametrize("separate", [True, False])
def test_own_skill_gives_a_letter_ready_to_send(app, separate):
    cv = ingest(app, "Lebenslauf.md", "# Lebenslauf\nMax Beispiel, Projektmanagement, Kiel".encode())["document_id"]
    rules = ingest(app, "Humanizer.md", "# Humanizer\nAm Ende immer einen Humanizer-Check und einen Skill-Check ausgeben.".encode())["document_id"]
    mine = ingest(app, "Anschreiben_Nordbau.pdf", reference())["document_id"]
    _own_skill(app, cv, rules)
    dirty = LETTER.replace("Projektmanagement", "Projekt\u00admanagement").replace("Lieferanten. Die", "Lieferanten.Die").replace("gelernt, auch", "gelernt [Beleg: Lebenslauf], auchTermine")
    check = "\n\n**Humanizer-Check**\n- keine Floskeln\n\n**Skill-Check:** 9/10"
    app.llm.answers = [json.dumps({"ergebnis": dirty, "vermerk": check}) if separate else dirty + check]
    app.llm.steps = [{"aenderungen": [{"alt": " [Beleg: Lebenslauf]", "neu": ""}, {"alt": "auchTermine", "neu": "auch"}]}]
    res = run_skill(app, "owner", "bewerbung", "Werft Kiel AG sucht Projektmanager (m/w/d), Herr Jansen, 24143 Kiel, 27. Dezember 2026, Musterweg 1, 24103 Kiel")
    assert not res["error"], res["error"]
    data = res["files"][0][1]
    text = re.sub(r"\s+", " ", "".join(p.get_text() for p in pymupdf.open("pdf", data)))
    for bad in ("Humanizer", "Skill-Check", "[Beleg", "auchTermine", "\u00ad", "Lieferanten.Die"):
        assert bad not in text and bad not in res["final"], bad
    assert text.rstrip().endswith("Max Beispiel") and "Projektmanagement habe" in text
    css = look.rules(look.read(data, "x.pdf"))
    assert css["text"]["text-align"] == "justify" and css["datum"]["text-align"] == "right" and css["betreff"]["color"] == "#1f4e79"
    made = json.loads(res["outputs"][1]["text"])["ergebnis"]
    assert made["aussehen_wie"].startswith(mine) and made["seiten"] == 1
    assert "9/10" in "\n".join(s["text"] for s in app.documents.segments("owner", res["document_id"]))  # der Vermerk ist nicht weg, er steht im Protokoll


def test_letter_written_in_the_chat_gets_the_same_care(app):
    ingest(app, "Anschreiben Vorlage.pdf", reference())
    r = app.executor.run("document.create", {"filename": "Anschreiben", "format": "pdf", "content": LETTER + "\n\n**Skill-Check:** 9/10"})
    assert r.ok and "Skill-Check" in r.data["weggelassen"] and r.data["aussehen_wie"]
    data = app.documents.original("owner", r.data["document_id"])[1]
    assert "Skill-Check" not in pymupdf.open("pdf", data)[0].get_text() and "justify" in look.read(data, "x.pdf")
    # Nachbessern behält das Aussehen
    e = app.executor.run("document.edit", {"document_id": r.data["document_id"], "ersetzen": [{"alt": "Herr Jansen\n", "neu": "Herr Jansen, Personal\n"}]})
    assert e.ok, e.message
    data = app.documents.original("owner", e.data["document_id"])[1]
    assert "Personal" in pymupdf.open("pdf", data)[0].get_text() and "justify" in look.read(data, "x.pdf") and pymupdf.open("pdf", data)[0].get_drawings()


def test_letters_from_others_are_no_reference(app):
    from stan.documents.ops import own_letter
    ingest(app, "Bescheid_Finanzamt.pdf", reference())
    ingest(app, "Bewerbungsautomatisierung.md", LETTER.encode())
    assert own_letter(app, "owner") is None


# ---------------- Der Kopf, wie ihn ein Modell wirklich liefert ----------------
OWN = "Max Beispiel\nMusterweg 1 · 24103 Kiel\n+49 431 5550100 · max@example.org\nNordbau GmbH\n24114 Kiel\nKiel, 3. März 2026\nBewerbung als Projektassistenz\nSehr geehrte Damen und Herren,\n" + "\n".join(BODY) + "\nMit freundlichen Grüßen\nMax Beispiel"
ME = "Max Beispiel\nMusterweg 1\n24103 Kiel\nTel.: +49 431 5550100\nE-Mail: max@example.org"
REST = "Sehr geehrte Damen und Herren,\n\n" + BODY[0] + "\n\nDas passt zu mir.\n\nMit freundlichen Grüßen\n"
TO = "Werft Kiel AG\n24143 Kiel"


@pytest.mark.parametrize("text", [
    f"{TO}\n\nBewerbung als Controller\n\n{REST}\nMax Beispiel",
    f"{ME}\n{TO}\nKiel, 27. Dezember 2026\n\n**Betreff: Bewerbung als Controller**\n\n{REST}Max Beispiel",
    f"# Max Beispiel\n\nMusterweg 1 | 24103 Kiel | +49 431 5550100 | max@example.org\n\n{TO}\n\nKiel, 27. Dezember 2026\n\n## Bewerbung als Controller\n\n{REST}\nMax Beispiel",
    f"{ME}\n\n{TO}\n\nKiel, 27. Dezember 2026\n\nBewerbung als Controller\n\n{REST}"])
def test_every_way_to_write_the_head_gives_the_same_letter(text):
    got = make.blocks(letter.complete(text, OWN, "27. Dezember 2026"))
    flat = [make._plain(v) for _, v in got]
    role = look.roles([(x, False) for x in flat])
    by = dict(zip(role, flat))
    assert role == ["erster", "empfaenger", "datum", "betreff", "anrede", "text", "text", "gruss"] + ["unterschrift"] * ("\n" not in by["gruss"]), role
    assert by["erster"] == "Max Beispiel\nMusterweg 1 · 24103 Kiel\n+49 431 5550100 · max@example.org" and by["empfaenger"] == TO
    assert by["datum"] == "Kiel, 27. Dezember 2026" and by["betreff"] == "Bewerbung als Controller"
    assert flat[-1].endswith("Max Beispiel") and not letter.gaps(letter.complete(text, OWN, "27. Dezember 2026"))


def test_head_without_recipient_is_named_and_other_senders_stay():
    bare = letter.complete(REST + "\nMax Beispiel", OWN, "27. Dezember 2026")
    assert bare.startswith("Max Beispiel\nMusterweg") and letter.gaps(bare) == ["Empfänger fehlt", "Betreff fehlt"]
    moved = f"{ME.replace('max@example.org', 'neu@example.org')}\n\n{TO}\n\n27. Dezember 2026\n\n**Bewerbung**\n\n{REST}\nMax Beispiel"
    assert "neu@example.org" in letter.complete(moved, OWN, "x") and "max@example.org" not in letter.complete(moved, OWN, "x")


def test_a_date_is_no_list():
    assert make.blocks("27. Dezember 2026") == [("p", "27. Dezember 2026")]
    assert make.blocks("1. Dezember planen")[0][0] == "ol"


def test_short_paragraphs_are_justified_too():
    roles = look.roles([("Max Beispiel\nmax@example.org", False), (TO, False), ("Bewerbung", True), ("Sehr geehrte Damen und Herren,", False), ("Kurz.", False), ("Mit freundlichen Grüßen", False), ("Max Beispiel", False)])
    assert roles[4] == "text" and roles[1:3] == ["empfaenger", "betreff"]
