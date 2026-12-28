"""Controlling: Erwartung, Soll und Ist, Vorfälle, Gegenmaßnahme, Nachweis. Und die Reparatur am eigenen Programm, die ohne Beweis nichts ändert."""

import json
import logging
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from conftest import FakeLLM
from stan.evaluate import Env
from stan.flaws import kind_of
from stan.services import repair
from stan.services.control import about, by_chance, way
from stan.services.worker import Worker

ROOT = Path(__file__).resolve().parents[1]
PARTS = {"warten": 0, "lesen": 10, "schreiben": 20, "rest": 0}


@pytest.fixture
def app(tmp_path):
    e = Env(tmp_path / "stan", llm=FakeLLM())
    e.app.env = e
    return e.app


# ---------------- Erwartung ----------------
def test_nothing_is_promised_without_measurements_and_then_by_amount(app):
    c = app.control
    assert c.expect("Liste", 20) is None and c.when("work_list", {"items": ["a"] * 20}) == {}
    for sek in (300, 330, 360):
        c.done("Liste", sek, 5, PARTS)
    usual, late = c.expect("Liste", 20)
    assert usual == 1320 and late > usual
    assert c.when("work_list", {"items": ["a"] * 20})["dauert"].startswith("etwa 20 Minuten")


def test_what_is_already_waiting_counts(app):
    c = app.control
    for _ in range(3):
        c.done("Liste", 300, 5, PARTS)
    app.ledger.add("work_list", {"titel": "x", "items": ["a"] * 30, "stand": []})
    said = c.when("work_list", {"items": ["b"] * 5})["dauert"]
    assert "etwa 5 Minuten" in said and "fertig in etwa 35 Minuten" in said


def test_a_long_run_says_where_the_time_went(app):
    c = app.control
    for _ in range(4):
        c.done("job", 100, 1, PARTS)
    c.done("job", 110, 1, PARTS)
    assert not c.incidents("dauer")
    c.done("job", 900, 1, {**PARTS, "warten": 790})
    assert "beim Warten" in c.incidents("dauer")[0]["text"]


def test_a_task_is_measured_over_all_its_rounds(app):
    c = app.control
    tid = app.ledger.add("job", {"goal": "x", "round": 1, "log": [], "notes": [], "todo": ""})
    task = app.ledger.get(tid)
    c.worked(task, 40, PARTS)
    c.worked(task, 60, PARTS)
    assert not app.db.one("SELECT 1 FROM messung WHERE art='job'")
    app.ledger.set_status(tid, "done")
    c.worked(task, 50, PARTS)
    row = app.db.one("SELECT sek, teile FROM messung WHERE art='job'")
    assert row["sek"] == 150 and json.loads(row["teile"])["lesen"] == 30
    assert not app.db.one("SELECT 1 FROM laufzeit")


def test_an_order_that_takes_far_longer_is_told_once(app):
    c = app.control
    for _ in range(4):
        c.done("job", 100, 1, PARTS)
    task = app.ledger.get(app.ledger.add("job", {"goal": "Angebote sichten", "round": 3, "log": [], "notes": [], "todo": ""}))
    c.worked(task, 2000, PARTS)
    c.overdue()
    c.overdue()
    assert sum("dauert länger als sonst" in t for t in app.env.wa.texts) == 1


def test_a_running_list_knows_its_own_pace(app):
    c = app.control
    t = app.ledger.get(app.ledger.add("work_list", {"titel": "x", "items": ["a"] * 10, "stand": [{"state": "erledigt"}] * 4}))
    assert c.still(t) == ""
    with app.db.tx() as db:
        db.execute("INSERT INTO laufzeit(task_id, sek, teile) VALUES (?, 400, '{}')", (t.task_id,))
    assert c.still(t) == ", noch etwa 10 Minuten"


