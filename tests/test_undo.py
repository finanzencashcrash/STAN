"""Rückgängig: Jede Aktion wird wirklich ausgeführt, zurückgedreht und mit dem Stand davor verglichen, danach das Zurückdrehen zurückgenommen."""

import base64
import json
import re
from datetime import datetime, timedelta

import pytest

from conftest import FakeLLM
from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.ops import trust, undo
from stan.ops.undo import merged
from stan.sandbox import add_document
from stan.util import BERLIN

SKILL = {"name": "probe", "title": "Probelauf", "goal": "Einen Text zusammenfassen", "input": "Text", "steps": [{"title": "Lesen", "instruction": "Fasse den Text zusammen."}]}
GUIDE = {"name": "brief", "title": "Briefe schreiben", "goal": "So schreibt man Briefe", "text": "Kurz und höflich schreiben, ohne Floskeln. Immer mit Datum."}
PROGRAM = {"name": "summe", "title": "Summe rechnen", "goal": "Zahlen zusammenzählen", "input": "Zahlen", "text": "return sum(eingabe)"}


@pytest.fixture()
def e(tmp_path):
    env = evaluate.Env(tmp_path, llm=FakeLLM())
    g = env.net.google
    g.add_mail("m1", "Kim <kim@example.org>", "Treffen", "Passt Freitag?")
    g.add_mail("m2", "Shop <shop@example.org>", "Rabatt", "Nur heute", bulk=True)
    g.add_mail("m3", "Alt <alt@example.org>", "Früher", "Lange her")
    g.messages["m3"]["labelIds"] = ["UNREAD"]  # schon archiviert
    g.labels.append({"id": "L9", "name": "Privat", "type": "user"})
    g.add_event("e1", "Zahnarzt", datetime.now(BERLIN).replace(hour=9, minute=0, second=0, microsecond=0) + timedelta(days=2))
    env.app.google.mail_infos(["m1", "m2", "m3"])
    env.app.google.events(datetime.now(BERLIN), datetime.now(BERLIN) + timedelta(days=5))
    return env


def do(e, op, args, scope="owner"):
    with trust.level(trust.DIRECT):
        r = e.app.executor.run(op, args, scope=scope)
        if r.status == "approval_required":
            e.app.approvals.decide(r.approval.approval_id, approve=True, actor_id="owner", channel="whatsapp_owner")
            r = e.app.executor.run(op, args, scope=scope, approval_id=r.approval.approval_id)
    assert r.ok, (op, r.message)
    return r


def state(e) -> dict:
    """Alles, was der Owner sehen kann: Dateien, Einträge, Dokumente, Mails, Entwürfe und Termine."""
    app, g, out = e.app, e.net.google, {}
    root = app.layout.root
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_file() and rel.split("/")[0] in ("memory", "projects", "contacts", "events", "decisions", "identity", "active_context.md", "skills", "staging") and "index" not in rel and "verlauf" not in rel \
                and not rel.startswith(str(app.skills.hist.relative_to(root))):
            out[rel] = p.read_text(encoding="utf-8")
    for t in [t for t in undo.ROWS if t != "meta"]:
        out[t] = [tuple(r) for r in app.db.query(f"SELECT rowid, * FROM {t} ORDER BY rowid")]
    out["takt"] = app.courses.rhythm()
    out["kalender"] = [(r["value"]) for r in app.db.query("SELECT value FROM meta WHERE key LIKE 'kalender:modus'")]
    out["dokumente"] = [{k: m.get(k) or None for k in ("document_id", *undo.CARD)} for m in app.documents.look("owner").all if not m.get("hidden")]
    out["suche"] = sorted({(r["document_id"]) for r in app.search("owner").conn.execute("SELECT document_id FROM chunks WHERE status='active' AND document_id IS NOT NULL")})
    out["mails"] = {k: sorted(m["labelIds"]) for k, m in g.messages.items()}
    out["entwürfe"] = sorted(base64.urlsafe_b64decode(v + "==") for v in g.drafts.values())
    out["termine"] = {k: {a: b for a, b in v.items() if a not in ("etag", "id", "status") and b is not None} for k, v in g.events.items()}
    return out


