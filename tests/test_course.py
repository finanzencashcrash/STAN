"""Lernkurse: Buch zerlegen, vorbereiten, im Takt fragen, abwechseln, erklären, Probeklausur."""

import json
import time
from datetime import datetime, timedelta

import pytest

from conftest import FakeLLM, ingest
from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.llm.client import LLMUnavailable
from stan.ops.ledger import KINDS
from stan.services.worker import Worker
from stan.util import BERLIN

NOON = datetime.now(BERLIN).replace(hour=12, minute=0, second=0, microsecond=0)


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    e.wa.replier = lambda to: (lambda text: e.wa.send_text(to, text))
    e.conv()
    return e


def book(chapters=4, pages=2):
    import pymupdf
    doc, toc = pymupdf.open(), []
    for c in range(1, chapters + 1):
        for p in range(pages):
            pg = doc.new_page()
            y = 60
            for line in [f"{c} Kapitel Thema{c}"] + [f"Der Begriff B{c} bedeutet auf dieser Seite genau {c}{p} Tage Puffer im Plan, Zeile {i} im Text." for i in range(45)]:
                pg.insert_text((50, y), line, fontsize=9)
                y += 15
        toc.append([1, f"{c} Thema{c}", (c - 1) * pages + 1])
    doc.set_toc(toc)
    return doc.tobytes()


def lesson(n=3, **kw):
    def make(messages):
        unit = messages[-1]["content"].split("Einheit: ")[1].split("\n")[0]
        loc = messages[-1]["content"].split("[page:")[1].split("]")[0] if "[page:" in messages[-1]["content"] else None
        cards = [{"art": "anwendung" if i == n - 1 else "wissen", "frage": f"Frage {i}: was ist wichtig bei {unit}?", "antwort": "Puffer einplanen", **({"fundstelle": f"page:{loc}"} if loc else {})} for i in range(n)]
        return {"worum": f"Hier geht es um {unit.split(', ')[-1]}.", "erklaerung": "Ein Puffer ist Zeitreserve.\n\nPuffer schützt den Plan.", "beispiel": "Ein Umzug: ein Tag extra.",
                "merken": ["Puffer = Reserve"], "karten": cards} | kw
    return make


def tool(e, **a):
    return json.loads(run_tool(TurnContext(e.app, e.conv(), "owner", "runtime", 3000), "lernkurs", a))


def say(e, **a):
    ctx = TurnContext(e.app, e.conv(), "owner", "runtime", 3000)
    run_tool(ctx, "lernkurs", a)
    return ctx.final[0]


def work(e, times=20):
    w = Worker(e.app)
    for _ in range(times):
        got = e.app.ledger.acquire("t", kinds=["course"], lease_s=600)
        if not got:
            return
        w.run_task(*got)


def spanish(e, title="Spanisch"):
    e.app.llm.steps = [{"einheiten": [f"{title} {i}" for i in range(6)]}, lesson(), lesson()]
    r = tool(e, was="anlegen", titel=title, ziel="Anfänger, Urlaub")
    assert r["status"] == "erledigt", r
    work(e)
    return r["ergebnis"]["kurs"]


def pm(e, **a):
    did = ingest(e.app, "Projektmanagement.pdf", book())["document_id"]
    e.app.llm.steps = [lesson(), lesson()]
    r = tool(e, was="anlegen", titel="Projektmanagement", document_id=did, **a)
    assert r["status"] == "erledigt", r
    work(e)
    return r["ergebnis"]["kurs"]


def quiz(e, *kurse):
    """Der Owner will abgefragt werden: Alles Vorbereitete war dran, im Takt kommen Fragen."""
    for c in e.app.courses.list():
        for u in e.app.courses.units(c, "bereit"):
            e.app.courses.open(c, u)
    tool(e, was="takt", art="fragen", alle_minuten=60)


def ask(e, n=0):
    """Was im Takt kommt, n Stunden später."""
    e.wa.texts.clear()
    e.app.sessions.set_state(e.conv().conv_id, {})
    assert e.app.courses.tick(NOON + timedelta(hours=n)), n
    return e.wa.texts[-1]


