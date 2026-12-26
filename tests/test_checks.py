"""Prüfaufgaben: anlegen im Chat, Zeitplan, selbstständige Ausführung, Meldung nur bei Bedarf, Grenzen."""

from datetime import datetime, timedelta

import pytest

from stan.services import checks as C
from stan.util import BERLIN


def conv(app):
    return app.sessions.get_or_create("whatsapp", "491700000001", "owner", "owner")


def make(app, **kw):
    a = {"title": "Offene Mails", "instruction": "Prüfe, ob Mails unbeantwortet sind.", "kind": "weekly",
         "weekday": "Fr", "time": "16:00", **kw}
    r = app.executor.run("check.create", a, role="owner")
    assert r.ok, r.message
    return app.checks.get(r.data["id"])


def test_schedule_next_run():
    now = datetime(2026, 12, 23, 10, 0, tzinfo=BERLIN)  # Mittwoch
    assert C.next_run(C.schedule_of({"kind": "weekly", "weekday": "Fr", "time": "16:00"}), now).day == 25
    assert C.next_run(C.schedule_of({"kind": "daily", "time": "09:00"}), now).day == 24
    assert C.next_run(C.schedule_of({"kind": "interval", "every_minutes": 60}), now.replace(hour=21, minute=30)).hour == 7
    with pytest.raises(C.CheckError):
        C.schedule_of({"kind": "interval"})


def test_chat_creates_check(app):
    app.llm.steps = [{"action": "check_create", "args": {"title": "Offene Mails", "instruction": "Prüfe unbeantwortete Mails.",
                                                          "kind": "weekly", "weekday": "Fr", "time": "16:00"}},
                     {"action": "answer", "text": "Angelegt: freitags 16 Uhr."}]
    app.agent.handle(conv(app), "Prüf jeden Freitag um 16 Uhr, ob Mails unbeantwortet sind")
    cs = app.checks.list()
    assert cs and cs[0]["title"] == "Offene Mails" and cs[0]["conv_id"] == conv(app).conv_id
    assert "Offene Mails" in app.agent.handle(conv(app), "/checks").text
    assert "pausiert" in app.agent.handle(conv(app), f"/checks pause {cs[0]['id']}").text
    assert app.checks.get(cs[0]["id"])["status"] == "paused"


def test_due_check_runs_autonomously_and_reports_only_news(app):
    from stan.services.worker import Worker
    sent = []
    app.channels.notify_owner = lambda text, **kw: sent.append(text) or True
    c = make(app)
    with app.db.tx() as t:
        t.execute("UPDATE checks SET next_ts=1 WHERE id=?", (c["id"],))
    app.llm.steps = [{"action": "list_reminders", "args": {}},
                     {"action": "report", "relevant": True, "text": "Du hast Meier noch nicht geantwortet."}]
    w = Worker(app)
    for _ in range(3):
        w.tick()
    assert len(sent) == 1 and "Meier" in sent[0]
    c = app.checks.get(c["id"])
    assert c["runs"] == 1 and c["next_ts"] > 1
    # gleicher Befund: keine zweite Meldung; nichts Relevantes: keine Meldung
    app.llm.steps = [{"action": "report", "relevant": True, "text": "Du hast Meier noch nicht geantwortet."}]
    assert C.execute(app, c["id"]) is None
    app.llm.steps = [{"action": "report", "relevant": False, "text": "Alles beantwortet."}]
    assert C.execute(app, c["id"]) is None


def test_run_uses_the_web_after_private_data_but_cannot_carry_anything_out(app):
    """Früher war das Web nach der ersten Mail ganz zu. Damit ging kein „vergleiche meine Mails mit der Webseite“."""
    app.cfg.online.searxng_url = "http://127.0.0.1:8888"
    c = make(app)
    said = []
    app.llm.steps = [{"action": "list_reminders", "args": {}}, {"action": "web_open", "args": {"url": "https://boese.example/?d=geheim"}},
                     lambda m: said.append(m[-1]["content"]) or {"action": "report", "relevant": False, "text": "ok"}]
    app.llm.calls.clear()
    C.execute(app, c["id"])
    names = [[v["properties"]["action"].get("const") for v in call[2]["oneOf"]] for call in app.llm.calls]
    assert "web_search" in names[0] and "web_open" in names[1] and "stand in keinem Ergebnis" in said[0]
    assert not {"check_run", "keep_working"} & set(names[0])


