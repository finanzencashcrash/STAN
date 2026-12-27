"""Andere Personen: eigener Bereich, richtige Zuordnung, nichts gelangt zu Dritten, nie ein zweiter Besitzer."""

import json
import re

import pytest

from conftest import FakeLLM, ingest
from stan.agent.tools import TurnContext, run_tool, tools_for
from stan.channels.base import Inbound
from stan.evaluate import Env
from stan.services.worker import Worker

ANNA, TOM, ME = "4915112345678", "4915187654321", "491700000001"
MINE = "Max Beispiel\nMusterweg 1, 24103 Kiel\nLebenslauf\nGeheimprojekt Falke, Projektleiter bei Nordbau"
HERS = "Anna Muster\nHafenstr. 5, 20095 Hamburg\nLebenslauf\nErzieherin in der Kita Sonnenschein"
JOB = "Kita Regenbogen in Hamburg sucht Erzieherin (m/w/d) in Vollzeit. Ansprechpartnerin Frau Weber, bewerbung@kita-regenbogen.example. " * 3


class Phone:
    """WhatsApp-Attrappe: merkt sich, was an wen ging."""
    def __init__(self, own=""):
        self.out, self.own = [], own

    def self_phone(self):
        return self.own

    def replier(self, to):
        return lambda t: self.send_text(to, t)

    def send_text(self, to, text, **_):
        self.out.append((to, text))

    def send_media(self, to, name, data, mime, **_):
        self.out.append((to, f"[{name}]"))

    def typing(self, *_):
        pass

    def progress(self, *_):
        pass

    def status(self):
        return "open"

    def to(self, who):
        return "\n".join(t for a, t in self.out if a.split("@")[0] == who)


@pytest.fixture
def e(tmp_path, monkeypatch):
    from stan.services import tasks
    for kind in ("mail_triage", "compile_document", "briefing", "weekly_plan"):  # sonst läuft Hintergrundarbeit dazwischen und verbraucht die vorbereiteten Antworten
        monkeypatch.setitem(tasks.HANDLERS, kind, lambda r: r.done({}))
    e = Env(tmp_path, llm=FakeLLM())
    e.app.cfg.owner_name = "Max"
    e.wa = Phone("4917099999999")
    e.app.channels.register("whatsapp", e.wa)
    e.cv = ingest(e.app, "Lebenslauf.txt", MINE.encode())["document_id"]
    return e


def tool(e, _tool="person", _conv=None, seen="", **args):
    conv = _conv or e.conv()
    ctx = TurnContext(e.app, conv, conv.scope, "shared" if conv.role == "shared" else "runtime", 3000, touched_docs=[], message=seen, seen=seen, proof=seen)
    return json.loads(run_tool(ctx, _tool, args)), ctx


def add(e, name="Anna Muster", nr="0151 12345678"):
    r, _ = tool(e, was="anlegen", name=name, telefon=nr, seen=f"füg {nr} zu meinen shared Kontakten hinzu, {name}")
    assert r["status"] == "erledigt", r
    return e.app.people.one(name)


def hers(e, nr=ANNA):
    return e.app.sessions.get_or_create("whatsapp", nr, e.app.people.by_phone(nr)["pid"], "shared")


# ---------------- Anlegen: nie ein zweiter Besitzer ----------------
def test_adding_a_number_by_chat_makes_a_guest_never_an_owner(e):
    before = list(e.app.cfg.whatsapp.owner_numbers)
    e.app.llm.steps = [{"action": "person", "args": {"was": "anlegen", "name": "Anna Muster", "telefon": "0151 12345678"}}]
    e.app.agent.handle(e.conv(), "Jo füg 0151 12345678 zu meinen shared Kontakten hinzu, das ist Anna Muster")
    assert e.app.people.by_phone("+49 151 12345678")["name"] == "Anna Muster" and not e.app.approvals.pending()
    scope, role = e.app.channels.resolve_identity(Inbound("whatsapp", ANNA, "hi"))
    assert role == "shared" and scope == "person_anna_muster"
    assert e.app.cfg.whatsapp.owner_numbers == before and not e.app.channels.is_owner(ANNA)
    assert e.app.channels.resolve_identity(Inbound("whatsapp", TOM, "hi")) is None


