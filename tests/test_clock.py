"""Was STAN nach der Uhr tut: Vermerk und Meldung gelten zusammen, auch wenn dazwischen der Strom ausfällt. Und was nach langer Pause oder ohne Netz anders ist."""

import json
import sqlite3
import time
from datetime import datetime, timedelta

import httpx
import pytest

from stan import wache
from stan.ops.stop import reconcile
from stan.ops.work import duty, first_time
from stan.services import briefing, mailwatch
from stan.sqlite import _disk
from stan.util import BERLIN, iso, utcnow
from test_ausfall import fast as fast
from test_durable import e as e, msg, step, until
from test_kairos import snapshot


class Gone(BaseException):
    """Strom weg."""


def crash(monkeypatch, obj, name):
    """Genau hier endet der Prozess."""
    def boom(*a, **k):
        raise Gone
    monkeypatch.setattr(obj, name, boom)


def offline(e):
    def away(req):
        raise httpx.ConnectError("Network is unreachable")
    e.app.http_transport = httpx.MockTransport(away)
    e.app.google.RETRY_WAIT = 0


# ---------------- ganz oder gar nicht ----------------
def _reminder(e):
    e.app.reminders.create("owner", "Müll rausbringen", utcnow() + timedelta(minutes=1))
    e.app.db.conn.execute("UPDATE reminders SET due_ts=?", (int(time.time()) - 60,))
    return e.app.reminders.deliver, "Müll rausbringen"


def _event(e):
    e.g.events.clear()
    e.g.add_event("e1", "Zahnarzt", datetime.now(BERLIN) + timedelta(minutes=30))
    return lambda: mailwatch.calendar_reminders(e.app), "Zahnarzt"


def _contract(e):
    e.app.contracts.add("Fitnessstudio")
    e.app.db.conn.execute("UPDATE contracts SET cent=2990, kuendigen_bis=?", (f"{datetime.now(BERLIN) + timedelta(days=6):%Y-%m-%d}",))
    return e.app.contracts.remind, "Fitnessstudio"


def _laptop(e):
    e.app.cfg.kairos.enabled = True
    e.app.kairos.store.put_snapshot(snapshot())
    return e.app.kairos.remind, "Oma Erna"


@pytest.mark.parametrize("make", [_reminder, _event, _contract, _laptop])
def test_a_crash_neither_swallows_nor_doubles_what_the_clock_wants_to_say(e, make):
    do, word = make(e)
    said = lambda: sum(word in t for t in e.wa.texts)
    with pytest.MonkeyPatch.context() as m, pytest.raises(Gone):  # vor dem Festschreiben: Es ist, als wäre nichts gewesen
        crash(m, e.app.journal, "report")
        do()
    e.app.journal.follow()
    assert said() == 0
    with pytest.MonkeyPatch.context() as m, pytest.raises(Gone):  # danach: Es geht beim nächsten Start hinaus
        crash(m, e.app.journal, "follow")
        do()
    assert said() == 0
    e.app.journal.follow()
    do()
    assert said() == 1


def test_a_mark_in_another_database_may_be_missing_without_saying_it_twice(e):
    do, word = _laptop(e)
    with pytest.MonkeyPatch.context() as m, pytest.raises(Gone):
        crash(m, e.app.kairos.store, "mark")
        do()
    do()
    assert sum(word in t for t in e.wa.texts) == 1 and all(word not in h["content"] for h in e.app.sessions.history(e.conv().conv_id))


def test_duty_inside_a_duty_belongs_to_the_outer_one(e):
    with pytest.raises(RuntimeError), duty(e.app):
        with duty(e.app):
            assert first_time(e.app, "x:1") and not first_time(e.app, "x:1")
            e.app.channels.notify_owner("Innen")
        raise RuntimeError
    e.app.journal.follow()
    assert not e.wa.texts and first_time(e.app, "x:1")


def test_the_note_about_a_rescue_stays_until_it_is_told(tmp_path, monkeypatch):
    (tmp_path / "gut").mkdir()
    note = tmp_path / "gut" / "meldung.txt"
    note.write_text("SyntaxError")
    monkeypatch.setattr(wache, "_installed", lambda: (tmp_path, tmp_path))
    said = []

    def dies(why, when):
        raise Gone
    with pytest.raises(Gone):
        wache.report(dies)
    assert note.exists()
    wache.report(lambda why, when: said.append(why))
    wache.report(lambda why, when: said.append(why))
    assert said == ["SyntaxError"] and not note.exists()


