"""Zugriff auf den Rechner und: Es fehlt kein Werkzeug."""
import json
import re
import shutil
import tempfile
from pathlib import Path

import pytest

from conftest import FakeLLM
from stan import evaluate
from stan.agent.tools import ALL_TOOLS, TOOLS, TurnContext, run_tool, tools_for
from stan.services import job, round as round_

needs_bwrap = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap fehlt")


def step(action, **args):
    return {"action": action, "args": args} if action != "answer" else {"action": "answer", **args}


@pytest.fixture
def e(monkeypatch, request):
    home = Path(tempfile.mkdtemp(prefix="stan-test-", dir="/var/tmp"))  # nicht /tmp: das ist im Lesemodus leer
    request.addfinalizer(lambda: shutil.rmtree(home, ignore_errors=True))
    (home / "Dokumente").mkdir(parents=True)
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id").write_text("GEHEIMSCHLUESSEL")
    (home / "Dokumente" / "liste.md").write_text("# Liste\n- eins\n")
    monkeypatch.setenv("HOME", str(home))
    env = evaluate.Env(home / "stan", llm=FakeLLM())
    env.home = home
    return env


def ctx(e, **kw):
    return TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], **kw)


@needs_bwrap
def test_looking_needs_no_question_and_cannot_change_anything(e):
    c = ctx(e)
    assert "liste.md" in run_tool(c, "pc_shell", {"befehl": "ls Dokumente", "aendern": False}) and not c.pending_approvals
    for bad in ("rm -rf Dokumente", "echo x > neu.txt", "sh -c 'echo x >> Dokumente/liste.md'", f"python3 -c \"open('{e.home}/neu.txt','w')\""):
        run_tool(c, "pc_shell", {"befehl": bad, "aendern": False})
    assert (e.home / "Dokumente" / "liste.md").read_text() == "# Liste\n- eins\n" and not (e.home / "neu.txt").exists()
    # kein Netz, keine Steuerung laufender Programme, keine fremden Prozesse beenden
    assert "lo" in run_tool(c, "pc_shell", {"befehl": "cat /proc/self/net/dev; ls -A /run /tmp", "aendern": False})
    out = run_tool(c, "pc_shell", {"befehl": "ls -A /run | wc -l; timeout 3 bash -c '</dev/tcp/1.1.1.1/53' && echo ONLINE", "aendern": False})
    assert "ONLINE" not in out and out.splitlines()[1] == "0"


@needs_bwrap
def test_secrets_and_own_store_stay_invisible(e, monkeypatch):
    monkeypatch.setenv("STAN_WEB_SECRET", "umgebungsgeheimnis")
    c, root, conf = ctx(e), e.app.cfg.root, e.app.cfg.config_dir
    out = run_tool(c, "pc_shell", {"befehl": f"cat .ssh/id; ls {root} {conf}; env", "aendern": False})
    assert "GEHEIM" not in out and "operations.sqlite" not in out and "umgebungsgeheimnis" not in out
    (e.home / "link").symlink_to(e.home / ".ssh" / "id")
    for path in ("~/.ssh/id", "link", str(root), "Dokumente/../.ssh/id"):
        assert "geschützt" in run_tool(c, "pc_read", {"pfad": path})
    assert "geschützt" in run_tool(c, "pc_write", {"pfad": str(root / "x"), "inhalt": "x"})
    changing = e.app.pc.run(f"cat ~/.ssh/id; echo x > {root}/db/operations.sqlite", None, True)
    assert "GEHEIM" not in changing["ausgabe"] and (root / "db" / "operations.sqlite").stat().st_size > 10


@needs_bwrap
def test_change_waits_for_yes_then_stan_goes_on_by_himself(e):
    """Bisher war nach dem „ja“ Schluss, auch wenn noch Arbeit daran hing."""
    e.app.cfg.pc.ask = True
    e.app.llm.steps = [step("pc_shell", befehl="mkdir Archiv && mv Dokumente/liste.md Archiv/ && ls Archiv", aendern=True), step("answer", text="Verschiebe ich nach deinem Ja.")]
    assert "mkdir Archiv" in e.say("Räum die Liste ins Archiv und sag mir, was drinsteht") and not (e.home / "Archiv").exists()
    e.app.llm.steps = [step("pc_read", pfad="Archiv/liste.md"), step("answer", text="Verschoben. Drin steht: eins.")]
    assert "Drin steht: eins" in e.say("ja")
    assert (e.home / "Archiv" / "liste.md").exists() and "Exit 0" in "\n".join(m["content"] for m in e.app.llm.calls[-1][1])


