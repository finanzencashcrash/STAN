"""Die Nacht vom 28. auf den 29.12.2026: 21 Bewerbungen, 5,5 Stunden. Je Ursache ein Test."""

import json
import re

import httpx
import pytest

from conftest import FakeLLM, ingest
from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.config import LLMConfig
from stan.llm.client import LLMClient, LLMTooLong
from stan.llm.room import RESULT_PREFIX
from stan.services import application, job
from stan.services.flow import result_schema, run_skill
from stan.services.skills import SkillError, pretends
from stan.services.worker import Worker

LINK = "https://jobs.example/7"
AD = "Projektassistenz bei der Beispiel GmbH in Kiel. " + "Du planst Termine, pflegst Listen und hältst den Kontakt zu den Beteiligten. " * 6


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    e.app.warm_done = True
    with e.app.db.tx() as c:
        c.execute("DELETE FROM tasks")
    return e


def chat(e, message="", **kw):
    return TurnContext(e.app, e.conv(), "owner", "owner", 3000, touched_docs=[], message=message, **kw)


def letter(uses="eingabe", **kw):
    return {"name": "brief", "title": "Brief", "goal": "Brief schreiben", "input": "Thema", "steps": [
        {"title": "Stichpunkte", "instruction": "Stichpunkte zum Thema sammeln.", "uses": [uses]},
        {"title": "Brief", "instruction": "Daraus den Brief schreiben.", "uses": ["schritt1"], **kw}]}


def done(text="", fehlt="", **kw):
    return json.dumps({"fehlt": fehlt, "ergebnis": text, **kw}, ensure_ascii=False)


# ---------------- Ein Ergebnis kann nicht mehr im falschen Feld landen ----------------
def test_only_a_text_that_goes_out_has_room_for_a_remark(e):
    assert "vermerk" not in result_schema(False)["properties"] and result_schema(True)["properties"]["vermerk"]["maxLength"] == 200
    e.app.skills.save(letter())
    asked = []
    real = e.app.llm.text_in
    e.app.llm.text_in = lambda m, schema, **kw: asked.append("vermerk" in schema["properties"]) or real(m, schema, **kw)
    e.app.llm.answers = [done("Punkt A"), done("Lieber Kim, Punkt A.", vermerk="Skill-Check bestanden")]
    res = run_skill(e.app, "owner", "brief", "Sommerfest")
    assert not res["error"] and res["final"].startswith("Lieber Kim, Punkt A.") and "Skill-Check" not in res["final"] and asked == [False, True]


def test_an_empty_answer_is_asked_again_and_what_is_missing_stops_the_flow(e):
    e.app.skills.save(letter())
    e.app.llm.answers = [done("Punkt A"), done(""), done("Lieber Kim, Punkt A.")]
    assert run_skill(e.app, "owner", "brief", "Sommerfest")["final"].startswith("Lieber Kim")
    e.app.llm.answers = [done(fehlt="die Stellenanzeige")]
    res = run_skill(e.app, "owner", "brief", "Sommerfest")
    assert "die Stellenanzeige" in res["error"] and not res["outputs"]
    e.app.llm.answers = [done("Punkt A"), done(fehlt="der Name")]
    assert "Es fehlt der Name" in run_skill(e.app, "owner", "brief", "Sommerfest")["error"]


@pytest.mark.parametrize("what,goes_on", [("fertiges Ergebnis", True), ("nur eine Meldung", False)])
def test_a_result_and_a_complaint_at_once_are_settled_by_the_model(e, what, goes_on):
    e.app.skills.save(letter())
    e.app.llm.answers, e.app.llm.steps = [done("Punkt A"), done("BLOCKED: Kein Brief möglich.", fehlt="die Anzeige")], [{"ist": what}]
    res = run_skill(e.app, "owner", "brief", "Sommerfest")
    assert bool(res["error"]) is not goes_on and (not goes_on or any("die Anzeige" in x for x in res["doubt"]))


def test_documents_the_instruction_speaks_of_are_there_to_read(e):
    d = ingest(e.app, "Regeln.md", "# Regeln\nImmer mit Moin beginnen.\n".encode())["document_id"]
    sk = letter()
    sk["steps"][1]["instruction"] = f"Brief nach den Regeln in {d} schreiben."
    e.app.skills.save(sk)
    e.app.llm.answers = [done("Punkt A"), done("Moin Kim, Punkt A.")]
    assert not run_skill(e.app, "owner", "brief", "Sommerfest")["error"]
    assert "Immer mit Moin beginnen" in str(e.app.llm.calls[-1][1])


