"""Überall gleich viel können und wissen: Was im Gespräch geht, geht auch im Auftrag im Hintergrund, in Prüfaufgaben, Listen und Abläufen.
Fehlt irgendwo etwas ohne Grund, schlägt das hier an und nicht erst beim Owner."""

from __future__ import annotations

import json

import pymupdf
import pytest
from conftest import FakeLLM
from conftest import ingest as _ingest
from test_workflows import ctx, _drain

from stan import evaluate
from stan.agent.tools import TOOLS, run_tool, tools_for
from stan.documents import look, office
from stan.documents.make import make
from stan.llm.client import LLMUnavailable
from stan.services import checks, job, round as round_, worklist
from stan.services.flow import run_skill
from stan.services.skills import NOT_A_STEP, SKILL_TOOLS

LETTER = ("Max Beispiel\nMusterweg 1\n24000 Kiel\n\nFirma X GmbH\nPersonal\n\nKiel, 24. Dezember 2026\n\n**Bewerbung als Projektleiter**\n\n"
          "Sehr geehrte Damen und Herren,\n\n" + "dies ist ein längerer Absatz mit genug Text für mehrere Zeilen. " * 6 + "\n\nMit freundlichen Grüßen\nMax Beispiel")
CSS = ("@page {margin: 96pt 69pt 85pt 83pt} body {font-family: serif; font-size: 12pt; line-height: 1.5} "
       ".erster {text-align: right; font-size: 10pt; color: #1a1aaa} .datum {text-align: right} .betreff {font-size: 13pt; font-weight: bold}")


def ingest(app, name, data):
    return _ingest(app, name, data)["document_id"]


def step(tool, **args):
    return {"action": tool, "args": args}


DONE = {"action": "fertig", "text": "Alles erledigt.", "offen": []}


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    e.app.warm_done = True
    with e.app.db.tx() as c:
        c.execute("DELETE FROM tasks")
    return e


def files(e, ext):
    return [m for m in e.app.documents.list("owner") if m["filename"].endswith(ext)]


def spans(data):
    return [(s["text"], round(s["size"], 1), round(s["bbox"][2])) for b in pymupdf.open("pdf", data)[0].get_text("dict")["blocks"] for ln in b.get("lines", []) for s in ln["spans"] if s["text"].strip()]


def letters(e, *names):
    """Ablauf mit fester Vorlage, wie ihn der Owner einmal eingerichtet hat."""
    pattern = ingest(e.app, "Muster.pdf", make("pdf", LETTER, CSS))
    r = json.loads(run_tool(ctx(e), "skill_save", {
        "name": "brief", "title": "Brief", "goal": "Aus einer Anzeige einen Brief als PDF und einen Entwurf machen", "input": "Anzeige", "steps": [
            {"title": "Betreff", "instruction": "Nenne den Betreff.", "uses": ["eingabe"]},
            {"title": "Brief", "instruction": "Schreibe den Brief.", "uses": ["eingabe"], "show": True},
            {"title": "PDF", "instruction": "Ablegen.", "tool": "create_file", "uses": ["schritt1"], "bind": {"content": "schritt2", "format": "=pdf", "filename": "schritt1", "vorlage": pattern}},
            {"title": "Entwurf", "instruction": "Entwurf.", "tool": "mail_draft", "uses": ["schritt1"], "bind": {"subject": "schritt1", "body": "=Anbei mein Schreiben.", "attachments": "schritt3"}}]}))
    assert r["status"] == "erledigt", r
    return pattern


# ---------------- Nichts fehlt ohne Grund ----------------
def test_every_tool_is_available_everywhere_or_has_a_reason(e):
    chat = {t.name for t in tools_for(e.app, "owner")}
    assert not chat - set(SKILL_TOOLS) - set(NOT_A_STEP), "In Abläufen fehlt etwas ohne Grund"
    assert not (set(SKILL_TOOLS) | set(NOT_A_STEP) | set(round_.NOT_HERE) | set(round_.CORE)) - set(TOOLS)
    assert not set(SKILL_TOOLS) & set(NOT_A_STEP)
    assert set(round_.NOT_HERE) == {"keep_working", "work_list", "check_run", "quiz_start", "lernkurs", "lebensplan", "background_tasks"}  # nur, was sich selbst starten oder den Owner brauchen würde
    assert checks.CHECK.only is None and worklist.ENTRY.only is None and round_.Kind().only is None