def test_book_becomes_units_by_chapter_and_only_the_next_ones_are_prepared(e):
    exam = (datetime.now(BERLIN) + timedelta(days=30)).date().isoformat()
    ku = pm(e, pruefung=exam)
    c = e.app.courses.get(ku)
    units = e.app.courses.units(c)
    assert list(dict.fromkeys(u["chapter"] for u in units)) == ["1 Thema1", "2 Thema2", "3 Thema3", "4 Thema4"]
    assert [u["status"] for u in units].count("bereit") == 2 and "course" in KINDS
    covered = [x for u in units for x in json.loads(u["locators"])]
    assert set(covered) == {f"page:{i}" for i in range(1, 9)}
    o = tool(e, was="zeigen")["kurse"][0]
    assert "Noch 30 Tage" in o["tempo"] and o["karten"] == 0  # Karten einer Einheit zählen erst, wenn sie dran war
    assert "Netz" not in o["nächste_einheit"]


def test_long_sections_are_split_without_losing_text(e):
    text = "\n\n".join(f"Absatz {i}: " + "Inhalt über Risiken und Pläne. " * 12 for i in range(80))
    did = ingest(e.app, "Lang.txt", text.encode())["document_id"]
    c = e.app.courses.create("owner", "Lang", did)
    got = "\n".join(s["text"] for u in e.app.courses.units(c) for s in e.app.courses.source(c, u))
    assert all(f"Absatz {i}:" in got for i in range(80))


def test_a_course_teaches_and_does_not_quiz(e):
    pm(e)
    assert not e.app.courses.tick(NOON.replace(hour=3))  # nachts nicht
    first = ask(e)
    for part in ("Projektmanagement, Einheit 1 von", "1 Thema1", "Hier geht es um", "Ein Puffer ist Zeitreserve.\n\nPuffer schützt", "Beispiel", "Das Wichtigste"):
        assert part in first, part
    assert "Frage" not in first and not e.conv().state
    assert not e.app.courses.tick(NOON + timedelta(minutes=30))  # der Takt gilt
    second = ask(e, 3)
    assert "Einheit 2 von" in second and "Frage" not in second


def test_next_lesson_on_demand_and_reading_one_again(e):
    ku = pm(e)
    assert "Einheit 1 von" in say(e, was="lernen") and "Einheit 2 von" in say(e, was="lernen", kurs=ku)
    assert not e.app.courses.tick(datetime.now(BERLIN).replace(hour=12))  # gerade erst gelernt: der Takt zählt ab da
    assert "Einheit 1 von" in say(e, was="lernen", kapitel=["1"])
    assert "ein paar Minuten" in say(e, was="lernen")  # noch nichts vorbereitet: kommt von selbst, sobald sie fertig ist
    e.app.llm.steps = [lesson(), lesson()]
    work(e)
    e.wa.texts.clear()
    assert e.app.courses.tick(NOON.replace(hour=22)) and "Einheit 3 von" in e.wa.texts[-1]
    n = len(e.app.courses.units(e.app.courses.get(ku)))
    assert "bereite ich gerade vor" in say(e, was="lernen", kapitel=[str(n)])
    e.app.llm.steps = [lesson()]
    work(e, 1)
    assert f"Einheit {n} von" in e.wa.texts[-1]
    assert "nicht" in say(e, was="lernen", kapitel=["Gibt es nicht"])
    r = json.loads(run_tool(TurnContext(e.app, e.conv(), "owner", "runtime", 3000), "lernkurs", {"was": "skript"}))
    assert "fehler" not in r and "pdf" in json.dumps(r).lower()


def test_quiz_only_about_what_was_taught(e):
    pm(e)
    first = e.app.learning.start(e.conv())
    assert "erst die erste Einheit" in first and "Einheit 1 von" in first and "Frage 1/" not in first and not e.conv().state
    text = e.app.learning.start(e.conv())
    assert "Frage 1/3" in text and "Einheit 2" not in text
    units = {e.app.learning.get(i)["unit_id"] for i in e.conv().state["quiz"]["cards"]}
    assert units == {e.app.courses.units(e.app.courses.list()[0], "dran")[0]["id"]}