# ---------------- Ein falsches Zeichen kostet nicht den ganzen Brief ----------------
def _client(handler):
    c = LLMClient(LLMConfig(base_url="http://llm", slots=2))
    c._http = httpx.Client(base_url="http://llm", transport=httpx.MockTransport(handler))
    return c


def _says(text):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})


FORM = {"type": "object", "additionalProperties": False, "required": ["ergebnis"], "properties": {"ergebnis": {"type": "string"}}}


def test_a_stray_character_is_mended_where_it_stands():
    good = "Sehr geehrte Damen und Herren,\n\n" + " ".join(f"im Projekt {n} habe ich Termine geplant, Listen gepflegt und Berichte geschrieben." for n in "ABCDEFGHIJ")
    bad = good + " Gern arbeite ich mich in neue 领域 ein."
    asked = []

    def handler(req):
        body = json.loads(req.content)
        asked.append(body)
        if "stellen" in str(body["response_format"]):
            return _says(json.dumps({"stellen": ["Gern arbeite ich mich in neue Gebiete ein."]}))
        return _says(json.dumps({"ergebnis": bad}, ensure_ascii=False))
    out = _client(handler).json([{"role": "user", "content": "Schreib den Brief"}], FORM, max_tokens=250)
    assert out["ergebnis"] == good + " Gern arbeite ich mich in neue Gebiete ein." and len(asked) == 2
    assert asked[1]["max_tokens"] < 300 and asked[1]["messages"][0] == asked[0]["messages"][0]  # baut auf derselben Anfrage auf, gelesen ist alles schon


def test_does_the_repair_not_help_it_is_written_anew():
    good = "Guten Tag,\n\n" + "das ist ein ganz gewöhnlicher Satz mit genug Wörtern darin. " * 14
    texts = iter([good + "Neue 领域 dazu.", good + "Alles gut."])

    def handler(req):
        if "stellen" in str(json.loads(req.content)["response_format"]):
            return _says(json.dumps({"stellen": ["Neue 领域 dazu."]}, ensure_ascii=False))
        return _says(json.dumps({"ergebnis": next(texts)}, ensure_ascii=False))
    assert _client(handler).json([{"role": "user", "content": "x"}], FORM, max_tokens=250)["ergebnis"].endswith("Alles gut.")


# ---------------- Zu lange Anfragen ----------------
def _full(needed):
    return httpx.Response(400, json={"error": {"code": 400, "message": f"request ({needed} tokens) exceeds the available context size (8192 tokens), try increasing it", "type": "exceed_context_size_error",
                                               "n_prompt_tokens": needed, "n_ctx": 8192}})


def test_too_long_is_cut_by_the_real_count_and_sent_once_more():
    sizes = []

    def handler(req):
        n = sum(len(m["content"]) for m in json.loads(req.content)["messages"]) // 2  # hier sind es zwei Zeichen je Token, geschätzt waren drei
        sizes.append(n)
        return _full(n) if n > 8192 else _says('{"ergebnis": "gut"}')
    messages = [{"role": "system", "content": "s" * 2000}, *({"role": "user", "content": f"{RESULT_PREFIX}web_open:\n" + "x" * 6000} for _ in range(3))]
    assert _client(handler).json(messages, FORM, max_tokens=200) == {"ergebnis": "gut"}
    assert len(sizes) == 2 and sizes[1] < 8000 and "x" * 5000 in messages[-1]["content"]  # das Neueste bleibt
    with pytest.raises(LLMTooLong):  # gibt es nichts zu kürzen, steht das ehrlich da
        _client(handler).json([{"role": "system", "content": "s" * 30000}], FORM, max_tokens=200)


def test_a_full_round_ends_instead_of_failing_the_order(e):
    job.start(e.app, "Zwei Rechnungen", e.conv())
    full = LLMTooLong("exceeds the available context size", 40000, 32768)

    def boom(messages):
        raise full
    e.app.llm.steps = [{"action": "calc", "args": {"function": "expression", "args": {"expression": "1 + 1"}}}, boom, {"action": "fertig", "text": "Es sind 2.", "offen": []}]
    for _ in range(3):
        Worker(e.app).jobs()
    assert any("Es sind 2." in t for t in e.wa.texts) and not e.app.ledger.unfinished()


