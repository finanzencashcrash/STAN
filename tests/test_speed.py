"""Geschwindigkeit: Antwort im Schritt (ein Aufruf weniger), schlanker Kontext, Slot-Cache, Vorwärmen."""

import json
import time
from types import SimpleNamespace

import httpx

from stan.config import LLMConfig
from stan.llm.client import LLMClient


def owner_conv(app):
    return app.sessions.get_or_create("whatsapp", "491700000001", "owner", "owner")


def test_inline_answer_saves_a_model_call(app):
    app.llm.steps = [{"action": "answer", "text": "Morgen ist frei. Erschreckend."}]
    r = app.agent.handle(owner_conv(app), "Merk dir nichts, sag nur: was steht an?")
    assert r.text == "Morgen ist frei. Erschreckend."
    assert [c[0] for c in app.llm.calls] == ["json"]  # kein zweiter Aufruf
    assert '"text"' in json.dumps(app.llm.calls[0][2])
    assert app.sessions.history(owner_conv(app).conv_id)[-1]["content"] == r.text


def test_inline_answer_after_tool_step(app):
    app.llm.steps = [{"action": "calc", "args": {"function": "expression", "args": {"expression": "2*21"}}},
                     lambda msgs: {"action": "answer", "text": "42." if "42" in json.dumps(msgs) else "?"}]
    r = app.agent.handle(owner_conv(app), "Berechne 2*21")
    assert r.text == "42." and [c[0] for c in app.llm.calls] == ["json", "json"]


def test_detail_mode_and_empty_text_fall_back_to_answer_call(app):
    app.llm.answers = ["Ausführlich."]
    r = app.agent.handle(owner_conv(app), "detail: Berechne 2*21")
    assert r.text == "Ausführlich."
    assert "noch_offen" not in json.dumps(app.llm.calls[0][2])
    app.llm.calls.clear()
    app.llm.steps = [{"action": "answer", "text": "  "}]
    app.llm.answers = ["Normal."]
    assert app.agent.handle(owner_conv(app), "Berechne 3*3").text == "Normal."
    assert [c[0] for c in app.llm.calls] == ["json", "chat"]
    app.cfg.agent.inline_answer = False
    app.llm.calls.clear()
    app.agent.handle(owner_conv(app), "Berechne 4*4")
    assert "noch_offen" not in json.dumps(app.llm.calls[0][2])


def test_slot_api_calls(tmp_path):
    seen = []

    def h(req: httpx.Request):
        seen.append((req.url.path, req.url.params.get("action"), json.loads(req.content or b"{}")))
        return httpx.Response(200 if req.url.path == "/slots/0" else 501, json={})
    c = LLMClient(LLMConfig())
    c._http = httpx.Client(base_url="http://llm", transport=httpx.MockTransport(h))
    assert c.slot_action(0, "save", "stan-slot0.bin") is True
    assert c.slot_action(1, "restore", "stan-slot1.bin") is False
    assert seen[0] == ("/slots/0", "save", {"filename": "stan-slot0.bin"})
    assert not c.busy()


class WarmLLM:
    def __init__(self, restore_ok):
        self.restore_ok, self.actions, self.chats = restore_ok, [], []

    def health(self):
        return {"ok": True}

    def slot_action(self, slot, action, filename=None, wait_s=10):
        self.actions.append((slot, action))
        return action == "save" or slot in self.restore_ok

    def chat(self, messages, slot=None, max_tokens=None, priority="interactive", **kw):
        self.chats.append((slot, messages[0]["content"][:20], max_tokens, priority))

    def busy(self):
        return False


def test_warmup_restores_or_precomputes_and_guards_saving(app):
    from stan.llm import warm
    llm = WarmLLM(restore_ok={1})
    app.__dict__["llm"] = llm
    assert warm.save_all(app) == []  # vor dem Start nie sichern (würde gute Sicherung überschreiben)
    out = warm.startup(app, wait_s=1)
    assert out == {"geladen": [1], "vorgewärmt": [0]}
    assert llm.chats[0][0] == 0 and llm.chats[0][2] == 1 and llm.chats[0][3] == "background"
    assert llm.chats[0][1].startswith("You are STAN")
    assert warm.save_all(app) == [0, 1]