@needs_bwrap
def test_direct_orders_run_at_once_and_after_foreign_text_only_in_the_work_area(e):
    c = ctx(e)
    run_tool(c, "pc_shell", {"befehl": "touch direkt", "aendern": True})
    assert (e.home / "direkt").exists() and not c.pending_approvals
    run_tool(c, "mail_read", {"mail": (e.app.google.recent_handles("mail") or ["M1"])[0]})
    # ohne Frage, aber: eigene Ordner ja, Rest nein, Netz nein, Geheimes nein
    out = run_tool(c, "pc_shell", {"befehl": "mv Dokumente/liste.md Dokumente/neu.md && echo ok", "aendern": True})
    assert "ok" in out and (e.home / "Dokumente" / "neu.md").exists() and not c.pending_approvals
    out = run_tool(c, "pc_shell", {"befehl": "echo x > .bashrc; cat .ssh/id; timeout 3 bash -c '</dev/tcp/1.1.1.1/53' && echo ONLINE; touch /etc/x", "aendern": True})
    assert "voll=true" in out and "GEHEIM" not in out and "ONLINE" not in out and not (e.home / ".bashrc").exists()
    assert "freigabe_nötig" in run_tool(c, "pc_shell", {"befehl": "touch fremd", "aendern": True, "voll": True}) and not (e.home / "fremd").exists()


def test_programs_keep_running_and_long_commands_get_their_time(e):
    import os
    import signal
    e.app.cfg.pc.timeout_s = 1
    out = e.app.pc.run("sleep 25 & echo $!", None, True)
    pid = int(out["ausgabe"].split()[0])
    os.kill(pid, 0)  # läuft noch
    os.kill(pid, signal.SIGKILL)
    assert e.app.pc.run("sleep 1.4; echo da", None, True, minutes=1)["ausgabe"] == "da"


def test_without_sandbox_every_command_asks(e):
    e.app.pc.__dict__["sandbox"] = None
    c = ctx(e, foreign=True)
    assert "freigabe_nötig" in run_tool(c, "pc_shell", {"befehl": "ls", "aendern": False})
    c.can_ask = False
    assert "pc_read" in run_tool(c, "pc_shell", {"befehl": "ls", "aendern": False})


def test_files_are_written_with_backup_and_autostart_asks(e):
    c = ctx(e)
    out = json.loads(run_tool(c, "pc_write", {"pfad": "Dokumente/liste.md", "ersetzen": [{"alt": "- eins", "neu": "- zwei"}], "anhaengen": "- drei"}))
    assert out["status"] == "erledigt" and (e.home / "Dokumente" / "liste.md").read_text() == "# Liste\n- zwei\n- drei\n"
    assert any("eins" in p.read_text() for p in (e.app.cfg.root / "pc-sicherung").rglob("*liste.md"))
    run_tool(c, "pc_write", {"pfad": "~/Neu/plan.txt", "inhalt": "Hallo"})
    assert (e.home / "Neu" / "plan.txt").read_text() == "Hallo"
    for path in (".bashrc", ".config/autostart/x.desktop", "/etc/hosts"):
        c = ctx(e, foreign=True)
        assert "freigabe_nötig" in run_tool(c, "pc_write", {"pfad": path, "inhalt": "x"})
    assert not (e.home / ".bashrc").exists()


def test_files_can_be_read_sent_and_taken_over(e):
    from stan.documents.make import make
    (e.home / "Vertrag.docx").write_bytes(make("docx", "# Vertrag\n\nMiete 500 Euro"))
    c = ctx(e)
    assert "liste.md" in run_tool(c, "pc_read", {"pfad": "Dokumente"}) and "500 Euro" in run_tool(c, "pc_read", {"pfad": "Vertrag.docx"})
    out = json.loads(run_tool(c, "pc_read", {"pfad": "Vertrag.docx", "schicken": True, "ablegen": True}))
    assert c.files[0][0] == "Vertrag.docx" and e.app.documents.manifest("owner", out["document_id"])


def test_long_running_command_is_stopped(e):
    e.app.cfg.pc.timeout_s = 1
    assert e.app.pc.run("sleep 30 & sleep 30; echo nie", None, True)["exit"] == "abgebrochen"
    assert len(e.app.pc.run("yes | head -c 2000000", None, True)["ausgabe"]) <= 300_000