# ---------------- Ein erprobter Ablauf bleibt, wie er ist ----------------
def test_a_step_that_only_talks_about_a_tool_is_refused(e):
    talk = letter()
    talk["steps"][1]["instruction"] = "Brief schreiben. Dann PDF erstellen mit create_file(filename, format=pdf)."
    assert pretends(talk["steps"][1]) == "create_file" and not pretends({"title": "PDF", "tool": "create_file"})
    with pytest.raises(SkillError, match="create_file"):
        e.app.skills.save(talk)
    ghost = letter()
    ghost["steps"][0]["instruction"] = "Stichpunkte nach D77 sammeln."
    with pytest.raises(SkillError, match="D77"):
        e.app.skills.save(ghost)


@pytest.mark.fragt
def test_an_order_for_work_never_rebuilds_a_proven_workflow(e):
    e.app.skills.save(letter())
    change = {"name": "brief", "step": 2, "instruction": "Den Brief in drei Sätzen schreiben."}
    order = "mach die 21 Bewerbungen komplett neu, einmal durch deinen Workflow, und achte auf die Vorlage"
    assert "freigabe_nötig" in run_tool(chat(e, order), "skill_edit_step", change)  # auch an einem unerprobten nur mit Ja
    e.app.skills.fared("brief", gut=e.app.skills.get("brief")["version"])
    v = e.app.skills.get("brief")["version"]
    again = {**change, "instruction": "Den Brief in zwei Sätzen schreiben."}
    for a in (again, {**again, "gewollt": "der Ablauf soll künftig kürzere Briefe schreiben"}):  # ohne Beleg, und mit Worten, die niemand gesagt hat
        out = run_tool(chat(e, order), "skill_edit_step", a)
        assert "erprobt" in out and e.app.skills.get("brief")["version"] == v
    assert "erprobt" in run_tool(chat(e, order), "skill_edit", {"name": "brief", "ersetzen": [{"alt": "sammeln", "neu": "erfinden"}]})
    assert "erprobt" in run_tool(chat(e, order), "skill_save", letter())
    wish = "Der Ablauf soll ab jetzt immer nur zwei Sätze schreiben"
    out = run_tool(chat(e, wish), "skill_edit_step", {**again, "gewollt": "soll ab jetzt immer nur zwei Sätze schreiben"})
    assert "freigabe_nötig" in out and e.app.skills.get("brief")["version"] == v  # auch dann erst nach dem Ja
    ask = e.app.approvals.pending()[-1]
    assert "brief" in ask.summary and "zwei Sätzen" in ask.preview
    e.app.approvals.decide(ask.approval_id, approve=True, actor_id="owner", channel="cli_local")
    assert e.app.executor.run("skill.edit_step", {"name": "brief", "step": 2, "instruction": again["instruction"]}, scope=ask.scope, role="owner", approval_id=ask.approval_id).ok
    assert e.app.skills.get("brief")["version"] == v + 1


def _broken(e, history: bool):
    """Der Ablauf, wie ihn die Nacht vorfand: Schritt 1 schreibt schon den ganzen Brief und redet von create_file."""
    docs = application.find_documents(e.app)
    sk = {"name": "bewerbung", "title": "Bewerbung", "goal": "Anschreiben bis zum Entwurf", "input": "Stellenanzeige", "trigger": [], "documents": list(docs.values()), "steps": application._former(docs)}
    e.app.skills.save(sk)
    path = e.app.skills.dir / "bewerbung.json"
    was = json.loads(path.read_text())
    if history:
        (e.app.skills.hist).mkdir(exist_ok=True)
        (e.app.skills.hist / "bewerbung-v1.json").write_text(json.dumps(was))
    was["steps"][0] = {"title": "Anschreiben erstellen und als PDF speichern", "uses": ["eingabe"], "instruction": "Anschreiben schreiben. Dann PDF erstellen mit create_file(filename, format=pdf, content=…)."}
    path.write_text(json.dumps({**was, "version": 5}))