# ---------------- Gespräch bei voller Platte ----------------
@pytest.mark.parametrize("error", [sqlite3.OperationalError("database or disk is full"), OSError(28, "No space left on device")])
def test_a_full_disk_delays_the_answer_instead_of_becoming_one(e, monkeypatch, error):
    op, bad = e.app.executor.ops["active.add"], iter([True, True])
    real = op.run

    def write(*a, **k):
        if next(bad, False):
            with _disk():
                raise error
        return real(*a, **k)
    monkeypatch.setattr(op, "run", write)
    e.app.llm.steps = [step("add_task", section="Aufgaben", text="Reifen wechseln")] * 3 + [step("answer", text="Steht drin.")]
    e.app.channels.submit(msg("Merk dir: Reifen wechseln"), None)
    until(lambda: not e.app.channels.post.left() and not e.app.channels.post.waiting())
    assert e.wa.texts == ["Steht drin."] and [t for _, t in e.app.memory.open_items()].count("Reifen wechseln") == 1


# ---------------- nach langer Pause ----------------
def test_mails_of_a_long_weekend_are_not_missed(e):
    e.g.messages.clear()
    mailwatch.poll(e.app)
    e.g.add_mail("alt", "Kim Muster <kim@example.org>", "Frage", "Kommst du?")
    e.g.messages["alt"]["internalDate"] = str(int((time.time() - 4 * 86400) * 1000))
    e.app.db.conn.execute("UPDATE meta SET value=? WHERE key='abgerufen:mail'", (iso(utcnow() - timedelta(days=5)),))
    assert mailwatch.poll(e.app) == 1
    assert mailwatch.poll(e.app) == 0 and mailwatch.reach(e.app, "mail", "in:inbox newer_than:2d") == ("in:inbox newer_than:2d", 1)


def test_a_late_reminder_says_when_it_was_meant(e):
    for text, minutes in (("Eins", 3), ("Zwei", 25), ("Drei", 4000)):
        e.app.reminders.create("owner", text, utcnow() + timedelta(minutes=1))
        e.app.db.conn.execute("UPDATE reminders SET due_ts=? WHERE text=?", (int(time.time()) - 60 * minutes, text))
    e.app.reminders.deliver()
    got = {t.split()[1]: t for t in e.wa.texts}
    assert got["Eins"] == "Erinnerung: Eins" and got["Zwei"].endswith("(verspätet um 25 Min.)") and "(war für " in got["Drei"] and "4000" not in got["Drei"]


def _tick(e):
    e.app.db.conn.execute("DELETE FROM meta WHERE key='tick:aufsicht'")
    e.app.selfcheck.tick()


def test_being_switched_off_is_not_a_failing_connector(e):
    sc = e.app.selfcheck
    for _ in range(6):
        sc.connector("mail_poll", RuntimeError("kaputt"))
    d = sc._get("abruf:mail_poll")
    sc._set("abruf:mail_poll", {**d, "seit": time.time() - 97 * 3600, "zuletzt": time.time() - 96 * 3600})
    _tick(e)
    assert not e.wa.texts
    sc.connector("mail_poll", RuntimeError("kaputt"))
    assert sc._get("abruf:mail_poll")["n"] == 1


# ---------------- ohne Netz ----------------
def test_an_unreachable_google_is_one_plain_sentence_and_no_error_report(e, monkeypatch):
    offline(e)
    sc = e.app.selfcheck
    for name, fn in (("mail_poll", lambda: mailwatch.poll(e.app)), ("sent_poll", e.app.applications.poll_sent), ("cal_reminder", lambda: mailwatch.calendar_reminders(e.app))):
        with pytest.raises(Exception) as x:
            fn()
        for _ in range(6):
            sc.connector(name, x.value)
        sc._set(f"abruf:{name}", {**sc._get(f"abruf:{name}"), "seit": time.time() - 5 * 3600})
    e.wa.connected = lambda: False  # das ganze Internet ist weg: Eine Nachricht darüber käme erst an, wenn es vorbei ist
    _tick(e)
    assert not e.wa.texts
    e.wa.connected = lambda: True
    _tick(e)
    _tick(e)
    assert len(e.wa.texts) == 1 and e.wa.texts[0].startswith("Google ist seit 5 Stunden nicht erreichbar") and not e.wa.files