def test_questions_on_schedule_when_wanted(e):
    pm(e)
    tool(e, was="takt", art="fragen")
    assert "Frage" not in ask(e)  # noch nichts gelernt: erst die Einheit
    first = ask(e, 3)
    assert "Frage 0" in first and "Frage 1/1" not in first
    assert not e.app.courses.tick(NOON + timedelta(hours=6))  # die Frage ist noch offen
    e.app.llm.steps = [{"bewertung": "teilweise", "feedback": "Fast."}]
    r = e.app.agent.handle(e.conv(), "Puffer")
    assert "Teilweise" in r.text and "(S. 1)" in r.text and not e.conv().state
    assert tool(e, was="war_richtig")["status"] == "erledigt"


def test_old_courses_start_again_as_lessons(e):
    ku = pm(e)
    c = e.app.courses.get(ku)
    tool(e, was="takt", art="fragen", alle_minuten=60)
    with e.app.db.tx() as t:
        for x in ("insert", "update", "delete"):
            t.execute(f"DROP TRIGGER IF EXISTS undo_course_units_{x}")
            t.execute(f"DROP TRIGGER IF EXISTS journal_course_units_{x}")
        t.execute("ALTER TABLE course_units DROP COLUMN source")
    from stan.learning.course import Courses
    new = Courses(e.app)
    assert not new.units(c) and e.app.db.one("SELECT COUNT(*) n FROM cards WHERE course_id=?", (c["id"],))["n"]
    e.app.__dict__["courses"] = new
    assert new.rhythm()["art"] == "einheiten" and new.rhythm()["minuten"] == 60
    new.prepare_ahead()
    e.app.llm.steps = [lesson(), lesson()]
    work(e)
    assert "Einheit 1 von" in ask(e)


def test_contents_pages_and_headers_are_no_lessons_and_headings_cut_the_text():
    from stan.learning import syllabus
    body = "Ein Satz über dieses Thema mit genug Inhalt zum Lernen. " * 30
    toc = [(1, "Teil Eins", 2), (2, "1.1 Anfang", 2), (2, "1.2 Mitte", 2), (2, "1.3 Lang", 3), (3, "1.3.1 Erstens", 3), (3, "1.3.2 Zweitens", 4), (1, "Teil Zwei", 5), (1, "Teil Drei", 6), (1, "Teil Vier", 7)]
    toc = [(2, t, 1) for _, t, _ in toc] + toc
    pages = ["\n".join(f"{t} ........ (→ {p})" for _, t, p in toc[9:]), f"Teil Eins\n1.1 Anfang\nAAA {body}\n1.2\nMitte\nBBB {body}", f"1.3 Lang\n1.3.1 Erstens\nCCC {body * 3}",
             f"1.3.2 Zweitens\nDDD {body * 3}", f"Teil Zwei\nEEE {body}", f"Teil Drei\nFFF {body}", f"Teil Vier\nGGG {body}"]
    segs = [{"locator": f"page:{n}", "text": f"Mein Buch\nSeite {n} von 7\n{p}", "heading": ""} for n, p in enumerate(pages, 1)]
    us = syllabus.units(segs, toc)
    assert [u["title"] for u in us] == ["1.1 Anfang", "1.2 Mitte", "1.3 Lang, ab 1.3.1 Erstens", "1.3 Lang, ab 1.3.2 Zweitens", "Teil Zwei", "Teil Drei", "Teil Vier"]
    assert [next(m for m in "ABCDEFG" if m * 3 in u["source"]) for u in us] == list("ABCDEFG") and not any("Mein Buch" in u["source"] or "von 7" in u["source"] for u in us)


