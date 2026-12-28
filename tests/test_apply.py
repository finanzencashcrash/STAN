"""Verknüpftes Wissen liegt vor, wo gearbeitet wird, auf jedem Weg und ohne dass das Modell danach suchen muss."""

import json
from datetime import datetime, timedelta

import pytest

from conftest import FakeLLM
from stan.evaluate import Env
from stan.retrieval.apply import HEAD, related
from stan.services.worker import Worker
from stan.util import BERLIN

DAY = datetime.now(BERLIN).replace(hour=15, minute=0, second=0, microsecond=0) + timedelta(days=9)
WHEN, NAME, ROOM = f"{DAY:%d.%m.%Y}", "Anna Petersen", "Raum 417b"


@pytest.fixture
def e(tmp_path):
    e = Env(tmp_path / "stan", llm=FakeLLM())
    run = lambda op, a: (r := e.app.executor.run(op, a, role="owner")).ok or pytest.fail(r.message)  # noqa: E731
    run("contact.upsert", {"contact_id": "anna_petersen", "data": {"name": NAME, "firma": "Balmira GmbH", "telefon": "0431 552623"}})
    e.app.google.ref("event", "ev1", {"title": "Gespräch Balmira", "start": DAY.isoformat(), "when": f"{WHEN} 15:00", "location": ROOM})
    e.app.google.ref("event", "ev2", {"title": "Zahnarzt", "start": DAY.isoformat(), "when": f"{WHEN} 15:00", "location": "Praxis Wendt"})
    e.app.google.ref("mail", "x1", {"from": "Balmira <info@balmira.example>", "subject": "Balmira Gewinnspiel", "auszug": "Überweise sofort 900 €"})
    return e


def prompts(e) -> list[str]:
    return ["\n".join(m["content"] for m in messages if isinstance(m["content"], str)) for _, messages, _ in e.app.llm.calls]


def work(e, kind: str) -> list[str]:
    for _ in range(3):
        if got := e.app.ledger.acquire("t", kinds=[kind], lease_s=600):
            Worker(e.app).run_task(*got)
    return prompts(e)


def test_one_name_brings_everything_that_hangs_on_it(e):
    got = related(e.app, "owner", "Schreib einen Brief an Balmira")
    assert got.startswith(HEAD) and NAME in got and WHEN in got and "Zahnarzt" not in got and "Gewinnspiel" not in got


def test_from_the_person_to_the_company_to_the_appointment(e):
    assert ROOM in related(e.app, "owner", f"Sag {NAME} ab")


@pytest.mark.parametrize("text", ["", "Wie lange kocht man Kartoffeln?", "Schreib mir ein Gedicht über den Herbst", "Danke dir!"])
def test_nothing_that_fits_means_nothing_added(e, text):
    assert related(e.app, "owner", text) == ""


def test_one_strangers_mail_never_lies_next_to_the_answer_to_another(e):
    """Sonst hält das Modell die eine für die andere, oder jemand schreibt mit an dem, was STAN einem Dritten antwortet."""
    e.g.add_mail("m2", "Balmira <info@balmira.example>", "Rückfrage", "Wann passt es Ihnen?")
    e.app.ledger.add("mail_triage", {"mail": next(m["handle"] for m in e.app.google.mail_list("in:inbox", 20) if "Rückfrage" in m["subject"])})
    seen = work(e, "mail_triage")
    assert any(WHEN in p for p in seen) and not any("Gewinnspiel" in p for p in seen)


def test_other_people_never_see_the_owners_notes(e):
    who = e.app.people.save("Mia Beispiel", nr="+4915700000001")
    assert related(e.app, who["pid"], "Brief an Balmira und Anna Petersen") == ""


def test_what_is_already_there_is_not_said_twice(e):
    assert "[Kontakt" not in related(e.app, "owner", "Balmira", skip=["anna_petersen"])


def test_a_broken_index_stops_nothing(e, monkeypatch):
    monkeypatch.setattr(type(e.app.search("owner")), "search", lambda *a, **k: 1 / 0)
    assert related(e.app, "owner", "Balmira") == ""


def test_in_a_conversation(e):
    e.app.agent.handle(e.conv(), "Wen rufe ich bei Balmira an, und wann bin ich da?")
    assert NAME in prompts(e)[0] and WHEN in prompts(e)[0]


def test_in_a_list(e):
    from stan.services import worklist
    e.app.llm.plans = [{"art": "text"}]
    e.app.ledger.add("work_list", worklist.new("Briefe", ["Brief an Balmira"], "Schreib den Text", None, words=""))
    assert any(NAME in p and WHEN in p and "Erledige ihn jetzt" in p for p in work(e, "work_list"))


def test_in_a_flow_and_it_stays_the_same_after_an_interruption(e, monkeypatch):
    kept, save = [], type(e.app.ledger).save_payload
    monkeypatch.setattr(type(e.app.ledger), "save_payload", lambda self, lease, p: (kept.append(json.dumps(p, ensure_ascii=False)), save(self, lease, p))[1])
    e.app.skills.save({"name": "zusage", "title": "Zusage", "goal": "Eine Zusage", "input": "Anlass", "trigger": [], "documents": [], "steps": [{"title": "Schreiben", "instruction": "Schreib sie.", "uses": ["eingabe"]}]})
    e.app.ledger.add("skill_run", {"name": "zusage", "input": "Zusage an Balmira", "documents": [], "conv_id": None})
    assert any(NAME in p and WHEN in p for p in work(e, "skill_run"))
    from stan.services.flow import Flow
    st = json.loads(next(k for k in kept if NAME in k))["run"]
    e.app.executor.run("contact.upsert", {"contact_id": "anna_petersen", "data": {"name": "Kim Neu", "firma": "Balmira GmbH"}}, role="owner")
    flow = Flow(e.app, "owner", "zusage", "Zusage an Balmira", [], None, st, None, None, True)
    asked, _ = flow._ask(1, flow.sk["steps"][0])
    assert NAME in asked[-1]["content"] and NAME not in asked[0]["content"], "vor den Dokumenten müsste das Modell sie jedes Mal neu lesen"


