"""Dauerbetrieb: Neustart, getrennte Verbindung, Modell weg, Zwischenruf. Nichts geht verloren, nichts passiert doppelt."""

import json
import threading
import time
from datetime import timedelta

import httpx
import pytest

from conftest import FakeLLM
from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.channels.base import ChannelHub, Inbound, Unsendable
from stan.services.worker import Worker
from stan.util import iso, utcnow

ME = "491700000001"


def step(tool, **args):
    return {"action": tool, "args": args} if tool != "answer" else {"action": "answer", **args}


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    e.wa.replier = lambda to: (lambda text: e.wa.send_text(to, text))
    return e


def msg(text, n=0, **kw):
    return Inbound("whatsapp", ME, text, message_id=f"id{n}-{text}", reply_to=ME, **kw)


def until(cond, s=8):
    end = time.monotonic() + s
    while not cond():
        assert time.monotonic() < end, "Zeit abgelaufen"
        time.sleep(0.01)


def restart(e):
    """Neuer Prozess auf denselben Daten."""
    old = e.app.channels
    hub = ChannelHub(e.app)
    hub.channels = old.channels
    e.app.__dict__["channels"] = hub
    return hub


# ---------------- Zwischenruf ----------------
def test_a_message_during_work_reaches_the_running_job(e):
    inside, go = threading.Event(), threading.Event()

    def slow(_):
        inside.set()
        go.wait(8)
        return step("list_reminders")
    e.app.llm.steps = [slow, lambda m: step("answer", text="Gemacht, mit blau." if "doch lieber blau" in m[-1]["content"] else "Nur rot.")]
    e.app.channels.submit(msg("Mach das Plakat rot"), None)
    assert inside.wait(8)
    e.app.channels.submit(msg("doch lieber blau", 1), None)
    go.set()
    until(lambda: e.wa.texts)
    assert e.wa.texts == ["Gemacht, mit blau."]
    until(lambda: not e.app.channels.post.left() and not e.app.channels.post.waiting())  # beide Nachrichten sind beantwortet


def test_stop_works_at_once_while_a_job_is_running(e):
    inside, go = threading.Event(), threading.Event()

    def slow(_):
        inside.set()
        go.wait(8)
        return step("remember", text="Darf nicht mehr passieren")
    e.app.llm.steps = [slow, step("answer", text="Ende")]
    e.app.channels.submit(msg("Arbeite"), None)
    assert inside.wait(8)
    e.app.channels.submit(msg("/stop", 1), None)
    until(lambda: e.app.stop.active())
    until(lambda: e.wa.texts)  # die Bestätigung wartet nicht auf die laufende Arbeit
    go.set()
    until(lambda: not e.app.channels.post.left() and not e.app.channels.post.waiting())
    assert not e.app.memory.facts()


# ---------------- Eingang ----------------
def test_unanswered_message_is_taken_up_after_a_restart_without_repeating_what_is_done(e):
    hub = e.app.channels
    i = hub.post.put("whatsapp", {"channel": "whatsapp", "peer": ME, "text": "Merk dir das und antworte", "reply_to": ME}, [("a.txt", b"Inhalt")])
    hub.post.begin([i])
    run_tool(TurnContext(e.app, e.conv(), "owner", "runtime", 3000), "remember", {"text": "Schon gemerkt"})
    hub = restart(e)
    seen = []
    e.app.llm.steps = [lambda m: seen.append(m[-1]["content"]) or step("answer", text="Fertig.")]
    assert hub.resume() == 1
    until(lambda: not hub.post.left() and not hub.post.waiting())
    assert "Neustart unterbrochen" in seen[0] and 'nicht wiederholen: fact.add {"text": "Schon gemerkt"}' in seen[0] and "Fertig." in e.wa.texts[-1]
    assert any("a" in m["title"] for m in e.app.documents.list("owner"))  # der Anhang war mit gesichert