def test_unanswered_question_expires_and_other_messages_go_through(e):
    pm(e)
    quiz(e)
    ask(e)
    e.app.llm.means = {"Wie wird das Wetter?": "anderes"}
    e.app.llm.steps = [{"action": "answer", "text": "Sonnig."}]
    assert e.app.agent.handle(e.conv(), "Wie wird das Wetter?").text == "Sonnig."
    st = e.conv().state
    st["quiz"]["bis"] = time.time() - 1
    e.app.sessions.set_state(e.conv().conv_id, st)
    e.app.llm.steps = [{"action": "answer", "text": "Klar."}]
    assert e.app.agent.handle(e.conv(), "Puffer").text == "Klar." and not e.conv().state


def test_courses_alternate_and_can_be_narrowed_and_widened(e):
    a, b = pm(e), spanish(e)
    quiz(e)
    who = ["Spanisch" if "Spanisch:" in ask(e, i) else "PM" for i in range(4)]
    assert who.count("PM") == 2 and who[0] != who[1] and who[2] != who[3]
    r = tool(e, was="nur", kurse=[b])["ergebnis"]
    assert r == {"laufen_abwechselnd": ["Spanisch"], "pausieren": ["Projektmanagement"]}
    assert all("Spanisch:" in ask(e, 5 + i) for i in range(2))
    assert len(tool(e, was="alle")["ergebnis"]["laufen_abwechselnd"]) == 2
    tool(e, was="aendern", kurs=a, gewicht=3)
    order = [e.app.courses.pick()["deck"] for _ in range(8)]
    assert order.count("Projektmanagement") == 6
    assert "unbekannt" in tool(e, was="nur", kurse=["KU99"])["fehler"] and len(e.app.courses.list(status="aktiv")) == 2


def test_only_chapter_three(e):
    ku = pm(e)
    e.app.llm.steps = [lesson(), lesson()]
    r = tool(e, was="aendern", kurs=ku, kapitel=["Kapitel 3"])["ergebnis"]
    assert r["nächste_einheit"] == "3 Thema3, Teil 1"
    work(e)
    assert "3 Thema3" in ask(e)
    assert "nicht gefunden" in tool(e, was="aendern", kurs=ku, kapitel=["9"])["fehler"]
    assert "nur_kapitel" not in tool(e, was="aendern", kurs=ku, kapitel=[])["ergebnis"]


def test_explanation_keeps_the_question_open(e):
    pm(e)
    quiz(e)
    ask(e)
    e.app.llm.means = {"Hä, was ist ein Puffer?": "erklaeren"}
    e.app.llm.answers = ["Ein Puffer ist Zeitreserve."]
    r = e.app.agent.handle(e.conv(), "Hä, was ist ein Puffer?")
    assert "Zeitreserve" in r.text and "Zurück zur Frage" in r.text and e.conv().state["quiz"]
    assert "genau 10 Tage" in e.app.llm.calls[-1][1][-1]["content"]  # erklärt aus dem Buch


def test_mock_exam_shows_results_only_at_the_end(e):
    ku = pm(e)
    c = e.app.courses.get(ku)
    assert "zu wenig" in e.app.courses.exam(e.conv(), c)
    for u in e.app.courses.units(c, "bereit"):
        e.app.courses.open(c, u)
    text = e.app.courses.exam(e.conv(), c)
    assert "6 Fragen" in text
    e.app.llm.steps = [{"bewertung": v, "feedback": "x"} for v in ("richtig", "falsch", "teilweise", "richtig", "richtig", "richtig")]
    out = [e.app.agent.handle(e.conv(), f"Antwort {i}").text for i in range(6)]
    assert "Musterlösung" not in "".join(out[:5]) and "Probeklausur: 75 %" in out[5] and "Puffer einplanen (S." in out[5] and not e.conv().state


