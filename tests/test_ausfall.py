"""Was ausfallen kann, fällt aus: Modell, Netz, Strom, Platte. Danach muss jede Nachricht genau einmal beantwortet und jede Aktion genau einmal passiert sein."""

import json
import sqlite3
import threading

import httpx
import pytest

from stan.agent.tools import TurnContext, run_tool
from stan.channels.base import Inbound
from stan.config import LLMConfig
from stan.llm import client as llmclient
from stan.llm.client import LLMClient, LLMHiccup, LLMUnavailable
from stan.ops.executor import ExternalUncertain, Operation, OpResult
from stan.services import heal
from stan.services.worker import Worker
from test_durable import ME, e as e, msg, restart, step, until


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    """Wartezeiten vergehen sofort, aber nicht ganz: Andere Fäden sollen drankommen."""
    import time
    real = time.sleep
    for m in ("stan.channels.base.time.sleep",):
        monkeypatch.setattr(m, lambda s: real(min(s, 0.01)))


# ---------------- Modell ----------------
def test_a_message_during_an_outage_is_answered_later_exactly_once(e):
    n = iter(range(9))

    def flaky(_):
        if next(n) < 3:
            raise LLMUnavailable("weg")
        return step("answer", text="Da bin ich.")
    e.app.llm.steps = [flaky] * 4
    e.app.channels.submit(msg("Bist du da?"), None)
    until(lambda: not e.app.channels.post.left() and not e.app.channels.post.waiting())
    assert e.wa.texts == ["Da bin ich."]
    hist = e.app.sessions.history(e.conv().conv_id, 10)
    assert [h["content"] for h in hist if h["role"] == "user"].count("Bist du da?") == 1  # im Verlauf steht sie auch nur einmal


def test_a_second_try_does_not_repeat_what_is_already_done(e):
    def gone(_):
        raise LLMUnavailable("weg")
    todo = step("add_task", section="Aufgaben", text="Reifen wechseln")
    e.app.llm.steps = [todo, gone, todo, step("answer", text="Steht drin.")]
    e.app.channels.submit(msg("Merk dir: Reifen wechseln"), None)
    until(lambda: not e.app.channels.post.left() and not e.app.channels.post.waiting())
    assert [t for _, t in e.app.memory.open_items()].count("Reifen wechseln") == 1 and e.wa.texts == ["Steht drin."]


def _client(handler, monkeypatch):
    monkeypatch.setattr(llmclient.time, "sleep", lambda s: None)
    c = LLMClient(LLMConfig(base_url="http://llm"))
    c._http = c._bg_http = httpx.Client(base_url="http://llm", transport=httpx.MockTransport(handler))
    return c


def _answer(text="ok"):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})


def test_a_restarting_model_costs_time_but_not_the_answer(monkeypatch):
    todo = [_answer(), httpx.Response(503, text="Loading model"), httpx.ReadError("weg"), httpx.Response(500, text="oops"), _answer("doch")]

    def handler(req):
        if req.url.path != "/v1/chat/completions":
            return httpx.Response(200, json={"status": "ok"})
        x = todo.pop(0)
        if isinstance(x, Exception):
            raise x
        return x
    c = _client(handler, monkeypatch)
    ask = [{"role": "user", "content": "?"}]
    assert c.chat(ask).text == "ok" and c.chat(ask).text == "doch"


def test_a_model_that_never_ran_is_reported_at_once(monkeypatch):
    def handler(req):
        raise httpx.ConnectError("nein")
    with pytest.raises(LLMUnavailable):
        _client(handler, monkeypatch).chat([{"role": "user", "content": "?"}])


def test_garbage_is_asked_again_with_other_luck(monkeypatch):
    todo, temps = ["", "{\"a\": ", "[]", '{"a": 1}'], []

    def handler(req):
        temps.append(json.loads(req.content)["temperature"])
        return _answer(todo.pop(0))
    c = _client(handler, monkeypatch)
    schema = {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}}}
    with pytest.raises(llmclient.LLMError):  # dreimal daneben ist kein Ausrutscher mehr
        c.json([{"role": "user", "content": "?"}], schema)
    assert c.json([{"role": "user", "content": "?"}], schema) == {"a": 1}
    assert temps[0] <= 0.2 < temps[1]