@pytest.mark.parametrize("history", [True, False])
def test_the_update_repairs_the_damaged_application(e, history):
    _broken(e, history)
    Worker(e.app).migrate()
    new = e.app.skills.get("bewerbung")
    assert [s["title"] for s in new["steps"]] == [s["title"] for s in application.build(e.app, application.find_documents(e.app))["steps"]] and not any(pretends(s) for s in new["steps"])
    assert 5 in e.app.skills.versions("bewerbung") and e.app.skills.settled("bewerbung")  # die alte Fassung liegt noch da, die neue ist fest
    Worker(e.app).migrate()
    assert e.app.skills.get("bewerbung")["version"] == new["version"]


def test_any_damaged_workflow_gets_its_step_back(e):
    e.app.skills.save(letter())
    path = e.app.skills.dir / "brief.json"
    was = json.loads(path.read_text())
    e.app.skills.hist.mkdir(exist_ok=True)
    (e.app.skills.hist / "brief-v1.json").write_text(json.dumps(was))
    bad = json.loads(json.dumps(was))
    bad["steps"][1] = {"title": "Brief als PDF", "instruction": "Brief schreiben und create_file(format=pdf) aufrufen.", "uses": ["schritt1"]}
    path.write_text(json.dumps({**bad, "version": 2}))
    assert e.app.skills.heal() == ["brief"] and e.app.skills.heal() == []
    assert e.app.skills.get("brief")["steps"][1]["instruction"] == "Daraus den Brief schreiben."


# ---------------- Dasselbe für viele: alle auf einmal ----------------
def test_single_runs_are_pointed_to_the_list(e):
    e.app.skills.save(letter())
    job.start(e.app, "Briefe für A, B, C und D mit dem Ablauf brief", e.conv())
    run = lambda x: {"action": "skill_run", "args": {"name": "brief", "input": x}}  # noqa: E731
    e.app.llm.steps = [run("Thema A"), run("Thema B"), run("Thema C"), run("Thema C"), run("Thema D"), {"action": "fertig", "text": "Fertig.", "offen": []}]
    e.app.llm.answers = [done(f"{k} {n}") for n in "ABCD" for k in ("Punkt", "Brief")]
    Worker(e.app).jobs()
    said = {str(m["content"]) for c in e.app.llm.calls for m in (c[1] or []) if m["role"] == "user" and "work_list (ablauf „brief“" in str(m["content"])}
    held = [x for x in said if x.startswith("Noch nicht ausgeführt")]
    assert len(said) == 2 and len(held) == 1 and not e.app.llm.answers  # beim ersten Ergebnis gesagt, beim dritten Mal nachgefragt, danach entscheidet das Modell


# ---------------- Links, die es nicht mehr gibt ----------------
def test_a_page_read_before_is_still_there_when_the_link_is_dead(e):
    e.net.pages[LINK] = f"<html><title>Projektassistenz</title><body><p>{AD}</p></body></html>"
    assert "Projektassistenz bei der Beispiel GmbH" in run_tool(chat(e), "web_open", {"url": LINK})
    del e.net.pages[LINK]
    out = run_tool(chat(e), "web_open", {"url": LINK})
    assert "Projektassistenz bei der Beispiel GmbH" in out and "nicht mehr zu lesen" in out
    e.app.skills.save(letter())
    e.app.llm.answers = [done("Punkt A"), done("Brief A")]
    res = run_skill(e.app, "owner", "brief", f"Stelle: {LINK}")
    assert not res["error"] and any("nicht mehr zu lesen" in x for x in res["doubt"])
    with pytest.raises(Exception):  # wer wissen will, ob es sie noch gibt, bekommt eine ehrliche Antwort
        e.app.web.page_text(LINK)
    assert "fehler" in run_tool(chat(e), "web_open", {"url": "https://jobs.example/nie-gelesen"})


# ---------------- Was beim Owner ankommt ----------------
def test_a_forgotten_attachment_stands_out(e):
    cv, *letters = [ingest(e.app, f"{n}.md", f"# {n}\n\nText {n}\n".encode())["document_id"] for n in ("Lebenslauf neu", "Brief A", "Brief B", "Brief C", "Brief D", "Brief E")]
    p = {"did": []}
    for i, d in enumerate(letters):
        out = json.loads(run_tool(chat(e), "mail_draft", {"to": f"firma{i}@example.org", "subject": f"Bewerbung {i}", "body": "Anbei.", "attachments": [d, cv] if i != 3 else [d]}))
        p["did"].append({"op": "mail_draft", "text": out["ergebnis"]["entwurf"]})
    odd = job.odd_drafts(e.app, p)
    assert len(odd) == 1 and p["did"][3]["text"] in odd[0] and cv in odd[0]
    assert not job.odd_drafts(e.app, {"did": p["did"][:3]})  # drei sind noch kein Muster