def test_repetitions_come_before_the_exam_and_weak_units_are_named(e):
    exam = (datetime.now(BERLIN) + timedelta(days=5)).date()
    ku = pm(e, pruefung=exam.isoformat())
    quiz(e)
    ask(e)
    k = e.app.courses.due(e.app.courses.get(ku))[0]
    for g in (4, 4, 4):
        r = e.app.learning.apply_grade(k["card_id"], g)
    assert r["due"] == (exam - timedelta(days=1)).isoformat()
    for _ in range(4):
        e.app.learning.apply_grade(e.app.courses.due(e.app.courses.get(ku))[0]["card_id"], 1)
    assert tool(e, was="zeigen")["kurse"][0]["wackelt"][0].startswith("1 Thema1")


def test_rhythm(e):
    pm(e)
    assert "alle 30 Minuten eine Lerneinheit, Fragen nur auf Zuruf, Mo, Fr von 10:00 bis 18:00" in tool(e, was="takt", alle_minuten=30, von="10:00", bis="18:00", tage=["Fr", "Mo"])["ergebnis"]["takt"]
    assert "alle 120 Minuten eine Lerneinheit oder 2 Fragen" in tool(e, was="takt", fragen_am_tag=10, fragen=2, art="fragen")["ergebnis"]["takt"]
    assert tool(e, was="takt", an=False)["ergebnis"]["takt"].startswith("aus") and not e.app.courses.tick(NOON)
    assert "leer" in tool(e, was="takt", von="20:00", bis="08:00")["fehler"]


def test_a_unit_that_cannot_be_prepared_does_not_stop_the_course(e):
    did = ingest(e.app, "Projektmanagement.pdf", book())["document_id"]
    bad = lambda m: {"worum": "", "erklaerung": "", "beispiel": "", "merken": [], "karten": []}
    e.app.llm.steps = [bad, bad, lesson(), lesson()]
    tool(e, was="anlegen", titel="PM", document_id=did)
    work(e)
    units = e.app.courses.units(e.app.courses.list()[0])
    assert [u["status"] for u in units][:4] == ["leer", "leer", "bereit", "bereit"]


def test_invented_numbers_are_dropped(e):
    did = ingest(e.app, "Projektmanagement.pdf", book())["document_id"]

    def bad(m):
        d = lesson()(m)
        d["erklaerung"], d["beispiel"], d["merken"] = "Puffer schützt. Er dauert 777 Tage.\n\nMehr Text.", "", ["777 Tage"]
        d["karten"][0]["antwort"] = "888 Tage"
        return d
    e.app.llm.steps = [bad, bad]
    tool(e, was="anlegen", titel="PM", document_id=did)
    work(e)
    u = e.app.courses.units(e.app.courses.list()[0], "bereit")[0]
    assert u["explanation"].endswith("\n\nPuffer schützt.\n\nMehr Text.") and e.app.db.one("SELECT COUNT(*) n FROM cards WHERE unit_id=?", (u["id"],))["n"] == 2


def test_practise_now_mixes_courses_and_delete_removes_everything(e):
    a = pm(e)
    spanish(e)
    quiz(e)
    text = e.app.learning.start(e.conv())
    assert "Frage 1/" in text
    ids = e.conv().state["quiz"]["cards"]
    decks = [e.app.learning.get(i)["deck"] for i in ids]
    assert decks[0] != decks[1] and len(ids) == len(set(ids))
    assert tool(e, was="loeschen", kurs=a)["status"] == "erledigt" and len(e.app.courses.list()) == 1
    assert not e.app.db.one("SELECT COUNT(*) n FROM cards WHERE course_id=1")["n"]


def test_tick_survives_missing_model(e):
    pm(e)

    def boom(*a, **k):
        raise LLMUnavailable("aus")
    e.app.llm.json = boom
    assert "Einheit 1" in ask(e)  # Vorbereitetes kommt auch ohne Modell
    e.app.courses.work({"kurs": 99, "einheit": 1})


def test_a_paused_questionnaire_does_not_block_questions(e):
    pm(e)
    e.app.finance.store.set_flow("owner", "intake", {})
    assert not e.app.courses.tick(NOON)
    e.app.finance.store.set_flow("owner", "paused", {})
    assert e.app.courses.tick(NOON)