def test_a_message_that_keeps_killing_stan_is_given_up(e):
    hub = e.app.channels
    i = hub.post.put("whatsapp", {"channel": "whatsapp", "peer": ME, "text": "Gift", "reply_to": ME}, [])
    for _ in range(3):
        hub.post.begin([i])
    assert restart(e).resume() == 0 and "mehrmals abgestürzt" in e.wa.texts[-1] and not e.app.llm.calls


# ---------------- Ausgang ----------------
def test_nothing_is_lost_or_reordered_while_whatsapp_is_down(e):
    real, down = e.wa.send_text, [True]

    def send(to, text):
        if down[0]:
            raise RuntimeError("getrennt")
        real(to, text)
    e.wa.send_text = send
    assert not e.app.channels.notify_owner("eins") and not e.app.channels.notify_owner("zwei", files=[("p.pdf", b"x", "application/pdf")])
    hub = restart(e)
    down[0] = False
    assert hub.flush() == 0  # noch in der Wartezeit
    hub.post._do("UPDATE ausgang SET naechster=0")
    assert hub.flush() == 3 and e.wa.texts == ["eins", "zwei"] and e.wa.files[0][0] == "p.pdf" and hub.flush() == 0


def test_reports_go_to_the_chat_the_owner_writes_from(e):
    """Antworten kamen an, der fertige Bericht nicht: Er ging an die eigene Nummer statt in den Chat (…@lid)."""
    from stan.services import cockpit
    e.app.cfg.whatsapp.owner_numbers = []
    hub, sent = e.app.channels, []

    def send(to, text):
        if to == ME:
            raise RuntimeError("keine Verbindung zu dieser Adresse")
        sent.append((to, text))
    e.wa.send_text = send
    assert not hub.notify_owner("Bericht: drei Stellen passen")
    assert "noch nicht zugestellt: 1" in cockpit.status_text(e.app) and "keine Verbindung" in cockpit.status_text(e.app)
    hub.submit(Inbound("whatsapp", ME, "/status", message_id="s1", self_chat=True, reply_to="777@lid"), lambda t: None)
    until(lambda: len(sent) >= 2)
    assert sent[0] == ("777@lid", "Bericht: drei Stellen passen")  # das Liegengebliebene zuerst
    assert hub.notify_owner("Nächster Bericht") and sent[-1] == ("777@lid", "Nächster Bericht")
    assert not hub.undelivered()
    e.app.cfg.whatsapp.self_chat = False  # zählt der Chat nicht mehr als Owner, geht nichts mehr dorthin
    assert hub.owner_address() == ME


def test_other_people_and_groups_never_become_the_address_for_reports(e):
    e.app.cfg.whatsapp.shared_contacts = {"4915100000": "anna"}
    e.app.cfg.whatsapp.allow_groups = ["g1@g.us"]
    e.app.llm.steps = [{"action": "answer", "text": "Hallo"}] * 2
    hub = e.app.channels
    assert hub.submit(Inbound("whatsapp", "4915100000", "hi", message_id="a", reply_to="999@lid"), lambda t: None)
    assert hub.submit(Inbound("whatsapp", ME, "hi", message_id="b", is_group=True, group_id="g1@g.us", reply_to="g1@g.us"), lambda t: None)
    assert hub.owner_address() == ME


def test_what_can_never_be_sent_does_not_block_the_rest(e):
    def media(*a, **k):
        raise Unsendable("zu groß")
    e.wa.send_media = media
    e.app.channels.notify_owner("Bericht", files=[("gross.pdf", b"x", "application/pdf")])
    e.app.channels.notify_owner("danach")
    assert e.wa.texts[0] == "Bericht" and any("gross.pdf" in t and "zu groß" in t for t in e.wa.texts) and "danach" in e.wa.texts


def test_repeated_delivery_carries_the_same_key(e):
    keys = []

    def send(to, text, key=None):
        keys.append(key)
        if len(keys) == 1:
            raise TimeoutError("unklar")
    e.wa.keyed, e.wa.send_text = True, send
    e.app.channels.notify_owner("einmal")
    e.app.channels.flush(force=True)
    assert len(keys) == 2 and keys[0] == keys[1]