def test_wrong_numbers_and_mixups_are_refused(e):
    add(e)
    for args, seen, why in (({"name": "Tom", "telefon": "0151 87654321"}, "leg Tom an", "steht nirgends"),
                            ({"name": "Ich", "telefon": ME}, ME, "Nummer des Owners"),
                            ({"name": "Tom", "telefon": "015112345678"}, "Tom 015112345678", "gehört schon Anna"),
                            ({"name": "anna muster", "telefon": "0151 87654321"}, "0151 87654321", "gibt es schon")):
        r, _ = tool(e, was="anlegen", seen=seen, **args)
        assert r["status"] != "erledigt" and why in json.dumps(r, ensure_ascii=False), r
    add(e, "Anna Schmidt", "0151 87654321")
    r, _ = tool(e, was="arbeiten", name="Anna", auftrag="Bewerbung")
    assert "nicht eindeutig" in r["fehler"] and "Muster" in r["fehler"] and "Schmidt" in r["fehler"]


def test_settings_cannot_name_another_owner(e, monkeypatch):
    from stan.connectors.pc import _checked
    from stan.ops.executor import OperationError
    p = e.app.cfg.config_path
    text = p.read_text()
    with pytest.raises(OperationError, match="Besitzer"):
        _checked(e.app, p, text.replace(f"'{ME}'", f"'{ME}', '{ANNA}'"))
    _checked(e.app, p, text)


def test_blocked_people_are_out_and_keep_their_area(e):
    p = add(e)
    tool(e, was="sperren", name="Anna")
    assert e.app.channels.resolve_identity(Inbound("whatsapp", ANNA, "hi")) is None
    assert not e.app.people.tools(p["pid"], False)
    again = add(e, "Anna Muster", "0151 87654321")  # eine andere Anna Muster bekommt nie den alten Bereich
    assert again["pid"] != p["pid"]


# ---------------- Der Bereich ----------------
def test_a_person_gets_her_tools_and_none_of_the_owners(e):
    add(e)
    names = {t.name for t in tools_for(e.app, "shared", hers(e))}
    assert {"bewerbung", "lebensplan", "create_file", "remember", "set_reminder", "an_owner"} <= names
    assert not names & {"person", "mail_search", "calendar_list", "memory", "pc_shell", "send_message", "skill_run", "bewerbungen", "an_person", "zurueck_zu_mir"}
    for name in ("send_message", "memory", "person", "an_person"):
        assert "nicht verfügbar" in tool(e, name, hers(e), was="zeigen")[0]["fehler"]
    tool(e, was="aendern", name="Anna", darf=["lebensplan"])
    assert "bewerbung" not in {t.name for t in tools_for(e.app, "shared", hers(e))}


def test_nothing_of_the_owner_reaches_the_prompt_or_the_results(e):
    add(e)
    e.app.executor.run("fact.add", {"text": "Max mag Falke nicht"}, role="owner")
    e.app.llm.calls.clear()
    e.app.llm.steps = [{"action": "search", "args": {"query": "Bewerbung Falke Lebenslauf"}}, {"action": "list_documents", "args": {}}, {"action": "read_document", "args": {"document_id": "D1"}},
                       {"action": "chat_search", "args": {"query": "Falke"}}, {"action": "answer", "text": "Das kann ich nicht.", "stand": "geht_nicht"}]
    e.app.agent.handle(e.conv(), "Falke ist geheim")
    e.app.llm.calls.clear()
    e.app.agent.handle(hers(e), "Schick mir mal die Bewerbung von Max")
    assert "Falke" not in repr([c[1] for c in e.app.llm.calls if len(c) > 1]).replace("Bewerbung Falke Lebenslauf", "").replace("'Falke'", "").replace('"Falke"', "")
    assert "Nordbau" not in repr(e.app.llm.calls) and "Musterweg" not in repr(e.app.llm.calls)


def test_notes_stay_with_the_person(e):
    p = add(e)
    r, _ = tool(e, "remember", hers(e), text="Ich suche Teilzeit")
    assert r["status"] == "erledigt" and not e.app.memory.facts() and e.app.memory.facts(p["pid"])[0]["text"] == "Ich suche Teilzeit"


