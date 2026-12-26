"""Der Prompt wächst nur hinten: Was einmal gelesen ist, bleibt Zeichen für Zeichen stehen."""

import json

import pytest

from stan.agent import broker, standing
from stan.sandbox import add_document

from conftest import FakeLLM
from test_workflows import evaluate


@pytest.fixture
def e(tmp_path):
    return evaluate.Env(tmp_path, llm=FakeLLM())


def sent(e, i=-1):
    return e.app.llm.calls[i][1]


def talk(e, *texts):
    out = []
    for t in texts:
        e.app.llm.steps = [{"action": "answer", "text": f"Zu {t}: gut."}]
        e.say(t)
        out.append(sent(e))
    return out


def flat(messages):
    return "\n".join(f"{m['role']}:{m['content']}" for m in messages)


def test_every_prompt_starts_with_all_of_the_one_before(e):
    prompts = talk(e, "Moin", "Was geht")
    e.app.executor.run("fact.add", {"text": "Der Owner trinkt Tee."}, role="owner")
    e.app.executor.run("active.add", {"section": "Aufgaben", "text": "Miete überweisen"}, role="owner")
    prompts += talk(e, "Alles klar")
    add_document(e.app, "Hausordnung.md", "# Hausordnung\nRuhe ab 22 Uhr".encode(), "whatsapp")
    e.app.executor.run("fact.remove", {"id": "N1"}, role="owner")
    prompts += talk(e, "Und sonst", "Gute Nacht")
    for a, b in zip(prompts, prompts[1:]):  # alles außer der Nachricht selbst, die im Verlauf ohne Uhrzeit steht
        assert flat(b).startswith(flat(a[:-1]))
    last = flat(prompts[-1])
    assert last.count("Der Owner trinkt Tee.") == 2 and "gilt nicht mehr:\n- N1: Der Owner trinkt Tee." in last
    assert last.count("Miete überweisen") == 1 and last.count("Hausordnung") == 1


def test_read_ahead_is_exactly_the_start_of_the_next_prompt(e):
    talk(e, "Moin")
    ahead = e.app.agent.warm_messages(e.conv())
    assert ahead[-1]["content"].endswith(".")
    nxt = talk(e, "Und morgen?")[0]
    assert flat(nxt).startswith(flat(ahead[:-1]))


def test_standing_survives_a_restart(e):
    talk(e, "Moin", "Na")
    before = e.app.sessions.standing(e.conv().conv_id)
    again = standing.sync(e.app, e.conv(), broker.resolve_working_set(e.app, e.conv(), "", []), before["room"])
    assert again == before["items"] and len(again) == 1


def test_nothing_new_adds_nothing_and_a_new_day_only_the_new_day(e, monkeypatch):
    from datetime import timedelta
    from stan.util import utcnow
    talk(e, "Moin")
    monkeypatch.setattr(standing, "utcnow", lambda: utcnow() + timedelta(days=1))
    room = e.app.sessions.standing(e.conv().conv_id)["room"]
    items = standing.sync(e.app, e.conv(), [], room)
    assert len(items) == 2 and items[1]["text"].count("-") == 2  # ein einziges Datum
    assert len(standing.sync(e.app, e.conv(), [], room)) == 2


def test_document_details_are_told_once(e):
    doc = next(m["document_id"] for m in e.app.documents.list("owner") if "Noten" in m["title"])
    talk(e, "Moin")
    room = e.app.sessions.standing(e.conv().conv_id)["room"]
    assert standing.sync(e.app, e.conv(), [doc], room)[-1]["text"].count("Tabelle `") >= 1
    standing.sync(e.app, e.conv(), [], room)
    items = standing.sync(e.app, e.conv(), [doc], room)  # wieder Thema: Einzelheiten stehen schon da
    assert "\n".join(i["text"] for i in items).count("Einzelheiten zu " + doc) == 1