def test_background_work_knows_what_the_chat_knows(e):
    letters(e)
    run_tool(ctx(e), "remember", {"text": "Bewerbungen immer als PDF"})
    run_tool(ctx(e), "add_task", {"section": "Aufgaben", "text": "Steuerbescheid prüfen"})
    e.app.llm.steps = [{"action": "answer", "text": "Ja."}]
    e.say("Hallo")
    chat = "\n".join(m["content"] for m in e.app.llm.calls[-1][1])
    job.start(e.app, "Schreib die Briefe", e.conv())
    e.app.llm.steps = [dict(DONE)] * 3
    _drain(e)
    work = "\n".join(m["content"] for m in next(c for c in e.app.llm.calls if "<auftrag>" in str(c[1]))[1])
    for what in ("Bewerbungen immer als PDF", "Steuerbescheid prüfen", "Aus einer Anzeige einen Brief als PDF", "Muster (pdf)", "Datumshilfe"):
        assert what in chat, f"Chat: {what}"
        assert what in work, f"Auftrag: {what}"


# ---------------- Gespeicherte Abläufe im Auftrag ----------------
def test_a_job_uses_the_stored_workflow_for_each_entry_and_delivers_pdfs(e):
    pattern = letters(e)
    job.start(e.app, "Bewirb mich auf beide Stellen", e.conv())
    e.app.llm.steps = [step("skill_run", name="brief", input="Anzeige der Hafen AG, Projektleiter, 24000 Kiel, 24. Dezember 2026"), {"to": ""},
                       step("skill_run", name="brief", input="Anzeige der Nordwind GmbH, Controller, 24000 Kiel, 24. Dezember 2026"), {"to": ""}, dict(DONE), dict(DONE)]
    e.app.llm.answers = ["Bewerbung bei der Hafen AG", LETTER, "Bewerbung bei der Nordwind GmbH", LETTER]
    _drain(e)
    names = sorted(f[0] for f in e.wa.files)
    assert names == ["Bewerbung bei der Hafen AG.pdf", "Bewerbung bei der Nordwind GmbH.pdf"], names
    assert len(e.g.drafts) == 2 and "Alles erledigt" in e.wa.texts[-1]
    want, got = spans(e.app.documents.original("owner", pattern)[1]), spans(e.wa.files[0][1])
    assert abs(got[0][1] - want[0][1]) < 0.6 and abs(got[0][2] - want[0][2]) <= 3  # Absender klein und rechts wie im Muster


def test_an_interrupted_workflow_goes_on_where_it_was_and_doubles_nothing(e):
    letters(e)
    job.start(e.app, "Bewirb mich", e.conv())

    def gone(_):
        raise LLMUnavailable("weg")
    e.app.llm.steps = [step("skill_run", name="brief", input="Anzeige der Hafen AG, 24000 Kiel, 24. Dezember 2026"), gone]
    e.app.llm.answers = ["Bewerbung bei der Hafen AG", LETTER]
    from stan.services.worker import Worker
    w = Worker(e.app)
    w.run_task(*e.app.ledger.acquire("t", kinds=["job"], lease_s=600))
    assert len(files(e, "Hafen AG.pdf")) == 1 and not e.g.drafts
    with e.app.db.tx() as c:
        c.execute("UPDATE tasks SET not_before=NULL WHERE kind='job'")
    seen = []
    e.app.llm.steps = [{"to": ""}, lambda m: seen.append(m[1]["content"]) or dict(DONE), dict(DONE)]
    _drain(e)
    assert len(files(e, "Hafen AG.pdf")) == 1 and len(e.g.drafts) == 1
    assert "Gerade fertig geworden: skill_run" in seen[0] and [f[0] for f in e.wa.files] == ["Bewerbung bei der Hafen AG.pdf"]


def test_a_failed_workflow_is_told_and_the_job_goes_on(e):
    letters(e)
    job.start(e.app, "Bewirb mich", e.conv())
    seen = []
    e.app.llm.steps = [step("skill_run", name="brief", input=""), lambda m: seen.append(m[-1]["content"]) or dict(DONE), dict(DONE)]
    _drain(e)
    assert "Es fehlt die Eingabe" in seen[0]


