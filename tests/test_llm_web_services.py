"""LLM-Client-Protokoll, Web-UI-Sicherheit, T18, T20, T22, T23, Rechnen (E08)."""

import json
from decimal import Decimal

import httpx
import pytest

from stan.calc import finance
from stan.config import LLMConfig
from stan.llm.client import LLMClient, LLMError, LLMUnavailable


# ---------------- llama.cpp-Protokoll ----------------
def _client(handler):
    c = LLMClient(LLMConfig(base_url="http://llm", slots=2))
    c._http = httpx.Client(base_url="http://llm", transport=httpx.MockTransport(handler))
    return c


def test_llm_request_uses_cache_slot_and_no_thinking():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "<think>lang</think>Hallo"},
                                                      "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 900, "completion_tokens": 3},
                                         "timings": {"cache_n": 850, "prompt_n": 50, "prompt_ms": 400, "predicted_ms": 300}})

    c = _client(handler)
    comp = c.chat([{"role": "user", "content": "hi"}], slot=1)
    assert comp.text == "Hallo"
    assert seen["cache_prompt"] is True and seen["id_slot"] == 1
    assert seen["chat_template_kwargs"] == {"enable_thinking": False}
    assert comp.cached_tokens == 850


def test_llm_json_schema_and_validation():
    def handler(req):
        body = json.loads(req.content)
        assert body["response_format"]["type"] == "json_schema"
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"action": "answer"}'}, "finish_reason": "stop"}]})

    assert _client(handler).json([{"role": "user", "content": "x"}], {"type": "object"}) == {"action": "answer"}


