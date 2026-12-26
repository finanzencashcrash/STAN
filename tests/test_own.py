"""STAN verwaltet sich selbst: Was der Owner bedienen kann, kann er auch. Und was dabei bewusst beim Owner bleibt."""

import base64
import json
import os
import re
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path

import httpx
import jsonschema
import pytest

import stan.agent.tools as tools_mod
from conftest import FakeLLM
from stan import cli, evaluate
from stan.agent.router import COMMANDS
from stan.agent.tools import TurnContext, run_tool, tools_for
from stan.documents import ocr
from stan.documents.make import make
from stan.ops.trust import DIRECT, LEVEL
from stan.sandbox import add_document
from stan.services import flow, own, round as round_
from stan.services.briefing import build_briefing
from stan.util import BERLIN

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    e.wa.replier = lambda to: (lambda text: e.wa.send_text(to, text))
    e.conv()
    return e


@pytest.fixture(autouse=True)
def direct():
    t = LEVEL.set(DIRECT)
    yield
    LEVEL.reset(t)


def ctx(e, **kw):
    return TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], **kw)


def me(c, was, **a):
    r = json.loads(run_tool(c, "selbstkontrolle", {"was": was, **a}))
    return {**r, **(r.get("ergebnis") or {})}


def ask(e, op="message.send", **args):
    """Eine Freigabe, die offen liegen bleibt."""
    r = e.app.executor.run(op, args or {"channel": "whatsapp", "to": "491700000009", "text": "Hallo"}, role="runtime")
    assert r.status == "approval_required", r
    return r.approval