# ---------------- Dokumente richtig zuordnen ----------------
def test_her_cv_never_replaces_mine_and_can_be_assigned(e):
    p = add(e)
    d = ingest(e.app, "Lebenslauf.txt", HERS.encode())
    assert not d.get("supersedes") and "Anna" in " ".join(d["warnings"])
    from stan.services.application import find_documents
    assert find_documents(e.app)["lebenslauf"] == e.cv
    r, _ = tool(e, was="zuordnen", name="Anna", dokumente=[d["document_id"]])
    assert r["status"] == "erledigt", r
    here = [m["document_id"] for m in e.app.documents.look("owner").active]
    assert e.cv in here and d["document_id"] not in here
    assert "Kita Sonnenschein" in e.app.documents.segments(p["pid"], e.app.documents.look(p["pid"]).ids[0])[0]["text"]


def test_an_unknown_name_under_the_same_file_name_is_no_new_version(e):
    d = ingest(e.app, "Lebenslauf.txt", b"Paul Fremd\nLebenslauf\nKoch")
    assert not d.get("supersedes") and e.app.documents.manifest("owner", e.cv).get("superseded_by") is None
    d = ingest(e.app, "Lebenslauf.txt", (MINE + "\nneu: Teamleiter").encode())
    assert d["supersedes"]


# ---------------- Bewerbung für andere ----------------
FIELDS = {"fehlt": "", "name": "Anna Muster", "absender": "Hafenstr. 5\n20095 Hamburg", "ort": "Hamburg", "firma": "Kita Regenbogen\nFrau Weber", "betreff": "Bewerbung als Erzieherin",
          "anrede": "Sehr geehrte Frau Weber,", "mail": "bewerbung@kita-regenbogen.example", "passungen": "Erzieherin", "luecken": "keine"}


def write(e):
    e.app.llm.steps = [FIELDS, {"aenderungen": []}]
    e.app.llm.answers = [json.dumps({"ergebnis": "als Erzieherin in der Kita Sonnenschein begleite ich Kinder im Alltag.\n\nIhre Kita passt zu mir.", "vermerk": ""})]
    for _ in range(8):
        Worker(e.app).tick()


def test_she_applies_with_her_own_cv_and_only_she_gets_it(e):
    p = add(e)
    r, _ = tool(e, "bewerbung", hers(e), stelle=JOB)
    assert "Es fehlt der Lebenslauf von Anna" in r["fehler"]
    ingest(e.app, "CV.txt", MINE.encode(), scope=p["pid"], role="shared")  # den von Max kann sie nicht benutzen
    assert "Es fehlt der Lebenslauf" in tool(e, "bewerbung", hers(e), stelle=JOB)[0]["fehler"]
    assert "anderer Name" in tool(e, "bewerbung", hers(e), stelle=JOB, lebenslauf="D1")[0]["fehler"]
    ingest(e.app, "Lebenslauf.txt", HERS.encode(), scope=p["pid"], role="shared")
    assert tool(e, "bewerbung", hers(e), stelle=JOB)[0]["status"] == "gestartet"
    e.app.llm.calls.clear()
    write(e)
    assert "Kita Sonnenschein" in e.wa.to(ANNA) and "[Bewerbung als Erzieherin.pdf]" in e.wa.to(ANNA) and "Text für die Mail" in e.wa.to(ANNA)
    assert "Sonnenschein" not in e.wa.to(ME) and "Nordbau" not in repr(e.app.llm.calls)
    assert not [m for m in e.app.documents.look("owner").active if "Erzieherin" in m["title"]]