def test_worker_saves_slots_periodically_and_respects_vision(app):
    from stan.services.worker import Worker
    llm = WarmLLM(restore_ok=set())
    app.__dict__["llm"] = llm
    w = Worker(app)
    w.save_slots()
    assert llm.actions == []  # Vorwärmen noch nicht fertig
    app.warm_done = True
    w.save_slots()
    w.save_slots()  # Intervall: nur einmal
    assert [a for a in llm.actions if a[1] == "save"] == [(0, "save"), (1, "save")]
    app.__dict__["vision"] = SimpleNamespace(busy=1)
    app.ledger.add("reflection", {})
    w.tick()
    assert app.db.one("SELECT status FROM tasks WHERE kind='reflection'")["status"] == "ready"


def test_many_tables_do_not_blow_the_context(app):
    """Regression: PDF mit 39 Tabellen schickte 20k Token an einen Slot mit 16k."""
    from stan.agent import standing
    from stan.util import approx_tokens
    d = ingest_many_tables(app, 39)
    conv = owner_conv(app)
    ctx = standing.sync(app, conv, [d], 5000)[0]["text"]
    assert approx_tokens(ctx) < 5200 and "weitere Tabellen" in ctx
    assert ctx.count("Tabelle `") <= standing.MAX_TABLES_PER_DOC
    app.cfg.llm.context_tokens = 7500  # extrem knapp: Sicherheitsnetz muss kürzen statt Fehler 400 zu riskieren
    app.llm.answers = ["ok"]
    app.agent.handle(conv, "Zeig mir D1")
    sent = sum(len(m["content"]) for m in app.llm.calls[-1][1])
    assert sent / 3.0 < 7500


def ingest_many_tables(app, n):
    from conftest import ingest, make_xlsx
    sheets = {f"Blatt{i}": [["Modul", "Note", "ECTS"], ["A", 1.7, 6], ["B", 2.3, 6]] for i in range(n)}
    return ingest(app, "Viele.xlsx", make_xlsx(sheets))["document_id"]


def test_tools_sit_in_stable_prefix(app):
    conv = app.sessions.get_or_create("cli", "prefix", "owner", "owner")
    app.llm.steps = [{"action": "answer", "text": "eins"}, {"action": "answer", "text": "zwei"}]
    app.agent.handle(conv, "Erinner mich bitte: welche Erinnerungen habe ich?")
    app.agent.handle(conv, "Welche Erinnerungen stehen morgen an?")
    first, second = app.llm.calls[-2][1], app.llm.calls[-1][1]
    assert "Tools (" in first[0]["content"] and "Tools (" not in first[-1]["content"]
    assert first[0]["content"] == second[0]["content"]  # identischer Anfang -> wiederverwendbar

    app.cfg.agent.tools_in_system = False
    app.llm.steps = [{"action": "answer", "text": "drei"}]
    app.agent.handle(conv, "Welche Erinnerungen habe ich noch?")
    old = app.llm.calls[-1][1]
    assert "Tools (" in old[-1]["content"] and "Tools (" not in old[0]["content"]


class SlowServer:
    """Kleiner echter HTTP-Server statt Attrappe: Nur so zeigt sich, ob eine laufende Anfrage wirklich abbricht."""

    def __init__(self, slow_s=8.0):
        import http.server
        import json as js
        import threading
        self.seen = seen = []

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                body = js.loads(self.rfile.read(int(self.headers["Content-Length"])))
                text = body["messages"][-1]["content"]
                seen.append(text)
                if text == "hintergrund" and seen.count(text) == 1:
                    time.sleep(slow_s)
                out = js.dumps({"choices": [{"message": {"content": f"fertig: {text}"}, "finish_reason": "stop"}]}).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                except OSError:
                    pass

            def log_message(self, *a):
                pass
        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


