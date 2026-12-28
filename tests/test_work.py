"""Dauerhafte Arbeit (ops/work.py): Eine Hintergrundaufgabe darf jederzeit enden und macht danach genau dort weiter. Nichts geht verloren, nichts passiert doppelt."""

import errno
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from conftest import FakeLLM
from stan import evaluate
from stan.flaws import fits, not_text
from stan.llm.client import LLMClient
from stan.ops.work import WORK, Later, Work, gone, own_net, step
from stan.services import tasks
from stan.services.worker import Worker

ROOT = Path(__file__).resolve().parents[1]


class Dead(BaseException):
    """Strom weg."""


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    e.app.db.conn.execute("DELETE FROM tasks")
    e.app.warm_done = True
    e.wa.texts.clear()
    return e


def work_as(monkeypatch, fn, kind="lessons"):
    monkeypatch.setitem(tasks.HANDLERS, kind, fn)
    return kind


def go(e, w=None):
    """Ein Durchlauf des Dienstes, Wartezeiten sind vorbei."""
    e.app.db.conn.execute("UPDATE tasks SET not_before=NULL")
    w = w or Worker(e.app)
    try:
        w.jobs()
    finally:
        e.app.channels.flush(force=True)
    return w


def model(e, answers):
    """Der echte Modellzugang, dahinter ein gespielter Server. Gibt zurück, was gefragt wurde."""
    asked = []

    def server(req):
        if req.url.path != "/v1/chat/completions":
            return httpx.Response(200, json={"status": "ok"})
        asked.append(json.loads(req.content)["messages"][-1]["content"])
        a = answers(len(asked), asked[-1])
        return a if isinstance(a, httpx.Response) else httpx.Response(200, json={"choices": [{"message": {"content": a}, "finish_reason": "stop"}], "usage": {}})
    llm = LLMClient(e.app.cfg.llm)
    llm._http = llm._bg_http = httpx.Client(base_url="http://llm", transport=httpx.MockTransport(server))
    e.app.__dict__["llm"] = llm
    return asked


def ask(app, text, n=300):
    return app.llm.chat([{"role": "user", "content": text}], max_tokens=n, priority="background").text


# ---------------- Alle Arten, alle Störungen ----------------
@pytest.mark.parametrize("kind", "job work_list skill_run research course course_free person_order make_cards mail_triage ahead backup compile_document check_run briefing learn statement "
                                 "weekly_plan application_mail lessons reflection".split())
def test_every_kind_survives_every_disturbance(kind, tmp_path):
    """Stichprobe aus bench/hintergrund.py: Absturz, volle Platte, Modell weg oder Unsinn, Netz weg. Das Ergebnis muss dasselbe sein wie ungestört."""
    out = tmp_path / "e.json"
    p = subprocess.run([sys.executable, str(ROOT / "bench" / "hintergrund.py"), "--nur", kind, "--jede", "29", "--json", str(out)], capture_output=True, text=True, timeout=240, cwd=ROOT)
    rows = json.loads(out.read_text()) if out.exists() else []
    assert rows and not [r["prüfstand"] for r in rows if r.get("prüfstand")], p.stdout[-1500:] + p.stderr[-1500:]
    assert not [g for r in rows for g in r["gründe"]]


# ---------------- Weitermachen ----------------
def test_after_a_crash_nothing_is_asked_or_done_twice(e, monkeypatch):
    asked, cut = model(e, lambda n, q: f"Antwort auf {q}"), [True]

    def do(r):
        first = ask(r.app, "eins")
        r.app.executor.run("reminder.create", {"text": first, "in_minutes": 60}, role="owner", scope="owner")
        second = ask(r.app, "zwei")
        if cut and cut.pop():
            raise Dead
        r.tell(f"{first}, {second}")
        r.done({})
    e.app.ledger.add(work_as(monkeypatch, do), {})
    w = Worker(e.app)
    with pytest.raises(Dead):
        go(e, w)
    assert e.wa.texts == []  # gesagt wird erst, was gilt
    w.resume()
    go(e)
    assert asked == ["eins", "zwei"] and e.wa.texts == ["Antwort auf eins, Antwort auf zwei"]
    assert len(e.app.db.query("SELECT 1 FROM reminders")) == 1 and e.app.ledger.counts() == {"done": 1}