def dentist(e):
    now = datetime.now(BERLIN)
    return next(x["handle"] for x in e.app.google.events(now, now + timedelta(days=5)) if x["title"] == "Zahnarzt")


def day(n):
    return f"{datetime.now(BERLIN) + timedelta(days=n):%Y-%m-%d}"


def xlsx():
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active.title = "Noten"
    for row in (["Fach", "Note"], ["Mathe", 2], ["Bio", 3]):
        wb.active.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _card(e):
    with e.app.db.tx() as c:
        c.execute("INSERT INTO cards(card_id, scope, document_id, deck, question, answer, locator, generator, created_at, due) VALUES ('C1','owner','D1','Bio','Frage?','Antwort','page:1','x','2026-01-01','2026-01-01')")
    return "C1"


def _course(e):
    with e.app.db.tx() as c:
        c.execute("INSERT INTO courses(scope, title, created_at) VALUES ('owner', 'Projektmanagement', '2026-01-01')")
        c.execute("INSERT INTO course_units(course_id, nr, title) VALUES (1, 1, 'Anfang')")
    _card(e)
    if "course_id" in {r["name"] for r in e.app.db.query("PRAGMA table_info(cards)")}:
        with e.app.db.tx() as c:
            c.execute("UPDATE cards SET course_id=1")


def _event(e):
    return do(e, "event.append", {"date": "2026-03-01", "type": "notiz", "domain": "alltag", "description": "Rad repariert"}).data["event_id"]


def _decision(e):
    return do(e, "decision.create", {"date": "2026-03-01", "domain": "alltag", "title": "Rad behalten"}).data["decision_id"]


def _doc(e, name="Notiz.md", text="# Notiz\nDie Miete beträgt 900 Euro."):
    return add_document(e.app, name, text.encode() if isinstance(text, str) else text, "whatsapp")


def _made(e):
    return do(e, "document.create", {"filename": "Brief", "format": "docx", "content": "# Brief\n\nHallo Kim"}).data["document_id"]