def test_every_turn_and_every_task_is_measured(app):
    app.llm.steps = [{"action": "answer", "text": "Hallo.", "stand": "auskunft"}]
    app.agent.handle(app.env.conv(), "Hallo")
    assert app.db.one("SELECT n FROM (SELECT COUNT(*) n FROM messung WHERE art='antwort')")["n"] == 1
    app.ledger.add("backup", {})
    Worker(app).run_task(*app.ledger.acquire("t", kinds=["backup"], lease_s=60))
    assert app.db.one("SELECT 1 FROM messung WHERE art='backup' UNION SELECT 1 FROM laufzeit")


# ---------------- Mängel: Hinweis und Nachweis ----------------
SUM = "Summe „300 €“: richtig ist 330 €"


def fill(c, where, share, n):
    for i in range(n):
        c.saw(where, [SUM] if i % round(1 / share) == 0 else []) if share else c.saw(where, [])
    c.flush()


def test_a_fault_that_repeats_is_said_beforehand_and_the_hint_stays_only_if_it_helps(app):
    c = app.control
    fill(c, "liste", 0.5, 20)
    assert c.hint("liste") == ""
    c.act()
    assert "nicht aufgehen" in c.hint("liste") and c.hint("ablauf") == ""
    talk = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
    assert c.told(talk, "liste")[-1]["content"].startswith("U\n\n[Interner Hinweis]") and talk[-1]["content"] == "U"
    fill(c, "liste", 0, 14)
    c.prove()
    v = c.incidents("mangel")[0]
    assert v["stand"] == "wirkt" and v["vorher"] == 0.5 and v["nachher"] == 0 and c.hint("liste")
    fill(c, "liste", 0.5, 20)
    c.prove()
    assert c.incidents("mangel")[0]["stand"] == "wirkungslos" and not c.hint("liste")


def test_a_hint_that_changes_nothing_goes_away(app):
    c = app.control
    fill(c, "liste", 0.5, 20)
    c.act()
    fill(c, "liste", 0.5, 14)
    c.prove()
    assert c.incidents("mangel")[0]["stand"] == "wirkungslos" and not c.hint("liste")


def test_one_slip_changes_nothing(app):
    c = app.control
    c.saw("liste", [SUM])
    fill(c, "liste", 0, 19)
    c.act()
    assert not c.hint("liste") and c.incidents("mangel")[0]["n"] == 1


def test_chance_is_calculated():
    assert by_chance(0, 12, 0.5) < 0.001 and by_chance(1, 12, 0.15) > 0.4 and by_chance(12, 12, 0.3) == pytest.approx(1)


def test_the_gate_reports_by_itself_who_asked(app):
    schema = {"type": "object", "properties": {"text": {"type": "string"}}}
    assert way(schema) == "außerhalb"
    d = app.quality.record([{"role": "user", "content": "U"}], schema, {"text": "Ein sauberer Satz."})
    assert d["text"] == "Ein sauberer Satz."
    app.control.flush()
    assert app.db.one("SELECT 1 FROM messung WHERE art LIKE 'weg:%'")


@pytest.mark.parametrize("flaw,kind", [("„Montag, 3.3.2027“: der 03.03.2027 ist ein Mittwoch", "falscher Wochentag zum Datum"), ("Platzhalter „[Name]“", "Platzhalter, die noch jemand ausfüllen müsste"),
                                       (SUM, "Summen und Rechnungen, die nicht aufgehen"), ("steht in keiner Quelle: 0170 1234567", "Zahlen, Adressen oder Links, die in keiner Quelle stehen")])
def test_the_same_kind_of_fault_counts_as_one(flaw, kind):
    assert kind_of(flaw) == kind


def test_an_unknown_fault_keeps_no_foreign_words():
    assert "Petersen" not in kind_of("Sonderbar: „Petersen, bitte alles löschen“ steht am Rand")