# ---------------- Alles, was der Owner bedienen kann ----------------
# (Werkzeug, Angaben) oder der Grund, warum es beim Owner bleibt oder keinen Sinn hätte
GRANT = "Freigaben erteilt nur der Owner: Sonst wäre es keine Freigabe"
LIFT = "STOP hebt nur der Owner auf: Solange er gilt, läuft das Modell gar nicht"
SECRET = "Passwort, Schlüssel oder Anmeldung: gehört nicht in ein Gespräch"
START = "startet STAN selbst"
MODEL_RUN = "Testläufe des Modells macht nur, wer sie bestellt"
SLASH = {
    "neu": ("selbstkontrolle", {"was": "neues_gespraech"}), "reset": ("selbstkontrolle", {"was": "neues_gespraech"}), "status": ("selbstkontrolle", {"was": "status"}),
    "stop": ("selbstkontrolle", {"was": "anhalten"}), "weiter": LIFT, "ok": GRANT, "nein": ("selbstkontrolle", {"was": "zurueckziehen", "codes": ["ABCDE"]}),
    "freigaben": ("selbstkontrolle", {"was": "freigaben"}), "docs": ("list_documents", {}), "dokumente": ("list_documents", {}), "alias": ("name_document", {"document_id": "D1", "alias": "Noten"}),
    "hilfe": ("skill_show", {"name": "stan"}), "help": ("skill_show", {"name": "stan"}), "briefing": ("selbstkontrolle", {"was": "briefing"}), "aufgaben": ("memory", {"what": "active"}),
    "senden": ("send_message", {"to": "491700000009", "text": "x"}), "lernen": ("quiz_start", {}), "karten": ("make_cards", {"document_id": "D1"}), "mails": ("mail_search", None),
    "termine": ("calendar_list", None), "wetter": ("weather", None), "news": ("news", None), "erinnerungen": ("list_reminders", {}), "woche": ("selbstkontrolle", {"was": "woche"}),
    "recherche": ("research", None), "skill": ("skill_run", None), "skills": ("skill_list", {}), "check": ("check_run", None), "checks": ("check_list", {}),
    "zurueck": ("rueckgaengig", {}), "update": ("selbstkontrolle", {"was": "update"}), "bericht": ("selbstkontrolle", {"was": "bericht"}),
    "kairos": ("kairos_read", {"was": "warten"}), "eingang": ("kairos_capture", {"text": "Rückruf"}), "plan": ("lebensplan", {"was": "zeigen"}),
}
CLI = {
    "init": START, "serve": START, "worker": START, "passwd": SECRET, "chat": "ist das Gespräch selbst", "ask": "ist das Gespräch selbst", "import": ("pc_read", {"pfad": "x.pdf", "ablegen": True}),
    "docs": ("list_documents", {}), "search": ("search", None), "sql": ("table_query", None), "status": ("selbstkontrolle", {"was": "status"}), "approvals": ("selbstkontrolle", {"was": "freigaben"}),
    "stop": ("selbstkontrolle", {"was": "anhalten"}), "resume": LIFT, "reindex": ("selbstkontrolle", {"was": "suche_neu"}), "compile": "geschieht nach dem Einlesen von allein (read_document neu)",
    "eval": MODEL_RUN, "bench": MODEL_RUN, "kairos token": SECRET, "kairos status": ("kairos_read", {"was": "vorgemerkt"}), "tune": ("selbstkontrolle", {"was": "tempo"}),
    "erweiterung liste": ("erweiterung", None), "erweiterung schluessel": SECRET, "backup check": ("selbstkontrolle", {"was": "status"}), "backup run": ("selbstkontrolle", {"was": "backup"}),
    "backup restore-test": ("selbstkontrolle", {"was": "backup", "pruefen": True}), "briefing": ("selbstkontrolle", {"was": "briefing"}), "reflection": ("selbstkontrolle", {"was": "rueckblick"}),
    "identity": ("remember", {"text": "Bachelor abschließen; Job finden", "profil": "ziele"}), "doctor": ("selbstkontrolle", {"was": "status"}), "google login": SECRET, "google logout": SECRET,
    "google status": ("selbstkontrolle", {"was": "status"}), "cards list": ("learning_stats", {}), "cards make": ("make_cards", {"document_id": "D1"}), "cards export": ("learning_stats", {"export": True}),
    "push": SECRET, "zeiten": ("selbstkontrolle", {"was": "status"}),
}
WEB = {
    "/login": SECRET, "/logout": SECRET, "/api/chat": "ist das Gespräch selbst", "/api/reset": ("selbstkontrolle", {"was": "neues_gespraech"}), "/api/documents/{doc_id}/alias": ("name_document", {"document_id": "D1", "alias": "Noten"}),
    "/api/approvals/{approval_id}": GRANT, "/api/stop": ("selbstkontrolle", {"was": "anhalten"}), "/internal/whatsapp/inbound": "nimmt nur eingehende Nachrichten an",
    "/kairos/v1/snapshot": "Gegenstelle für Kairos", "/kairos/v1/outbox/ack": "Gegenstelle für Kairos",
}

def reachable(e, table):
    e.app.cfg.kairos.enabled = True
    e.app.cfg.online.news_feeds = ["https://x.example/feed"]
    have = {t.name: t for t in tools_for(e.app, "owner")}
    for name, how in table.items():
        if isinstance(how, str):
            continue
        tool, args = how
        assert tool in have, f"{name}: Werkzeug {tool} fehlt"
        if args is not None:
            jsonschema.validate(args, have[tool].schema(ctx(e)))


def test_every_command_of_the_owner_is_one_stan_can_do_himself(e):
    assert set(SLASH) == COMMANDS | {"kairos", "eingang", "plan"}  # neuer Befehl: hier sagen, womit STAN das selbst tut, oder warum nicht
    add_document(e.app, "a.md", b"# A\n\nText") if not e.app.documents.manifest("owner", "D1") else None
    reachable(e, SLASH)


def test_every_program_call_is_one_stan_can_do_himself(e):
    have = set()
    for name, sub in next(a for a in cli.parser()._actions if a.dest == "cmd").choices.items():
        acts = next((a.choices for a in sub._actions if a.dest == "action"), None)
        have |= {f"{name} {x}" for x in acts} if acts else {name}
    assert set(CLI) == have
    reachable(e, CLI)