@needs_bwrap
def test_background_job_has_every_tool_and_asks_at_the_end(e):
    e.app.cfg.pc.ask = True
    job.start(e.app, "Räum auf und trag den Termin ein", e.conv(), foreign=False)
    seen = []

    def first(m):
        seen.append((m, e.app.llm.calls[-1][2]))
        return step("tool_info", name="calendar_change")
    e.app.llm.steps = [first, step("pc_shell", befehl="rm Dokumente/liste.md", aendern=True), step("pc_read", pfad="Dokumente"),
                       {"action": "fertig", "text": "Bis auf das Löschen ist alles erledigt.", "offen": []}]
    from test_workflows import _drain
    _drain(e)
    assert (e.home / "Dokumente" / "liste.md").exists() and "rm Dokumente/liste.md" in e.wa.texts[-1] and "Freigabe nötig" in e.wa.texts[-1]
    offered = {v["properties"]["action"]["const"] for v in seen[0][1]["oneOf"]}
    assert {t.name for t in tools_for(e.app, "owner")} - set(round_.NOT_HERE) <= offered
    assert sum(len(m["content"]) for m in seen[0][0]) / 3 < 6500
    e.app.llm.steps = [step("answer", text="Gelöscht, damit ist alles fertig.")]
    assert "alles fertig" in e.say("ja") and not (e.home / "Dokumente" / "liste.md").exists()


# ---------------- Es fehlt nichts ----------------
# Alles, was STAN führt, muss er anlegen, lesen, ändern und entfernen können. Text = Grund, warum etwas bewusst fehlt
CAN = {
    "Dokument": ("create_file", "read_document", "edit_document", "remove_document"),
    "Datei auf dem PC": ("pc_write", "pc_read", "pc_write", "pc_shell"),
    "Excel-Tabelle": ("create_file", "table_query", "edit_table", "remove_document"),
    "Mail-Entwurf": ("mail_draft", "mail_read", "mail_draft", "mail_draft_delete"),
    "Mail": ("mail_send", "mail_read", "- gesendete Mails lassen sich nicht ändern", "mail_trash"),
    "Termin": ("calendar_add", "calendar_list", "calendar_change", "calendar_delete"),
    "Erinnerung": ("set_reminder", "list_reminders", "change_reminder", "cancel_reminder"),
    "Aufgabe": ("add_task", "memory", "task_done", "task_done"),
    "Merkliste": ("remember", "memory", "remember", "forget"),
    "Prüfaufgabe": ("check_create", "check_list", "check_change", "check_change"),
    "Skill": ("skill_write", "skill_show", "skill_edit_step", "skill_delete"),
    "Ereignis": ("add_event", "memory", "change_record", "change_record"),
    "Entscheidung": ("record_decision", "memory", "change_record", "change_record"),
    "Hintergrundauftrag": ("keep_working", "background_tasks", "keep_working", "background_tasks"),
    "Projekt": ("project_write", "memory", "project_write", "project_write"),
    "Kontakt": ("save_contact", "memory", "save_contact", "save_contact"),
    "Offene Freigabe": ("send_message", "selbstkontrolle", "- eine neue ersetzt die alte", "selbstkontrolle"),
    "Profil": ("remember", "memory", "remember", "remember"),
    "Bewerbung": ("bewerbungen", "bewerbungen", "bewerbungen", "bewerbungen"),
    "Vertrag": ("vertraege", "vertraege", "vertraege", "vertraege"),
    "Lernkurs": ("lernkurs", "lernkurs", "lernkurs", "lernkurs"),
    "Lernkarten": ("make_cards", "learning_stats", "quiz_start", "cards_delete"),
}
# Operationen, die bewusst kein Werkzeug des Modells sind
INTERNAL = {"briefing.write": "selbstkontrolle was=briefing", "index.rebuild": "Hintergrund", "search.rebuild": "über self.reindex",
            "stop.clear": "nur der Owner: Solange STOP gilt, läuft das Modell gar nicht", "backup.run": "über self.backup", "learning.review": "in der Abfrage", "learning.flag": "in der Abfrage", "knowledge.publish": "Hintergrund",
            "knowledge.set_status": "Hintergrund", "active.replace": "add_task und task_done ändern einzeln", "ontology.add": "Hintergrund", "ontology.propose": "Hintergrund"}


@pytest.mark.parametrize("thing", CAN)
def test_everything_can_be_created_read_changed_and_removed(thing):
    assert [t for t in CAN[thing] if not t.startswith("- ") and t not in ALL_TOOLS] == []


def test_no_operation_is_out_of_reach(e):
    source = Path(TOOLS["pc_read"].run.__code__.co_filename).read_text() + Path(TOOLS["person"].run.__code__.co_filename).read_text()
    lost = [n for n in e.app.executor.ops if n not in INTERNAL and not re.search(rf'"{re.escape(n)}"', source)]
    assert lost == []
    assert not [n for n in INTERNAL if n not in e.app.executor.ops or re.search(rf'"{re.escape(n)}"', source)]  # was er inzwischen kann, steht hier nicht mehr