def test_without_whatsapp_notices_appear_in_the_web_chat(e):
    e.app.channels.channels.pop("whatsapp")
    e.app.cfg.whatsapp.owner_numbers = []
    c = e.app.sessions.get_or_create("web", "local", "owner", "owner")
    e.app.channels.notify_owner("Auftrag fertig", files=[("b.txt", b"x", "text/plain")])
    last = e.app.sessions.history(c.conv_id, 5)[-1]["content"]
    assert "Auftrag fertig" in last and "b.txt" in last


# ---------------- Freigaben ----------------
def _two_drafts(e):
    g = e.app.google
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000)
    g.mail_list("in:inbox")
    return c, [json.loads(run_tool(c, "mail_draft", {"to": "keller@uni.example", "subject": f"S{n}", "body": f"Guten Tag, hier ist Teil {n}."})) for n in (1, 2)]


def test_one_yes_covers_everything_asked_at_once(e):
    e.app.google.mail_list("in:inbox")
    _two_drafts(e)
    ids = e.app.google.recent_handles("draft")
    e.app.llm.steps = [step("mail_send", draft=ids[0]), step("mail_send", draft=ids[1]), step("answer", text="Beide liegen bereit.")]
    assert "gilt für alle 2" in e.say("Schick beide ab") and not e.g.sent
    e.app.llm.steps = [step("answer", text="Beide sind raus.")]
    e.say("ja")
    assert len(e.g.sent) == 2 and not e.app.approvals.pending()


def test_mail_never_leaves_without_approval_even_on_direct_order(e):
    c, _ = _two_drafts(e)
    c.ordered = True
    for h in e.app.google.recent_handles("draft"):
        assert "freigabe" in run_tool(c, "mail_send", {"draft": h}).lower()
    assert not e.g.sent


# ---------------- Hintergrund ----------------
def test_long_job_does_not_starve_the_others(e):
    L = e.app.ledger
    with e.app.db.tx() as c:
        c.execute("DELETE FROM tasks")
    a, b = L.add("job", {}, priority=3), L.add("check_run", {}, priority=5)
    t, lease = L.acquire("w")
    assert t.task_id == a
    L.finish(lease, "ready", uncounted=True)
    t, lease = L.acquire("w", after=a)
    assert t.task_id == b


def test_restart_frees_interrupted_tasks_without_counting_an_attempt(e):
    L = e.app.ledger
    L.add("job", {"goal": "x"})
    L.acquire("w", kinds=["job"], lease_s=1800)
    assert L.acquire("neu", kinds=["job"]) is None
    assert L.release_all() == []  # nichts bleibt liegen
    t, _ = L.acquire("neu", kinds=["job"])
    assert t.attempts == 1


def test_model_outage_costs_no_attempts_and_is_reported_once(e, monkeypatch):
    app = e.app
    app.warm_done = True
    app.ledger.add("job", {"goal": "Etwas", "notes": []})
    app.llm.health = lambda: {"ok": False, "status": "aus"}
    w = Worker(app)
    w.jobs()
    assert app.ledger.list()[0].attempts == 0 and app.ledger.list()[0].status == "ready"
    from stan.services import mailwatch
    monkeypatch.setattr(mailwatch, "due", lambda *a: True)
    w.watch()
    assert not e.wa.texts  # kurze Aussetzer sind keine Meldung wert
    w.OUTAGE_MIN = 0
    w.watch()
    w.watch()
    assert len(e.wa.texts) == 1 and "stan-llm" in e.wa.texts[0]
    app.llm.health = lambda: {"ok": True}
    w.watch()
    app.llm.health = lambda: {"ok": False}
    w.watch()
    w.watch()
    assert len(e.wa.texts) == 2  # ein neuer Ausfall ist eine neue Meldung


