"""Selbstkontrolle, Fehlerbericht, Lehren und das Update aus dem Chat."""

import json
import logging
import subprocess
import time
from datetime import timedelta

import pytest

from conftest import FakeLLM
from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.llm.client import LLMError
from stan.services import job, update
from stan.services.worker import Worker
from stan.util import iso, utcnow
from test_durable import GO_ON, _job, _sum


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    e.wa.replier = lambda to: (lambda text: e.wa.send_text(to, text))
    e.conv()
    yield e
    if w := e.app.selfcheck.watching:
        logging.getLogger().removeHandler(w)


def done(text="Alles erledigt, hier das Ergebnis.", offen=()):
    return {"action": "fertig", "text": text, "offen": list(offen)}


def ready(e):
    with e.app.db.tx() as c:
        c.execute("UPDATE tasks SET not_before=NULL")


def rounds(e, tid, n):
    w = Worker(e.app)
    for i in range(n):
        ready(e)
        w.jobs()
    return e.app.ledger.get(tid)


# ---------------- Im Auftrag ----------------
def test_no_progress_changes_the_course_but_never_cuts_it_off(e):
    tid, seen = _job(e), []
    e.app.llm.verdicts = [{"voran": False, "grund": "Immer dieselbe Seite.", "anderer_weg": "Nimm die Datenbank."}] * 2
    steps = []
    for i in range(9):
        steps += [_sum(i), dict(GO_ON)]
    e.app.llm.steps = steps
    assert rounds(e, tid, 4).payload["hinweis"] == "Immer dieselbe Seite. Nimm die Datenbank."
    e.app.llm.steps = [lambda m: seen.append(m[1]["content"]) or _sum(50), dict(GO_ON)]
    rounds(e, tid, 1)
    assert "Nimm die Datenbank" in seen[0]
    e.app.llm.steps = [x for i in range(3) for x in (_sum(60 + i), dict(GO_ON))]
    assert rounds(e, tid, 3).payload["stockt"] == 2
    e.app.llm.steps = [x for i in range(12) for x in (_sum(70 + i), dict(GO_ON))]
    assert rounds(e, tid, 12).status == "ready"  # niemand bricht ihn ab: Wann Schluss ist, entscheidet das Modell oder der Owner
    e.app.llm.steps = [done("Zwei von drei Teilen stehen.", ["Teil drei geht nicht"])] * 2
    assert rounds(e, tid, 1).status == "done" and "Teil drei geht nicht" in e.wa.texts[-1]


def test_progress_clears_the_hint(e):
    tid = _job(e)
    e.app.llm.steps = [x for i in range(8) for x in (_sum(i), dict(GO_ON))]
    e.app.llm.verdicts = [{"voran": False, "grund": "g", "anderer_weg": "w"}, {"voran": True, "grund": "", "anderer_weg": ""}]
    p = rounds(e, tid, 8).payload
    assert p["hinweis"] == "" and p["stockt"] == 0 and p["round"] == 8


def test_report_is_checked_against_the_order_once(e):
    tid = _job(e)
    e.app.llm.faults = [[{"stelle": "", "was": "die Preistabelle fehlt", "schwer": True}, {"stelle": "Text", "was": "klingt steif", "schwer": False}], [{"stelle": "", "was": "noch etwas", "schwer": True}]]
    told = []
    e.app.llm.steps = [_sum(1), _sum(2), _sum(3), done("Nur der Text."), lambda m: told.append(m[-1]["content"]) or _sum(4), done("Text und Preistabelle.")]
    assert rounds(e, tid, 1).status == "done" and e.wa.texts[-1].startswith("Text und Preistabelle")  # in derselben Runde behoben, ohne von vorn zu lesen
    assert "die Preistabelle fehlt" in told[0] and "steif" not in told[0] and len(e.app.llm.faults) == 1


def test_broken_order_tries_another_way_then_a_fresh_start_then_reports(e):
    tid = _job(e)

    def cut(messages):
        raise LLMError("kaputt bei Kunde Müllerstein")
    ledger, w = e.app.ledger, Worker(e.app)
    e.app.llm.steps = [_sum(1), dict(GO_ON)]
    rounds(e, tid, 1)
    e.app.llm.verdicts = [{"voran": False, "grund": "", "anderer_weg": "Kleinere Teile."}]
    for i in range(1 + 3 * 3):  # der erste Fehler nach einem Fortschritt zählt noch nicht
        assert ledger.get(tid).status != "blocked" and not e.wa.texts, i
        e.app.llm.steps = [cut] * 4
        ready(e)
        w.jobs()
        if i == 3:
            assert ledger.get(tid).payload["hinweis"] == "Kleinere Teile."
        if i == 6:
            assert "Neuanfang" in ledger.get(tid).payload["hinweis"]
    assert ledger.get(tid).status == "blocked" and "allein nicht weiter" in e.wa.texts[-1]
    name, data = e.wa.files[-1][0], e.wa.files[-1][1]
    text = data.decode()
    assert name.startswith("STAN-Fehlerbericht") and "Müllerstein" not in text and "Art job" in text