def test_silence_is_noticed_in_proportion_to_the_work(monkeypatch):
    seen = []

    def handler(req):
        if req.url.path == "/health" or req.url.path == "/props":
            return httpx.Response(200, json={"status": "ok"})
        seen.append(req.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("still")
    c = _client(handler, monkeypatch)
    with pytest.raises(LLMHiccup):
        c.chat([{"role": "user", "content": "kurz"}], max_tokens=100)
    assert c.stalled == 3 and seen[0] < 130
    with pytest.raises(LLMHiccup):
        c.chat([{"role": "user", "content": "lang " * 12000}], max_tokens=100)
    assert 400 < seen[-1] <= c.cfg.request_timeout_s


# ---------------- Selbstheilung ----------------
def test_a_hanging_service_is_restarted_but_only_in_the_running_service(e, monkeypatch):
    done = []
    monkeypatch.setattr(heal, "restart", lambda unit: done.append(unit) or True)
    e.app.llm.health = lambda: {"ok": True}
    e.app.llm.stalled = 2
    w = Worker(e.app)
    w.watch()
    assert not done  # Test, Messung, Kommandozeile: nie an fremden Diensten drehen
    e.app.live = True
    with e.app.db.tx() as c:
        c.execute("DELETE FROM meta WHERE key='tick:watch'")
    w.watch()
    assert done == ["stan-llm"] and e.app.llm.stalled == 0


def test_a_stuck_stan_gives_up_and_a_healthy_one_does_not(e):
    stop, left = threading.Event(), []
    t = threading.Thread(target=heal.guard, args=(e.app, stop), kwargs={"every": 0.01, "stuck": 0.3, "leave": left.append})
    t.start()
    t.join(0.5)
    assert t.is_alive() and not left
    with e.app.db.conn.lock:  # als hielte jemand die Datenbank für immer fest
        t.join(5)
    assert left == [70]


# ---------------- Briefkasten ----------------
def test_a_message_that_could_not_be_stored_is_not_counted_as_seen(e, monkeypatch):
    post = e.app.channels.post
    monkeypatch.setattr("stan.channels.post.json.dumps", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("disk is full")))
    m = Inbound("whatsapp", ME, "wichtig", message_id="x1", reply_to=ME)
    with pytest.raises(sqlite3.OperationalError):
        e.app.channels.submit(m, None)
    monkeypatch.undo()
    assert not post.left()
    e.app.llm.steps = [step("answer", text="Angekommen.")]
    assert e.app.channels.submit(m, None) and not e.app.channels.submit(m, None)  # beim zweiten Mal ja, danach nicht noch einmal
    until(lambda: not post.left() and not post.waiting())
    assert e.wa.texts == ["Angekommen."]


def test_an_answer_written_just_before_a_crash_is_sent_and_not_made_again(e):
    hub = e.app.channels
    a = hub.post.put("whatsapp", {"channel": "whatsapp", "peer": ME, "text": "Frage", "reply_to": ME}, [])
    hub.post.begin([a])
    conv = e.conv()
    e.app.sessions.add(conv.conv_id, "user", "Frage", {"post": [a]})
    e.app.sessions.add(conv.conv_id, "assistant", "Antwort")
    assert restart(e).resume() == 0 and e.wa.texts == ["Antwort"] and not e.app.llm.calls and not hub.post.left()


def test_a_chat_survives_any_error_inside_its_thread(e, monkeypatch):
    hub, real, bad = e.app.channels, e.app.channels.post.done, iter([True, True])
    monkeypatch.setattr(hub.post, "done", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("disk is full")) if next(bad, False) else real(*a, **k))
    e.app.llm.steps = [step("answer", text="Eins"), step("answer", text="Eins"), step("answer", text="Eins"), step("answer", text="Zwei")]
    hub.submit(msg("Erste"), None)
    until(lambda: not hub.post.left() and not hub.post.waiting())
    hub.submit(msg("Zweite", 1), None)
    until(lambda: not hub.post.left() and not hub.post.waiting())
    assert e.wa.texts[-1] == "Zwei"


# ---------------- Aktionen ----------------
def _op(ex, name, run, **kw):
    ex.register(Operation(name, {"type": "object"}, run, **kw))


def test_an_unclear_action_is_looked_up_before_it_is_repeated(e):
    ex, there = e.app.executor, []

    def lost(app, a, s):
        there.append(a["x"])
        if len(there) == 1:
            raise ExternalUncertain("keine Antwort")
        return OpResult({"ok": True})
    _op(ex, "t.wirkt", lost, applied=lambda app, a, s, since: {"ok": True} if a["x"] in there else None)
    assert ex.run("t.wirkt", {"x": 1}).ok and there == [1]  # angekommen, nur die Antwort fehlte
    there.clear()
    _op(ex, "t.wirkt_nicht", lost, applied=lambda app, a, s, since: None)
    assert ex.run("t.wirkt_nicht", {"x": 1}).ok and there == [1, 1]
    there.clear()
    _op(ex, "t.offen", lost)
    assert ex.run("t.offen", {"x": 1}).status == "outcome_unknown" and there == [1]  # nicht feststellbar: nie von selbst noch einmal


def test_an_approved_action_is_never_repeated_on_its_own(e):
    ex, ran = e.app.executor, []

    def lost(app, a, s):
        ran.append(1)
        raise ExternalUncertain("keine Antwort")
    _op(ex, "t.senden", lost, approval="always", applied=lambda app, a, s, since: None)
    r = ex.run("t.senden", {"x": 1})
    assert r.status == "approval_required" and not ran
    e.app.approvals.decide(r.approval.approval_id, approve=True, actor_id="owner", channel="whatsapp_owner")
    r = ex.run("t.senden", {"x": 1}, approval_id=r.approval.approval_id)
    assert r.status == "outcome_unknown" and ran == [1]


def test_a_lost_google_answer_does_not_make_the_event_twice(e):
    e.app.google.RETRY_WAIT = 0
    real, first = e.net.google.handler, iter([True])

    def handler(req):
        r = real(req)
        if req.method == "POST" and req.url.path.endswith("/events") and next(first, False):
            raise httpx.ReadTimeout("Antwort verloren")
        return r
    e.net.google.handler = handler
    out = run_tool(TurnContext(e.app, e.conv(), "owner", "runtime", 3000), "calendar_add", {"title": "Zahnarzt", "date": "2031-03-04", "start": "10:00"})
    assert [x["summary"] for x in e.net.google.events.values()].count("Zahnarzt") == 1 and "Zahnarzt" in json.dumps(out, ensure_ascii=False, default=str)