def test_owner_can_correct_while_the_job_is_in_the_middle_of_a_round(e):
    tid = job.start(e.app, "Liste schreiben", e.conv())
    seen = []

    def first(_):
        job.add_remark(e.app, tid, "Bitte ohne Bremen")
        return step("calc", function="expression", args={"expression": "1 + 1"})
    e.app.llm.steps = [first, lambda m: seen.append(m) or dict(DONE), dict(DONE), dict(DONE)]
    _drain(e)
    assert len(seen[0]) > 3 and any("Bitte ohne Bremen" in m["content"] for m in seen[0])  # noch in derselben Runde


# ---------------- Ablauf anpassen ----------------
def test_a_step_can_be_changed_to_a_fixed_value_and_a_document(e):
    letters(e)
    new = ingest(e.app, "Neues Muster.pdf", make("pdf", LETTER, CSS.replace("12pt", "9pt")))
    r = json.loads(run_tool(ctx(e), "skill_edit_step", {"name": "brief", "step": 3, "bind": {"content": "schritt2", "format": "=docx", "filename": "schritt1", "vorlage": new}}))
    assert r["status"] == "erledigt", r
    sk = e.app.skills.get("brief")
    assert sk["steps"][2]["bind"]["vorlage"] == new and new in sk["documents"]
    e.app.llm.steps, e.app.llm.answers = [{"to": ""}], ["Betreff: Bewerbung/Hafen", LETTER]
    res = run_skill(e.app, "owner", "brief", "Anzeige")
    assert not res["error"] and res["files"][0][0].endswith(".docx")


def test_existing_application_workflow_gets_a_file_name_per_job(e):
    from stan.services import application as A
    sk = A.build(e.app, A.find_documents(e.app))
    sk["steps"][5]["bind"] = dict(A.OLD_PDF_BIND)
    e.app.skills.save(sk)
    assert A.upgrade(e.app) and e.app.skills.get("bewerbung")["steps"][5]["bind"] == A.PDF_BIND and A.upgrade(e.app) is False


# ---------------- Gestaltung ----------------
def test_look_of_a_pdf_is_measured_and_applied(e):
    did = ingest(e.app, "Muster.pdf", make("pdf", LETTER, CSS))
    css = look.read(e.app.documents.original("owner", did)[1], "Muster.pdf")
    assert "serif" in css and "12pt" in css and ".erster {text-align: right" in css and ".datum {text-align: right" in css and "line-height: 1.5" in css, css
    r = json.loads(run_tool(ctx(e), "create_file", {"filename": "Neu", "format": "pdf", "content": LETTER, "vorlage": did}))
    a, b = spans(e.app.documents.original("owner", did)[1]), spans(e.app.documents.original("owner", r["ergebnis"]["document_id"])[1])
    assert len(a) == len(b) and all(abs(x[1] - y[1]) < 0.6 and abs(x[2] - y[2]) <= 3 for x, y in zip(a, b)) and r["ergebnis"]["seiten"] == 1


@pytest.mark.skipif(not office.find(), reason="LibreOffice fehlt")
def test_look_of_a_word_file_is_taken_over(e):
    css = look.read(make("docx", LETTER, CSS), "Muster.docx")
    assert ".erster {text-align: right" in css and "12pt" in css and "sans" not in css.split("}")[1], css
    space = float(css.split("line-height: ")[1].split(";")[0])
    assert abs(space - 1.5) < 0.12, css


def test_a_text_file_as_template_says_what_to_do(e):
    did = ingest(e.app, "Format.md", "# Format\n\nBriefkopf rechts, Schrift Garamond 11".encode())
    r = json.loads(run_tool(ctx(e), "create_file", {"filename": "Neu", "format": "pdf", "content": LETTER, "vorlage": did}))
    assert "aussehen" in r["fehler"], r
    r = json.loads(run_tool(ctx(e), "create_file", {"filename": "Neu", "format": "pdf", "content": LETTER, "aussehen": ".erster {text-align: right} body {font-size: 11pt}"}))
    assert r["status"] == "erledigt" and spans(e.app.documents.original("owner", r["ergebnis"]["document_id"])[1])[0][1] == 11