# Aktion -> (vorbereiten, Eingaben aus dem Vorbereiteten)
CASES = {
    "calendar.mode": (lambda e: e.g.calendars.append({"id": "fam", "summary": "Familie", "selected": True}), lambda x: {"kalender": "Familie", "modus": "ignorieren"}),
    "calendar.create": (None, lambda x: {"title": "Kino", "date": day(3), "start": "20:00", "end": "22:00"}),
    "calendar.update": (None, lambda x: {"event": "K1", "start": "11:00", "location": "Kiel", "title": "Zahnarzt neu"}),
    "calendar.delete": (None, lambda x: {"event": "K1"}),
    "mail.draft": (None, lambda x: {"to": "kim@example.org", "subject": "Hallo", "body": "Bis Freitag!"}),
    "mail.draft#ändern": (lambda e: do(e, "mail.draft", {"to": "kim@example.org", "subject": "Hallo", "body": "Bis Freitag!"}), lambda x: {"draft": "ENT1", "body": "Doch Samstag."}),
    "mail.draft_delete": (lambda e: do(e, "mail.draft", {"to": "kim@example.org", "subject": "Hallo", "body": "Bis Freitag!"}), lambda x: {"draft": "ENT1"}),
    "mail.mark": (None, lambda x: {"mails": ["M1", "M3"], "gelesen": True, "posteingang": False, "stern": True, "label": "Privat"}),
    "mail.trash": (None, lambda x: {"mails": ["M1", "M3"]}),
    "mail.trash_senders": (None, lambda x: {"senders": ["shop@example.org"]}),
    "mail.import_attachment": (lambda e: (e.net.google.add_mail("m4", "Kim <kim@example.org>", "Datei", "anbei", files={"plan.md": b"# Plan\nAlles gut."}), e.app.google.mail_infos(["m4"]))[0], lambda x: {"mail": "M4", "filename": "plan.md"}),
    "document.chart": (None, lambda x: {"titel": "Noten", "daten": "Fach;Note\nBWL;1,7"}),
    "document.create": (None, lambda x: {"filename": "Liste", "format": "md", "content": "# Liste\nBrot"}),
    "document.edit": (_made, lambda x: {"document_id": x, "ersetzen": [{"alt": "Hallo Kim", "neu": "Moin Kim"}]}),
    "document.edit#fremd": (_doc, lambda x: {"document_id": x, "anhaengen": "Kaution 1800 Euro."}),
    "document.hide": (_doc, lambda x: {"document_id": x}),
    "document.set_meta": (_doc, lambda x: {"document_id": x, "title": "Mietnotiz", "aliases": ["miete"], "doc_type": "notiz"}),
    "document.ingest": (lambda e: e.app.documents.receive("owner", "neu.md", b"# Neu\nEtwas Neues.", {"channel": "whatsapp"}), lambda x: {"quarantine_ref": x}),
    "table.edit": (lambda e: _doc(e, "Noten.xlsx", xlsx()), lambda x: {"document_id": x, "sheet": "Noten", "edits": [{"cell": "B2", "value": 1}]}),
    "reminder.create": (None, lambda x: {"text": "Müll raus", "in_minutes": 60}),
    "reminder.change": (lambda e: do(e, "reminder.create", {"text": "Müll raus", "in_minutes": 60}), lambda x: {"id": "R1", "text": "Papier raus", "recur": "weekly"}),
    "reminder.cancel": (lambda e: do(e, "reminder.create", {"text": "Müll raus", "in_minutes": 60}), lambda x: {"id": "R1"}),
    "fact.add": (lambda e: do(e, "fact.add", {"text": "Trinkt Tee"}), lambda x: {"text": "Mag Kiel"}),
    "fact.remove": (lambda e: do(e, "fact.add", {"text": "Trinkt Tee"}), lambda x: {"id": "N1"}),
    "active.add": (None, lambda x: {"section": "Aufgaben", "text": "Steuer machen"}),
    "active.change": (lambda e: do(e, "active.add", {"section": "Aufgaben", "text": "Steuer machen"}), lambda x: {"match": "Steuer", "action": "done"}),
    "active.replace": (None, lambda x: {"content": "# Aktiver Kontext\n\n## Aufgaben\n- Neu\n"}),
    "project.note": (None, lambda x: {"project_id": "umzug", "text": "Kartons da"}),
    "project.write": (lambda e: do(e, "project.write", {"project_id": "umzug", "content": "# Umzug\nMai"}), lambda x: {"project_id": "umzug", "content": "# Umzug\nJuni"}),
    "project.write#auflösen": (lambda e: do(e, "project.write", {"project_id": "umzug", "content": "# Umzug\nMai"}), lambda x: {"project_id": "umzug", "content": ""}),
    "contact.upsert": (None, lambda x: {"contact_id": "kim", "data": {"name": "Kim", "mail": "kim@example.org"}}),
    "contact.upsert#weg": (lambda e: do(e, "contact.upsert", {"contact_id": "kim", "data": {"name": "Kim"}}), lambda x: {"contact_id": "kim", "data": {}, "entfernen": True}),
    "event.append": (_event, lambda x: {"date": "2026-04-01", "type": "notiz", "domain": "alltag", "description": "Rad verkauft"}),
    "event.amend": (_event, lambda x: {"event_id": x, "changes": {"outcome": "läuft"}}),
    "decision.create": (None, lambda x: {"date": "2026-03-01", "domain": "alltag", "title": "Rad behalten"}),
    "decision.update": (_decision, lambda x: {"decision_id": x, "changes": {"result": "gut"}}),
    "record.remove": (_event, lambda x: {"id": x}),
    "record.remove#entscheidung": (_decision, lambda x: {"id": x}),
    "identity.set": (None, lambda x: {"key": "beruf", "value": "Studium"}),
    "ontology.add": (None, lambda x: {"domain": "alltag", "term": "fahrrad"}),
    "ontology.propose": (None, lambda x: {"domain": "alltag", "term": "fahrrad"}),
    "application.write": (None, lambda x: {"was": "eintragen", "firma": "Muster GmbH", "stelle": "Praktikum"}),
    "application.write#löschen": (lambda e: do(e, "application.write", {"was": "eintragen", "firma": "Muster GmbH"}), lambda x: {"was": "loeschen", "nr": "B1"}),
    "contract.write": (lambda e: do(e, "contract.write", {"was": "eintragen", "name": "Handy", "betrag": 10}), lambda x: {"was": "aendern", "nr": "V1", "betrag": 12, "status": "gekündigt"}),
    "check.create": (None, lambda x: {"title": "Mails prüfen", "instruction": "Sieh nach, ob etwas unbeantwortet ist", "kind": "daily", "time": "08:00"}),
    "check.update": (lambda e: do(e, "check.create", {"title": "Mails prüfen", "instruction": "Sieh nach, ob etwas unbeantwortet ist", "kind": "daily", "time": "08:00"}), lambda x: {"id": 1, "action": "delete"}),
    "self.forget_lesson": (lambda e: (e.app.selfcheck, e.app.db.conn.execute("INSERT INTO lessons(ts, lage, besser) VALUES ('2026', 'a', 'b')")), lambda x: {"nr": 1}),
    "skill.save": (None, lambda x: {"skill": SKILL}),
    "skill.save_guide": (None, lambda x: {"guide": GUIDE}),
    "skill.save_program": (None, lambda x: {"program": PROGRAM}),
    "skill.edit": (lambda e: do(e, "skill.save", {"skill": SKILL}), lambda x: {"name": "probe", "title": "Probelauf zwei"}),
    "skill.edit_step": (lambda e: do(e, "skill.save", {"skill": SKILL}), lambda x: {"name": "probe", "step": 1, "title": "Genau lesen"}),
    "skill.delete": (lambda e: do(e, "skill.save", {"skill": SKILL}), lambda x: {"name": "probe"}),
    "learning.course": (_course, lambda x: {"was": "aendern", "kurs": "KU1", "titel": "PM"}),
    "learning.course#takt": (_course, lambda x: {"was": "takt", "alle_minuten": 45, "fragen_am_tag": 12}),
    "learning.course_remove": (_course, lambda x: {"kurs": "KU1"}),
    "learning.review": (_card, lambda x: {"card_id": x, "grade": 4}),
    "learning.remove": (_card, lambda x: {"document_id": "D1"}),
    "learning.flag": (_card, lambda x: {"card_id": x}),
}