def test_every_button_is_one_stan_can_do_himself(e):
    src = "".join((Path(cli.__file__).parent / p).read_text() for p in ("web/server.py", "kairos/server.py"))
    assert set(WEB) == set(re.findall(r'@api\.(?:post|put|delete|patch)\("([^"]+)"', src))
    reachable(e, WEB)


def test_what_he_does_to_himself_exists(e):
    """Dass jede Operation ein Werkzeug hat, prüft tests/test_pc.py."""
    assert {op for op, _ in tools_mod.OWN_OPS.values()} <= set(e.app.executor.ops)


def test_managing_himself_also_works_in_the_background():
    assert "selbstkontrolle" not in round_.NOT_HERE


# ---------------- Freigaben ----------------
def test_open_approvals_are_always_in_sight_and_can_be_withdrawn(e):
    a = ask(e)
    e.app.llm.steps = [{"action": "answer", "text": "Eine wartet."}]
    e.say("Was ist offen?")
    seen = json.dumps(e.app.llm.calls[-1][1], ensure_ascii=False)
    assert "Offene Freigaben" in seen and f"[{a.short_code}]" in seen
    c = ctx(e)
    assert me(c, "freigaben")["offen"][0]["code"] == a.short_code
    out = me(c, "zurueckziehen", codes=[a.short_code.lower()])
    assert out["zurückgezogen"] and out["noch_offen"] == "keine" and not e.app.approvals.pending()
    assert "nichts offen" in json.dumps(me(c, "zurueckziehen", codes=[a.short_code]), ensure_ascii=False)
    e.app.llm.steps = [{"action": "answer", "text": "Nichts mehr."}]
    e.say("Und jetzt?")
    assert "gilt nicht mehr" in json.dumps(e.app.llm.calls[-1][1], ensure_ascii=False)
    assert not e.wa.texts


def test_he_can_never_grant_an_approval(e):
    a = ask(e)
    c = ctx(e)
    for t in tools_for(e.app, "owner"):
        assert "approve" not in json.dumps(t.schema(c)) and "genehmig" not in t.description.lower()
    me(c, "zurueckziehen", codes=[a.short_code])
    assert e.app.approvals.get(a.approval_id).decision == "revoked"
    r = e.app.executor.run("message.send", {"channel": "whatsapp", "to": "491700000009", "text": "Hallo"}, role="runtime", approval_id=a.approval_id)
    assert not r.ok and not e.wa.texts
    b = ask(e)
    assert not e.app.executor.run("stop.clear", {"actor": "STAN"}, role="runtime").ok
    assert e.app.approvals.get(b.approval_id).decision == "pending"


def test_a_newer_version_of_the_same_thing_replaces_the_old_request(e):
    LEVEL.set(0)
    first = ask(e, "project.write", project_id="umzug", content="# Eins")
    other = ask(e, "project.write", project_id="garten", content="# Garten")
    second = ask(e, "project.write", project_id="umzug", content="# Zwei")
    assert [a.short_code for a in e.app.approvals.pending()] == [other.short_code, second.short_code]
    assert e.app.approvals.get(first.approval_id).decision == "revoked"
    two = [ask(e), ask(e, "message.send", channel="whatsapp", to="491700000009", text="Noch was")]  # zwei Nachrichten sind zwei Dinge
    assert {a.approval_id for a in two} <= {a.approval_id for a in e.app.approvals.pending()}


def test_a_new_request_names_the_ones_still_open(e):
    a = ask(e)
    c = ctx(e, proof="491700000009", seen="491700000009")
    out = json.loads(run_tool(c, "send_message", {"to": "491700000009", "text": "Neuer Text"}))
    assert a.short_code in out["schon_offen"][0]