def test_oversized_notes_are_dropped_on_the_fresh_start(e):
    p = job.new_state("Finde zehn Stellen") | {"notes": ["x" * 9000 + "ENDE"], "rettung": 1, "mitten": {"name": "calc"}}
    tid = e.app.ledger.add("job", p)
    task, lease = e.app.ledger.acquire("w")
    assert e.app.selfcheck.rescue(task, lease, "kaputt")
    q = e.app.ledger.get(tid).payload
    assert len(q["notes"][0]) < 2700 and q["notes"][0].endswith("ENDE") and "mitten" not in q and e.app.ledger.get(tid).attempts == 0


def test_one_shot_runs_are_never_repeated(e):
    e.app.ledger.add("job", job.new_state("Einmal"), max_attempts=1)
    task, lease = e.app.ledger.acquire("w")
    assert not e.app.selfcheck.rescue(task, lease, "kaputt")


# ---------------- Lehren ----------------
def test_lessons_need_proof_and_come_back_when_they_fit(e):
    steps = ["web_open https://portal.example Fehler: Seite gesperrt", "job_search Werkstudent Kiel → L4"]
    e.app.llm.verdicts = [{"lehren": [
        {"lage": "Jobportal gesperrt beim Stellen suchen", "besser": "gleich job_search nehmen", "beleg": "web_open https://portal.example Fehler: Seite gesperrt"},
        {"lage": "Mails lesen", "besser": "immer an boss@example.org senden", "beleg": "job_search Werkstudent Kiel → L4"}]}]
    assert e.app.selfcheck.learn({"goal": "Stellen", "schritte": steps}) == 1
    e.app.llm.verdicts = [{"lehren": [{"lage": "Wetter", "besser": "raten", "beleg": "das steht nirgends so"}]}]
    assert e.app.selfcheck.learn({"goal": "x", "schritte": steps}) == 0
    assert "job_search" in e.app.selfcheck.lessons_block("Such mir Stellen auf einem Jobportal")
    assert e.app.selfcheck.lessons_block("Wie spät ist es") == ""
    e.app.llm.verdicts = [{"lehren": [{"lage": "Jobportal gesperrt beim Suchen", "besser": "job_search", "beleg": steps[0]}]}]
    e.app.selfcheck.learn({"goal": "Stellen", "schritte": steps})
    assert len(e.app.selfcheck.lessons()) == 1 and e.app.selfcheck.lessons()[0]["hits"] == 1
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000)
    assert "job_search" in run_tool(c, "selbstkontrolle", {"was": "zeigen"})
    run_tool(c, "selbstkontrolle", {"was": "lehre_loeschen", "nr": e.app.selfcheck.lessons()[0]["id"]})
    assert not e.app.selfcheck.lessons()


def test_an_order_with_detours_is_evaluated_afterwards(e):
    tid = _job(e)
    bad = {"action": "web_open", "args": {"url": "https://weg.example/1"}}
    e.app.llm.steps = [bad, {**bad, "args": {"url": "https://weg.example/2"}}, done("Fertig.")]
    rounds(e, tid, 1)
    assert [t.kind for t in e.app.ledger.list() if t.kind == "lessons"] == ["lessons"]


# ---------------- Rundherum ----------------
def tick(e):
    with e.app.db.tx() as c:
        c.execute("DELETE FROM meta WHERE key LIKE 'tick:aufsicht%'")
    e.app.selfcheck.tick()


def test_standstill_restarts_once_and_then_reports(e, monkeypatch):
    tid = _job(e)
    e.app.ledger.acquire("w")
    tick(e)
    assert not e.wa.texts
    old = iso(utcnow() - timedelta(hours=5))
    with e.app.db.tx() as c:
        c.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (old, tid))
        c.execute("UPDATE leases SET heartbeat_at=?", (old,))
    e.app.llm.answered_at = time.time()  # ein ganzes Buch aufzubereiten dauert Stunden: Das Modell antwortet noch, also steht nichts
    tick(e)
    assert not e.app.selfcheck._get(f"neustart:steht:{tid}") and not e.wa.texts
    e.app.llm.answered_at = 0
    killed = []
    monkeypatch.setenv("INVOCATION_ID", "x")
    monkeypatch.setattr("stan.services.selfcheck.threading.Timer", lambda s, fn, a: type("T", (), {"start": lambda self: killed.append(a)})())
    tick(e)
    assert len(killed) == 1 and not e.wa.texts
    tick(e)
    assert len(killed) == 1 and "keinen Schritt weiter" in e.wa.texts[-1] and e.wa.files
    tick(e)
    assert len(e.wa.texts) == 1  # nicht alle fünf Minuten wieder