def test_an_early_save_in_the_second_run_forgets_nothing(e, monkeypatch):
    """Der zweite Anlauf speichert früh seinen Stand. Was der erste danach schon getan hatte, gilt weiter."""
    asked, cut, count = model(e, lambda n, q: q.upper()), [True], []

    def do(r):
        r.save()
        said = ask(r.app, "frage")
        step(r.app, "zählen", lambda: count.append(1) or len(count))
        if cut and cut.pop():
            raise Dead
        r.done({"said": said})
    e.app.ledger.add(work_as(monkeypatch, do), {})
    w = Worker(e.app)
    with pytest.raises(Dead):
        go(e, w)
    w.resume()
    go(e)
    assert asked == ["frage"] and count == [1] and e.app.ledger.counts() == {"done": 1}


def test_the_same_question_twice_gets_two_answers(e, monkeypatch):
    asked = model(e, lambda n, q: f"Nummer {n}")
    got = []

    def do(r):
        got.extend([ask(r.app, "noch einmal"), ask(r.app, "noch einmal")])
        r.done({})
    e.app.ledger.add(work_as(monkeypatch, do), {})
    go(e)
    assert got == ["Nummer 1", "Nummer 2"] and len(asked) == 2 and not e.app.db.query("SELECT 1 FROM antworten")


def test_new_tasks_from_a_task_exist_once(e, monkeypatch):
    cut = [True]

    def do(r):
        r.app.ledger.add("learn", {"von": "hier"})
        if cut and cut.pop():
            raise Dead
        r.done({})
    e.app.ledger.add(work_as(monkeypatch, do), {})
    w = Worker(e.app)
    with pytest.raises(Dead):
        go(e, w)
    w.resume()
    go(e)
    assert len(e.app.db.query("SELECT 1 FROM tasks WHERE kind='learn'")) == 1


# ---------------- Ausfälle sind kein Ergebnis ----------------
def test_a_full_disk_pauses_the_task(e, monkeypatch):
    full = [True]

    def do(r):
        try:
            if full and full.pop():
                from stan.util import disk_full
                exc = OSError(errno.ENOSPC, "No space left on device")
                disk_full(exc)
                raise exc
        except Exception:  # so fängt mancher Dienst Fehler ab: Ein Ausfall darf dort nicht als Ergebnis landen
            r.tell("ging nicht")
        r.tell("geschafft")
        r.done({})
    e.app.ledger.add(work_as(monkeypatch, do), {})
    w = go(e)
    t = e.app.ledger.list()[0]
    assert (t.status, t.attempts) == ("retry_wait", 0) and e.wa.texts == []
    go(e, w)
    assert e.wa.texts == ["geschafft"]


def test_an_outage_is_only_a_pause_inside_a_task(e):
    gone(sqlite3.OperationalError("database or disk is full"))  # im Gespräch bleibt es ein Fehler, den der Aufrufer meldet
    token = WORK.set(Work(e.app, "t"))
    try:
        with pytest.raises(Later):
            gone(OSError("weg"))
        gone(OSError("weg"), 60, patience_s=0)  # zu lange weg: ohne das weiter
        with own_net():
            assert WORK.get().net is False
        assert WORK.get().net is True
    finally:
        WORK.reset(token)


def test_a_dead_network_pauses_and_a_shaky_one_is_not_noticed(e, monkeypatch):
    calls, away = [], [True]

    def net(req):
        calls.append(req.url.path)
        if away[0] or len(calls) % 2:
            raise httpx.ConnectError("Network is unreachable")
        return httpx.Response(200, text="da")
    e.app.http_transport = httpx.MockTransport(net)
    monkeypatch.setattr(type(e.app), "offline", lambda self: away[0])

    def do(r):
        with r.app.http() as h:
            r.tell(h.get("https://museum.example/zeiten").text)
        r.done({})
    e.app.ledger.add(work_as(monkeypatch, do), {})
    w = go(e)
    assert e.app.ledger.list()[0].status == "retry_wait" and len(calls) == 3
    away[0] = False
    go(e, w)
    assert e.wa.texts == ["da"]