def test_every_action_is_either_reversible_and_tried_here_or_says_why_not(e):
    ops, tried = set(e.app.executor.ops), {k.split("#")[0] for k in CASES} | {"pc.write", "change.undo"}
    assert ops == set(undo.WHAT) | set(undo.NEVER) and not set(undo.WHAT) & set(undo.NEVER)
    assert tried == set(undo.WHAT), (tried ^ set(undo.WHAT))


@pytest.mark.parametrize("name", CASES)
def test_undo_and_redo(e, name):
    prepare, args = CASES[name]
    made = prepare(e) if prepare else None
    before = state(e)
    r = do(e, name.split("#")[0], args(made))
    after = state(e)
    assert r.undo and after != before, "nicht mitgeschrieben"
    back = do(e, "change.undo", {"nr": [r.undo]})
    now = state(e)
    assert {k: (before.get(k), now.get(k)) for k in {*before, *now} if before.get(k) != now.get(k)} == {}
    do(e, "change.undo", {"nr": [back.undo]})  # doch nicht
    now = state(e)
    if name not in ("calendar.create", "document.edit", "document.edit#fremd"):
        assert {k: (after.get(k), now.get(k)) for k in {*after, *now} if after.get(k) != now.get(k)} == {}
    do(e, "change.undo", {"nr": [r.undo]})  # und wieder zurück
    assert state(e) == before