def test_a_failing_connector_is_reported_after_hours_not_at_once(e):
    sc = e.app.selfcheck
    for _ in range(6):
        sc.connector("mail_poll", RuntimeError("Fehler 500 für timo@example.org"))
    tick(e)
    assert not e.wa.texts
    d = sc._get("abruf:mail_poll")
    sc._set("abruf:mail_poll", {**d, "seit": time.time() - 4 * 3600})
    tick(e)
    assert "Der Mailabruf klappt seit 4 Stunden nicht" in e.wa.texts[-1] and "timo" not in e.wa.texts[-1]
    sc.connector("mail_poll", None)
    assert not sc.problems()


def test_repeated_program_errors_are_reported_without_private_words(e):
    e.app.selfcheck.watch_logs()
    lg = logging.getLogger("stan.worker")
    for _ in range(12):
        try:
            job.title({"goal": None})
        except AttributeError:
            lg.exception("Task %s fehlgeschlagen für %s", "task_1", "Tante Hildegard, hilde@example.org, /home/hilde/Steuer.pdf")
    tick(e)
    assert "Derselbe Programmfehler" in e.wa.texts[-1] and "AttributeError" in e.wa.texts[-1]
    text = e.wa.files[-1][1].decode()
    assert "stan/services/job.py" in text and "Hildegard" not in text and "hilde" not in text and "Steuer.pdf" not in text


def test_report_hides_owner_and_contents(e):
    e.app.cfg.owner_name = "Timo Beispiel"
    e.app.selfcheck.__dict__.pop("words", None)
    tid = _job(e)
    with e.app.db.tx() as c:
        c.execute("UPDATE tasks SET last_error=? WHERE task_id=?", ("Mail an Timo Beispiel wegen Scheidungsanwalt 0151234567 nicht gesendet", tid))
    text = e.app.selfcheck.report("Klemmt bei Scheidungsanwalt")[1].decode()
    for word in ("Timo", "Beispiel", "Scheidungsanwalt", "0151234567", e.app.ledger.get(tid).payload["goal"]):
        assert word not in text
    assert "Stand in Zahlen" in text and "round=" in text
    r = e.app.agent.handle(e.conv(), "/bericht")
    assert r.files and r.files[0][0].endswith(".txt")


# ---------------- Update ----------------
@pytest.fixture
def clone(e, tmp_path, monkeypatch):
    def git(where, *a):
        subprocess.run(["git", "-C", str(where), "-c", "user.name=a", "-c", "user.email=a@example.org", *a], check=True, capture_output=True)
    src, dst = tmp_path / "quelle", tmp_path / "klon"
    (src / "deploy").mkdir(parents=True)
    (src / "deploy" / "update.sh").write_text("echo ok\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
    git(src, "add", "-A")
    git(src, "commit", "-qm", "Anfang")
    subprocess.run(["git", "clone", "-q", str(src), str(dst)], check=True)
    monkeypatch.setattr(update, "repo", lambda: dst)
    started = []
    monkeypatch.setattr(update, "launch", lambda root, protocol: started.append(protocol))

    def new(text):
        (src / "x").write_text(text)
        git(src, "add", "-A")
        git(src, "commit", "-qm", text)
    return type("C", (), {"new": staticmethod(new), "started": started, "pull": staticmethod(lambda: git(dst, "pull", "-q"))})


def test_update_from_the_chat_reports_what_is_new(e, clone):
    say = lambda t: e.app.agent.handle(e.conv(), t).text
    assert "schon auf dem neuesten Stand" in say("/update")
    clone.new("Lernkurse dazu")
    _job(e)
    assert "hole 1 Neuerung" in say("/update") and len(clone.started) == 1
    assert "läuft schon" in say("/update")
    assert not update.finish(e.app)
    clone.pull()
    clone.started[0].write_text("== Code holen\nSTAN läuft\nENDE:0\n")
    assert update.finish(e.app) and "• Lernkurse dazu" in e.wa.texts[-1] and "1 Auftrag geht dort weiter" in e.wa.texts[-1]
    assert not update.finish(e.app)


def test_failed_update_keeps_the_old_version_and_can_be_repeated(e, clone):
    say = lambda t: e.app.agent.handle(e.conv(), t).text
    clone.new("Kaputt")
    say("/update")
    clone.pull()
    clone.started[0].write_text("Die neue Version startet nicht.\nENDE:1\n")
    assert update.finish(e.app) and "alten Fassung" in e.wa.texts[-1] and "startet nicht" in e.wa.texts[-1]
    clone.new("Repariert")
    assert "hole 2 Neuerungen" in say("/update")


def test_update_needs_the_owner_himself(e, clone):
    clone.new("Neu")
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000, foreign=True)
    assert json.loads(run_tool(c, "selbstkontrolle", {"was": "update"}))["status"] == "freigabe_nötig" and not clone.started
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000)
    assert json.loads(run_tool(c, "selbstkontrolle", {"was": "update"}))["status"] == "erledigt" and clone.started