@pytest.mark.parametrize("content,finish", [("", "stop"), ('{"a": ', "length"), ("kein json", "stop")])
def test_llm_json_rejects_broken_output(content, finish):
    def handler(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": finish}]})

    with pytest.raises(LLMError):
        _client(handler).json([{"role": "user", "content": "x"}], {"type": "object"})


def test_t22_llm_unreachable_is_explicit():
    def handler(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(LLMUnavailable):
        _client(handler).chat([{"role": "user", "content": "x"}])


def test_llm_streaming():
    sse = ('data: {"choices":[{"delta":{"content":"Hal"}}]}\n\n'
           'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}],"timings":{"cache_n":5}}\n\n'
           "data: [DONE]\n\n")

    def handler(req):
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    toks = []
    comp = _client(handler).chat([{"role": "user", "content": "x"}], on_token=toks.append)
    assert comp.text == "Hallo" and toks == ["Hal", "lo"]


# ---------------- Rechnen (deterministisch) ----------------
def test_calc_deterministic():
    assert finance.run("npv", {"rate": 0.05, "cashflows": [-1000, 300, 400, 500]}) == {"npv": "80.44"}
    assert finance.run("npv", {"rate": "5%".rstrip("%") and 0.05, "cashflows": ["-1000", "300", "400", "500"]})["npv"] == "80.44"
    assert finance.run("weighted_average", {"values": [1.7, 2.3, 1.3], "weights": [6, 6, 5]})["ergebnis"] == "1.7941"
    assert finance.run("expression", {"expression": "2^10"})["ergebnis"] == "1024"
    assert finance.run("position_size", {"account": 10000, "risk_pct": 1, "entry": 100, "stop": 95})["units"] == "20.0000"
    w = finance.run("whatif_npv", {"rate": 0.05, "cashflows": [-1000, 300, 400, 500],
                                   "scenarios": {"worst": {"rate": 0.08, "cf_factor": 0.9}}, "sensitivity": [0.03, 0.07]})
    assert w["basis"]["npv"] == "80.44" and Decimal(w["worst"]["npv"]) < 0
    for bad in ("__import__('os')", "open('x')", "a+1", "9**99999"):
        with pytest.raises(finance.CalcError):
            finance.evaluate(bad)
    with pytest.raises(finance.CalcError):
        finance.run("irr", {"cashflows": [100, 200]})


# ---------------- Web-UI ----------------
@pytest.fixture
def client(app):
    from fastapi.testclient import TestClient
    from stan.web.auth import hash_password
    from stan.web.server import create_app
    app.cfg.web.password_hash = hash_password("richtig-langes-pw")
    return TestClient(create_app(app))


def test_web_requires_login_and_csrf(client, app):
    assert client.get("/api/status").status_code == 401
    assert client.post("/login", data={"password": "falsch"}, follow_redirects=False).headers["location"].startswith("/login")
    client.post("/login", data={"password": "richtig-langes-pw"})
    assert client.get("/api/status").status_code == 200
    assert client.post("/api/reset").status_code == 403
    csrf = client.get("/api/session").json()["csrf"]
    assert client.post("/api/reset", headers={"x-csrf": csrf}).status_code == 200


def test_web_get_never_approves(client, app):
    client.post("/login", data={"password": "richtig-langes-pw"})
    r = app.executor.run("message.send", {"channel": "whatsapp", "to": "4915112345678", "text": "x"}, role="runtime")
    aid = r.approval.approval_id
    client.get(f"/api/approvals/{aid}")
    client.get("/api/approvals")
    assert app.approvals.get(aid).decision == "pending"
    csrf = client.get("/api/session").json()["csrf"]
    res = client.post(f"/api/approvals/{aid}", json={"approve": False}, headers={"x-csrf": csrf})
    assert res.json()["status"] == "denied"


def test_web_chat_streams(client, app):
    client.post("/login", data={"password": "richtig-langes-pw"})
    csrf = client.get("/api/session").json()["csrf"]
    app.llm.answers = ["Servus"]
    r = client.post("/api/chat", data={"text": "Hallo"}, headers={"x-csrf": csrf})
    assert "event: done" in r.text and "Servus" in r.text


def test_sidecar_endpoint_requires_token(client, app):
    assert client.post("/internal/whatsapp/inbound", json={}).status_code in (401, 403)


# ---------------- T20: fehlendes/falsches Backupmount ----------------
def test_t20_backup_refuses_missing_mount(app, tmp_path):
    from stan.services.backup import BackupError, check_target, run_backup
    app.cfg.backup.enabled = True
    app.cfg.backup.mount = str(tmp_path / "mnt-leer")
    app.cfg.backup.repo = str(tmp_path / "mnt-leer" / "borg")
    (tmp_path / "mnt-leer").mkdir()
    with pytest.raises(BackupError, match="nicht gemountet"):
        check_target(app)
    with pytest.raises(BackupError):
        run_backup(app)
    assert not (tmp_path / "mnt-leer" / "borg").exists()
    r = app.executor.run("backup.run", {}, role="owner")
    assert r.status == "failed"


def test_t21_db_snapshot_consistent(app):
    from stan.ops.db import Database
    from stan.services.backup import snapshot_databases
    app.executor.run("active.add", {"section": "Notizen", "text": "vor backup"}, role="runtime")
    target = snapshot_databases(app)
    copy = Database(target / "operations.sqlite")
    n = copy.one("SELECT COUNT(*) n FROM audit_events")["n"]
    assert n == app.db.one("SELECT COUNT(*) n FROM audit_events")["n"]


# ---------------- T18: Ressourcen-Admission ----------------
def test_t18_heavy_job_admission(app, monkeypatch):
    from stan.services import resources
    monkeypatch.setattr(resources, "mem_available_pct", lambda: 5.0)
    ok, why = app.resources.admit_heavy()
    assert not ok and "RAM" in why
    assert app.resources.background_paused()
    from stan.services.worker import Worker
    app.ledger.add("compile_document", {"document_id": "D1"})
    Worker(app).tick()
    comp = [t for t in app.ledger.list() if t.kind == "compile_document"]
    assert comp and all(t.status == "ready" for t in comp)  # nicht gestartet


# ---------------- T23: doppelte Scheduler / unveränderte Reminder ----------------
def test_t23_scheduler_dedupe_and_no_spam(app):
    from stan.services.briefing import write_briefing
    from stan.services.worker import Worker
    w = Worker(app)
    w.schedule()
    w.schedule()
    n = sum(1 for t in app.ledger.list() if t.kind == "briefing")
    assert n <= 1
    _, changed1 = write_briefing(app)
    _, changed2 = write_briefing(app)
    assert changed1 and not changed2


def test_briefing_finds_deadlines(app):
    from stan.services.briefing import build_briefing
    from stan.util import BERLIN, utcnow
    from datetime import timedelta
    soon = (utcnow().astimezone(BERLIN) + timedelta(days=3)).date().isoformat()
    past = (utcnow().astimezone(BERLIN) - timedelta(days=2)).date().isoformat()
    app.executor.run("active.add", {"section": "Deadlines", "text": f"Hausarbeit abgeben {soon}"}, role="runtime")
    app.executor.run("active.add", {"section": "Deadlines", "text": f"Rechnung zahlen {past}"}, role="runtime")
    b = build_briefing(app)
    assert "Hausarbeit" in b and "Überfällig" in b


def test_trading_stats_read_only(app):
    from conftest import ingest, make_xlsx
    from stan.services.trading import stats
    d = ingest(app, "journal.xlsx", make_xlsx({"Trades": [["Symbol", "Profit"], ["EURUSD", 50], ["EURUSD", -20],
                                                           ["DAX", 30], ["DAX", -40]]}))
    s = stats(app, "owner", d["dataset_ids"][0], "profit", "symbol")
    assert s["trades"] == 4 and s["netto"] == "20.00" and s["profit_factor"] == "1.33" and s["max_drawdown"] == "40.00"
    assert not any("order" in n or "trade." in n for n in app.executor.ops)


def test_reflection_report(app):
    from stan.services.reflection import build_reflection
    app.executor.run("event.append", {"date": "2026-12-01", "type": "bewerbung", "domain": "career",
                                      "description": "Bewerbung X"}, role="runtime")
    rel, text = build_reflection(app, days=3650)
    assert "bewerbung" in text and "ohne festgehaltenes Ergebnis" in text


def test_logo_and_favicon_served(client):
    assert client.get("/favicon.ico").headers["content-type"] == "image/x-icon"
    r = client.get("/icons/logo.svg")
    assert r.status_code == 200 and r.text.startswith("<svg")
    assert client.get("/icons/../server.py").status_code == 404
    assert client.get("/manifest.webmanifest").json()["icons"]


# ---------------- Unsinn von außen ----------------
@pytest.mark.parametrize("body", ["", "kaputt", "[1]", "\"x\"", "null", "{\"alias\": [1]}", "{\"approve\": \"vielleicht\"}", "{\"active\": 7}", pytest.param("[" * 100_000, id="tief")])
@pytest.mark.parametrize("path", ["/api/documents/D1/alias", "/api/approvals/x", "/api/stop", "/internal/whatsapp/inbound"])
def test_garbage_from_outside_gets_an_answer_and_changes_nothing(client, app, path, body):
    from stan.channels.whatsapp import WhatsAppChannel
    app.channels.register("whatsapp", WhatsAppChannel(app))
    client.post("/login", data={"password": "richtig-langes-pw"})
    api = type(client)(client.app, client=("127.0.0.1", 5), cookies=client.cookies)
    got = api.post(path, content=body, headers={"x-csrf": client.get("/api/session").json()["csrf"], "x-stan-token": app.cfg.secrets.get("STAN_SIDECAR_TOKEN", "")})
    assert got.status_code == 400 and got.json()["detail"] and not app.stop.active()


def test_a_message_with_one_wrong_field_still_arrives(app):
    from stan.channels.whatsapp import WhatsAppChannel
    from stan.util import shaped
    from stan.web.server import INBOUND
    seen, wa = [], WhatsAppChannel(app)
    app.channels.submit = lambda msg, reply: seen.append(msg) and False
    wa.handle_inbound(shaped({"from": 4915700000000, "text": "Hallo", "quoted": "kaputt", "media": {"filename": ["x"], "data_b64": "%%%a"}, "is_group": "nein"}, INBOUND)[0])
    assert seen[0].text == "Hallo" and seen[0].peer == "4915700000000" and not seen[0].is_group and "noch einmal schicken" in seen[0].problem


def test_unexpected_errors_are_answered_readably_and_land_in_the_log(client, app, monkeypatch, caplog):
    client.post("/login", data={"password": "richtig-langes-pw"})
    monkeypatch.setattr(type(app.documents), "list", lambda *a, **k: {}["weg"])
    got = type(client)(client.app, cookies=client.cookies, raise_server_exceptions=False).get("/api/documents")
    assert got.status_code == 500 and "weg" in got.json()["detail"] and any(r.exc_info for r in caplog.records)


@pytest.mark.parametrize("argv", [["import", "gibt-es-nicht.pdf"], ["sql", "T1", "DROP TABLE x"], ["docs", "--scope", "fremd"], ["cards", "make", "quatsch"], ["compile", "D999"]])
def test_the_terminal_says_what_went_wrong(app, monkeypatch, capsys, argv):
    from stan import cli
    monkeypatch.setattr(cli, "_app", lambda a: app)
    assert cli.main(argv) == 1
    said = capsys.readouterr()
    assert "Das ging nicht: " in said.err and "Traceback" not in said.err + said.out