def test_the_report_brings_results_not_leftovers(e):
    made = [json.loads(run_tool(chat(e), "create_file", {"filename": n, "format": f, "content": f"# {n}\n\nEin ganz normaler Text für {n}."}))["ergebnis"]["document_id"]
            for n, f in (("Anschreiben Nord", "md"), ("Anschreiben Nord fertig", "pdf"), ("Übersicht", "md"), ("Verworfen", "pdf"))]
    assert e.app.executor.run("document.hide", {"document_id": made[3]}, scope="owner", role="owner").ok
    e.wa.files.clear()
    p = {**job.new_state("Schreib alle Briefe " + "und noch einen " * 12), "docs": made, "conv_id": e.conv().conv_id}
    job._deliver(e.app, p, f"Fertig. Die Übersicht liegt in {made[2]}.")
    names = " ".join(str(f[0]) if isinstance(f, tuple) else str(f) for f in e.wa.files)
    print(names)
    assert "Nord_fertig" in names.replace(" ", "_") and "bersicht" in names and "Verworfen" not in names and not re.search(r"Anschreiben[ _]Nord\.md", names)
    assert "Verworfen" not in e.wa.texts[-1] and "Auszug" not in job.title(p) and len(job.title(p)) < 95


def test_the_interim_report_names_what_exists(e, monkeypatch):
    p = {**job.new_state("Alle Briefe"), "docs": ["D1", "D2"], "did": [{"op": "mail_draft", "text": "ENT1 an Kim"}], "started": 1, "todo": "alter Stand"}
    job._still_here(e.app, p)
    assert "2 Dateien und 1 Mailentwurf" in e.wa.texts[-1] and "alter Stand" not in e.wa.texts[-1]
    n = len(e.wa.texts)
    job._still_here(e.app, {**p, "said": None, "said_n": 0, "unterlauf": {"run": {"stand": [{"state": "erledigt"}] * 3}}})
    assert len(e.wa.texts) == n  # die Liste meldet sich selbst


def test_tables_are_readable_on_the_phone():
    from stan.channels.whatsapp import to_whatsapp
    out = to_whatsapp("Stand:\n| Nr | Firma | Link |\n|---|:---|---|\n| 1 | **Nord** | https://a.example |\n| 2 | Süd | – |\n\nEnde | hier")
    assert out == "Stand:\n*Nr · Firma · Link*\n• 1 · *Nord* · https://a.example\n• 2 · Süd · –\n\nEnde | hier"


def test_a_push_with_umlauts_and_quotes_arrives(e, monkeypatch):
    e.app.cfg.notify.ntfy_url, e.app.cfg.secrets["STAN_NTFY_TOPIC"] = "https://ntfy.example", "thema"
    got = []
    monkeypatch.setattr(e.app, "http", lambda **kw: httpx.Client(transport=httpx.MockTransport(lambda r: got.append(r) or httpx.Response(200))))
    assert e.app.push.send("STAN: „Übersicht“\nfertig – prüfen", "Text")
    assert dict(got[0].headers.raw)[b"Title"].decode() == "STAN: „Übersicht“ fertig – prüfen"


@pytest.mark.fragt
def test_nothing_that_runs_by_itself_is_created_or_changed_without_a_yes(e):
    for tool, args in (("skill_save", letter()), ("set_reminder", {"text": "Müll", "time": "18:00", "date": "2099-01-01", "recur": "weekly"}),
                       ("check_create", {"title": "Stellen", "instruction": "Neue Stellen suchen und melden.", "kind": "daily", "time": "09:00"})):
        out = run_tool(chat(e, "leg das bitte an"), tool, args)
        assert "freigabe_nötig" in out, (tool, out)
    assert not e.app.skills.get("brief") and not e.app.reminders.list("owner", 10)
    assert "freigabe_nötig" not in run_tool(chat(e, "erinner mich morgen"), "set_reminder", {"text": "Einmal", "time": "18:00", "date": "2099-01-01"})