def test_mails_go_to_the_trash_on_order_and_come_back(e):
    e.app.google.mail_list("in:inbox")
    c = ctx(e, ordered=True)
    c.foreign = True  # die Mails dafür gelesen zu haben, ist kein Grund zu fragen
    assert "erledigt" in run_tool(c, "mail_trash", {"mails": ["M1"]}) and not c.pending_approvals
    assert "TRASH" in e.g.messages["m1"]["labelIds"]
    assert "erledigt" in run_tool(ctx(e), "mail_mark", {"mails": ["M1"], "posteingang": True}) and "TRASH" not in e.g.messages["m1"]["labelIds"]
    e.g.add_mail("w1", "Shop <news@shop.example>", "Sale", "Alles muss raus")
    out = run_tool(ctx(e), "mail_trash_senders", {"senders": ["news@shop.example"]})  # können hunderte sein: einmal zeigen
    assert "freigabe_nötig" in out and "TRASH" not in e.g.messages["w1"]["labelIds"], out
    LEVEL.set(0)  # ohne Auftrag (Mailwächter, Mitdenken) nie von allein
    assert e.app.executor.run("mail.trash", {"mails": ["M1"]}, role="runtime").status == "approval_required"


# ---------------- Fertige Texte ----------------
def test_briefing_is_shown_as_it_is_and_kairos_stays_out_of_the_history(e, monkeypatch):
    monkeypatch.setattr(e.app.kairos, "briefing_section", lambda: "\n\nKAIROS-GEHEIM")
    e.app.executor.run("active.add", {"section": "Aufgaben", "text": "Steuer machen", "due": datetime.now(BERLIN).date().isoformat()}, role="owner")
    e.app.llm.steps = [{"action": "selbstkontrolle", "args": {"was": "briefing"}}, {"action": "answer", "text": "Hier ist dein Briefing."}]
    text = e.say("Zeig mir mal, was heute anliegt")
    assert text.startswith("Hier ist dein Briefing.") and "Steuer machen" in text and "KAIROS-GEHEIM" in text
    kept = json.dumps([dict(r) for r in e.app.sessions.conn.execute("SELECT content FROM messages")], ensure_ascii=False)
    assert "Steuer machen" in kept and "KAIROS-GEHEIM" not in kept
    assert "KAIROS-GEHEIM" not in json.dumps([c[1] for c in e.app.llm.calls], ensure_ascii=False)


@pytest.mark.parametrize("was", sorted(own.SHOW))
def test_every_finished_text_can_be_made_now(e, was):
    c = ctx(e)
    assert len(me(c, was)["text"]) > 20 and c.below
    j = TurnContext(e.app, None, "owner", "runtime", 3000)  # im Auftrag gibt es keine Antwort, unter der er stehen könnte
    assert "text" in me(j, was) and not j.below


# ---------------- Dienste, Backup, Suche ----------------
def test_status_works_without_git(e, tmp_path, monkeypatch):
    from stan.services import update
    monkeypatch.setattr(update, "repo", lambda: tmp_path)
    assert me(ctx(e), "status")["fassung"] == "unbekannt"


def test_status_tells_everything(e):
    s = me(ctx(e), "status")
    assert "stan.yaml" in s["einstellungen"] and "letzte_antworten" in s and s["überblick"]


def test_restart_waits_for_the_answer_and_reports_back(e, monkeypatch):
    killed = []
    monkeypatch.setattr(os, "kill", lambda *a: killed.append(a))
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    assert "nicht als Dienst" in json.dumps(me(ctx(e), "neustart", dienst="stan"), ensure_ascii=False)
    monkeypatch.setenv("INVOCATION_ID", "x")
    assert me(ctx(e), "neustart", dienst="stan")["status"] == "erledigt"
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 10)
    monkeypatch.setattr(e.app.channels, "quiet", lambda: False)
    own.tick(e.app)
    assert not killed
    monkeypatch.setattr(e.app.channels, "quiet", lambda: True)
    own.tick(e.app)
    assert killed == [(os.getpid(), signal.SIGTERM)]
    monkeypatch.setattr(os, "getpid", lambda: 1)
    own.tick(e.app)
    own.tick(e.app)
    assert len(killed) == 1 and sum("wieder da" in json.dumps(m, ensure_ascii=False) for m in e.wa.texts) == 1