def _job(e, goal="Stellen suchen und Anschreiben schreiben"):
    from stan.services import job
    e.app.warm_done = True
    with e.app.db.tx() as c:
        c.execute("DELETE FROM tasks")  # nur dieser Auftrag, nicht die Dokumente der Testumgebung
    return job.start(e.app, goal, e.conv())


def _sum(n):
    return step("calc", function="expression", args={"expression": f"{int(n)} + 1"})


GO_ON = {"action": "weiter", "ergebnisse": "Firma A passt", "offen": "Anschreiben für Firma A"}
DONE = {"action": "fertig", "text": "Alles erledigt, Firma A passt.", "offen": []}


def test_a_long_job_reports_its_progress_and_status_shows_it(e, monkeypatch):
    from stan.services import cockpit, job
    now = [time.time()]
    monkeypatch.setattr(job.time, "time", lambda: now[0])
    _job(e)
    w = Worker(e.app)

    def rounds(n, minutes):
        for _ in range(n):
            e.app.llm.steps = [_sum(now[0]), dict(GO_ON)]
            now[0] += minutes * 60
            w.jobs()
    rounds(1, 5)
    assert not e.wa.texts  # kurz: kein Gerede
    rounds(1, 6)
    assert len(e.wa.texts) == 1 and "Zwischenstand" in e.wa.texts[0] and "Anschreiben für Firma A" in e.wa.texts[0]
    rounds(2, 6)
    assert len(e.wa.texts) == 1  # Abstand wächst
    rounds(2, 6)
    assert len(e.wa.texts) == 2
    assert "Stellen suchen" in "\n".join(cockpit.working_on(e.app)) and "Stellen suchen" in cockpit.status_text(e.app)
    e.app.llm.steps = [dict(DONE)]
    w.jobs()
    assert "Alles erledigt" in e.wa.texts[-1] and not cockpit.working_on(e.app)


def test_one_cut_off_step_does_not_cost_the_whole_round(e):
    from stan.llm.client import LLMError

    def cut(messages):
        raise LLMError("strukturierte Ausgabe abgeschnitten")
    _job(e)
    e.app.llm.steps = [_sum(1), cut, dict(DONE)]
    Worker(e.app).jobs()
    assert e.app.ledger.list()[0].status == "done" and "Alles erledigt" in e.wa.texts[-1]
    last = [m["content"] for m in e.app.llm.calls[-1][1]]
    assert any("kam nicht an" in x for x in last) and any(x.startswith("Ergebnis von calc") for x in last)  # weiß noch, was davor war


def test_steps_that_are_too_long_never_block_an_order(e):
    """Der Auftrag hing nach 201 Schritten, weil derselbe zu lange Schritt immer wieder an derselben Stelle abriss."""
    from stan.llm.client import LLMBadOutput

    def cut(messages):
        raise LLMBadOutput("strukturierte Ausgabe abgeschnitten", '{"action": "create_file", "args": {"content": "Liste ' + "x" * 900 + " ENDE")
    tid = _job(e)
    w = Worker(e.app)
    e.app.llm.steps = [cut, cut, cut]
    w.jobs()
    assert e.app.ledger.get(tid).status == "ready" and e.app.ledger.get(tid).attempts == 0  # nächste Runde statt Fehlversuch
    a, b, c = e.app.llm.json_max_tokens[-3:]
    assert b > a == c
    seen = e.app.llm.calls[-1][1][-1]["content"]
    assert "create_file" in seen and "ENDE" in seen and "Nichts davon wurde ausgeführt" in seen
    e.app.llm.steps = [cut, dict(DONE)]
    w.jobs()
    assert "in kleinen Teilen" in e.app.llm.calls[-1][1][1]["content"]
    assert e.app.ledger.get(tid).status == "done" and "Alles erledigt" in e.wa.texts[-1]


def test_model_that_only_produces_too_long_steps_still_reports(e):
    from stan.llm.client import LLMBadOutput

    def cut(messages):
        raise LLMBadOutput("strukturierte Ausgabe abgeschnitten", "x" * 500)
    tid = _job(e)
    e.app.llm.steps = [cut] * 40
    for _ in range(6):
        Worker(e.app).jobs()
    assert e.app.ledger.get(tid).status == "blocked" and "nicht fertig geworden" in e.wa.texts[-1] and "Mach weiter" in e.wa.texts[-1]