def test_md_becomes_pdf_without_retyping_and_edits_keep_the_look(e):
    raw = json.loads(run_tool(ctx(e), "create_file", {"filename": "Anschreiben Hafen", "format": "md", "content": LETTER}))["ergebnis"]["document_id"]
    r = json.loads(run_tool(ctx(e), "create_file", {"filename": "Anschreiben Hafen", "format": "pdf", "aus": raw, "aussehen": CSS}))
    pdf = r["ergebnis"]["document_id"]
    assert e.app.documents.original("owner", pdf)[0] == "Anschreiben Hafen.pdf" and e.app.documents.source("owner", pdf).strip() == LETTER.strip()
    new = json.loads(run_tool(ctx(e), "edit_document", {"document_id": pdf, "ersetzen": [{"alt": "Projektleiter", "neu": "Controller"}]}))["ergebnis"]["document_id"]
    before, after = (spans(e.app.documents.original("owner", d)[1]) for d in (pdf, new))
    assert before[0] == after[0] and any("Controller" in x[0] for x in after)


def test_file_needs_content_from_somewhere(e):
    assert "Es fehlt der Inhalt" in run_tool(ctx(e), "create_file", {"filename": "Leer", "format": "pdf"})


# ---------------- Entwürfe und Fassungen ----------------
def test_attachments_of_a_draft_are_swapped_without_touching_the_text(e):
    raw = json.loads(run_tool(ctx(e), "create_file", {"filename": "Brief", "format": "md", "content": LETTER}))["ergebnis"]["document_id"]
    r = json.loads(run_tool(ctx(e), "mail_draft", {"to": "", "subject": "Bewerbung", "body": "Sehr geehrte Damen und Herren, anbei.", "attachments": [raw]}))
    ent = r["ergebnis"]["entwurf"]
    assert "Rohfassung" in r["hinweis"] and ent in r["hinweis"]
    pdf = json.loads(run_tool(ctx(e), "create_file", {"filename": "Brief", "format": "pdf", "aus": raw}))["ergebnis"]["document_id"]
    r = json.loads(run_tool(ctx(e), "mail_draft", {"draft": ent, "attachments": [pdf]}))
    assert r["ergebnis"]["entwurf"] == ent and r["ergebnis"]["anhänge"] == ["Brief.pdf"] and len(e.g.drafts) == 1
    m = e.g.mail(next(iter(e.g.drafts)))
    assert "anbei" in m.get_body(("plain",)).get_content() and [a.get_filename() for a in m.iter_attachments()] == ["Brief.pdf"]
    r = json.loads(run_tool(ctx(e), "edit_document", {"document_id": pdf, "ersetzen": [{"alt": "Projektleiter", "neu": "Controller"}]}))
    assert ent in r["hinweis"] and "alte Fassung" in r["hinweis"]  # der Anhang ist eine Kopie


def test_same_name_is_said_to_replace_the_older_one(e):
    a = json.loads(run_tool(ctx(e), "create_file", {"filename": "Anschreiben", "format": "pdf", "content": "Hiermit bewerbe ich mich bei der Hafen AG als Werkstudent."}))["ergebnis"]["document_id"]
    r = json.loads(run_tool(ctx(e), "create_file", {"filename": "Anschreiben", "format": "pdf", "content": "Hiermit bewerbe ich mich bei der Hafen AG als Praktikant."}))
    assert r["ergebnis"]["ersetzt"] == a and "verschiedenen Namen" in r["hinweis"]
    # inhaltlich etwas anderes: steht daneben, statt das erste zu verdecken
    r = json.loads(run_tool(ctx(e), "create_file", {"filename": "Anschreiben", "format": "pdf", "content": "Lieber Vermieter, die Heizung tropft seit gestern."}))
    assert "ersetzt" not in r["ergebnis"] and not e.app.documents.manifest("owner", a)["superseded_by"] == r["ergebnis"]["document_id"]


def test_a_draft_still_needs_a_text(e):
    assert "Es fehlt der Text" in run_tool(ctx(e), "mail_draft", {"subject": "Hallo"})