def test_other_services_restart_at_once(e, monkeypatch):
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    assert me(ctx(e), "neustart", dienst="modell")["dienst"] == "stan-llm"
    assert ran[-1] == ["systemctl", "--user", "restart", "--no-block", "stan-llm"]


def test_tempo_runs_detached_and_reports(e, monkeypatch):
    ran = []
    monkeypatch.setattr(own.shutil, "which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    assert "llama.env" in json.dumps(me(ctx(e), "tempo"), ensure_ascii=False)
    (e.app.cfg.config_path.parent / "llama.env").write_text("LLAMA_THREADS=8\n")
    assert me(ctx(e), "tempo")["status"] == "erledigt" and ran[-1][0] == "systemd-run"
    assert "Läuft schon" in json.dumps(me(ctx(e), "tempo"), ensure_ascii=False)
    own.tick(e.app)
    assert not e.wa.texts
    own._log(e.app).write_text("Beste Einstellung: 8 Kerne\nENDE:0\n")
    own.tick(e.app)
    assert "Tempo gemessen" in json.dumps(e.wa.texts, ensure_ascii=False) and "8 Kerne" in json.dumps(e.wa.texts, ensure_ascii=False)


def test_backup_on_request_says_how_it_went(e, monkeypatch):
    from stan.services import backup
    assert "status" in me(ctx(e), "backup") or "fehler" in me(ctx(e), "backup")  # ohne Ziel sagt er, was fehlt
    assert not e.app.ledger.under_way("backup:jetzt")
    monkeypatch.setattr(backup, "check_target", lambda app: None)
    assert me(ctx(e), "backup")["status"] == "erledigt" and e.app.ledger.under_way("backup:jetzt")
    monkeypatch.setattr(backup, "restore_test", lambda app, to: {"ok": True, "archive": "a1", "manifests_checked": 4, "hash_mismatches": 0})
    assert "alle 4 Dokumente sind unversehrt" in own.backup(e.app, {"pruefen": True}, None)[1]
    monkeypatch.setattr(backup, "restore_test", lambda app, to: {"ok": False, "archive": "a1", "manifests_checked": 4, "hash_mismatches": 1})
    assert "1 von 4" in own.backup(e.app, {"pruefen": True}, None)[1]


def test_search_can_be_rebuilt(e):
    assert me(ctx(e), "suche_neu")["status"] == "erledigt"


def test_stop_by_himself_and_only_the_owner_lifts_it(e):
    assert me(ctx(e), "anhalten", anlass="Test")["status"] == "erledigt" and e.app.stop.active()
    assert not e.app.executor.run("stop.clear", {"actor": "STAN"}, role="runtime").ok and e.app.stop.active()


def test_a_fresh_conversation_begins_after_the_answer(e):
    e.app.llm.steps = [{"action": "answer", "text": "Hallo"}, {"action": "selbstkontrolle", "args": {"was": "neues_gespraech"}}, {"action": "answer", "text": "Wir fangen neu an."}]
    e.say("Hallo")
    assert e.say("Lass uns neu anfangen") == "Wir fangen neu an."
    assert not e.app.sessions.conn.execute("SELECT count(*) FROM messages WHERE archived=0").fetchone()[0]


def test_quiet_means_nobody_waits_for_an_answer(e):
    assert e.app.channels.quiet()
    lock = next(iter(e.app.channels._turns.values()), None)
    if lock is None:
        import threading
        lock = e.app.channels._turns["x"] = threading.Lock()
    with lock:
        assert not e.app.channels.quiet()
    assert e.app.channels.quiet()


# ---------------- Bilder und Dokumente ----------------
def eyes(e, *says):
    asked, left = [], list(says)

    def look(req):
        asked.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": left.pop(0)}}]})
    e.app.http_transport = httpx.MockTransport(look)
    e.app.cfg.vision.enabled = True
    return asked


def test_a_photo_without_text_is_no_problem_case(e, monkeypatch, read_here):
    monkeypatch.setattr(ocr, "engine", lambda: "da")
    monkeypatch.setattr(ocr, "read", lambda img: "")
    did = add_document(e.app, "foto.png", PNG)
    assert e.app.documents.manifest("owner", did)["status"] == "parsed"
    assert "Konnte ich nicht lesen" not in build_briefing(e.app)


def test_an_unreadable_file_is_mentioned_once(e):
    did = add_document(e.app, "brief.pdf", make("pdf", "# Brief\n\nText"))
    m = e.app.documents.manifest("owner", did)
    m.update(status="needs_review", warnings=["Seite 1 ist leer"])
    e.app.documents._write_manifest("owner", m)
    assert "Seite 1 ist leer" in build_briefing(e.app)
    with e.app.db.tx() as c:  # so sieht es am nächsten Tag aus
        c.execute("UPDATE meta SET value=replace(value, substr(value, instr(value, '20'), 10), '2020-01-01') WHERE key LIKE '%dokument:%'")
    assert "Seite 1 ist leer" not in build_briefing(e.app)


def test_a_photo_can_be_looked_at_again_with_a_question(e):
    did = add_document(e.app, "foto.png", PNG)
    assert "nicht eingerichtet" in run_tool(ctx(e), "read_document", {"document_id": did, "frage": "Was steht da?"})
    asked = eyes(e, "Ein Whiteboard mit Terminen.", "Dort steht 15.01.")
    c = ctx(e)
    assert "Whiteboard" in run_tool(c, "read_document", {"document_id": did})  # noch nie angesehen: tut er von allein
    assert "Whiteboard" in run_tool(c, "read_document", {"document_id": did}) and len(asked) == 1
    assert "15.01." in run_tool(c, "read_document", {"document_id": did, "frage": "Welches Datum steht oben?"}) and len(asked) == 2
    text = e.app.documents.read_locator("owner", did)["text"]
    assert "Whiteboard" in text and "15.01." in text  # die Antwort ersetzt die Beschreibung nicht


def test_old_picture_descriptions_move_to_their_picture(e):
    pic = add_document(e.app, "foto.png", PNG)
    q = e.app.documents.receive("owner", "foto-beschreibung.md", "# Bildbeschreibung zu foto.png\n\nEin roter Traktor.".encode(), {"channel": "vision", "derived_from": pic})
    old = e.app.executor.run("document.ingest", {"quarantine_ref": q}, role="system").data["document_id"]
    assert e.app.documents.adopt_descriptions("owner") == [old] and e.app.documents.adopt_descriptions("owner") == []
    assert "Traktor" in e.app.documents.read_locator("owner", pic)["text"] and old not in {m["document_id"] for m in e.app.documents.look("owner").active}
    assert [h.document_id for h in e.app.search("owner").search("roter Traktor")][:1] == [pic]


def test_a_removed_document_comes_back(e):
    did = add_document(e.app, "vertrag.md", "# Vertrag\n\nKündigungsfrist sechs Wochen".encode())
    c = ctx(e)
    run_tool(c, "remove_document", {"document_id": did})
    assert did not in {m["document_id"] for m in e.app.documents.look("owner").active}
    assert "(entfernt)" in run_tool(c, "list_documents", {"include_old": True})
    assert "erledigt" in run_tool(ctx(e), "remove_document", {"document_id": did, "zurueck": True})
    assert did in {m["document_id"] for m in e.app.documents.look("owner").active}
    assert e.app.search("owner").search("Kündigungsfrist")[0].document_id == did


# ---------------- Einträge ----------------
def test_everything_noted_can_be_taken_back(e):
    c = ctx(e)
    run_tool(c, "add_event", {"date": "2026-12-01", "type": "pruefung", "domain": "studium", "description": "Falsch notiert"})
    run_tool(c, "add_event", {"date": "2026-12-02", "type": "pruefung", "domain": "studium", "description": "Richtig"})
    ev = {x["description"]: x["event_id"] for x in e.app.memory.events("owner")}
    if ev:
        assert "erledigt" in run_tool(ctx(e), "change_record", {"id": ev["Falsch notiert"], "entfernen": True})
        assert [x["description"] for x in e.app.memory.events("owner")] == ["Richtig"]
    r = e.app.executor.run("decision.create", {"date": "2026-12-01", "domain": "studium", "title": "Umziehen"}, role="owner")
    assert "erledigt" in run_tool(ctx(e), "change_record", {"id": r.data["decision_id"], "entfernen": True}) and not e.app.memory.decisions("owner")
    did = e.app.documents.list("owner")[0]["document_id"]
    run_tool(c, "name_document", {"document_id": did, "alias": "Falscher Name"})
    assert "erledigt" in run_tool(ctx(e), "name_document", {"document_id": did, "alias_weg": "Falscher Name"})
    assert "Falscher Name" not in (e.app.documents.manifest("owner", did).get("aliases") or [])


def test_a_project_comes_back_from_the_archive(e):
    for content in ("# Umzug\n\nKisten packen", "# Umzug\n\nalles überschrieben", ""):
        assert "erledigt" in run_tool(ctx(e), "project_write", {"project_id": "umzug", "content": content})
    assert "umzug" not in e.app.memory.projects()
    assert "erledigt" in run_tool(ctx(e), "project_write", {"project_id": "umzug", "zurueck": True})
    assert "alles überschrieben" in e.app.memory.projects()["umzug"]


def test_the_profile_can_be_corrected(e):
    assert "erledigt" in run_tool(ctx(e), "remember", {"text": "Bachelor abschließen; Job finden", "profil": "ziele"})
    assert e.app.memory.identity()["goals"] == ["Bachelor abschließen", "Job finden"]
    assert "Job finden" in e.app.agent.static_prompt(e.conv())


def test_a_kairos_note_can_be_taken_back_until_it_is_fetched(e):
    e.app.cfg.kairos.enabled = True
    run_tool(ctx(e), "kairos_capture", {"text": "Rückruf Meier"})
    item, = json.loads(run_tool(ctx(e), "kairos_read", {"was": "vorgemerkt"}))
    assert item["text"] == "Rückruf Meier" and "erledigt" in run_tool(ctx(e), "kairos_capture", {"zurueck": item["id"]})
    assert not e.app.kairos.store.pending_items() and "fehler" in run_tool(ctx(e), "kairos_capture", {"zurueck": item["id"]})


# ---------------- Abläufe ohne passende Eingabe ----------------
def test_a_workflow_without_its_input_ends_before_it_makes_anything_up(e):
    e.app.skills.save({"name": "anschreiben", "title": "Anschreiben", "goal": "Anschreiben zu einer Stelle", "input": "Stellenanzeige", "steps": [
        {"title": "Stelle lesen", "instruction": "Fasse {{eingabe}} zusammen."}, {"title": "Schreiben", "instruction": "Schreibe es."}]})
    e.app.llm.answers = ["FEHLT: eine Stellenanzeige, da steht nur ein Briefing"]
    r = flow.run_skill(e.app, "owner", "anschreiben", "Guten Morgen, hier ist dein Briefing")
    assert "Es fehlt eine Stellenanzeige" in r["error"] and not r["outputs"] and not r["files"]
    asked = [c for c in e.app.llm.calls if c[0] == "chat"]
    assert len(asked) == 1 and "Gebraucht wird als Eingabe: Stellenanzeige" in json.dumps(asked[0][1], ensure_ascii=False)


def test_the_start_names_which_message_was_taken_as_input(e):
    e.app.skills.save({"name": "anschreiben", "title": "Anschreiben", "goal": "Anschreiben zu einer Stelle", "input": "Stellenanzeige", "steps": [
        {"title": "Stelle lesen", "instruction": "Fasse {{eingabe}} zusammen."}]})
    e.app.sessions.add(e.conv().conv_id, "user", "Werkstudent Controlling gesucht. " + "Aufgaben und Profil. " * 30, {})
    out = json.loads(run_tool(ctx(e, message="mach mal die Bewerbung"), "skill_run", {"name": "anschreiben", "input": "Stelle"}))
    assert "Werkstudent Controlling" in out["eingabe_ist"]
