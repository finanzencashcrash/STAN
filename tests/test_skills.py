"""Skills: STAN baut eigene Abläufe (z. B. Bewerbung aus Stellenanzeige bis zum Mailentwurf), bessert sie auf
„ja, frag nicht jedes mal“ nach, startet sie per Auslöser und führt sie im Hintergrund Schritt für Schritt aus."""

import json

import httpx
import pytest

from conftest import ingest
from stan.agent.router import route
from stan.services.skills import SkillError, check
from stan.services.worker import Worker
from test_connectors import FakeGoogle


def owner_conv(app):
    return app.sessions.get_or_create("whatsapp", "491700000001", "owner", "owner")


def wa(app):
    sent = []

    class WA:
        def send_text(self, to, text):
            sent.append((to, text))

        def status(self):
            return "open"

    app.channels.register("whatsapp", WA())
    return sent


@pytest.fixture
def docs(app):
    ids = {}
    for key, name, text in [("wf", "Bewerbungsworkflow.md", "# Bewerbungsworkflow\n1. Anzeige analysieren\n2. Anschreiben max. 1 Seite\n"),
                            ("hum", "Humanizer.md", "# Humanizer\nKeine Floskeln wie 'hiermit bewerbe ich mich'.\n"),
                            ("cv", "Lebenslauf.md", "# Lebenslauf Timo Beispiel\nWerkstudent Controlling 2025, B.Sc. BWL\n")]:
        ids[key] = ingest(app, name, text.encode())["document_id"]
    return ids


def bewerbung(d):
    return {"name": "bewerbung", "title": "Bewerbung aus Stellenanzeige", "goal": "Anschreiben bis zum Gmail-Entwurf",
            "input": "Stellenanzeige als Text, Link oder Datei", "trigger": ["Stellenanzeige", "bewirb mich"],
            "documents": [d["wf"], d["hum"], d["cv"]],
            "steps": [
                {"title": "Anzeige analysieren", "instruction": "Firma, Rolle, Anforderungen, Kontakt-Mail herausziehen.",
                 "uses": ["eingabe", d["wf"]]},
                {"title": "Anschreiben", "instruction": "Anschreiben nach Workflow, nur Fakten aus dem Lebenslauf.",
                 "uses": ["schritt1", d["cv"], d["wf"]]},
                {"title": "Humanizer", "instruction": "Text nach Humanizer-Regeln überarbeiten.", "uses": ["schritt2", d["hum"]]},
                {"title": "Mailentwurf", "instruction": "Entwurf an die Kontaktadresse aus Schritt 1.", "tool": "mail_draft",
                 "uses": ["schritt1"], "bind": {"body": "schritt3"}}]}


# ---------------- Prüfung der Definition ----------------
def test_check_rejects_forward_refs_and_unknown_docs(app, docs):
    sk = bewerbung(docs)
    sk["steps"][0]["uses"] = ["schritt2"]
    with pytest.raises(SkillError, match="nur frühere Schritte"):
        check(sk, app)
    sk = bewerbung(docs)
    sk["documents"] = ["D99"]
    with pytest.raises(SkillError, match="gibt es nicht"):
        check(sk, app)
    sk = bewerbung(docs)
    sk["steps"][1]["bind"] = {"body": "schritt1"}
    with pytest.raises(SkillError, match="bind nur zusammen mit tool"):
        check(sk, app)
    assert check(bewerbung(docs), app)["trigger"] == ["stellenanzeige", "bewirb mich"]


# ---------------- Bauen im Chat ----------------
def test_build_skill_in_chat_with_large_args(app, docs):
    conv = owner_conv(app)
    app.llm.steps = [{"action": "skill_save", "args": bewerbung(docs)},
                     lambda m: {"action": "answer", "text": "Skill bewerbung gespeichert (4 Schritte)."
                                if '"erledigt"' in m[-1]["content"] else "?"}]
    r = app.agent.handle(conv, "Erstelle eine Automatisierung: aus einer Stellenanzeige eine Bewerbung bis zum Mailentwurf")
    assert r.text.startswith("Skill bewerbung gespeichert")
    assert "skill_save" in [v["properties"]["action"]["const"] for v in app.llm.calls[0][2]["oneOf"]]
    assert app.llm.json_max_tokens[0] >= 2600          # ganzer Skill passt ins JSON, nichts abgeschnitten
    sk = app.skills.get("bewerbung")
    assert sk["version"] == 1 and len(sk["steps"]) == 4
    prompt = next(m["content"] for m in app.llm.calls[0][1] if "Nachricht: Erstelle" in m["content"])
    assert "Bausteine für Skill-Schritte" in prompt and "mail_draft" in prompt
    offered = [v["properties"]["action"]["const"] for v in app.llm.calls[0][2]["oneOf"]]
    assert "github_search" not in offered               # GitHub-Werkzeuge nur, wenn danach gefragt