def test_events_known_beforehand_are_announced_without_google(e):
    e.g.events.clear()
    soon = datetime.now(BERLIN) + timedelta(hours=3)
    e.g.add_event("e1", "Zahnarzt", soon)
    assert mailwatch.calendar_reminders(e.app) == 0
    offline(e)
    ahead = json.loads(e.app.db.one("SELECT value FROM meta WHERE key='kalender:voraus'")["value"])
    ahead[0]["start"] = (datetime.now(BERLIN) + timedelta(minutes=40)).isoformat()  # zweieinhalb Stunden später
    e.app.db.conn.execute("UPDATE meta SET value=? WHERE key='kalender:voraus'", (json.dumps(ahead),))
    for _ in range(2):
        with pytest.raises(Exception, match="nicht erreichbar"):  # der Abruf gilt trotzdem als misslungen
            mailwatch.calendar_reminders(e.app)
    assert sum("Zahnarzt" in t for t in e.wa.texts) == 1


# ---------------- Briefing ----------------
def test_the_briefing_names_the_day_and_drops_what_is_over(e, monkeypatch):
    class Clock(datetime):
        at = datetime(2027, 3, 3, 7, 0, tzinfo=BERLIN)

        @classmethod
        def now(cls, tz=None):
            return cls.at
    monkeypatch.setattr(briefing, "datetime", Clock)
    ev = lambda title, a, b, all_day=False, place="": {"title": title, "start": a, "end": b, "all_day": all_day, "location": place}
    monkeypatch.setattr(e.app.google, "today_and_tomorrow", lambda: [
        ev("Nachtzug", "2027-03-02T23:00:00+01:00", "2027-03-03T08:15:00+01:00"), ev("Feier", "2027-03-03T00:05:00+01:00", "2027-03-03T01:05:00+01:00"),
        ev("Messe", "2027-03-03T00:00:00+01:00", "2027-03-05T00:00:00+01:00", True), ev("Zahnarzt", "2027-03-04T09:00:00+01:00", "2027-03-04T10:00:00+01:00", place="Kiel")])
    first = briefing.build_briefing(e.app)
    assert "Heute im Kalender\n• bis 08:15 Nachtzug\n• ganztägig Messe\n" in first and "Morgen im Kalender\n• ganztägig Messe\n• 09:00–10:00 Zahnarzt, Kiel" in first and "Feier" not in first
    monkeypatch.setattr(e.app.google, "today_and_tomorrow", lambda: [ev("Zahnarzt", "2027-03-04T09:00:00+01:00", "2027-03-04T10:00:00+01:00")])
    a = briefing.write_briefing(e.app)[1]
    Clock.at += timedelta(days=1)
    b = briefing.write_briefing(e.app)[1]
    assert a and b  # derselbe Termin, gestern „morgen“, heute „heute“


def test_ordered_runs_and_their_tick_belong_together(e):
    """Eine einmal bestellte Aufgabe wird abgehakt und angefangen in einem Zug."""
    c = e.app.checks
    c.create({"title": "Abends", "instruction": "Sieh nach.", "kind": "once", "date": f"{datetime.now(BERLIN) + timedelta(days=1):%Y-%m-%d}", "time": "18:00"}, e.conv().conv_id)
    e.app.db.conn.execute("UPDATE checks SET next_ts=?", (int(time.time()) - 60,))
    with pytest.MonkeyPatch.context() as m, pytest.raises(Gone):
        crash(m, e.app.ledger, "add")
        c.enqueue_due()
    assert e.app.db.one("SELECT status FROM checks")["status"] == "active"
    assert c.enqueue_due() == 1 and c.enqueue_due() == 0
    assert e.app.db.one("SELECT status FROM checks")["status"] == "done" and [t.kind for t in e.app.ledger.unfinished().values()].count("job") == 1


@pytest.mark.parametrize("arrived", [False, True])
def test_an_event_cut_off_while_being_entered_is_there_exactly_once(e, arrived):
    """Strom weg genau beim Eintragen: Der neue Anlauf darf es weder für erledigt halten noch doppelt eintragen."""
    e.g.events.clear()
    args, since, real = {"title": "Zahnarzt", "date": f"{e.fri:%Y-%m-%d}", "start": "09:00"}, time.time() - 1, e.app.http_transport

    def dies(req):
        if req.method == "POST" and "calendar" in str(req.url):
            if arrived:
                e.net.handler(req)
            raise Gone
        return e.net.handler(req)
    e.app.http_transport = httpx.MockTransport(dies)
    with pytest.raises(Gone):
        e.app.executor.run("calendar.create", args, role="owner", task_id="turn1")
    e.app.http_transport = real
    reconcile(e.app)
    note = e.app.channels._interrupted("owner", since)
    assert "noch nicht erledigt: calendar.create" in note and "nicht wiederholen: " not in note
    last = e.app.db.one("SELECT MAX(rowid) n FROM executions")["n"]
    assert e.app.executor.again("calendar.create", args, turn="turn1", since=last, role="owner").ok
    assert [x["summary"] for x in e.g.events.values()] == ["Zahnarzt"]
