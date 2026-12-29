"""So, wie es im Alltag war (29.12.2026): die wiederkehrende Suche mit angehängtem Ablauf, fremde Kalender, „bleib bei Einheit 1“, Freigaben in ganzen Sätzen."""

import json
from datetime import datetime, timedelta

import pytest

from conftest import FakeLLM
from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.sandbox import add_document
from stan.services import checks, job, known
from stan.services.mailwatch import calendar_reminders
from stan.services.round import Round
from stan.services.worker import Worker
from stan.util import BERLIN

AD = "Projektassistenz bei der {0} in Kiel. Bewerbung an jobs@firma.example. " + "Termine pflegen, Berichte schreiben, Budget überwachen und mit Lieferanten sprechen. " * 60


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    e.app.cfg.llm.context_tokens = 32768
    e.wa.replier = lambda to: (lambda text: e.wa.send_text(to, text))
    e.conv()
    return e


def ctx(e, **kw):
    return TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], **kw)


def hits(*rows):
    return json.dumps({"status": "erledigt", "ergebnis": [{"nr": i, "titel": t, "url": u, "auszug": "Text"} for i, (t, u) in enumerate(rows, 1)]}, ensure_ascii=False)


def run_all(e):
    w = Worker(e.app)
    for _ in range(60):
        with e.app.db.tx() as c:
            c.execute("UPDATE tasks SET not_before=NULL")
        if not (got := e.app.ledger.acquire(w.owner, kinds=["check_run", "skill_run", "work_list", "job"], lease_s=600)):
            return
        w.run_task(*got)


def ready_flow(e):
    e.app.executor.run("skill.save", {"skill": {"name": "anschreiben", "title": "Anschreiben", "goal": "Aus einer Anzeige ein Anschreiben machen", "input": "Text oder Link der Anzeige", "trigger": ["anzeige"], "documents": [],
                                                "steps": [{"title": "Text", "uses": ["eingabe"], "instruction": "Schreib ein kurzes Anschreiben zur Anzeige."}]}}, role="owner")


def test_the_nine_o_clock_search_runs_itself_and_uses_its_flow_only_for_what_it_found(e):
    ready_flow(e)
    lst = add_document(e.app, "Stellen.md", b"# Stellen\n\n| Nr | Firma | Link |\n|---|---|---|\n| 1 | Altwerk GmbH | https://jobs.example/view/alt-1234567 |")
    for n, firm in ((1234567, "Altwerk GmbH"), (7654321, "Neuwerk GmbH")):
        e.net.pages[f"https://jobs.example/view/x-{n}"] = f"<html><title>Projektassistenz {firm}</title><body><p>{AD.format(firm)}</p></body></html>"
    c = e.app.checks.create({"title": "Stellensuche", "instruction": f"Durchsuch die Portale nach Projektassistenz. Jede neue Stelle, die nicht in {lst} steht, ganz in {lst} speichern und dafür den Ablauf ausführen.",
                             "kind": "weekdays", "time": "09:00", "skill": "anschreiben"}, e.conv().conv_id)
    e.app.web.search = lambda q, n=6, page=1: [{"nr": 1, "titel": "Alt", "url": "https://www.jobs.example/view/x-1234567?utm_source=a", "auszug": "a"}, {"nr": 2, "titel": "Neu", "url": "https://jobs.example/view/x-7654321", "auszug": "b"}]
    seen = []

    def saw(step):
        return lambda messages: (seen.append(messages[-1]["content"]), step(messages) if callable(step) else step)[1]
    key = lambda m: next(iter(__import__("re").findall(r"L\d+", json.dumps(e.app.db.one("SELECT 'L'||MAX(id) k FROM tool_results WHERE tool='web_open'")["k"]))))
    e.app.llm.steps = [saw({"action": "web_search", "args": {"query": "Projektassistenz"}}), saw({"action": "web_open", "args": {"url": "https://jobs.example/view/x-7654321"}}),
                       saw(lambda m: {"action": "edit_document", "args": {"document_id": lst, "anhaengen": "| 2 | Neuwerk GmbH | https://jobs.example/view/x-7654321 |", "quellen": [key(m)]}}),
                       saw(lambda m: {"action": "work_list", "args": {"titel": "Anschreiben", "eintraege": [key(m)], "ablauf": "anschreiben"}}),
                       *[{"action": "report", "relevant": True, "text": "Eine neue Stelle: Neuwerk GmbH, Anschreiben liegt bereit."}] * 3]
    e.app.llm.answers = ["Sehr geehrte Damen und Herren, hiermit bewerbe ich mich."] * 5
    e.app.checks.run_now(c["id"])
    run_all(e)
    assert "Durchsuch die Portale" in seen[0] and '<ablauf name="anschreiben">' in seen[0]
    assert not e.app.db.query("SELECT 1 FROM tasks WHERE kind='skill_run'"), "die Suchanweisung ist keine Eingabe für den Ablauf"
    assert "schon_bekannt" in seen[1] and f"steht in {lst}" in seen[1] and "x-7654321" in seen[1] and "x-1234567" not in seen[1]
    asked = [str(c[1]) for c in e.app.llm.calls if "Schreib ein kurzes Anschreiben" in str(c[1])]
    assert asked and "Projektassistenz bei der Neuwerk GmbH" in asked[0], "der Ablauf bekommt die gefundene Anzeige"
    text = next(
        e.app.documents.source("owner", m["document_id"]) for m in e.app.documents.list("owner") if m["filename"] == "Stellen.md")
    assert text.count("Budget überwachen") == 60 and "web_daten" not in text, "die Anzeige steht ganz drin, abgeschrieben vom Programm"
    assert e.app.checks.get(c["id"])["last_result"].startswith("Eine neue Stelle") and any("Neuwerk" in str(x) for x in e.wa.texts)