def test_order_stuck_on_a_too_long_step_goes_on_after_a_restart(e):
    tid = _job(e)
    with e.app.db.tx() as c:
        c.execute("UPDATE tasks SET status='blocked', attempts=3, last_error='strukturierte Ausgabe abgeschnitten'")
    e.app.ledger.revive_busy()
    assert e.app.ledger.get(tid).status == "ready" and e.app.ledger.get(tid).attempts == 0


def test_go_on_restarts_an_order_that_stands_still(e):
    """„Mach weiter“ hing nur eine Notiz an einen Auftrag, an dem niemand mehr arbeitete."""
    from stan.agent import broker
    tid = _job(e)
    assert "Du arbeitest im Hintergrund" in broker.running_block(e.app, e.conv())
    with e.app.db.tx() as c:
        c.execute("UPDATE tasks SET status='blocked', attempts=3, last_error='abgeschnitten'")
    block = broker.running_block(e.app, e.conv())
    assert "Steht still" in block and "abgeschnitten" in block and "Du arbeitest" not in block
    nr = next(iter(e.app.ledger.unfinished()))
    e.app.llm.steps = [{"action": "keep_working", "args": {"auftrag": "Der Owner will, dass es weitergeht", "zu": nr}},
                       {"action": "answer", "text": "Läuft wieder.", "stand": "ausgefuehrt"}]
    e.app.agent.handle(e.conv(), "mach weiter")
    t = e.app.ledger.get(tid)
    assert t.status == "ready" and t.attempts == 0 and len(e.app.ledger.unfinished()) == 1  # derselbe Auftrag, kein zweiter


def test_full_notebook_that_cannot_be_condensed_does_not_stop_the_order(e):
    """Runde 15 fing nie an: Schon das Zusammenfassen der Notizen riss jedes Mal ab."""
    from stan.llm.client import LLMBadOutput

    def cut(messages):
        assert "verdichtest" in messages[0]["content"]
        raise LLMBadOutput("strukturierte Ausgabe abgeschnitten", "x")
    tid = _job(e)
    p = e.app.ledger.get(tid).payload
    p["notes"] = [f"[Runde {i}] Firma {i}: https://firma{i}.de/stelle " + "y" * 600 for i in range(14)]
    with e.app.db.tx() as c:
        c.execute("UPDATE tasks SET payload=? WHERE task_id=?", (json.dumps(p), tid))
    e.app.llm.steps = [cut, dict(DONE)]
    Worker(e.app).jobs()
    assert e.app.ledger.get(tid).status == "done"
    prompt = e.app.llm.calls[-1][1][1]["content"]
    assert "https://firma13.de/stelle" in prompt and "read_more L" in prompt


def test_asking_about_a_running_order_is_not_answered_with_nothing_done(e):
    _job(e)
    later = {"action": "answer", "text": "Läuft noch, ich melde mich.", "stand": "noch_offen"}
    e.app.llm.steps = [dict(later) for _ in range(4)]
    assert "Ausgeführt ist damit noch nichts" not in e.app.agent.handle(e.conv(), "Wie weit bist du?").text


def test_errors_spread_over_a_long_job_do_not_add_up(e):
    from stan.llm.client import LLMError

    def cut(messages):
        raise LLMError("kaputt")
    tid = _job(e)
    w = Worker(e.app)
    for i in range(4):
        e.app.llm.steps = [cut] * 4
        w.jobs()
        assert e.app.ledger.get(tid).status == "retry_wait"
        with e.app.db.tx() as c:
            c.execute("UPDATE tasks SET not_before=NULL")
        e.app.llm.steps = [_sum(i), dict(GO_ON)]
        w.jobs()
        assert e.app.ledger.get(tid).status == "ready" and e.app.ledger.get(tid).attempts == 0


