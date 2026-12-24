"""Absturz an jeder Stelle: STAN wird mitten in der Arbeit beendet und neu gestartet. Am Ende ist alles genau einmal da."""

import json

import pytest

from conftest import FakeLLM
from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.ops.stop import reconcile
from stan.sandbox import add_document
from stan.services import job
from stan.services.worker import Worker


class Crash(BaseException):
    """Prozess weg: kein except-Zweig bekommt das mit."""


def bomb(e, at: int):
    """Zählt alle Stellen, an denen etwas festgehalten oder bewirkt wird, und stürzt an der at-ten ab."""
    n = [0]

    def tick(*_):
        n[0] += 1
        if n[0] == at:
            raise Crash

    def wrap(obj, name, before=True, after=True):
        real = getattr(obj, name)

        def run(*a, **kw):
            if before:
                tick()
            out = real(*a, **kw)
            if after:
                tick()
            return out
        setattr(obj, name, run)
    wrap(e.app.executor, "run")
    wrap(e.app.executor, "_set_state", after=False)  # gewirkt, aber noch nicht vermerkt
    wrap(e.app.ledger, "save_payload")
    wrap(e.app.llm, "json", after=False)
    wrap(e.app.llm, "chat", after=False)
    return n


PLAN = [("create_file", {"filename": "Angebot", "format": "md", "content": "# Angebot\nFenster putzen für alle"}),
        ("set_reminder", {"text": "Angebot prüfen", "in_minutes": 500}),
        ("calendar_add", {"title": "Besichtigung", "date": "2031-03-04", "start": "10:00"}),
        ("mail_draft", {"to": "x@y.example", "subject": "Angebot", "body": "Guten Tag, anbei unser Angebot."}),
        ("skill_run", {"name": "zusage", "input": "Bitte zusagen"})]


def world(e):
    names = [m["title"] for m in e.app.documents.list("owner") if not e.app.documents.is_log(m)]
    return {"create_file": sum("Angebot" in n for n in names), "set_reminder": len(e.app.reminders.list("owner")),
            "calendar_add": sum(v["summary"] == "Besichtigung" for v in e.g.events.values()), "drafts": len(e.g.drafts)}


def work(e, plan):
    """Ein Modell, das seinen Verlauf liest: Was dort gelungen ist, macht es nicht noch einmal; bei offenem Ausgang sieht es nach."""
    def next_step(messages, schema, **kw):
        if "action" not in json.dumps(schema):  # Angaben für einen Werkzeugschritt des Ablaufs
            return {}
        t = next(t for t in e.app.ledger.list() if t.kind == "job")
        ok = {x["n"] for x in t.payload["log"] if x["ok"]}
        w = world(e)
        for tool, args in plan:
            if tool in ok or w.get(tool):
                continue
            if any(x["n"] == tool and "Neustart" in x["z"] or "neu gestartet" in x["z"] for x in t.payload["log"]) and w["drafts"] >= 1 + (tool == "skill_run"):
                continue  # „erst nachsehen“: Es ist schon da
            return {"action": tool, "args": args}
        return {"action": "fertig", "text": "Alles ist angelegt.", "offen": []}
    return next_step


def start(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    add_document(e.app, "Muster.md", b"# Muster\nText", "whatsapp")
    r = run_tool(TurnContext(e.app, e.conv(), "owner", "owner", 3000, touched_docs=[]), "skill_save", {
        "name": "zusage", "title": "Zusage", "goal": "Eine Zusage schreiben", "input": "Text", "steps": [
            {"title": "Text", "instruction": "Schreib die Zusage"},
            {"title": "Entwurf", "instruction": "Leg den Entwurf an", "tool": "mail_draft", "uses": ["schritt1"],
             "bind": {"to": "=a@b.example", "subject": "=Zusage", "body": "schritt1"}}]})
    assert "erledigt" in r, r
    return e


def finish(e):
    for _ in range(12):
        got = e.app.ledger.acquire("t", kinds=["job", "skill_run"], lease_s=600)
        if not got:
            return
        Worker(e.app).run_task(*got)


def scenario(tmp_path, at: int, kind: str = "job") -> tuple[bool, dict, list]:
    e = start(tmp_path)
    e.app.llm.json = work(e, PLAN)
    e.app.llm.answers = ["Ich sage gern zu."] * 9
    if kind == "job":
        job.start(e.app, "Leg das Angebot ganz an", None)
    else:
        e.app.ledger.add("skill_run", {"name": "zusage", "input": "Bitte", "documents": [], "conv_id": None}, max_attempts=1)
    real = {o: dict(vars(o)) for o in (e.app.executor, e.app.ledger, e.app.llm)}
    n = bomb(e, at)
    crashed = False
    try:
        finish(e)
    except Crash:
        crashed = True
    for o, attrs in real.items():  # neuer Prozess auf denselben Daten
        o.__dict__.clear()
        o.__dict__.update(attrs)
    e.app.ledger.release_all()
    reconcile(e.app)
    finish(e)
    return crashed, {**world(e), "stellen": n[0]}, e.wa.texts


@pytest.mark.parametrize("at", [*range(2, 57, 6), 13, 29, 45])
def test_a_job_survives_a_crash_anywhere(tmp_path, at):
    crashed, w, said = scenario(tmp_path, at)
    assert crashed
    assert (w["create_file"], w["set_reminder"], w["calendar_add"], w["drafts"]) == (1, 1, 1, 2), (at, w, said)
    assert sum("Alles ist angelegt" in t for t in said) == 1, said


@pytest.mark.parametrize("at", [2, 5, 7, 9, 11])
def test_a_workflow_survives_a_crash_anywhere(tmp_path, at):
    crashed, w, said = scenario(tmp_path, at, "skill_run")
    assert w["drafts"] == 1 and len(said) == 1, (at, w, said)


def test_database_from_before_gets_the_new_column(tmp_path):
    import sqlite3
    from stan.ops.db import SCHEMA, Database
    c = sqlite3.connect(tmp_path / "alt.db")
    c.executescript(SCHEMA)
    c.close()
    for _ in range(2):
        assert "result_json" in {r["name"] for r in Database(tmp_path / "alt.db").query("PRAGMA table_info(executions)")}