def test_a_file_on_the_pc(e, tmp_path):
    e.app.cfg.pc.enabled = True
    p = tmp_path / "notiz.txt"
    r = do(e, "pc.write", {"pfad": str(p), "inhalt": "eins\nzwei\ndrei\n"})
    q = do(e, "pc.write", {"pfad": str(p), "ersetzen": [{"alt": "zwei", "neu": "ZWEI"}]})
    p.write_text(p.read_text() + "vier\n")  # der Owner schreibt selbst weiter
    do(e, "change.undo", {"nr": [q.undo]})
    assert p.read_text() == "eins\nzwei\ndrei\nvier\n"
    with trust.level(trust.DIRECT):
        r = e.app.executor.run("change.undo", {"nr": [r.undo]})
    assert not r.ok and "an derselben Stelle" in r.message and p.exists()


def test_several_at_once_and_what_came_later_stays(e):
    do(e, "fact.add", {"text": "Wohnt in Kiel"})
    a = do(e, "fact.add", {"text": "Trinkt Tee"}).undo
    do(e, "fact.add", {"text": "Mag Kiel"})
    b = do(e, "reminder.create", {"text": "Müll raus", "in_minutes": 60}).undo
    do(e, "change.undo", {"nr": [a, b]})
    assert [f["text"] for f in e.app.memory.facts()] == ["Wohnt in Kiel", "Mag Kiel"] and not e.app.reminders.list("owner")
    with trust.level(trust.DIRECT):
        assert "schon zurückgedreht" in e.app.executor.run("change.undo", {"nr": [a]}).message
        assert "gibt es nicht" in e.app.executor.run("change.undo", {"nr": [999]}).message


def test_two_changes_to_the_same_thing_go_back_together_but_not_the_older_alone(e):
    do(e, "reminder.create", {"text": "Müll raus", "in_minutes": 60})
    a = do(e, "reminder.change", {"id": "R1", "text": "Papier raus"}).undo
    b = do(e, "reminder.change", {"id": "R1", "text": "Glas raus"}).undo
    with trust.level(trust.DIRECT):
        r = e.app.executor.run("change.undo", {"nr": [a]})
    assert not r.ok and "noch einmal geändert" in r.message
    do(e, "change.undo", {"nr": [a, b]})
    assert e.app.reminders.list("owner")[0]["text"] == "Müll raus"


def test_an_event_changed_in_google_meanwhile_is_left_alone(e):
    n = do(e, "calendar.update", {"event": dentist(e), "start": "11:00"}).undo
    e.net.google.events["e1"]["start"] = {"dateTime": e.net.google.events["e1"]["start"]["dateTime"].replace("T11", "T12")}
    with trust.level(trust.DIRECT):
        r = e.app.executor.run("change.undo", {"nr": [n]})
    assert not r.ok and "noch einmal geändert" in r.message


def test_an_event_google_has_already_thrown_away_is_entered_again_under_the_same_name(e):
    k = dentist(e)
    n = do(e, "calendar.delete", {"event": k}).undo
    e.net.google.deleted.clear()
    do(e, "change.undo", {"nr": [n]})
    assert [x["summary"] for x in e.net.google.events.values()].count("Zahnarzt") == 1 and e.app.google.event_get(k)["title"] == "Zahnarzt" and dentist(e) == k


def test_in_the_chat(e):
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000)
    out = json.loads(run_tool(c, "remember", {"text": "Trinkt am liebsten Tee"}))
    assert out["nr"] and out["nr"] in [x["nr"] for x in json.loads(run_tool(c, "rueckgaengig", {}))["änderungen"]]
    assert "Gemerkt" in run_tool(c, "rueckgaengig", {"nr": [out["nr"]]}) and not e.app.memory.facts()