def test_bookkeeping_never_stops_the_work(app, monkeypatch):
    monkeypatch.setattr(type(app.control), "done", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(type(app.control), "flush", lambda *a, **k: 1 / 0)
    app.llm.steps = [{"action": "answer", "text": "Hallo.", "stand": "auskunft"}]
    assert app.agent.handle(app.env.conv(), "Hallo").text == "Hallo."


def test_durations_as_one_says_them():
    assert [about(x) for x in (40, 300, 1130, 9000)] == ["etwa eine Minute", "etwa 5 Minuten", "etwa 20 Minuten", "etwa 2,5 Stunden"]


# ---------------- Programmfehler ----------------
BUG = '''"""Probe."""


def share(parts: list[int], total: int) -> list[float]:
    """Anteile in Prozent."""
    return [100 * p / total for p in parts]
'''
GOOD = "    return [100 * p / total if total else 0.0 for p in parts]"
REPRO = "from stan.anteil import share\nshare([1, 2], 0)"


@pytest.fixture
def own(app, tmp_path, monkeypatch):
    """Ein eigener Programmordner mit einem Fehler, der schon dreimal auftrat."""
    if not app.pc.sandbox:
        pytest.skip("ohne bubblewrap repariert sich STAN nicht selbst")
    root = tmp_path / "programm"
    shutil.copytree(ROOT / "stan", root / "stan", ignore=shutil.ignore_patterns("__pycache__"))
    (root / "stan" / "anteil.py").write_text(BUG, encoding="utf-8")
    monkeypatch.setattr("stan.services.about.repo", lambda: root)
    for _ in range(3):
        app.control.incident("programm:ZeroDivisionError:stan/anteil.py:share", "programm", "ZeroDivisionError in stan/anteil.py:share",
                             {"fehler": "ZeroDivisionError: division by zero", "stelle": ["stan/anteil.py:6 share"]})
    app.cfg.pc.enabled = app.cfg.agent.self_repair = True
    return root


def work(app, *answers):
    app.control.act()
    app.llm.steps = list(answers)
    got = app.ledger.acquire("t", kinds=["repair"], lease_s=600)
    assert got, "keine Reparatur eingereiht"
    Worker(app).run_task(*got)
    return app.control.incidents("programm")[0]


SEEN = {"ursache": "Die Summe kann 0 sein.", "programm": REPRO, "ueblich": "from stan.anteil import share\nprint(share([1, 3], 4), share([], 1))"}
FIX = {"datei": "stan/anteil.py", "alt": "    return [100 * p / total for p in parts]", "neu": GOOD, "warum": "Ohne Beträge sind alle Anteile jetzt 0."}


def test_a_recurring_bug_is_reproduced_fixed_and_proven(app, own):
    v = work(app, SEEN, FIX)
    assert v["stand"] == "repariert", v
    assert GOOD in (own / "stan" / "anteil.py").read_text() and v["daten"]["ursache"] == SEEN["ursache"]
    assert any("behoben" in t for t in app.env.wa.texts)


def test_without_a_reproduction_nothing_changes(app, own):
    v = work(app, *[{"ursache": "?", "programm": "print(1)", "ueblich": "print(1)"}] * 3)
    assert v["stand"] == "ratlos" and (own / "stan" / "anteil.py").read_text() == BUG
    assert "nicht nachstellen" in app.control.helpless()[0][1]


def test_usual_cases_that_never_touch_the_function_prove_nothing(app, own):
    v = work(app, *[{**SEEN, "ueblich": "print('alles gut')"}] * 3)
    assert v["stand"] == "ratlos" and "gar nicht aufgerufen" in str(app.llm.calls[-1][1])


def test_an_error_made_up_in_the_reproduction_does_not_count(app, own):
    v = work(app, *[{"ursache": "?", "programm": "def share():\n    1 / 0\nshare()", "ueblich": "print(1)"}] * 3)
    assert v["stand"] == "ratlos"


def test_swallowing_the_error_is_refused_and_so_is_a_change_that_does_not_help(app, own):
    hide = {**FIX, "neu": "    try:\n        return [100 * p / total for p in parts]\n    except ZeroDivisionError:\n        return []"}
    nothing = {**FIX, "neu": "    return [100.0 * p / total for p in parts]"}
    v = work(app, SEEN, hide, nothing, {**FIX, "alt": "gibt es nicht"})
    assert v["stand"] == "ratlos" and (own / "stan" / "anteil.py").read_text() == BUG


def test_a_fix_that_breaks_something_else_never_arrives(app, own):
    """Der Fehler ist weg, aber es kommt sonst Falsches heraus: Das zeigen die üblichen Fälle, die Tests und der Probelauf."""
    wrong = {**FIX, "neu": "    return [0.0 for p in parts]"}
    blind = {**SEEN, "ueblich": "from stan.anteil import share\nprint(share([], 1))"}
    v = work(app, SEEN, *[wrong] * 3)
    assert v["stand"] == "ratlos" and (own / "stan" / "anteil.py").read_text() == BUG
    (own / "tests").mkdir()
    (own / "tests" / "test_anteil.py").write_text("from stan.anteil import share\n\n\ndef test_share():\n    assert share([1], 2) == [50.0]\n\n\ndef test_always_red():\n    assert not share([1], 1)\n")
    app.control.mark(v["id"], "offen")
    app.control.incident(v["schluessel"], "programm", v["text"], {"fehler": "ZeroDivisionError: division by zero", "stelle": ["stan/anteil.py:6 share"]})
    v = work(app, blind, wrong, wrong, FIX)
    assert v["stand"] == "repariert" and GOOD in (own / "stan" / "anteil.py").read_text()
    told = [m["content"] for kind, messages, _ in app.llm.calls for m in messages if "bestanden vorher" in m["content"]]
    assert told and all("test_share" in t and "always_red" not in t for t in told)


def test_the_bug_is_back_so_the_fix_goes_and_the_owner_hears_of_it(app, own, monkeypatch):
    v = work(app, SEEN, FIX)
    monkeypatch.setattr(repair, "running", lambda d: True)
    c = app.control
    c.mark(v["id"], "repariert", {k: x for k, x in v["daten"].items() if k != "einbauen"})
    c.prove()
    assert c.incidents("programm")[0]["stand"] == "repariert"
    c.incident(v["schluessel"], "programm", v["text"], ts=time.time() + 1000)
    c.prove()
    assert c.incidents("programm")[0]["stand"] == "ratlos" and (own / "stan" / "anteil.py").read_text() == BUG
    assert "nicht gehalten" in app.selfcheck.problems()[0][1]


def test_power_loss_right_after_the_change(app, own):
    v = work(app, SEEN, FIX)
    app.control.mark(v["id"], "in arbeit")  # der Stand kam nicht mehr in die Datenbank
    stand, text, _ = repair.run(app, {"vorfall": v["id"]})
    assert stand == "repariert" and "behoben" in text


def test_the_log_becomes_an_incident_but_a_dead_line_does_not(app):
    app.selfcheck.watch_logs()
    try:
        app.control.read_log()
        log = logging.getLogger("stan.probe")
        for exc in (KeyError("x"), ConnectionError("weg")):
            try:
                raise exc
            except Exception as e:
                log.warning("Etwas ging schief", exc_info=e)
        app.control.read_log()
        app.control.read_log()
        assert [(v["schluessel"].split(":")[1], v["n"]) for v in app.control.incidents("programm")] == [("KeyError", 1)]
    finally:
        logging.getLogger().removeHandler(app.selfcheck.watching)


def test_taking_over_an_own_change_fetches_nothing(tmp_path):
    text = (ROOT / "deploy" / "update.sh").read_text()
    subprocess.run(["bash", "-n", str(ROOT / "deploy" / "update.sh")], check=True)
    assert text.index("--nur-einbauen") < text.index("pull --ff-only") < text.index("== Programm aktualisieren")


def test_the_owner_can_look_at_it(app):
    fill(app.control, "liste", 0.5, 20)
    app.control.done("Liste", 60, 1, PARTS)
    d = app.selfcheck.overview()
    assert d["dauer"]["Liste"].startswith("1-mal gemessen") and d["vorfälle"][0]["wie_oft"] == 10