def test_a_flow_that_is_no_longer_there_is_still_reported(e):
    c = e.app.checks.create({"title": "Suche", "instruction": "Such etwas im Netz", "kind": "daily"})
    with e.app.db.tx() as t:
        t.execute("UPDATE checks SET skill='weg' WHERE id=?", (c["id"],))
    assert "gibt es nicht mehr" in checks.execute(e.app, c["id"], True)


def sieve(e, goal, **p):
    st = {**job.new_state(goal), **p}
    return st, known.Known(e.app, st, goal)


def test_known_hits_are_one_line_and_nothing_is_lost(e):
    d = add_document(e.app, "Liste.md", b"| 7 | Junior Projektmanager (m/w/d) | Nordwerk GmbH | Kiel |\n\nhttps://de.portal.example/jobs/view/titel-4490630866")
    st, k = sieve(e, f"Vergleiche mit {d}")
    same_elsewhere = json.dumps({"gesamt": 2, "stellen": [{"nr": 1, "titel": "Junior Projektmanager (w/m/d)", "firma": "Nordwerk GmbH", "link": "https://amt.example/suche/10000-9988776655-S"},
                                                         {"nr": 2, "titel": "Junior Projektmanager (w/m/d)", "firma": "Südwerk GmbH", "link": "https://amt.example/suche/10000-1122334455-S"}]}, ensure_ascii=False)
    r = json.loads(k.sift(same_elsewhere, "L1"))
    assert [x["nr"] for x in r["stellen"]] == [2] and "Nordwerk" in r["schon_bekannt"][0] and d in r["schon_bekannt"][0]
    r = json.loads(k.sift(hits(("A", "https://portal.example/jobs/view/4490630866?trk=x"), ("B", "https://portal.example/jobs/view/5550630866")), "L2"))
    assert [x["titel"] for x in r["ergebnis"]] == ["B"]
    r = json.loads(k.sift(hits(("B", "https://portal.example/jobs/view/5550630866")), "L3"))
    assert not r["ergebnis"] and "kam schon in L2" in r["schon_bekannt"][0]
    assert k.sift("kein json", "L4") == "kein json" and k.sift('{"treffer": [{"text": "x"}]}', "L4") == '{"treffer": [{"text": "x"}]}'


def test_the_list_may_be_called_by_its_name(e):
    d = add_document(e.app, "Stellenliste.md", b"| 1 | Projektassistenz | https://a.example/stelle-12345678 |")
    _, k = sieve(e, "Speichere jede neue Stelle, die noch nicht in der Stellenliste steht")
    assert f"steht in {d}" in k.sift(hits(("Projektassistenz", "https://www.a.example/s/12345678")), "L1")


def test_a_generic_page_is_not_taken_for_a_known_entry(e):
    d = add_document(e.app, "Liste.md", "Junior Projektmanager Jobs in Kiel gibt es viele, zuletzt am 20261229 gesehen".encode())
    _, k = sieve(e, f"Vergleiche mit {d}")
    r = json.loads(k.sift(hits(("Junior Projektmanager Jobs in Kiel", "https://a.example/20261229/jobs")), "L1"))
    assert len(r["ergebnis"]) == 1 and "schon_bekannt" not in r