def test_owner_hears_when_an_order_finally_fails(e):
    app = e.app
    app.ledger.add("job", {"goal": "Vergleiche Stromtarife", "notes": ["Tarif A kostet 30 Cent"]}, max_attempts=1)
    got = app.ledger.acquire("w")
    Worker(app).failed(*got, "Seite kaputt", 1)
    assert "Vergleiche Stromtarife" in e.wa.texts[0] and "Tarif A kostet 30 Cent" in e.wa.texts[0]


def test_unreadable_file_in_the_inbox_folder_is_reported(e):
    app = e.app
    app.layout.inbox.mkdir(parents=True, exist_ok=True)
    (app.layout.inbox / "film.xyz").write_bytes(bytes(range(256)) * 20)
    w = Worker(app)
    for _ in range(3):
        w.scan_inbox()
    assert len(e.wa.texts) == 1 and "film.xyz" in e.wa.texts[0]


# ---------------- Google ----------------
def _flaky(e, answers):
    """Vor die echte Antwort `answers` stellen (Statuscodes)."""
    inner, seen = e.net.handler, []

    def handler(req):
        if "/token" not in req.url.path and answers:
            seen.append(req.method)
            return httpx.Response(answers.pop(0), json={"error": {"message": "voll", "status": "x"}})
        return inner(req)
    e.app.http_transport = httpx.MockTransport(handler)
    e.app.google.RETRY_WAIT = 0
    return seen


def test_google_hiccups_are_ridden_out_but_writes_never_doubled(e):
    seen = _flaky(e, [503, 429])
    assert len(e.app.google.mail_list("in:inbox")) == 3 and len(seen) == 2
    _flaky(e, [500])
    from stan.connectors.google import GoogleError
    with pytest.raises(GoogleError):
        e.app.google._req("POST", "https://www.googleapis.com/calendar/v3/calendars/primary/events", json={"summary": "x"})
    assert not any(x["summary"] == "x" for x in e.g.events.values())


def test_every_new_mail_is_picked_up_even_after_a_long_break(e):
    for n in range(40):
        e.g.add_mail(f"n{n}", "a@b.example", f"Mail {n}", "Text")
    from stan.services.mailwatch import poll
    e.app.cfg.google.mail_watch = True
    assert poll(e.app) == 43 and poll(e.app) == 0


def test_all_visible_calendars_are_read_and_events_changed_where_they_are(e):
    e.g.calendars = [{"id": "uni", "summary": "Uni", "selected": True}, {"id": "aus", "summary": "Aus", "selected": False}]
    e.g.add_event("u1", "Vorlesung", e.fri.replace(hour=8))
    e.g.add_event("a1", "Unsichtbar", e.fri.replace(hour=9))
    e.g.events["u1"]["_cal"], e.g.events["a1"]["_cal"] = "uni", "aus"
    got = {x["title"]: x for x in e.app.google.events(e.fri.replace(hour=0), e.fri + timedelta(days=1))}
    assert got["Vorlesung"]["calendar"] == "Uni" and "Zahnarzt Dr. Meier" in got and "Unsichtbar" not in got
    e.net.log.clear()
    run_tool(TurnContext(e.app, e.conv(), "owner", "runtime", 3000, ordered=True), "calendar_delete", {"event": got["Vorlesung"]["handle"]})
    assert "u1" not in e.g.events and any("DELETE" in x and "/calendars/uni/" in x for x in e.net.log)


def test_a_series_is_changed_as_a_whole_only_when_asked(e):
    e.g.add_event("serie", "Training", e.fri.replace(hour=18))
    e.g.events["serie"]["recurrence"] = ["RRULE:FREQ=WEEKLY"]
    e.g.add_event("eins", "Training", e.fri.replace(hour=18))
    e.g.events["eins"]["recurringEventId"] = "serie"
    h = next(x["handle"] for x in e.app.google.events(e.fri.replace(hour=0), e.fri + timedelta(days=1)) if x["id"] == "eins")
    c = TurnContext(e.app, e.conv(), "owner", "runtime", 3000, ordered=True)
    run_tool(c, "calendar_change", {"event": h, "title": "Nur heute"})
    assert e.g.events["eins"]["summary"] == "Nur heute" and e.g.events["serie"]["summary"] == "Training"
    run_tool(c, "calendar_change", {"event": h, "title": "Immer", "serie": True})
    assert e.g.events["serie"]["summary"] == "Immer"