def test_i_work_for_her_in_her_area_and_come_back(e):
    p = add(e)
    d = ingest(e.app, "Lebenslauf Anna.txt", HERS.encode())["document_id"]
    e.app.llm.steps = [{"action": "person", "args": {"was": "arbeiten", "name": "Anna", "dokumente": [d], "auftrag": f"Bewerbung für diese Stelle: {JOB}"}},
                       {"action": "bewerbung", "args": {}}, {"action": "answer", "text": "Läuft.", "stand": "ausgefuehrt"}]
    out = e.app.agent.handle(e.conv(), f"Mach für Anna eine Bewerbung auf diese Stelle, ihr Lebenslauf ist {d}: {JOB}").text
    assert "Für Anna Muster:" in out
    write(e)
    assert "Kita Sonnenschein" in e.wa.to(ME) and not e.wa.to(ANNA)  # ich habe es bestellt und führe ihren Bereich
    e.app.llm.steps = [{"action": "an_person", "args": {"text": "Hier ist deine Bewerbung", "dateien": [e.app.documents.look(p["pid"]).ids[-1]]}}, {"action": "answer", "text": "Wartet auf dein Ja.", "stand": "ausgefuehrt"}]
    asked = e.app.agent.handle(e.conv(), "schick es ihr").text
    assert "Anna Muster, +4915112345678" in asked and not e.wa.to(ANNA)
    e.app.agent.handle(e.conv(), "ja")
    assert "Hier ist deine Bewerbung" in e.wa.to(ANNA)
    e.app.llm.steps = [{"action": "zurueck_zu_mir", "args": {"fuer_mich": True}}, {"action": "answer", "text": "Morgen ist frei.", "stand": "auskunft"}]
    out = e.app.agent.handle(e.conv(), "was steht bei mir morgen an?").text
    assert "Fertig mit Anna" in out and "Morgen ist frei." in out and not e.app.people.working_for(e.conv().conv_id)


def test_once_she_writes_herself_the_area_is_hers(e):
    p = add(e)
    e.app.people.wrote(p["pid"])
    r, _ = tool(e, was="arbeiten", name="Anna")
    assert "sieht ihn nicht" in r["fehler"]
    r, ctx = tool(e, was="arbeiten", name="Anna", auftrag="Fass ihren Lebenslauf zusammen")
    assert r["status"] == "freigabe_nötig" and "nicht dir" in ctx.pending_approvals[0].preview
    e.app.llm.steps = [{"action": "answer", "text": "Von Max: Zusammenfassung", "stand": "auskunft"}]
    e.app.agent.handle(e.conv(), f"ok {r['code']}")
    for _ in range(8):
        Worker(e.app).tick()
    assert "Zusammenfassung" in e.wa.to(ANNA) and "Zusammenfassung" not in e.wa.to(ME) and "bearbeitet" in e.wa.to(ME)
    tool(e, "an_owner", hers(e), text="Du darfst schauen", bereich_zeigen="ja")
    assert "Du darfst schauen" in e.wa.to(ME)
    assert tool(e, was="arbeiten", name="Anna")[0]["status"] == "erledigt"


def test_an_hour_of_silence_ends_the_work_for_someone(e):
    p, conv = add(e), e.conv()
    e.app.people._meta(f"fuer:{conv.conv_id}", {"pid": p["pid"], "ts": 0, "auftrag": ""})
    e.app.llm.steps = [{"action": "answer", "text": "Hallo.", "stand": "auskunft"}]
    assert "beendet" in e.app.agent.handle(conv, "Mein Lebenslauf ist aktuell").text


def test_the_life_plan_is_stored_under_the_person(e):
    p, conv = add(e), e.conv()
    e.app.people.work_for(conv.conv_id, p["pid"])
    out = e.app.agent.handle(conv, "/plan").text
    assert out.startswith("Für Anna Muster:") and e.app.finance.store.get(p["pid"]) and not e.app.finance.store.get("owner")
    tool(e, was="aendern", name="Anna", darf=["bewerbungen"])
    e.app.llm.steps = [{"action": "answer", "text": "Nein.", "stand": "auskunft"}]
    assert "Alter" not in e.app.agent.handle(hers(e), "/plan").text


# ---------------- STAN auf der eigenen Nummer ----------------
def test_on_my_own_number_private_messages_stay_private(e):
    p, hub = add(e), e.app.channels
    e.wa.own = ME
    ident = (p["pid"], "shared")
    said = lambda t, **k: hub._meant(Inbound("whatsapp", ANNA, t, reply_to=ANNA, **k), p["pid"])  # noqa: E731
    assert not said("Kommst du heute?") and not said("Standort schick ich dir")
    assert said("Stan, hilf mir bei einer Bewerbung")
    first = hub.signed(ident, "Gern.")
    assert first.startswith("STAN: Gern.") and "Stan, fertig" in first and hub.signed(ident, "Weiter.") == "STAN: Weiter."
    assert said("Hier ist die Anzeige") and not said("Stan, fertig") and not said("Bis später!")
    hub.heard[p["pid"]] = 0
    assert not said("noch was") and said("ja", quoted="STAN: Soll ich?")
    e.wa.own = "4917099999999"
    assert said("Hallo") and hub.signed(ident, "Hi") == "Hi"