def test_after_foreign_text_lasting_things_still_ask(e):
    n, m = do(e, "fact.add", {"text": "Trinkt Tee"}).undo, do(e, "reminder.create", {"text": "Müll raus", "in_minutes": 60}).undo
    with trust.level(trust.ORDERED):
        assert e.app.executor.run("change.undo", {"nr": [n]}).status == "approval_required"
        assert e.app.executor.run("change.undo", {"nr": [m]}).ok


def test_nothing_is_recorded_outside_an_action_and_secrets_stay_out(e):
    was = e.app.undo.last("owner")
    e.app.reminders.create("owner", "direkt", datetime.now(BERLIN) + timedelta(hours=1))
    assert undo.STEPS.get() is None and e.app.undo.last("owner") == was
    do(e, "calendar.create", {"title": "Kino", "date": day(3), "start": "20:00", "end": "22:00"})
    kept = b"".join(json.dumps(undo._unpack(r["data"])).encode() for r in e.app.db.query("SELECT data FROM undo"))
    assert b"tok" not in kept and b"access" not in kept


def test_merging():
    assert merged("a\nb\nc\n", "a\nc\n", "a\nb\nc\nd\n") == "a\nc\nd\n"
    assert merged("a\nb\n", "a\n", "a\nB\n") is None
    assert merged("a\n", "a\nx\n", "0\na\n") == "0\na\nx\n"
    assert merged("a\nb\n", "a\n", "a\n") == "a\n"  # schon von Hand entfernt


# ---------------- Was sonst noch Rückfragen spart ----------------
def test_mails_nobody_answered(e):
    g = e.net.google
    now = int(datetime.now().timestamp() * 1000)
    for mid, to, thread in (("s1", "Prof <prof@uni.example>", "ta"), ("s2", "Amt <amt@stadt.example>", "tb"), ("s3", "no-reply@shop.example", "tc")):
        g.add_mail(mid, "Ich <ich@example.org>", f"Frage {mid}", "Wann passt es?", sent_to=to)
        g.messages[mid].update(threadId=thread, internalDate=str(now - 5 * 86400000))
    g.add_mail("a1", "Amt <amt@stadt.example>", "Re: Frage s2", "Morgen.")
    g.messages["a1"]["threadId"] = "tb"
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000)
    out = json.loads(run_tool(c, "mail_search", {"ohne_antwort": True}))["ohne_antwort"]
    assert [x["betreff"] for x in out] == ["Frage s1"] and "prof@uni.example" in out[0]["an"]


def test_a_new_event_says_what_else_is_on(e):
    k = dentist(e)
    r = do(e, "calendar.create", {"title": "Vorlesung", "date": day(2), "start": "09:30", "end": "11:00"})
    assert len(r.data["gleichzeitig"]) == 1 and "Zahnarzt" in r.data["gleichzeitig"][0]
    assert "gleichzeitig" not in do(e, "calendar.create", {"title": "Danach", "date": day(2), "start": "11:00", "end": "12:00"}).data
    assert "Danach" in do(e, "calendar.update", {"event": k, "start": "11:30"}).data["gleichzeitig"][0]


def test_the_command_works_without_a_model(e):
    from stan.agent.commands import TABLE
    n = do(e, "fact.add", {"text": "Trinkt Tee"}).undo
    run = TABLE["zurueck"][0]
    assert f"{n} – Gemerkt: Trinkt Tee" in run(e.app, e.conv(), "")
    assert "Zurückgedreht: Gemerkt" in run(e.app, e.conv(), str(n)) and not e.app.memory.facts()
    assert "schon zurückgedreht" in run(e.app, e.conv(), str(n))


def test_the_log_names_the_number_without_a_tangle_of_brackets(e):
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], actions=[])
    run_tool(c, "add_task", {"section": "Aufgaben", "text": "Müll rausbringen", "due": None, "due_words": None})
    assert re.fullmatch(r"nr \d+", c.actions[-1]["text"])