def test_ja_frag_nicht_jedes_mal_edits_without_asking_again(app, docs):
    conv = owner_conv(app)
    app.skills.save(bewerbung(docs))
    app.llm.steps = [{"action": "answer", "text": "Schritt 2 nutzt den Humanizer nicht. Soll ich ihn ergänzen?"}]
    app.agent.handle(conv, "Prüfe den Bewerbungsworkflow, was fehlt?")
    app.llm.steps = [{"action": "skill_edit_step", "args": {"name": "bewerbung", "step": 2,
                                                            "uses": ["schritt1", docs["cv"], docs["wf"], docs["hum"]]}},
                     {"action": "answer", "text": "Schritt 2 nutzt jetzt auch den Humanizer (v2)."}]
    r = app.agent.handle(conv, "ja frag nicht jedes mal")
    assert r.steps[0]["tool"] == "skill_edit_step"
    sk = app.skills.get("bewerbung")
    assert sk["version"] == 2 and docs["hum"] in sk["steps"][1]["uses"]
    assert (app.layout.root / "skills" / ".history" / "bewerbung-v1.json").exists()


def test_original_failing_sentence_routes_to_build_mode(app, docs):
    assert route("optimiere und ergänze die fehlenden Funktionen nach Untersuchung der Dateien").task_class == "skill"
    conv = owner_conv(app)
    app.skills.save(bewerbung(docs))
    app.llm.steps = [{"action": "answer", "text": "Skill bewerbung gespeichert."}]
    app.agent.handle(conv, "Erstelle den Bewerbungs-Skill")
    app.llm.steps = [{"action": "answer", "text": "Erledigt."}]
    app.agent.handle(conv, "nimm noch eine Betreffzeile mit Stellenbezeichnung dazu")
    user = [h for h in app.sessions.history(conv.conv_id) if h["role"] == "user"][-1]
    assert user["meta"]["class"] == "skill"


def test_edit_step_insert_delete_and_validation(app, docs):
    app.skills.save(bewerbung(docs))
    sk = app.skills.edit_step("bewerbung", 4, "insert", {"title": "Paket", "instruction": "Kurzprofil für Indeed schreiben.",
                                                         "uses": ["schritt3"]})
    assert len(sk["steps"]) == 5 and sk["steps"][3]["title"] == "Paket"
    sk = app.skills.edit_step("bewerbung", 4, "delete", {})
    assert len(sk["steps"]) == 4
    with pytest.raises(SkillError):
        app.skills.edit_step("bewerbung", 2, "replace", {"uses": ["schritt3"]})
    assert app.skills.get("bewerbung")["version"] == 3  # fehlerhafte Änderung nicht gespeichert


# ---------------- Auslöser und Ausführung ----------------
@pytest.fixture
def gapp(app):
    fake = FakeGoogle()
    app.cfg.google.enabled = True
    d = app.cfg.config_dir
    (d / "google_client.json").write_text(json.dumps({"installed": {"client_id": "cid", "client_secret": "cs"}}))
    (d / "google_token.json").write_text(json.dumps({"refresh_token": "r1", "access_token": "a", "expires_at": 0}))
    app.http_transport = httpx.MockTransport(fake.handler)
    app.fake_google = fake
    return app


ANZEIGE = "Stellenanzeige: Werkstudent Projektmanagement (m/w/d) bei Muster GmbH, Kontakt jobs@muster.de"