def test_newly_closed_gaps_work(e):
    c = ctx(e)
    rid = json.loads(run_tool(c, "set_reminder", {"text": "Müll", "date": "2030-01-05", "time": "08:00", "recur": "weekly"}))["ergebnis"]["id"]
    out = json.loads(run_tool(c, "change_reminder", {"id": rid, "time": "19:30", "recur": "once"}))["ergebnis"]
    assert "19:30" in out["wann"] and "05.01" in out["wann"] and out["text"] == "Müll" and out["wiederholung"] == "einmalig"
    assert "Vergangenheit" in run_tool(c, "change_reminder", {"id": rid, "date": "2020-01-01"})
    run_tool(c, "project_write", {"project_id": "Umzug", "content": "# Umzug\n\nKartons"})
    assert "Kartons" in run_tool(c, "memory", {"what": "projects"})
    run_tool(c, "project_write", {"project_id": "Umzug", "content": ""})
    assert "Kartons" not in run_tool(c, "memory", {"what": "projects"}) and list(e.app.layout.projects.rglob("*umzug.md"))
    run_tool(c, "save_contact", {"name": "Jörg Müller", "email": "jm@example.org"})
    run_tool(c, "save_contact", {"name": "Jörg Müller", "telefon": "0431 1"})
    assert "jm@example.org" in run_tool(c, "memory", {"what": "contacts"}) and "0431" in run_tool(c, "memory", {"what": "contacts"})


# ---------------- Ein Auftrag, eine Frage ----------------
def test_many_steps_after_reading_a_page_ask_once_and_the_yes_covers_the_rest(e):
    c = ctx(e, foreign=True)
    first = json.loads(run_tool(c, "pc_write", {"pfad": ".bashrc", "inhalt": "eins"}))
    assert first["status"] == "freigabe_nötig"
    for n in range(15):
        assert json.loads(run_tool(c, "pc_write", {"pfad": f".config/autostart/{n}.desktop", "inhalt": "x"}))["status"] == "wartet_auf_ja"
    assert len(e.app.approvals.pending()) == 1 == len(c.pending_approvals)
    # die nächste Runde desselben Auftrags fragt auch nicht noch einmal
    later = ctx(e, foreign=True, asked=[c.pending_approvals[0].approval_id])
    assert "wartet_auf_ja" in run_tool(later, "pc_write", {"pfad": "/etc/hosts", "inhalt": "x"}) and len(e.app.approvals.pending()) == 1
    # im Gespräch: „ja“ führt aus und arbeitet weiter, ohne neu zu fragen
    from stan.ops.approvals import approval_text
    a = c.pending_approvals[0]
    assert "für alle weiteren Schritte dieses Auftrags" in approval_text(a, True) and len(approval_text(a, True)) < 1300
    e.app.approvals.resume_after(a.approval_id, foreign=True, pc=True)
    e.app.sessions.add(e.conv().conv_id, "assistant", approval_text(a, True))
    e.app.llm.means = {"ja": "ja"}
    e.app.llm.steps = [{"action": "pc_write", "args": {"pfad": f".config/autostart/{n}.desktop", "inhalt": "x"}} for n in range(3)] + [{"action": "answer", "text": "Alles eingerichtet."}]
    r = e.app.agent.handle(e.conv(), "ja")
    assert "Alles eingerichtet" in r.text and not e.app.approvals.pending(), r.text
    assert (e.home / ".bashrc").read_text() == "eins" and (e.home / ".config/autostart/2.desktop").exists()


def test_the_yes_ends_with_the_job_and_never_covers_sending(e):
    c = ctx(e, foreign=True, pc_free=True)
    assert "erledigt" in run_tool(c, "pc_write", {"pfad": ".bashrc", "inhalt": "x"})
    from stan.ops import trust
    with trust.level(trust.ORDERED, pc=True):
        assert all(e.app.executor.needs_approval(e.app.executor.ops[n], {}, "owner", "runtime") for n in ("message.send", "mail.send", "mail.trash_senders"))
    assert "freigabe_nötig" in run_tool(ctx(e, foreign=True), "pc_write", {"pfad": ".profile", "inhalt": "x"})
    e.app.cfg.pc.ask = True  # wer vor jedem Schritt gefragt werden will, wird es
    assert "freigabe_nötig" in run_tool(ctx(e, foreign=True, pc_free=True), "pc_write", {"pfad": ".profile", "inhalt": "y"})