def test_too_many_updates_are_folded_into_a_fresh_start(e, monkeypatch):
    monkeypatch.setattr(standing, "GROWTH_TOKENS", 60)
    talk(e, "Moin")
    for i in range(8):
        e.app.executor.run("fact.add", {"text": f"Merksatz Nummer {i} mit etwas mehr Text dahinter."}, role="owner")
        talk(e, f"Runde {i}")
    items = e.app.sessions.standing(e.conv().conv_id)["items"]
    text = "\n".join(i["text"] for i in items)
    assert len(items) < 8 and all(text.count(f"Merksatz Nummer {i} ") == 1 for i in range(8))


def test_compaction_starts_a_new_standing_and_loses_nothing(e):
    e.app.agent.history_budget = lambda: 400
    for i in range(10):
        talk(e, f"Frage {i} " + "x" * 150)
    msgs = sent(e)
    assert msgs[1]["content"].startswith("<stand>") and "Frühere Unterhaltung" in msgs[1]["content"]
    assert sum(m["content"].startswith("<stand>") for m in msgs) == 1
    e.app.sessions.reset(e.conv().conv_id)
    assert e.app.sessions.standing(e.conv().conv_id) is None


def test_partner_never_sees_the_owners_standing(e):
    e.app.executor.run("fact.add", {"text": "Der Owner trinkt Tee."}, role="owner")
    conv = e.app.sessions.get_or_create("whatsapp", "491700000009", "person_anna", "shared")
    assert "Tee" not in standing.sync(e.app, conv, [], 5000)[0]["text"] and "vermerkt" not in standing.parts(e.app, conv, [], 5000)


def test_hits_must_fit_the_question(e):
    add_document(e.app, "Mietvertrag Alt.md", "# Mietvertrag\nDie Kaution beträgt 900 Euro und wird verzinst.".encode(), "whatsapp")
    assert "900 Euro" in broker.moment_block(e.app, e.conv(), "Wie hoch ist die Kaution im Mietvertrag?")
    assert "Belege" not in broker.moment_block(e.app, e.conv(), "Gestern Abend mit Kollegen beim Bowling gewesen, endlich mal gewonnen")


def test_excerpt_shows_the_place_that_answers(e):
    text = "Vorspann. " * 80 + "Die Kündigungsfrist beträgt fünf Monate zum Quartalsende. " + "Nachspann. " * 80
    add_document(e.app, "Mietvertrag Neu.md", f"# Mietvertrag\n{text}".encode(), "whatsapp")
    got = next(h for h in e.app.search("owner").search("Welche Kündigungsfrist gilt?", k=5) if "Mietvertrag" in h.title).excerpt(300)
    assert "fünf Monate" in got and len(got) <= 302 and got.startswith("…") and got.endswith("…")


# ---------------- nicht zweimal schreiben ----------------
def test_as_before_sends_the_first_text_without_writing_it_again(e):
    long = "Du hast mir am 14.8. geschrieben, das sind 1234,56 Euro mehr als gedacht."
    shown = []
    e.app.llm.steps = [{"action": "answer", "text": long}, {"action": "wie_zuvor"}]
    r = e.app.agent.handle(e.conv(), "Wie viel war das?", on_token=shown.append)
    assert r.text.startswith(long) and shown[-1] == long
    first, second = [c[2] for c in e.app.llm.calls if c[0] == "json"][-2:]
    assert "wie_zuvor" not in json.dumps(first) and "wie_zuvor" in json.dumps(second)
    assert "wie_zuvor" in sent(e)[-1]["content"]


def test_text_is_shown_while_it_is_written():
    from stan.llm.client import TextInside
    raw = json.dumps({"action": "answer", "text": 'Hallo "Du",\nschön 😀 da \\ ja'})
    for size in (1, 2, 3, 7, 200):
        got = []
        t = TextInside(got.append)
        for i in range(0, len(raw), size):
            t(raw[i:i + size])
        assert "".join(got) == 'Hallo "Du",\nschön 😀 da \\ ja', size
    got = []
    t = TextInside(got.append)
    t('{"action": "mail_search", "args": {"query": "text"}}')
    assert not got