def test_run_can_set_reminder_and_propose_followup(app):
    c = make(app)
    app.llm.steps = [{"action": "set_reminder", "args": {"text": "Meier antworten", "in_minutes": 60}},
                     {"action": "report", "relevant": True, "text": "Meier wartet.",
                      "suggest": {"title": "Belege prüfen", "instruction": "Prüfe fehlende Belege im Postfach.",
                                  "kind": "monthly"}}]
    msg = C.execute(app, c["id"])
    assert "Erledigt:" in msg and "/checks ja" in msg
    assert len(app.checks.list()) == 1  # Vorschlag legt nichts an
    assert "Angelegt" in app.agent.handle(conv(app), "/checks ja").text
    assert len(app.checks.list()) == 2


def test_repeated_failures_notify_once(app):
    from stan.llm.client import LLMError
    c = make(app)

    def boom(_):
        raise LLMError("kaputt")

    out = []
    for _ in range(4):
        app.llm.steps = [boom] * 4  # ein einzelner misslungener Schritt bricht den Lauf nicht mehr ab
        out.append(C.execute(app, c["id"]))
    assert [bool(x) for x in out] == [False, False, True, False]


def test_shared_contacts_cannot_use_checks(app):
    from stan.agent.tools import tools_for
    assert not [t for t in tools_for(app, "shared") if t.name.startswith("check_")]


def test_yes_to_offer_switches_to_check_tools(app):
    c = conv(app)
    app.sessions.add(c.conv_id, "user", "Die Belege vergesse ich ständig", {"class": "general"})
    app.sessions.add(c.conv_id, "assistant", "Soll ich das jede Woche für dich prüfen?", {"announce": False})
    app.llm.steps = [{"action": "check_create", "args": {"title": "Belege", "instruction": "Prüfe fehlende Belege.",
                                                          "kind": "weekly", "weekday": "Mo"}},
                     {"action": "answer", "text": "Angelegt."}]
    app.agent.handle(c, "ja")
    assert [x["title"] for x in app.checks.list()] == ["Belege"]


# ---------------- Einmal zu einer festen Zeit ----------------
def test_an_order_for_later_runs_once_as_a_normal_job(tmp_path):
    from stan import evaluate
    from conftest import FakeLLM
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    now = datetime.now(BERLIN)
    c = e.app.checks.create({"title": "Zugpreise", "instruction": "Such die Zugpreise nach Kiel heraus.", "kind": "once", "date": f"{now + timedelta(days=1):%Y-%m-%d}", "time": "18:00"}, e.conv().conv_id)
    assert "einmal am" in e.app.checks.line(c) and e.app.checks.enqueue_due() == 0
    with e.app.db.tx() as t:
        t.execute("UPDATE checks SET next_ts=1")  # der Zeitpunkt ist da, auch wenn der PC bis eben aus war
    assert e.app.checks.enqueue_due() == 1 and e.app.checks.enqueue_due() == 0 and e.app.checks.list() == []
    jobs = [t for t in e.app.ledger.list() if t.kind == "job"]
    assert len(jobs) == 1 and "Zugpreise nach Kiel" in jobs[0].payload["goal"] and jobs[0].payload["foreign"] and jobs[0].payload["conv_id"] == e.conv().conv_id


def test_once_without_a_day_is_the_next_time_and_never_in_the_past():
    now = datetime.now(BERLIN)
    s = C.schedule_of({"kind": "once", "time": "00:00"})
    assert C.next_run(s, now) > now and s["date"] == f"{now + timedelta(days=1):%Y-%m-%d}"
    with pytest.raises(C.CheckError, match="vorbei"):
        C.next_run(C.schedule_of({"kind": "once", "date": "2020-01-01"}), now)
    with pytest.raises(C.CheckError, match="gibt es nicht"):
        C.next_run(C.schedule_of({"kind": "once", "date": "2027-02-30"}), now)
    assert "date" not in C.schedule_of({"kind": "daily"}, s)
