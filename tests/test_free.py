"""Freier Modus: keine Stichwörter, kein Abfangen – das Modell sieht immer alle Werkzeuge und entscheidet."""

import pytest


@pytest.fixture
def free(app):
    app.cfg.agent.free_mode = True
    return app


def conv(app):
    return app.sessions.get_or_create("whatsapp", "491700000001", "owner", "owner")


def names(call):
    return [v["properties"]["action"]["const"] for v in call[2]["oneOf"]]


def test_every_message_gets_the_same_full_toolset_and_prefix(free):
    free.llm.steps = [{"action": "answer", "text": "a"}, {"action": "answer", "text": "b"}]
    free.agent.handle(conv(free), "Hallo")
    free.agent.handle(conv(free), "Den wieder weg")
    a, b = free.llm.calls[-2], free.llm.calls[-1]
    assert names(a) == names(b) and {"set_reminder", "lebensplan", "skill_save", "check_create"} <= set(names(a))
    assert a[1][0]["content"] == b[1][0]["content"]  # Werkzeuge bleiben im Cache


def test_job_ad_with_pension_word_goes_to_the_model(free):
    free.llm.steps = [{"action": "answer", "text": "Fit: 6/10"}]
    r = free.agent.handle(conv(free), "Bewerte den Fit: Stellenbeschreibung (m/w/d), betriebliche Altersvorsorge. " * 8)
    assert r.text == "Fit: 6/10" and free.finance.store.flow("owner") is None


def test_model_can_start_the_life_plan_and_text_is_passed_through(free):
    free.llm.steps = [{"action": "lebensplan", "args": {"was": "starten"}}]
    r = free.agent.handle(conv(free), "Was bleibt mir eigentlich im Alter?")
    assert "Wie alt bist du?" in r.text
    assert "Wie" not in free.agent.handle(conv(free), "abbrechen").text.split("verworfen")[0]
    assert free.finance.store.flow("owner") is None


def test_long_message_is_handed_to_a_skill_without_copying(free):
    free.executor.run("skill.save", {"skill": {"name": "test", "title": "Testablauf", "goal": "Text prüfen", "input": "Text",
                                               "steps": [{"title": "Lesen", "instruction": "Fasse zusammen."}]}}, role="owner")
    ad = "Stellenanzeige " + "Aufgaben und Profil. " * 30
    free.llm.steps = [{"action": "skill_run", "args": {"name": "test"}}, {"action": "answer", "text": "Läuft."}]
    free.agent.handle(conv(free), ad)
    row = free.db.one("SELECT payload FROM tasks WHERE kind='skill_run'")
    assert ad.strip()[:50] in row["payload"] and "test (Testablauf)" in free.llm.calls[0][1][0]["content"]


def test_commands_and_confirmations_still_work(free):
    assert "Noch keine Prüfaufgaben" in free.agent.handle(conv(free), "/checks").text


def test_eval_runs_without_executing_tools(free, capsys):
    from stan import evaluate
    free.llm.steps = [{"action": "set_reminder", "args": {"text": "Miete", "in_minutes": 5}}, {"action": "answer", "text": "ok"}]
    assert evaluate.run(free, only=5) == 0
    assert "1 von 1 richtig" in capsys.readouterr().out and not free.reminders.list("owner")