def test_posting_triggers_skill_and_runs_to_mail_draft(gapp, docs):
    app = gapp
    sent = wa(app)
    conv = owner_conv(app)
    app.skills.save(bewerbung(docs))
    app.llm.steps = [{"action": "skill_run", "args": {"name": "bewerbung", "input": ANZEIGE}},
                     {"action": "answer", "text": "Bewerbung läuft, Entwurf kommt gleich."}]
    r = app.agent.handle(conv, ANZEIGE)
    assert r.steps[0]["tool"] == "skill_run"
    acts = app.sessions.history(conv.conv_id)[-1]["meta"]["actions"]
    assert acts[0]["op"] == "skill_run" and acts[0]["status"] == "gestartet"
    seen = {}

    def chat_step(n, out):
        def f(msgs):
            seen[n] = msgs[-1]["content"]
            return out
        return f

    app.llm.calls.clear()
    app.llm.answers = [chat_step(1, "Muster GmbH, Werkstudent PM, Kontakt jobs@muster.de"),
                       chat_step(2, "Sehr geehrte Damen und Herren, hiermit bewerbe ich mich ..."),
                       chat_step(3, "Hallo Team der Muster GmbH, ich bringe zwei Jahre Controlling mit ...")]
    app.llm.steps = [lambda msgs: {"to": "jobs@muster.de", "subject": "Bewerbung Werkstudent Projektmanagement"}]
    task = app.ledger.acquire("t", kinds=["skill_run"])
    Worker(app).run_task(*task)
    # jeder Schritt sieht nur seine Daten
    assert "Muster GmbH" in seen[1] and "Bewerbungsworkflow" in seen[1] and "Lebenslauf" not in seen[1]
    assert "Werkstudent Controlling" in seen[2]
    assert "Humanizer" in seen[3] and "Lebenslauf" not in seen[3]
    # Werkzeugschritt: body fest aus Schritt 3, das Modell füllt nur Empfänger/Betreff
    tool_schema = [c for c in app.llm.calls if c[0] == "json"][0][2]
    assert "body" not in tool_schema["properties"]
    raw = app.fake_google.drafts["d1"]["raw"]
    assert "jobs@muster.de" in raw and "zwei Jahre Controlling" in raw and "hiermit bewerbe" not in raw
    assert not app.fake_google.sent                     # gesendet wird nichts ohne ok CODE
    msg = sent[-1][1]
    assert "fertig" in msg and "mail_draft: erledigt" in msg and "abgelegt" in msg
    hist = app.sessions.history(conv.conv_id)[-1]
    assert hist["meta"]["skill"] == "bewerbung" and "mail_draft" in json.dumps(hist["meta"]["actions"])
    t = app.ledger.get(task[0].task_id)
    assert t.status == "done" and t.result["steps"] == 4 and t.result["document_id"]


def test_failed_step_reports_and_does_not_retry(app, docs):
    sent = wa(app)
    app.skills.save(bewerbung(docs))
    app.ledger.add("skill_run", {"name": "bewerbung", "input": ANZEIGE, "conv_id": None}, max_attempts=1)
    app.llm.answers = ["Analyse", ""]  # Schritt 2 liefert nichts
    Worker(app).run_task(*app.ledger.acquire("t", kinds=["skill_run"]))
    assert "abgebrochen" in sent[-1][1] and "Schritt 2" in sent[-1][1] and "1 von 4" in sent[-1][1]
    assert app.ledger.acquire("t", kinds=["skill_run"]) is None   # kein zweiter Lauf, keine doppelten Entwürfe


def test_skill_command_shows_and_runs(app, docs):
    conv = owner_conv(app)
    app.skills.save(bewerbung(docs))
    assert "bewerbung" in app.agent.handle(conv, "/skills").text
    assert "4. Mailentwurf" in app.agent.handle(conv, "/skill bewerbung").text
    assert "läuft" in app.agent.handle(conv, f"/skill bewerbung {ANZEIGE}").text
    t = app.ledger.acquire("t", kinds=["skill_run"])[0]
    assert t.payload["input"].startswith("Stellenanzeige") and t.payload["conv_id"] == conv.conv_id
    assert app.llm.calls == []


def test_trigger_does_not_steal_other_classes(app, docs):
    app.skills.save(bewerbung(docs))
    conv = owner_conv(app)
    app.agent.handle(conv, "Erinnere mich morgen an die Stellenanzeige")
    user = [h for h in app.sessions.history(conv.conv_id) if h["role"] == "user"][-1]
    assert user["meta"]["class"] == "reminder"