# ---------------- Suche ----------------
def test_german_compounds_and_endings_are_found(e):
    from stan.sandbox import add_document
    add_document(e.app, "Strom.md", "# Unterlagen\n\nDie Stromrechnung liegt dem Kündigungsschreiben bei.".encode())
    e.app.outbox.process()
    find = lambda q: [h.title for h in e.app.search("owner").search(q)]
    for q in ("Rechnungen", "Schreiben", "Kündigungen", "Kundigung"):
        assert any("Strom" in t for t in find(q)), q
    assert "Mietvertrag" in find("Verträge")[0]
    c = e.conv()
    e.app.sessions.add(c.conv_id, "user", "Mein Handyvertrag läuft im Mai aus")
    e.app.sessions.add(c.conv_id, "user", "Heute gibt es Nudeln")
    assert [x["text"] for x in e.app.sessions.search("owner", "Vertrag")] == ["Mein Handyvertrag läuft im Mai aus"]
    assert e.app.sessions.search("owner", "Verträge")


# ---------------- Rechner, Backup, Formate ----------------
def test_backup_covers_every_database_and_every_folder(e, monkeypatch):
    import sqlite3
    from stan.services import backup
    app = e.app
    app.sessions.add(e.conv().conv_id, "user", "wichtig")
    (app.layout.root / "neuer_ordner").mkdir()
    t = backup.snapshot_databases(app)
    assert sqlite3.connect(t / "sessions_sessions.sqlite").execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    assert (t / "operations.sqlite").exists() and (t / "tables_owner.sqlite").exists()
    repo = app.layout.root.parent / "borg"
    repo.mkdir()
    (repo / "config").write_text("x")
    (app.cfg.config_path.parent / "borg.pass").write_text("x")
    cmds = []
    monkeypatch.setattr(backup, "check_target", lambda app: repo)
    monkeypatch.setattr(backup, "borg_bin", lambda: "borg")
    monkeypatch.setattr(backup.subprocess, "run", lambda cmd, **k: cmds.append(cmd) or type("R", (), {"returncode": 0, "stderr": ""})())
    backup.run_backup(app)
    given = cmds[0][next(n for n, x in enumerate(cmds[0]) if str(x).startswith(f"{repo}::")) + 1:]
    assert {"sessions", "documents", "neuer_ordner", "backup/db-snapshots"} <= set(given) and not {"db", "tmp", "staging"} & set(given)


def test_briefing_names_a_full_disk_and_a_missing_backup(e, monkeypatch):
    from stan.services.briefing import build_briefing
    app = e.app
    monkeypatch.setattr(app.resources, "warnings", lambda: ["Platte knapp: 3 % frei"])
    app.cfg.backup.enabled, app.cfg.backup.repo = True, "/x"
    text = build_briefing(app)
    assert "Platte knapp" in text and "noch kein Backup" in text
    with app.db.tx() as c:
        c.execute("INSERT INTO meta(key, value) VALUES ('last_backup', ?)", (iso(utcnow() - timedelta(days=5)),))
    assert "vor 5 Tagen" in build_briefing(app)