def test_what_a_finished_run_saw_is_known_next_time_but_not_after_a_broken_one_or_a_change(e):
    c = e.app.checks.create({"title": "Suche", "instruction": "Such etwas im Netz", "kind": "daily"})
    rows = hits(("A", "https://a.example/eins"))
    st, k = sieve(e, "x", aufgabe=c["id"])
    k.sift(rows, "L1")
    assert "schon_bekannt" not in sieve(e, "x", aufgabe=c["id"])[1].sift(rows, "L2"), "der Lauf war nicht zu Ende"
    known.remember(e.app, c["id"], st)
    assert "schon da" in sieve(e, "x", aufgabe=c["id"])[1].sift(rows, "L3")
    assert "schon_bekannt" not in sieve(e, "x", aufgabe=c["id"])[1].sift(rows.replace("Text", "jetzt 20 % billiger"), "L4"), "geändert ist neu"
    e.app.checks.update(c["id"], {"instruction": "Such etwas ganz anderes im Netz"})
    assert "schon_bekannt" not in sieve(e, "x", aufgabe=c["id"])[1].sift(rows, "L5")


def test_nothing_is_read_over_and_over(e):
    d = add_document(e.app, "Lang.md", ("# Liste\n" + "\n".join(f"Zeile {i} mit Firma{i} GmbH" for i in range(90))).encode())
    p = job.new_state(f"Arbeite mit {d}")
    p["round"] = 1

    def a_round():
        r = Round(e.app, p, [], False, lambda: None, lambda: None, checks.CHECK)
        r.messages = [{"role": "system", "content": ""}, {"role": "user", "content": ""}]
        return r
    r = a_round()
    r._called("read_document", {"document_id": d})
    assert "Firma3 GmbH" in r.messages[-1]["content"]
    r._called("read_document", {"document_id": d, "offset": 0})
    assert "steht weiter oben" in r.messages[-1]["content"]
    r = a_round()
    r._called("read_document", {"document_id": d})
    assert "Firma3 GmbH" in r.messages[-1]["content"] and not r.gained, "in der nächsten Runde einmal, aber das ist kein Fortschritt"
    r = a_round()
    r._called("read_document", {"document_id": d})
    assert "schon 2-mal ganz gelesen" in r.messages[-1]["content"]
    r._called("read_document", {"document_id": d, "finden": ["firma88 gmbh", "Nirgendwo AG"]})
    assert "Zeile 88" in r.messages[-1]["content"] and "„Nirgendwo AG“: kommt nicht vor" in r.messages[-1]["content"]
    r._called("edit_document", {"document_id": d, "anhaengen": "Neu"})
    new = p["docs"][-1]
    r._called("read_document", {"document_id": new})
    assert "Firma3 GmbH" in r.messages[-1]["content"], "geändert: darf wieder gelesen werden"


def test_past_the_end_says_so(e):
    d = add_document(e.app, "Kurz.md", b"Nur ein Satz.")
    r = json.loads(run_tool(ctx(e), "read_document", {"document_id": d, "offset": 5000}))
    assert "schon zu Ende" in r["ende"] and "fehler" not in r


def test_a_sentence_from_a_pdf_can_be_replaced_as_it_was_read(e):
    from stan.documents.ops import apply_edits
    text = "Die Verbindung von Prozessen, **digitaler** Transformation und Enterprise-Technology entspricht der Schnittstelle. Ende."
    got = apply_edits(text, {"ersetzen": [{"alt": "Prozessen, digitaler Transformation und EnterpriseTechnology\nentspricht der Schnitt-\nstelle.", "neu": "Prozessen und Technik passt."}]})
    assert got == "Die Verbindung von Prozessen und Technik passt. Ende."


# ---------------- Kalender ----------------
def foreign(e):
    e.g.calendars = [{"id": "fremd", "summary": "Kalender von Kim", "selected": True, "accessRole": "reader"}, {"id": "fam", "summary": "Familie", "selected": True, "accessRole": "writer"}]
    soon = datetime.now(BERLIN).replace(second=0, microsecond=0) + timedelta(minutes=10)
    for i, (cal, title) in enumerate((("fremd", "Kims Aufgabe"), ("fam", "Essen bei Oma"))):
        e.g.add_event(f"x{i}", title, soon, 30)
        e.g.events[f"x{i}"]["_cal"] = cal
    return soon


def test_a_calendar_he_may_only_read_never_reminds(e):
    foreign(e)
    calendar_reminders(e.app)
    said = json.dumps(e.wa.texts, ensure_ascii=False)
    assert "Essen bei Oma" in said and "Kims Aufgabe" not in said
    r = json.loads(run_tool(ctx(e), "calendar_list", {}))
    assert "Kims Aufgabe" not in json.dumps(r["termine"], ensure_ascii=False) and "Kalender von Kim" in r["fremde_kalender"]
    assert "Kims Aufgabe" in run_tool(ctx(e), "calendar_list", {"kalender": "Kalender von Kim"})