def test_a_task_that_kills_stan_is_put_aside_and_the_rest_goes_on(e, monkeypatch):
    done = []

    def kill(r):
        raise Dead
    monkeypatch.setitem(tasks.HANDLERS, "learn", lambda r: (done.append(1), r.done({})))
    bad = e.app.ledger.add(work_as(monkeypatch, kill), {"goal": "Etwas Tödliches"}, priority=1)
    e.app.ledger.add("learn", {}, priority=8)
    for _ in range(3):
        w = Worker(e.app)
        with pytest.raises(Dead):
            go(e, w)
        w.resume()
    go(e)
    e.app.channels.flush(force=True)
    assert e.app.ledger.get(bad).status == "blocked" and done == [1]
    assert [t for t in e.wa.texts if "Etwas Tödliches" in t and "abgestürzt" in t] and e.wa.files
    e.app.ledger.heal()
    assert e.app.ledger.get(bad).status == "blocked"  # nicht von selbst wieder


def test_crashes_at_different_places_do_not_add_up(e, monkeypatch):
    model(e, lambda n, q: q)
    n = [0]

    def do(r):
        n[0] += 1
        for i in range(n[0]):
            ask(r.app, f"Frage {i}")
        if n[0] < 7:
            raise Dead
        r.done({})
    t = e.app.ledger.add(work_as(monkeypatch, do), {})
    for _ in range(6):
        w = Worker(e.app)
        with pytest.raises(Dead):
            go(e, w)
        w.resume()
    go(e)
    assert e.app.ledger.get(t).status == "done"


def test_switching_off_is_no_crash(e, monkeypatch):
    t = e.app.ledger.add(work_as(monkeypatch, lambda r: (_ for _ in ()).throw(Dead())), {})
    for _ in range(5):
        w = Worker(e.app)
        with pytest.raises(Dead):
            go(e, w)
        e.app.ledger.ended_well()
        w.resume()
    assert e.app.ledger.get(t).status == "ready"


# ---------------- Das Modell liefert Unbrauchbares ----------------
def test_a_record_instead_of_text_is_asked_again(e):
    asked = model(e, lambda n, q: ["", '{"action": "ans', "{}", "null"][n - 1] if n < 3 else "Hier ist der Text.")
    assert ask(e.app, "schreib") == "Hier ist der Text." and len(asked) == 3


def test_a_wanted_record_passes_on_the_second_time(e):
    asked = model(e, lambda n, q: '{"name": "Timo", "alter": 21}')
    assert ask(e.app, "gib mir JSON") == '{"name": "Timo", "alter": 21}' and len(asked) == 2


@pytest.mark.parametrize("text, bad", [("", True), ("null", True), ("{}", True), ('{"action": "ans', True), ('{"a": 1}', True), ("[]", True), ("Guten Tag", False), ("[1] Quelle eins", False),
                                       ("{Name} bitte einsetzen", False), ("[Link](https://a.example)", False), ("- [ ] offen", False), ("[ ] Brot kaufen", False)])
def test_not_text(text, bad):
    assert bool(not_text(text)) is bad


def test_a_record_must_have_the_wanted_form():
    schema = {"oneOf": [{"type": "object", "required": ["action", "text"], "properties": {"action": {"const": "fertig"}, "text": {"type": "string"}}},
                        {"type": "object", "required": ["action", "n"], "properties": {"action": {"const": "weiter"}, "n": {"type": "integer"}}}]}
    assert fits({"action": "fertig", "text": "ja"}, schema) == "" and fits({"action": "weiter", "n": 3}, schema) == ""
    assert "n: 'x'" in fits({"action": "weiter", "n": "x"}, schema) and fits({"action": "los"}, schema) and fits({"a": 1}, schema)
    assert fits({"l": [{"k": True}, {"k": 1}]}, {"type": "object", "properties": {"l": {"type": "array", "items": {"properties": {"k": {"type": "boolean"}}}}}})