def test_old_office_formats_are_converted(monkeypatch, read_here):
    from stan.documents import office
    from stan.documents.make import make
    from stan.documents.parsers import ParseError, parse
    asked = []

    def convert(data, ext):
        asked.append(ext)
        return make("xlsx" if ext == ".xls" else "docx", "| A | B |\n|---|---|\n| x | 12 |"), "xlsx" if ext == ".xls" else "docx"
    monkeypatch.setattr(office, "convert", convert)
    def ole(inside):
        return b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(600) + inside.encode("utf-16-le")
    assert parse(ole("Workbook"), "alt.xls").tables[0].rows == [["x", 12]] and parse(ole("WordDocument"), "Brief").segments and parse(b"{\\rtf1 x}", "ohne").segments
    assert asked == [".xls", ".doc", ".rtf"]
    monkeypatch.setattr(office, "convert", lambda *a: (_ for _ in ()).throw(OSError("LibreOffice ist nicht installiert")))
    with pytest.raises(ParseError, match="LibreOffice"):
        parse(ole("WordDocument"), "alt.doc")
    with pytest.raises(ParseError, match="beschädigt"):
        parse(ole(""), "kaputt.xls")


def test_long_voice_messages_count_as_the_owners_own_words(e):
    from stan.services import reflect
    text = "Ich möchte künftig immer zuerst das Ergebnis lesen. " * 30
    assert len(text) > reflect.OWN_CHARS
    assert reflect._limit({"meta": {"spoken": True}}) >= len(text) > reflect._limit({"meta": {}})


def test_approval_in_the_web_reaches_the_conversation_and_the_work_goes_on(e):
    from fastapi.testclient import TestClient
    from stan.web.auth import hash_password
    from stan.web.server import create_app
    e.app.cfg.web.password_hash = hash_password("pw")
    e.app.cfg.secrets["STAN_WEB_SECRET"] = "geheim" * 6
    c = TestClient(create_app(e.app), follow_redirects=False)
    c.post("/login", data={"password": "pw"})
    head = {"x-csrf": c.get("/api/session").json()["csrf"]}
    _two_drafts(e)
    ids = e.app.google.recent_handles("draft")
    for h, goes_on in zip(ids, (False, True)):
        e.app.llm.steps = [step("mail_send", draft=h), step("answer", text="Liegt bereit.")]
        e.say("Schick ab")
        a = e.app.approvals.pending()[0]
        if goes_on:
            e.app.approvals.resume_after(a.approval_id)
            e.app.llm.steps = [step("answer", text="Rest ist auch gemacht.")]
        assert c.post(f"/api/approvals/{a.approval_id}", json={"approve": True, "payload_sha256": a.payload_sha256}, headers=head).json()["status"] == "done"
        last = [m["content"] for m in e.app.sessions.history(e.conv().conv_id, 4)]
        assert any("Erledigt" in t for t in last)
    until(lambda: any("Rest ist auch gemacht." in t for t in e.wa.texts))
    assert len(e.g.sent) == 2


def test_a_list_goes_on_inside_the_entry_where_the_model_dropped_out(e):
    from stan.llm.client import LLMUnavailable
    app = e.app
    app.ledger.add("work_list", {"title": "Briefe", "items": ["Brief an A", "Brief an B"], "instruction": "Schreib ihn als Datei.", "skill": None, "done": []})

    def write(name):
        return step("create_file", filename=name, format="txt", content=f"Sehr geehrte Damen und Herren, das ist {name}")

    def gone(_):
        raise LLMUnavailable("weg")
    done = {"action": "report", "relevant": True, "text": "Brief liegt bei."}
    w = Worker(app)

    def rounds(n=12):
        for _ in range(n):
            got = app.ledger.acquire("t", kinds=["work_list"], lease_s=600)
            if not got:
                return
            w.run_task(*got)
    app.llm.steps = [write("Brief A"), gone]
    rounds()
    app.llm.steps = [done, write("Brief B"), done]
    with app.db.tx() as c:
        c.execute("UPDATE tasks SET not_before=NULL WHERE kind='work_list'")
    rounds()
    names = [m["title"] for m in app.documents.list("owner") if m["title"].startswith("Brief ")]
    assert sorted(names) == ["Brief A", "Brief B"] and "2 von 2 erledigt" in e.wa.texts[-1]
    assert [f[0] for f in e.wa.files] == ["Brief A.txt", "Brief B.txt"]  # auch die Datei von vor dem Ausfall kommt an