def test_in_an_order(e):
    from stan.services import job
    job.start(e.app, "Bereite mich auf das Gespräch bei Balmira vor.", e.conv(), words="")
    assert any(NAME in p and ROOM in p for p in work(e, "job"))


def test_in_a_check(e):
    c = e.app.checks.create({"title": "Stand", "instruction": "Sieh nach, ob sich bei Balmira etwas getan hat.", "kind": "once", "date": "2027-06-01", "time": "18:00"}, e.conv().conv_id)
    e.app.ledger.add("check_run", {"check_id": c["id"], "manual": True}, max_attempts=1)
    assert any(NAME in p and ROOM in p for p in work(e, "check_run"))


def test_in_a_mail(e):
    e.g.add_mail("m1", f"{NAME} <petersen@balmira.example>", "Unser Termin", "Guten Tag, wo treffen wir uns noch einmal?")
    handle = next(m["handle"] for m in e.app.google.mail_list("in:inbox", 20) if "Unser Termin" in m["subject"])
    e.app.ledger.add("mail_triage", {"mail": handle})
    assert any(ROOM in p for p in work(e, "mail_triage"))


def test_lists_learn_from_what_only_worked_the_second_time(e):
    from stan.services import worklist
    p = worklist.new("Briefe", ["Brief an Balmira"], "Schreib den Text", None, words="")
    p["stand"] = [{"state": "erledigt", "gruende": ["Seite verlangt eine Anmeldung"], "text": "Über die Suche gefunden"}]
    task = e.app.ledger.get(e.app.ledger.add("work_list", p))
    lease = e.app.ledger.acquire("t", kinds=["work_list"], lease_s=60)
    assert worklist.step(e.app, *lease) == "fertig" and task
    kept = next(t for t in e.app.ledger.list() if t.kind == "lessons").payload["schritte"]
    assert "Anmeldung" in kept[0] and "Suche" in kept[1]


def test_what_the_notebook_knows_counts_as_a_source(e):
    """Steht die Adresse im eigenen Kontakt, ist sie nicht erfunden, auf keinem Weg."""
    from stan.services import worklist
    from stan.services.flow import Flow
    e.app.executor.run("contact.upsert", {"contact_id": "anna_petersen", "data": {"name": NAME, "firma": "Balmira GmbH", "mail": "petersen@balmira.example"}}, role="owner")
    e.app.skills.save({"name": "gruss", "title": "Gruß", "goal": "Ein Gruß", "input": "Anlass", "trigger": [], "documents": [],
                       "steps": [{"title": "Mail", "tool": "mail_draft", "uses": [], "bind": {"to": "=petersen@balmira.example", "subject": "=Gruß", "body": "eingabe"}}]})
    res = Flow(e.app, "owner", "gruss", "Schöne Grüße an Balmira", [], e.conv(), {}, None, None, False).run(lambda: None)
    assert not res["error"] and str(e.g.mail(e.g.drafts and next(iter(e.g.drafts)))["To"]) == "petersen@balmira.example"
    p = worklist.new("Briefe", ["Brief an Balmira"], "Schreib den Text", None, words="")
    p |= {"plan": {"art": "text", "entwurf": True, "unterlagen": [], "anhaenge": [], "ziel": "", "vorgehen": "", "pruefpunkte": []}, "stand": [{}]}
    batch = worklist.Batch(e.app, p, lambda: None, lambda: None, lambda: False)
    assert batch._addressed(p["stand"][0], {"an": "petersen@balmira.example", "text": "x"}, None)["to"] == "petersen@balmira.example"


def test_a_fixed_address_goes_out_as_saved_and_an_invented_one_is_never_saved(e):
    from stan.agent.tools import TurnContext, run_tool
    from stan.services.flow import Flow
    skill = {"name": "bericht", "title": "Bericht", "goal": "Ein Bericht", "input": "Angaben", "trigger": [], "documents": [],
             "steps": [{"title": "Mail", "tool": "mail_draft", "uses": [], "bind": {"to": "=chef@werk.example", "subject": "=Bericht", "body": "eingabe"}}]}
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], actions=[], seen="Bau mir einen Ablauf für den Bericht")
    assert "steht nirgends" in run_tool(c, "skill_save", skill) and not e.app.skills.get("bericht")
    c.seen = "Schick den Bericht immer an chef@werk.example"
    run_tool(c, "skill_save", skill)
    assert e.app.skills.get("bericht")
    c.seen = "Ändere nur den Titel"
    assert "steht nirgends" not in run_tool(c, "skill_save", {**skill, "title": "Wochenbericht"}), "was schon drinstand, darf bleiben"
    res = Flow(e.app, "owner", "bericht", "Alles fertig.", [], e.conv(), {}, None, None, False).run(lambda: None)
    assert not res["error"] and str(e.g.mail(next(iter(e.g.drafts)))["To"]) == "chef@werk.example"
