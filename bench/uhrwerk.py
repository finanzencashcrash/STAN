"""Alles, was STAN nach der Uhr tut, mit Stromausfall an jeder Stelle: Kommt jede Meldung trotzdem genau einmal?

    python bench/uhrwerk.py [--tree andere/fassung] [--nur termin,vertrag] [--jede 3] [--json datei] [--zeigen]

Erinnerungen, Terminhinweise, Fristen, Lerneinheiten, bestellte Aufträge, der Eingangsordner, Neustart- und Update-Meldungen: Jede Pflicht läuft einmal ungestört, dabei zählt der Prüfstand
alle Stellen, an denen etwas gespeichert oder verschickt wird. Dann endet der Prozess für jede dieser Stelle einmal genau dort, STAN startet neu, die Uhr läuft weiter. Gut ist es nur, wenn
danach dieselben Meldungen dastehen wie ungestört, jede genau einmal, auch im Gesprächsverlauf, und dieselben Aufträge eingereiht sind.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import uhr  # noqa: E402  zuerst: stellt die Uhr

import copy  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

import absturz as A  # noqa: E402  verdrahtet Datenbank, Dateien und Google

args, B = A.args, A.B
from stan import evaluate, sandbox  # noqa: E402
from stan.services.worker import Worker  # noqa: E402

A.logging.disable(A.logging.CRITICAL)
threading.excepthook = lambda a: None
TZ = ZoneInfo("Europe/Berlin")
START = datetime(2027, 3, 3, 18, 5, tzinfo=TZ)  # ein Mittwochabend


def _now():
    return datetime.now(TZ).replace(second=0, microsecond=0)


def _meta(e, key, value):
    with e.app.db.tx() as c:
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, value if isinstance(value, str) else json.dumps(value)))


# ---------------- Die Pflichten: jede stellt her, was gleich fällig ist ----------------
def erinnerung(e):
    e.app.reminders.create("owner", "Müll rausbringen", _now() - timedelta(minutes=1))
    e.app.reminders.create("owner", "Reifen prüfen", _now() - timedelta(minutes=2))


def erinnerung_wiederholt(e):
    e.app.reminders.create("owner", "Blumen gießen", _now() + timedelta(minutes=1), "weekly")
    e.app.db.conn.execute("UPDATE reminders SET due_ts=?", (int(time.time()) - 60,))


def erinnerung_person(e):
    A._person(e)
    e.app.reminders.create("person_mia_beispiel", "Tabletten", _now() - timedelta(minutes=1))


def termin(e):
    e.g.add_event("t1", "Zahnarzt", _now() + timedelta(minutes=40))
    e.g.add_event("t2", "Gruppentreffen", _now() + timedelta(minutes=50))


def bewerbung(e):
    e.app.applications.add("Nordwind GmbH", "Werkstudent", "beworben")
    e.app.applications.add("Ahorn AG", "Trainee", "beworben")
    e.app.db.conn.execute("UPDATE applications SET seit='2027-01-20'")


def vertrag(e):
    for name in ("Fitnessstudio", "Zeitung"):
        e.app.contracts.add(name)
    e.app.db.conn.execute("UPDATE contracts SET cent=2990, kuendigen_bis=?", (f"{_now() + timedelta(days=6):%Y-%m-%d}",))


def lernkarten(e):
    e.app.cfg.learning.enabled = e.app.cfg.learning.daily_reminder = True
    e.app.learning.stats("owner")
    e.app.db.conn.execute("INSERT INTO cards(card_id, scope, document_id, deck, question, answer, locator, generator, created_at, due) VALUES ('c1','owner','D1','Miete','Was ist Skonto?','Ein Nachlass','S. 1','hand','2027-01-01T08:00:00Z','2027-01-02')")


def pruefaufgabe(e):
    e.app.checks.create({"title": "Zugpreise", "instruction": "Such die Zugpreise nach Kiel heraus.", "kind": "daily", "time": "18:00"}, e.conv().conv_id)
    e.app.db.conn.execute("UPDATE checks SET next_ts=?", (int(time.time()) - 60,))


def einmal_bestellt(e):
    pruefaufgabe(e)
    e.app.db.conn.execute("UPDATE checks SET schedule=?", (json.dumps({"kind": "once", "time": "18:00", "date": "2027-03-03"}),))


def google_abgelaufen(e):
    e.expired = True


def eingangsordner(e):
    (e.app.layout.inbox / "Mietvertrag.txt").write_text("Der Mietvertrag beginnt am 1. April 2027. Die Kaution beträgt 900 Euro.")
    (e.app.layout.inbox / "Kaputt.pdf").write_bytes(b"%PDF-1.4 kaputt")


def neue_mails(e):
    e.g.add_mail("n1", "Frau Petersen <petersen@wohnbau.example>", "Schlüssel", "Der Schlüssel liegt bereit.")
    e.g.add_mail("n2", "Dr. Keller <keller@uni.example>", "Klausur", "Raum 12.")


def laptop(e):
    e.app.cfg.kairos.enabled = e.app.cfg.kairos.reminders = True
    e.app.kairos.store.put_snapshot({"version": 1, "generatedAt": f"{_now():%Y-%m-%dT%H:%M:%SZ}", "today": {"contracts": [{"id": "c1", "title": "Fitnessstudio", "daysToDeadline": 7}], "people": [{"id": "p1", "kind": "birthday", "name": "Oma", "inDays": 1}]},
                                     "tasks": [{"id": "a1", "kind": "waiting", "title": "Angebot", "remindOn": "2027-03-01", "waitingOn": "Firma Kühl"}]})


def neustart(e):
    _meta(e, "neustart:läuft", {"pid": 1, "ts": time.time()})


def update(e):
    e.app.layout.implementation.mkdir(parents=True, exist_ok=True)
    (e.app.layout.implementation / "update.log").write_text("alles gut\nENDE:0\n")
    _meta(e, "update:läuft", {"von": "abc", "neu": ["Etwas Neues"], "ts": time.time() - 60})


def update_misslungen(e):
    update(e)
    (e.app.layout.implementation / "update.log").write_text("kaputt\nENDE:1\n")


def platte(e):
    e.full = True


def lerneinheit(e):
    e.app.cfg.learning.enabled = True
    text = "Kapitel 1 Skonto\n\n" + " ".join(["Skonto ist ein Nachlass auf den Rechnungsbetrag, wenn der Kunde innerhalb einer kurzen Frist zahlt."] * 6)
    c = e.app.courses.create("owner", "Rechnungen", sandbox.add_document(e.app, "Buch.txt", text.encode()))
    unit = e.app.db.one("SELECT id FROM course_units WHERE course_id=? ORDER BY nr", (c["id"],))["id"]
    e.app.db.conn.execute("UPDATE course_units SET status='bereit', explanation='Skonto heißt: schnell zahlen, weniger zahlen.' WHERE id=?", (unit,))
    e.app.courses.set_rhythm(an=True, tage=list(range(7)), von="08:00", bis="22:00")


DUTIES = {f.__name__: f for f in (erinnerung, erinnerung_wiederholt, erinnerung_person, termin, bewerbung, vertrag, lernkarten, lerneinheit, pruefaufgabe, einmal_bestellt, google_abgelaufen, eingangsordner,
                                  neue_mails, laptop, neustart, update, update_misslungen, platte)}


# ---------------- Ablauf ----------------
class World(A.World):
    def __init__(self, name, base: Path):
        uhr.set_to(START)
        self.name, self.base = name, base
        e = evaluate.Env(base / "vorlage", llm=A.FakeLLM())
        A._home(e, base / "vorlage")
        self._world(e)
        e.g.events.clear()
        self.flags = {}
        e.expired = e.full = False
        e.app.sessions.add(e.conv().conv_id, "user", "Moin")
        DUTIES[name](e)
        # andere tägliche Pflichten sind an diesem Tag schon erledigt, außer der geprüften
        for m in list(e.g.messages):
            if not m.startswith("n"):
                e.app.ledger.add("mail_triage", {"mail": m}, dedupe_key=f"mail:{m}", status="done")
        c = e.app.cfg
        self.flags = {"learning": copy.copy(c.learning), "kairos": copy.copy(c.kairos), "expired": e.expired, "full": e.full}
        self.google = copy.deepcopy({k: v for k, v in e.g.__dict__.items()})
        self.close(e)

    def start(self, folder: Path, google: dict, wa=None):
        e = self.open(folder, google, wa)
        app = e.app
        app.cfg.learning, app.cfg.kairos, app.cfg.whatsapp.daily_briefing = self.flags["learning"], self.flags["kairos"], False
        app.warm_done = True
        if self.flags["expired"]:
            app.google.expired = True
        if self.flags["full"]:
            real = app.resources.snapshot
            app.resources.snapshot = lambda *a, **k: {**real(*a, **k), "disk_free_pct": 1}
        app.selfcheck.report = lambda *a, **k: ("bericht.txt", b"Bericht", "text/plain")  # enthält Uhrzeiten
        return e, Worker(app)

    def trial(self, n: int, at: int) -> str:
        uhr.set_to(START)
        folder = self.copy(n)
        try:
            e, w = self.start(folder, copy.deepcopy(self.google))
            B.at, B.n, B.dead, B.places, B.on = at, 0, False, [], True
            dead = False
            try:
                for _ in range(2):  # der Eingangsordner nimmt eine Datei erst, wenn sie sich nicht mehr ändert
                    w.timers()
                    uhr.advance(5)
            except A.Gone:
                dead = True
            finally:
                B.on = B.dead = False
            place = B.places[-1] if B.places else "?"
            places = list(B.places)
            if dead:
                google, wa = dict(e.g.__dict__), e.wa
                self.close(e)
                e, w = self.start(folder, google, wa)
                getattr(w, "resume", w.app.ledger.release_all)()
            for _ in range(8):  # eine gute Stunde danach
                uhr.advance(360)
                w.timers()
                w.app.journal.follow() if hasattr(w.app, "journal") else None
            got = self.result(e)
            self.close(e)
            if not at:
                self.want, self.places = got, places
                return "" if got["meldungen"] or got["aufträge"] or got["dokumente"] else "ungestört passiert nichts"
            if not dead or got == self.want:
                return ""
            k = next(k for k in got if got[k] != self.want[k])
            return f"{place}: {k}: {json.dumps(self.want[k], ensure_ascii=False)[:260]} -> {json.dumps(got[k], ensure_ascii=False)[:260]}"
        except Exception as exc:
            if not at:
                raise
            return f"{type(exc).__name__}: {str(exc)[:200]}"
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    @staticmethod
    def close(e):
        A.World.close(e)
        for db in (e.app.sessions, e.app.channels.post):
            try:
                db.conn.close()
            except Exception:
                pass

    @staticmethod
    def result(e) -> dict:
        say = lambda t: A.STAMP.sub("~", re.sub(r"In \d+ Min|\(verspätet um \d+ Min\.\)|\(von .*? ging eben nicht raus\)\n|mit Stand \w+", "", t)).strip()
        talk = e.app.sessions.get_or_create("whatsapp", e.wa.owner_target(), "owner", "owner")
        return {"meldungen": sorted(say(t) for t in e.wa.texts), "verlauf": sorted(say(h["content"]) for h in e.app.sessions.history(talk.conv_id)), "dateien": sorted(n for n, _ in e.wa.files), "aufträge": sorted((r["kind"], json.dumps(json.loads(r["payload"]).get("mail", ""))) for r in e.app.db.query("SELECT kind, payload FROM tasks WHERE kind NOT IN ('ahead','learn','briefing')")),
                "dokumente": sorted(d["title"] for d in e.app.documents.list("owner")), "erinnerungen": sorted((r["text"], r["status"]) for r in e.app.db.query("SELECT text, status FROM reminders"))}


def main() -> None:
    out, t0 = {}, uhr.real_time()
    for name in [n for n in DUTIES if not args.nur or n in args.nur.split(",")]:
        base = Path(tempfile.mkdtemp(prefix="uhrwerk"))
        try:
            w = World(name, base)
            odd = w.trial(0, 0)
            if odd:
                raise RuntimeError(odd)
            bad = [x for at in range(1, len(w.places) + 1, args.jede) if (x := w.trial(at, at))]
            out[name] = {"stellen": len(range(0, len(w.places), args.jede)), "ausfälle": len(bad), "gründe": bad}
        except Exception as exc:
            out[name] = {"stellen": 0, "ausfälle": 0, "prüfstand": f"{type(exc).__name__}: {str(exc)[:300]}"}
        finally:
            shutil.rmtree(base, ignore_errors=True)
        x = out[name]
        if args.zeigen and not x.get("prüfstand"):
            print("    ungestört:", json.dumps(w.want, ensure_ascii=False)[:700])
        print(f"{name:24s} {x['stellen']:3d} Stellen {x['ausfälle']:3d} Ausfälle  {x.get('prüfstand', '')}", flush=True)
        if args.zeigen:
            for g in x.get("gründe", []):
                print("    ", g, flush=True)
    n, bad = sum(x["stellen"] for x in out.values()), sum(x["ausfälle"] for x in out.values())
    print(f"\nzusammen: {len(out)} Pflichten, {n} Abstürze, {bad} Ausfälle = {100 * bad / max(1, n):.1f} %  ({uhr.real_time() - t0:.0f} s)")
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