def test_ignoring_a_calendar_holds_for_good_and_works_at_once(e):
    soon = foreign(e)
    c = ctx(e)
    c.foreign = True  # gleich nach dem Lesen fremder Termine: trotzdem ohne Rückfrage
    r = json.loads(run_tool(ctx(e), "calendar_setup", {"kalender": "familie", "modus": "ignorieren"}))
    assert r["status"] == "erledigt"
    calendar_reminders(e.app)
    assert "Oma" not in json.dumps(e.wa.texts, ensure_ascii=False)
    e.app.google._calendars = None  # Neustart
    assert not [x for x in e.app.google.events(soon - timedelta(hours=1), soon + timedelta(hours=1)) if x["title"] == "Essen bei Oma"]
    assert {"name": "Familie", "modus": "ignorieren"} in json.loads(run_tool(ctx(e), "calendar_setup", {}))["kalender"]
    assert not e.app.db.query("SELECT 1 FROM ext_refs WHERE kind='event' AND data LIKE '%Oma%'")
    run_tool(ctx(e), "calendar_setup", {"kalender": "Kalender von Kim", "modus": "voll"})
    calendar_reminders(e.app)
    assert "Kims Aufgabe" in json.dumps(e.wa.texts, ensure_ascii=False)


def test_an_unknown_calendar_names_the_ones_there_are(e):
    foreign(e)
    assert "Kalender von Kim, Familie" in run_tool(ctx(e), "calendar_setup", {"kalender": "Arbeit", "modus": "ignorieren"})


# ---------------- Lernen ----------------
def course(e, opened=3):
    cs = e.app.courses
    c = cs.create("owner", "Projektmanagement")
    cs._fill(c["id"], [{"chapter": "", "title": f"Thema {i}", "locators": [], "source": ""} for i in range(1, 7)])
    with e.app.db.tx() as t:
        t.execute("UPDATE course_units SET status='bereit', explanation='Stoff'")
    for _ in range(opened):
        cs.next_lesson("owner")
    return cs, c


@pytest.mark.fragt
def test_stay_at_unit_one_means_stay(e):
    cs, c = course(e)
    r = json.loads(run_tool(ctx(e), "lernkurs", {"was": "bleiben", "kapitel": ["Einheit 1"]}))
    assert r["status"] == "erledigt" and r["ergebnis"]["bleibt_bei"] == "Thema 1", "wirkt sofort, ohne „ja“"
    noon = datetime.now(BERLIN).replace(hour=12, minute=0)
    for d in range(1, 8):
        assert not cs.tick(noon + timedelta(days=d))
    assert not cs.next_lesson("owner") and "1 von 6" in cs.overview(cs.get(c["id"]))["einheiten"]
    assert "bleibt_bei" in cs.overview(cs.get(c["id"]))
    k = ctx(e)
    run_tool(k, "lernkurs", {"was": "lernen", "kapitel": ["1"]})
    assert "Thema 1" in k.final[0] and cs.get(c["id"])["halt"], "noch einmal lesen heißt nicht weiter"
    run_tool(k, "lernkurs", {"was": "lernen"})
    assert "Thema 2" in k.final[0] and not cs.get(c["id"])["halt"]


@pytest.mark.fragt
def test_slowing_down_needs_no_yes_but_starting_does(e):
    course(e)
    for a in ({"was": "takt", "an": False}, {"was": "takt", "pause_bis": "2027-01-10"}, {"was": "aendern", "status": "pausiert"}):
        assert json.loads(run_tool(ctx(e), "lernkurs", a))["status"] == "erledigt", a
    assert json.loads(run_tool(ctx(e), "lernkurs", {"was": "takt", "alle_minuten": 30}))["status"] == "freigabe_nötig"


# ---------------- Freigaben ----------------
@pytest.mark.fragt
def test_an_approval_is_written_for_a_person(e):
    from stan.ops.approvals import approval_text
    ready_flow(e)
    c = e.app.checks.create({"title": "Suche", "instruction": "Such etwas im Netz", "kind": "daily"})
    k = ctx(e)
    run_tool(k, "check_change", {"id": c["id"], "action": "change", "kind": "weekdays", "time": "09:00", "skill": "anschreiben"})
    run_tool(k, "set_reminder", {"text": "Müll", "repeat": "weekly", "when": f"{datetime.now(BERLIN) + timedelta(days=1):%Y-%m-%d} 09:00"})
    run_tool(k, "lernkurs", {"was": "anlegen", "titel": "Spanisch"})
    texts = [approval_text(a) for a in k.pending_approvals]
    assert len(texts) >= 2 and "werktags um 09:00" in texts[0] and "Such etwas im Netz" in texts[0] and "Wiederkehrende Aufgabe „Suche“ ändern" in texts[0]
    assert not any(x in t for t in texts for x in ("{", '"', "check.update", "learning.course", "every_minutes"))