def test_chat_interrupts_background_work_which_then_finishes(monkeypatch):
    """Regression: „was geht“ wartete über eine Minute, weil im Hintergrund ein Dokument aufbereitet wurde."""
    import threading
    monkeypatch.setattr(LLMClient, "PAUSE_S", 0.3)
    s = SlowServer()
    c = LLMClient(LLMConfig(base_url=s.url, slots=2))
    c.chat([{"role": "user", "content": "warmlaufen"}])  # offene Chat-Verbindung darf nicht mit gekappt werden
    got = []
    t = threading.Thread(target=lambda: got.append(c.chat([{"role": "user", "content": "hintergrund"}], priority="background", wait_s=900).text))
    t.start()
    while "hintergrund" not in s.seen:
        time.sleep(0.02)
    t0 = time.monotonic()
    assert c.chat([{"role": "user", "content": "was geht"}]).text == "fertig: was geht"
    assert time.monotonic() - t0 < 2
    t.join(10)
    assert got == ["fertig: hintergrund"] and s.seen.count("hintergrund") == 2  # von selbst wiederholt, kein Fehler
    s.http.shutdown()


def test_changed_prompt_is_read_before_the_next_message(app):
    from stan.llm import warm
    conv = owner_conv(app)
    app.llm.steps = [{"action": "answer", "text": "Hi."}]
    app.agent.handle(conv, "was geht")
    assert app.llm.calls[-1][1][0]["content"] == app.agent.static_prompt(conv)  # vorgewärmt wird genau das, was gesendet wird
    assert app.ahead.is_set()  # die Antwort ist raus: sofort vorauslesen
    llm = WarmLLM(restore_ok={0, 1})
    app.__dict__["llm"] = llm
    assert warm.refresh(app) and not warm.refresh(app)  # einmal, danach gibt es nichts Neues
    assert llm.chats[0][0] == conv.slot(app.cfg.llm.slots) and llm.chats[0][2:] == (1, "ahead")
    app.executor.run("fact.add", {"text": "Der Owner trinkt Tee."}, role="owner")
    assert warm.refresh(app) and not warm.refresh(app)
    app.warm_done = True
    warm.save_all(app)
    llm.chats.clear()
    assert warm.startup(app, wait_s=1)["geladen"] == [0, 1] and len(llm.chats) == 1  # nach einem Neustart: prüfen, ob die Sicherung noch passt


# ---------------- Eine Änderung, ein Durchgang ----------------
def remind(**more):
    return {"action": "set_reminder", "args": {"text": "Wäsche", "date": "2027-01-15", "time": "09:00", **more.pop("args", {})}, **more}


def test_reply_that_came_with_the_change_saves_a_call(app):
    app.llm.steps = [remind(antwort="Mach ich, am 15. Januar um 9 Uhr.")]
    r = app.agent.handle(owner_conv(app), "Erinner mich am 15.1. um 9 an die Wäsche")
    assert r.text == "Mach ich, am 15. Januar um 9 Uhr." and len(app.llm.calls) == 1 and app.reminders.list("owner")
    assert "[Aktionen: set_reminder: erledigt" in str(app.sessions.history(owner_conv(app).conv_id)[-1])  or app.sessions.history(owner_conv(app).conv_id)[-1]["content"] == r.text


def test_early_reply_only_counts_when_it_is_true(app):
    c = owner_conv(app)
    wrong = [remind(args={"date": "2027-02-31"}, antwort="Steht."),            # ging schief
             remind(args={"weekday": "Sa"}, antwort="Am Freitag, dem 15."),     # Wochentag und Datum passten nicht, berichtigt
             remind(antwort="Steht, kostet 12,50 Euro.")]                       # Zahl aus dem Nichts
    for step in wrong:
        app.llm.calls.clear()
        app.llm.steps = [step, {"action": "answer", "text": "Berichtigt.", "stand": "auskunft"}]
        assert app.agent.handle(c, "Erinner mich").text == "Berichtigt." and len(app.llm.calls) == 2


def test_early_reply_is_only_offered_where_the_result_holds_no_news(app):
    app.agent.handle(owner_conv(app), "Hallo")
    with_reply = {v["properties"]["action"]["const"] for v in app.llm.calls[0][2]["oneOf"] if "antwort" in v["properties"]}
    assert "set_reminder" in with_reply and not with_reply & {"mail_search", "search", "mail_send", "programm", "pc_shell"}


def test_shared_arguments_stand_only_once(app):
    p = app.agent.static_prompt(owner_conv(app))
    assert "change_reminder(id, … wie set_reminder)" in p and p.count("Mo|Di|Mi") == 0