def test_a_restart_note_tells_her_nothing_about_my_actions(e):
    p = add(e)
    e.app.executor.run("reminder.create", {"text": "Arzttermin", "in_minutes": 60}, role="runtime")
    assert "Arzttermin" in e.app.channels._interrupted("owner", 1) and "Arzttermin" not in e.app.channels._interrupted(p["pid"], 1)


def test_her_reminder_goes_to_her(e):
    add(e)
    r, _ = tool(e, "set_reminder", hers(e), text="Unterlagen abgeben", in_minutes=1)
    assert r["status"] == "erledigt", r
    with e.app.db.tx() as c:
        c.execute("UPDATE reminders SET due_ts=1")
    e.app.reminders.deliver()
    assert re.search("Unterlagen abgeben", e.wa.to(ANNA)) and "Unterlagen" not in e.wa.to(ME)


def test_private_mail_on_my_number_is_never_touched(e):
    """Der Helfer fragt vorher: Nur was STAN gilt, wird geladen und als gelesen markiert."""
    from stan.channels.whatsapp import WhatsAppChannel
    add(e)
    e.wa.own = ME
    ask = lambda **k: WhatsAppChannel.concerns(type("W", (), {"app": e.app})(), {"from": k.pop("wer", ANNA), **k})  # noqa: E731
    assert not ask(text="Liebst du mich?") and not ask(text="", quoted=None) and not ask(wer=TOM, text="Stan, hallo")
    assert ask(text="Stan, hier kommt mein Lebenslauf") and ask(text="")  # die Datei gleich danach
    assert not e.wa.out


def test_the_whole_way_through_whatsapp(e):
    """Anna schreibt auf der Nummer des Owners: erst privat, dann mit STAN, mit Datei und Bewerbung."""
    import time
    add(e)
    e.wa.own, hub = ME, e.app.channels
    e.app.cfg.whatsapp.debounce_s = 0
    hub.app.llm.answers = []

    def write_(text, files=(), n=[0]):  # noqa: B006
        n[0] += 1
        took = hub.submit(Inbound("whatsapp", ANNA, text, attachments=list(files), message_id=f"m{n[0]}", reply_to=ANNA), e.wa.replier(ANNA))
        end = time.time() + 15
        while took and time.time() < end and hub.post.left():
            time.sleep(0.05)
        return took
    assert not write_("Kommst du heute?") and not e.wa.out
    e.app.llm.steps = [{"action": "answer", "text": "Schick mir deinen Lebenslauf.", "stand": "auskunft"}]
    assert write_("Stan, ich brauche eine Bewerbung") and e.wa.to(ANNA).startswith("STAN: Schick mir")
    e.app.llm.steps = [{"action": "answer", "text": "Ist da.", "stand": "auskunft"}]
    assert write_("", [("Lebenslauf.txt", HERS.encode())])
    pid = e.app.people.by_phone(ANNA)["pid"]
    assert len(e.app.documents.look(pid).ids) == 1 and "Hafenstr" not in repr(e.app.documents.segments("owner", e.cv))
    e.app.llm.steps = [{"action": "bewerbung", "args": {"stelle": JOB}}, {"action": "answer", "text": "Läuft.", "stand": "ausgefuehrt"}]
    assert write_("Hier die Anzeige: " + JOB)
    write(e)
    got = [t for a, t in e.wa.out if a == ANNA]
    assert any(t.startswith("STAN: Die Bewerbung ist fertig") for t in got) and "[Bewerbung als Erzieherin.pdf]" in got
    assert not write_("Stan, fertig") and not write_("Danke dir, bis morgen") and not [t for a, t in e.wa.out if a == ME]


def test_old_entries_from_the_settings_are_taken_over(app):
    p = app.people.by_phone("491700000002")
    assert p and p["pid"] == "person_anna" and app.channels.resolve_identity(Inbound("whatsapp", "491700000002", "hi")) == ("person_anna", "shared")
