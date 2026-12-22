"""Geschwindigkeit: Antwort im Schritt (ein Aufruf weniger), schlanker Kontext, Slot-Cache, Vorwärmen."""

import json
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
    assert '"text"' not in json.dumps(app.llm.calls[0][2])
    app.llm.calls.clear()
    app.llm.steps = [{"action": "answer", "text": "  "}]
    app.llm.answers = ["Normal."]
    assert app.agent.handle(owner_conv(app), "Berechne 3*3").text == "Normal."
    assert [c[0] for c in app.llm.calls] == ["json", "chat"]
    app.cfg.agent.inline_answer = False
    app.llm.calls.clear()
    app.agent.handle(owner_conv(app), "Berechne 4*4")
    assert '"text"' not in json.dumps(app.llm.calls[0][2])


def test_lean_context_for_simple_classes(app):
    from conftest import NOTEN, ingest, make_xlsx
    from stan.agent import broker
    ingest(app, "Noten.xlsx", make_xlsx(NOTEN))
    conv = owner_conv(app)
    lean = broker.context_block(app, conv, "erinner mich", "reminder", ["D1"], 5000)
    full = broker.context_block(app, conv, "Noten", "table", ["D1"], 5000)
    assert "Noten" not in lean and "Datumshilfe" in lean
    assert "Noten" in full and len(lean) < len(full)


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
    from conftest import make_pdf
    from stan.agent import broker
    from stan.util import approx_tokens
    d = ingest_many_tables(app, 39)
    conv = owner_conv(app)
    ctx = broker.context_block(app, conv, "Was steht in D1?", "general", [d], 5000)
    assert approx_tokens(ctx) < 5200 and "weitere Tabellen" in ctx
    assert ctx.count("Tabelle `") <= broker.MAX_TABLES_PER_DOC
    app.cfg.llm.context_tokens = 4000  # extrem knapp: Sicherheitsnetz muss kürzen statt Fehler 400 zu riskieren
    app.llm.answers = ["ok"]
    app.agent.handle(conv, "Zeig mir D1")
    sent = sum(len(m["content"]) for m in app.llm.calls[-1][1])
    assert sent / 3.0 < 4000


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
    assert "Tools:" in first[0]["content"] and "Tools:" not in first[-1]["content"]
    assert first[0]["content"] == second[0]["content"]  # identischer Anfang -> wiederverwendbar

    app.cfg.agent.tools_in_system = False
    app.llm.steps = [{"action": "answer", "text": "drei"}]
    app.agent.handle(conv, "Welche Erinnerungen habe ich noch?")
    old = app.llm.calls[-1][1]
    assert "Tools:" in old[-1]["content"] and "Tools:" not in old[0]["content"]