# ---------------- GitHub ----------------
def gh_transport(calls):
    import base64

    def handler(req):
        calls.append(str(req.url))
        if req.url.path == "/search/repositories":
            return httpx.Response(200, json={"items": [{"full_name": "acme/cover-letter-ai", "description": "Anschreiben-Generator",
                                                        "stargazers_count": 42, "language": "Python",
                                                        "pushed_at": "2026-11-01T00:00:00Z", "html_url": "https://github.com/acme/cover-letter-ai"}]})
        if req.url.path == "/repos/acme/cover-letter-ai/contents":
            return httpx.Response(200, json=[{"path": "prompts", "type": "dir"}, {"path": "README.md", "type": "file"}])
        if req.url.path == "/repos/acme/cover-letter-ai/readme":
            return httpx.Response(200, json={"encoding": "base64", "size": 30,
                                             "content": base64.b64encode(b"# Cover letter\nStep 1: parse job ad").decode()})
        return httpx.Response(404, json={})
    return httpx.MockTransport(handler)


def test_github_search_and_read(app):
    calls = []
    app.http_transport = gh_transport(calls)
    from stan.agent.tools import TurnContext, run_tool
    ctx = TurnContext(app, owner_conv(app), "owner", "runtime")
    res = json.loads(run_tool(ctx, "github_search", {"query": "cover letter generator"}))
    assert res["status"] == "erledigt" and res["ergebnis"]["repos"][0]["repo"] == "acme/cover-letter-ai"
    r = json.loads(run_tool(ctx, "github_read", {"repo": "acme/cover-letter-ai"}))
    assert "prompts/" in r["dateien"] and "parse job ad" in r["readme"] and "<github_daten>" in r["readme"]
    assert "fehler" in json.loads(run_tool(ctx, "github_read", {"repo": "acme/cover-letter-ai", "path": "../x"}))
    assert all(c.startswith("https://api.github.com/") for c in calls)


def test_github_search_with_personal_terms_needs_approval(app):
    app.cfg.owner_name = "Timo Beispiel"
    app.http_transport = gh_transport([])
    r = app.executor.run("github.search", {"query": "lebenslauf Timo Beispiel"}, role="runtime")
    assert r.status == "approval_required"


def test_github_tools_offered_when_asked(app):
    conv = owner_conv(app)
    app.llm.steps = [{"action": "answer", "text": "Ok."}]
    app.agent.handle(conv, "Such auf GitHub nach vorhandenen Umsetzungen für Bewerbungs-Generatoren und bau das als Skill nach")
    names = [v["properties"]["action"]["const"] for v in app.llm.calls[0][2]["oneOf"]]
    assert "github_search" in names and "skill_save" in names


def test_application_automation_is_installed_and_runs_from_an_ad(app):
    from conftest import ingest
    from stan.agent.loop import unwrap_answer
    ingest(app, "Lebenslauf.md", b"# Lebenslauf\nBWL-Student, Excel.")
    ingest(app, "Bewerbungsautomatisierung.md", b"# Regeln\nNichts erfinden.")
    ingest(app, "humanizer.md", b"# Humanizer\nKurze Saetze.")
    c = app.sessions.get_or_create("whatsapp", "491700000001", "owner", "owner")
    r = app.agent.handle(c, "Entwickle eine Automatisierung: ich schreibe dir eine Stellenanzeige, du machst das Anschreiben")
    sk = app.skills.get("bewerbung")
    assert "Angelegt" in r.text and sk and len(sk["documents"]) == 3 and sk["steps"][-1]["tool"] == "mail_draft"
    r = app.agent.handle(c, "Stellenanzeige: Werkstudent Controlling bei Beispiel GmbH in Kiel, Excel erforderlich.")
    assert "läuft" in r.text and app.llm.calls == []
    assert app.db.one("SELECT COUNT(*) n FROM tasks WHERE kind='skill_run'")["n"] == 1
    assert unwrap_answer('{"action": "answer", "text": "Ja,\\nfertig."}') == "Ja,\nfertig."
    assert unwrap_answer('{"action": "answer", "text": "abgeschnitten') == "abgeschnitten"
