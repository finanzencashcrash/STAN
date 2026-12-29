"""Jede Hintergrundarbeit unter jeder Störung: Kommt am Ende dasselbe heraus wie ungestört?

    python bench/hintergrund.py [--tree andere/fassung] [--teil 0/4] [--nur job,course] [--stoerung absturz,modell_weg] [--jede 3] [--json datei] [--zeigen]

Alle Arten von Hintergrundarbeit laufen einmal ungestört, und der Prüfstand zählt dabei alle Stellen, an denen etwas passiert: jede Änderung in einer Datenbank, jede geschriebene Datei, jede
Anfrage ans Modell, jeder Zugriff aufs Netz, jede Sendung. Dann läuft jede Arbeit für jede Stelle und jede Störung noch einmal: Prozess weg, Platte voll, Modell kurz weg, lange weg, mit Fehler
oder mit Müll als Antwort, Netz weg. Danach vergeht Zeit, STAN startet neu, wo der Prozess weg war, und niemand hilft nach. Gut ist es nur, wenn die Arbeit fertig wird und alles so aussieht
wie im ungestörten Lauf: jede Datei, jeder Eintrag, jede Meldung genau einmal. Echt ist alles auf STANs Seite, gespielt sind Modell, WhatsApp und Google.
"""

from __future__ import annotations

import copy
import errno
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import strom  # noqa: E402
import absturz as A  # noqa: E402  verdrahtet Datenbank, Dateien und Google mit strom.B und lädt die gewünschte Fassung

A.ap.add_argument("--stoerung", default="")
args = A.ap.parse_args()

import httpx  # noqa: E402

from spielmodell import actions, attach, fill  # noqa: E402
from stan import evaluate, sandbox  # noqa: E402
from stan.app import App  # noqa: E402
from stan.config import load_config  # noqa: E402
from stan.services.worker import Worker  # noqa: E402

FAULTS = ["absturz", "platte_voll", "modell_weg", "modell_lange_weg", "modell_fehler", "modell_muell", "netz_weg", "netz_lange_weg"]
GARBAGE = ["", '{"action": "ans', "Klar, mache ich!", "{}", "null", "[]", "Das ist das. " * 200, '{"a": 1}']
_mono, _off = time.monotonic, [0.0]
time.monotonic = lambda: _mono() + _off[0]
_clock = time.time
time.time = lambda: _clock() + _off[0]
time.sleep = lambda s: _off.__setitem__(0, _off[0] + s)  # Warten kostet hier keine Zeit


class Place(strom.Bomb):
    """Wie im Absturz-Prüfstand, nur mit Störungen, die der Prozess überlebt."""
    fault, until, kind = "", 0.0, 0

    def tick(self, where):
        if self.on and self.fault == "platte_voll":
            kind = "netz" if "Google" in where or "WhatsApp" in where else "modell" if "Modell" in where else "platte"
            if kind != "platte" or not where.startswith("vor"):
                return
            self.n += 1
            self.places.append(where)
            if self.n == self.at:
                raise (sqlite3.OperationalError("database or disk is full") if re.search(r"Festschreiben|INSERT|UPDATE|DELETE|REPLACE", where) else OSError(errno.ENOSPC, "No space left on device"))
            return
        if self.fault in ("", "absturz"):
            super().tick(where)

    def call(self, what: str) -> bool:
        """Eine Anfrage nach draußen (modell oder netz). True = genau hier schlägt die Störung zu."""
        if not self.on or not self.fault.startswith(what):
            return False
        self.n += 1
        self.places.append(what)
        return self.at > 0 and (self.n == self.at or self.fault == "modell_muell" and self.n == self.at + 1 and self.kind % 2 == 1)  # Müll kommt auch mal zweimal


B = A.B = strom.B = Place()
A.logging.disable(A.logging.CRITICAL)
threading.excepthook = lambda a: None


# ---------------- Das Modell: weiß nur, was in der Anfrage steht, und antwortet darauf immer gleich ----------------
ORDER = ("Fass mir den Umzug zusammen und leg alles an, was dafür nötig ist. Übergabe ist am Dienstag, 5. Januar 2027, um 10 Uhr mit Frau Petersen im Ahornweg 12. "
         "Die Kaution beträgt 1.240 Euro, die Miete 620,00 €, der Transporter kostet 89,50 €.")
TEXT = ("Die Übergabe ist am Dienstag, 5. Januar 2027, um 10 Uhr mit Frau Petersen. Die Kaution beträgt 1.240 Euro.\n\n"
        "Der Transporter kostet 89,50 €. Bitte lies bei der Übergabe alle Zähler ab.")
STEPS = [("create_file", {"filename": "Umzugsplan", "format": "md", "content": f"# Umzugsplan\n\n{TEXT}"}, "Umzugsplan"),
         ("set_reminder", {"text": "Zähler ablesen", "date": "2027-01-05", "time": "09:00"}, "Zähler ablesen"),
         ("remember", {"text": "Die Übergabe macht Frau Petersen"}, "Die Übergabe macht Frau Petersen"),
         ("mail_draft", {"to": "petersen@wohnbau.example", "subject": "Übergabe am Dienstag", "body": f"Guten Tag Frau Petersen,\n\n{TEXT}\n\nViele Grüße\nTimo Beispiel"}, "Übergabe am Dienstag"),
         ("calendar_add", {"title": "Wohnungsübergabe", "date": "2027-01-05", "start": "10:00"}, "Wohnungsübergabe")]
JOURNAL = (Path(sys.modules["stan"].__file__).parent / "ops" / "journal.py").exists()  # der alte Stand hat noch keins
BAD = re.compile(r'"fehler"|nicht ausgeführt|unklar|fehlgeschlagen')


def todo(messages: list[dict], can: dict) -> tuple | None:
    """Der nächste Schritt, der nach allem, was in der Anfrage steht, noch fehlt."""
    for name, a, mark in STEPS:
        if name not in can:
            continue
        done = False
        for i, m in enumerate(messages):
            if mark in m["content"] and ("(erledigt" in m["content"] or m["role"] == "assistant" or name in m["content"]):
                after = messages[i + 1]["content"][:400] if m["role"] == "assistant" and i + 1 < len(messages) else ""
                done = done or not BAD.search(after)
        if not done:
            return name, a
    return None


def model(props, schema, messages, body):
    can, said = actions(schema), "\n".join(m["content"] for m in messages if isinstance(m["content"], str))
    if "maengel" in props:
        return {"maengel": []}
    if "aenderungen" in props and "inhalt" not in props:
        return {"aenderungen": []}
    if "voran" in props:
        return {"voran": True, "grund": "", "anderer_weg": ""}
    if "erfuellt" in props:
        return {"fehlt": [], "erfuellt": True}
    if "lehren" in props:
        return {"lehren": [{"lage": "Eine Webseite antwortet nicht", "besser": "Gleich die zweite Fundstelle nehmen statt dieselbe Seite noch dreimal zu laden", "beleg": "fetch_url museum.example: nicht erreichbar"}]}
    if "pruefpunkte" in props:
        return {"ziel": "Ein Brief je Eintrag", "art": "datei", "unterlagen": [], "vorgehen": "", "pruefpunkte": [], "format": "md", "gestaltung": "", "entwurf": False, "anhaenge": []}
    if "inhalt" in props:
        if "dokument" in props:  # nach einer Unterbrechung liegt die Datei schon da, und sie stimmt
            return {"fehlt": "", "befund": "", "dokument": props["dokument"]["enum"][0], "aenderungen": [], "inhalt": "", "name": ""}
        who = re.findall(r"Firma (\w+)", said)[-1]
        return {"fehlt": "", "befund": "", "inhalt": f"# Brief an Firma {who}\n\n{TEXT}", "name": f"Brief {who}"}
    if "antwort_noetig" in props:
        return {"kategorie": "persönlich", "wichtig": True, "antwort_noetig": True, "zusammenfassung": "Fragt nach dem Umzug.", "frist": "2027-01-04", "termin_titel": "", "termin_datum": "", "termin_start": "", "termin_ende": "", "termin_ort": ""}
    if "karten" in props:
        spot = (props["karten"]["items"]["properties"].get("fundstelle") or {"enum": [""]})["enum"][0]
        unit = (re.findall(r"Einheit: (.+)", said) or ["die Übergabe"])[-1]
        cards = [{"frage": f"Was gilt laut {spot} für {unit}, Punkt {n}?", "antwort": a, **({"fundstelle": spot} if spot else {}), **({"art": "wissen"} if "art" in props["karten"]["items"]["properties"] else {})}
                 for n, a in enumerate(("Frau Petersen kommt.", "Die Zähler werden abgelesen."), 1)]
        return {"karten": cards} if "erklaerung" not in props else {"worum": "Es geht um die Übergabe.", "erklaerung": TEXT, "beispiel": "", "merken": ["Zähler ablesen"], "karten": cards}
    if "einheiten" in props:
        return {"einheiten": ["Grundlagen der Übergabe", "Zähler richtig ablesen", "Kaution zurückholen"]}
    if "proposed_terms" in props:
        return {"title": "Umzug", "domain": props["domain"]["enum"][0], "summary": "Übergabe mit Frau Petersen.", "sections": {k: "nicht enthalten" for k in props["sections"]["properties"]}, "proposed_terms": ["wohnungsuebergabe"]}
    if "buchungen" in props:
        rows = re.findall(r"(\d\d)\.(\d\d)\.(\d{4})\W+(Netflix|Meyer|Stadtwerke)\W+(-?[\d.,]+)", said.split("<auszug>")[-1])
        return {"buchungen": [{"datum": f"{y}-{m}-{d}", "betrag": b, "wer": w, "zweck": "", "kategorie": "sonstiges" if "sonstiges" in props["buchungen"]["items"]["properties"]["kategorie"]["enum"] else props["buchungen"]["items"]["properties"]["kategorie"]["enum"][0], "rhythmus": "monatlich"} for d, m, y, w, b in rows],
                "stand_anfang": "", "stand_ende": ""}
    if "beleg" in props and "stand" in props:
        return {"art": "neu", "nr": 0, "firma": "Nordwind GmbH", "stelle": "Werkstudent Controlling", "stand": props["stand"]["enum"][0] if "gespräch" not in props["stand"]["enum"] else "gespräch", "beleg": "wir laden Sie herzlich zum Vorstellungsgespräch ein"}
    if props and all(re.fullmatch(r"n\d+", k) for k in props):
        return {k: {"bleibt": "fakt", "eintraege": [{"beleg": "ich esse keine Nüsse", "text": "Isst keine Nüsse, wegen einer Allergie", "ersetzt": "0"}]} if "keine Nüsse" in said and k == "n1" else {"bleibt": "nichts", "eintraege": []} for k in props}
    if "nutzen" in props:
        got = fill(schema)
        return got | {"nutzen": "gross", "geklaert_durch": "", "stuecke": {k: {**v, "zitate": [1, 2]} for k, v in got["stuecke"].items()}}
    if "queries" in props:
        return {"queries": ["Schifffahrtsmuseum Kiel Öffnungszeiten"]}
    if "ergebnis" in props:
        return {"fehlt": "", "ergebnis": TEXT, "vermerk": ""}
    if "report" in can:
        p = can["report"]["properties"]
        if "belege" in p:
            return {"action": "report", "relevant": True, "text": "Der Zahnarzt und das Treffen mit der Statistikgruppe liegen in derselben Woche, plan den Weg ein.",
                    "belege": [{"zitat": z, **({"quelle": "Kalender"} if "quelle" in p["belege"]["items"]["properties"] else {})} for z in ("Zahnarzt Dr. Meier", "Gruppentreffen Statistik")]}
        step = todo(messages, can) if "Umzugsplan" in said else None
        return {"action": step[0], "args": step[1]} if step else {**fill(can["report"]), "action": "report", "relevant": True, "text": "Der Zug kostet morgen 39 Euro." if "Zugpreise" in said else TEXT}
    if "fertig" in can:
        step = todo(messages, can)
        return {"action": step[0], "args": step[1]} if step else {"action": "fertig", "text": f"Alles angelegt.\n\n{TEXT}", "offen": []}
    if "answer" in can:
        stand = can["answer"]["properties"].get("stand", {}).get("enum", ["auskunft"])
        return {"action": "answer", "text": TEXT, "stand": "auskunft" if "auskunft" in stand else stand[0]}
    if not schema:
        return f"Guten Tag Frau Petersen,\n\n{TEXT}\n\nViele Grüße\nTimo" if "Frau Petersen <" in said or "<mail>" in said else TEXT
    return None


# ---------------- Die 19 Arten ----------------
def _doc(e, name="Umzugsbuch.txt"):
    e.app.cfg.learning.enabled = True
    para = " ".join(["Die Übergabe der Wohnung macht Frau Petersen, die Zähler werden vor Ort gemeinsam abgelesen und im Protokoll festgehalten."] * 3)
    return sandbox.add_document(e.app, name, f"Kapitel 1 Übergabe\n\n{para}\n\nKapitel 2 Zähler\n\n{para}".encode())


def _mail(e, mid, frm, subject, body):
    e.g.add_mail(mid, frm, subject, body)
    return next(m["handle"] for m in e.app.google.mail_list("in:inbox", 20) if subject in m["subject"])


def compile_document(e):
    e.app.ledger.add("compile_document", {"document_id": _doc(e)})


def make_cards(e):
    e.app.ledger.add("make_cards", {"document_id": _doc(e), "max_cards": 4, "conv_id": None})


def course(e):
    e.app.courses.create("owner", "Umzug", _doc(e))


def course_free(e):
    e.app.cfg.learning.enabled = True
    e.app.courses.create("owner", "Umzug ohne Buch", None, goal="Übergabe ohne Ärger")


def statement(e):
    lines = [f"{d:02d}.{m:02d}.2026;{w};{b}" for m in (9, 10, 11) for d, w, b in ((2, "Netflix", "-13,99"), (3, "Meyer", "-612,50"), (15, "Stadtwerke", "-85,00"))]
    e.app.ledger.add("statement", {"document_id": sandbox.add_document(e.app, "umsatz.csv", ("Datum;Empfänger;Betrag\n" + "\n".join(lines) + "\n").encode())}, priority=5)


def mail_triage(e):
    e.app.cfg.google.auto_drafts = True
    e.app.ledger.add("mail_triage", {"mail": _mail(e, "m9", "Frau Petersen <petersen@wohnbau.example>", "Umzug", f"Guten Tag,\n\nwie ist der Stand? {ORDER}")}, priority=4)


def application_mail(e):
    e.app.ledger.add("application_mail", {"mail": _mail(e, "m8", "Nordwind GmbH <jobs@nordwind.example>", "Ihre Bewerbung", "Guten Tag, wir laden Sie herzlich zum Vorstellungsgespräch ein. Nordwind GmbH, Werkstudent Controlling")})


def job(e):
    from stan.services import job as J
    J.start(e.app, ORDER, e.conv(), words=ORDER)


def work_list(e):
    from stan.services import worklist
    items = ["Brief an Firma Ahorn", "Brief an Firma Birke", "Brief an Firma Linde", "Brief an Firma Ulme"]
    p = {"title": "Briefe", "items": items, "instruction": "Schreib je Eintrag einen Brief zur Übergabe als Datei"}
    e.app.ledger.add("work_list", worklist.new(*p.values(), words=ORDER) if hasattr(worklist, "new") else {**p, "skill": None, "done": [], "conv_id": None}, priority=4)


def check_run(e):
    c = e.app.checks.create({"title": "Zugpreise", "instruction": "Such die Zugpreise nach Kiel heraus.", "kind": "once", "date": "2027-06-01", "time": "18:00"}, e.conv().conv_id)
    e.app.ledger.add("check_run", {"check_id": c["id"], "manual": True}, priority=4, max_attempts=1)


def skill_run(e):
    e.app.skills.save({"name": "umzug", "title": "Umzug zusammenfassen", "goal": "Zusammenfassung", "input": "Angaben", "trigger": ["umzug"], "documents": [],
                       "steps": [{"title": "Entwurf", "instruction": "Fass die Angaben zusammen.", "uses": ["eingabe"]}, {"title": "Prüfen", "instruction": "Lies es noch einmal.", "uses": ["schritt1"]},
                                 {"title": "Datei", "tool": "create_file", "uses": ["schritt2"], "bind": {"content": "schritt2", "filename": "=Umzug", "format": "=md"}},
                                 {"title": "Erinnern", "tool": "set_reminder", "uses": [], "bind": {"text": "=Zähler ablesen", "date": "=2027-01-05", "time": "=09:00"}},
                                 {"title": "Mail", "tool": "mail_draft", "uses": ["schritt2"], "bind": {"to": "=petersen@wohnbau.example", "subject": "=Übergabe", "body": "schritt2"}}]})
    e.app.ledger.add("skill_run", {"name": "umzug", "input": ORDER, "documents": [], "conv_id": e.conv().conv_id}, priority=4)


def person_order(e):
    A._person(e)
    e.app.ledger.add("person_order", {"text": "Fasse deine Unterlagen zusammen."}, scope="person_mia_beispiel", priority=4)


def research(e):
    e.app.ledger.add("research", {"topic": "Schifffahrtsmuseum Kiel Öffnungszeiten"})


def learn(e):
    for who, text in (("user", "Denk dran, ich esse keine Nüsse, sonst muss ich ins Krankenhaus."), ("assistant", "Verstanden.")):
        e.app.sessions.add(e.conv().conv_id, who, text)
    e.app.ledger.add("learn", {}, priority=7)


def lessons(e):
    e.app.ledger.add("lessons", {"goal": ORDER, "schritte": ["fetch_url museum.example: nicht erreichbar"] * 3 + ["web_search: 4 Treffer"] * 6}, priority=8, max_attempts=2)


def ahead(e):
    e.app.ledger.add("ahead", {}, priority=7, max_attempts=1)


def weekly_plan(e):
    e.app.ledger.add("weekly_plan", {}, priority=6)


def briefing(e):
    e.app.cfg.whatsapp.daily_briefing = True
    e.app.ledger.add("briefing", {}, priority=6)


def reflection(e):
    e.app.ledger.add("reflection", {}, priority=8)


def backup(e):
    e.app.ledger.add("backup", {"melden": True}, priority=3)


KINDS = {f.__name__: f for f in (compile_document, make_cards, course, course_free, statement, mail_triage, application_mail, job, work_list, check_run, skill_run, person_order, research, learn, lessons, ahead,
                                 weekly_plan, briefing, reflection, backup)}


# ---------------- Ablauf ----------------
def wire(e, folder: Path) -> None:
    """Die Außenwelt anschließen: Modell, Netz, Backupplatte."""
    app = e.app
    app.cfg.learning.enabled = app.cfg.google.auto_drafts = app.cfg.whatsapp.daily_briefing = True
    app.warm_done = True
    app.resources.admit_heavy = lambda *a, **k: (True, "")
    app.resources.background_paused = lambda: False
    played = attach(app, model)

    def llm(req):
        if B.fault in ("modell_weg", "modell_lange_weg") and time.monotonic() < B.until:
            raise httpx.ConnectError("Connection refused")
        if req.url.path == "/v1/chat/completions" and B.on:
            B.tick("vor Modell")
            if B.call("modell"):
                if B.fault == "modell_muell":
                    return played.said(GARBAGE[B.kind % len(GARBAGE)], json.loads(req.content))
                if B.fault == "modell_fehler":
                    return httpx.Response(500, text="internal error")
                B.until = time.monotonic() + (60 if B.fault == "modell_weg" else 3 * 3600)
                raise httpx.ConnectError("Connection refused")
        return played(req)
    app.llm._http = app.llm._bg_http = httpx.Client(base_url="http://llm", transport=httpx.MockTransport(llm))
    app.llm.last = app.llm.last or "schon einmal geantwortet"

    def net(req):
        if B.on and B.fault.startswith("netz") and time.monotonic() < B.until:
            raise httpx.ConnectError("Network is unreachable")
        if B.call("netz"):
            B.until = time.monotonic() + (600 if B.fault == "netz_weg" else 3 * 3600)
            raise httpx.ConnectError("Network is unreachable")
        return e.net.handler(req)
    app.http_transport = httpx.MockTransport(net)
    app.offline = lambda: B.fault.startswith("netz") and time.monotonic() < B.until
    from stan.services import backup as K
    repo = folder / "platte"
    repo.mkdir(exist_ok=True)
    (repo / "config").touch()
    borg = folder / "borg"
    borg.write_text("#!/bin/sh\nfor a; do case \"$a\" in *::*) n=\"${a##*::}\";; esac; done\ncase \"$1\" in create) [ -e \"%s/$n\" ] && echo \"Archive $n already exists\" >&2 && exit 2; : > \"%s/$n\";; list|info) ls \"%s\";; esac\nexit 0\n" % (repo, repo, repo))
    borg.chmod(0o755)
    (folder / "cfg" / "borg.pass").write_text("geheim")
    (folder / "cfg" / "borg.pass").chmod(0o600)
    app.cfg.backup.enabled, app.cfg.backup.repo = True, str(repo)
    K.check_target, K.borg_bin = lambda a: repo, lambda: str(borg)


def start(folder: Path, net, wa):
    """STAN startet auf diesen Daten."""
    e = evaluate.Env.__new__(evaluate.Env)
    e.app, e.net, e.wa, e.g = App(load_config(folder / "cfg" / "stan.yaml")), net, wa, net.google
    e.app.web._check_url = lambda url: url
    e.app.channels.register("whatsapp", wa)
    A._home(e, folder)
    wire(e, folder)
    return e


def quiet(e, on: bool, fn):
    B.on = on
    try:
        fn()
    except Exception:  # der Dienst fängt das ab und macht beim nächsten Durchlauf weiter
        pass
    finally:
        B.on = False


def later(e, hours: float) -> None:
    """So viel Zeit vergeht."""
    _off[0] += hours * 3600
    with e.app.db.raw if hasattr(e.app.db, "raw") else e.app.db.conn as c:
        c.execute("UPDATE tasks SET not_before=NULL, updated_at=? WHERE status IN ('retry_wait','blocked')", ("2026-12-28T00:00:00Z",))
    e.app.channels.post.conn.execute("UPDATE ausgang SET naechster=0")


def live(e, rounds=120) -> bool:
    """Der Dienst läuft, bis nichts mehr zu tun ist."""
    w, calm = Worker(e.app), 0
    e.app.ledger.release_all()
    quiet(e, False, e.app.channels.resume)
    for n in range(rounds):
        before = e.app.db.one("SELECT COALESCE(SUM(last),0) n FROM fencing")["n"]
        quiet(e, True, w.jobs)
        quiet(e, True, lambda: e.app.channels.flush(force=True))
        left = e.app.db.query("SELECT status, max_attempts FROM tasks WHERE status NOT IN ('done','cancelled')") or JOURNAL and e.app.db.query("SELECT 1 FROM journal WHERE art IN ('danach','bericht')")
        if not left and not e.app.channels.post.waiting():
            return True
        if e.app.db.one("SELECT COALESCE(SUM(last),0) n FROM fencing")["n"] == before:
            calm += 1
            later(e, 0.1 if calm < 4 else 2)
            if calm > 14:
                return False
    return False


class World:
    def __init__(self, name: str, base: Path):
        self.name, self.base = name, base
        e = evaluate.Env(base / "vorlage")
        A._home(e, base / "vorlage")
        e.wa = A.WhatsApp()
        e.app.channels.register("whatsapp", e.wa)
        wire(e, base / "vorlage")
        e.app.db.conn.execute("UPDATE tasks SET status='cancelled', dedupe_key=NULL")
        KINDS[name](e)
        e.wa.texts.clear(), e.wa.files.clear()
        self.net, self.wa = e.net, e.wa
        A.World.close(e)
        e.app.sessions.conn.close()

    def run(self, n: int, fault: str, at: int, kind: int = 0):
        """Ein Lauf mit einer Störung an der at-ten Stelle. Gibt das Ergebnis zurück oder den Grund, warum es keins gibt."""
        folder = self.base / f"lauf{n}"
        shutil.copytree(self.base / "vorlage", folder)
        cfg = folder / "cfg" / "stan.yaml"
        cfg.write_text(cfg.read_text().replace(str(self.base / "vorlage"), str(folder)))
        net, wa = copy.deepcopy(self.net), copy.deepcopy(self.wa)
        B.fault, B.at, B.n, B.dead, B.places, B.until, B.kind = fault, at, 0, False, [], 0.0, kind
        try:
            for _ in range(4):
                e = start(folder, net, wa)
                try:
                    done = live(e)
                    break
                except A.Gone:
                    B.dead, B.fault = False, ""
                    A.World.close(e)
            return e, done
        except BaseException as exc:
            if isinstance(exc, KeyboardInterrupt):
                raise
            return None, f"{type(exc).__name__}: {str(exc)[:200]}"


def seen(e) -> dict:
    out = A.everything(e)
    code = lambda x: re.sub(r"'ok \w+'", "'ok ~'", x)  # noqa: E731  Freigabecodes sind Zufall
    out["gespräch"] = [(r["role"], code(r["content"])) for r in e.app.sessions.tail("owner", "owner", 50)]
    out["whatsapp"] = [code(x) for x in out["whatsapp"] if not x.startswith("Zwischenstand zu")]  # nach langem Warten sagt STAN, wie weit es ist
    out["backups"] = len(list((e.home.parent / "platte").iterdir()))
    out["bewerbungen"] = [tuple(r) for r in e.app.db.query("SELECT firma, stelle, stand FROM applications")] if e.app.db.one("SELECT 1 FROM sqlite_master WHERE name='applications'") else []
    out["buchungen"] = [tuple(r) for r in e.app.db.query("SELECT datum, cent, wer FROM bookings")] if e.app.db.one("SELECT 1 FROM sqlite_master WHERE name='bookings'") else []
    out["freigaben"] = sorted(tuple(r) for r in e.app.db.query("SELECT operation, decision FROM approvals"))
    out["lektionen"] = [tuple(r) for r in e.app.db.query("SELECT title, status, explanation FROM course_units")]
    out["karten"] = [tuple(r) for r in e.app.db.query("SELECT deck, question, answer FROM cards")]
    out["gemerkt"] = sorted(f["text"] for f in e.app.memory.facts())
    out["wissen"] = sorted(p.name for p in e.app.layout.root.rglob("know_*") if p.is_file())
    for t, rows in list(out.items()):  # laufende Nummern dürfen Lücken haben
        if isinstance(rows, list) and rows and all(isinstance(r, tuple) and len(r) > 2 and isinstance(r[0], int) for r in rows):
            out[t] = [r[2 if r[0] == r[1] else 1:] for r in rows]
    return out


def main() -> None:
    part, of = map(int, args.teil.split("/"))
    names = [n for n in KINDS if not args.nur or n in args.nur.split(",")]
    faults = [f for f in FAULTS if not args.stoerung or f in args.stoerung.split(",")]
    out, t0 = [], time.time()
    for name, fault in [(n, f) for n in names for f in faults][part::of]:
        base = Path(tempfile.mkdtemp(prefix="hintergrund"))
        row = {"art": name, "stoerung": fault, "stellen": 0, "gründe": []}
        try:
            w = World(name, base)
            e, done = w.run(0, fault, 0)
            if done is not True:
                raise RuntimeError(f"schon ungestört nicht fertig: {done} {[tuple(r) for r in e.app.db.query('SELECT kind, status, last_error FROM tasks')] if e else ''}")
            want, places = seen(e), list(B.places)
            if args.zeigen and len(faults) == 1:
                print({k: v for k, v in want.items() if v and k in ("whatsapp", "whatsapp_dateien", "gespräch", "aufträge", "bewerbungen", "lektionen", "karten", "gemerkt", "wissen", "backups", "entwürfe", "buchungen", "reminders", "termine")})
            A.World.close(e)
            spots = [(at, k) for at in range(1, len(places) + 1, args.jede) for k in (range(len(GARBAGE)) if fault == "modell_muell" else [0])]
            row["stellen"] = len(spots)
            for at, kind in spots:
                e, done = w.run(at, fault, at, kind)
                try:
                    where = f"{places[at - 1]} ({at}{f', Müll {kind}' if fault == 'modell_muell' else ''})"
                    if e is None:
                        row["gründe"].append(f"{where}: {done}")
                    elif not done:
                        row["gründe"].append(f"{where}: nicht fertig: {[tuple(r) for r in e.app.db.query('SELECT kind, status, last_error FROM tasks WHERE status NOT IN (?,?)', ('done', 'cancelled'))]}"[:400])
                    elif odd := A.compare(want, seen(e)):
                        row["gründe"].append(f"{where}: anders: {odd[0][:500]}")
                finally:
                    if e:
                        A.World.close(e)
                    shutil.rmtree(base / f"lauf{at}", ignore_errors=True)
        except Exception as exc:
            row["prüfstand"] = f"{type(exc).__name__}: {str(exc)[:400]}"
            if args.zeigen:
                import traceback
                traceback.print_exc()
        finally:
            shutil.rmtree(base, ignore_errors=True)
        out.append(row)
        print(f"{name:18s} {fault:18s} {row['stellen']:4d} Stellen {len(row['gründe']):4d} Ausfälle  {row.get('prüfstand', '')}", flush=True)
        if args.zeigen:
            for g in row["gründe"][:12]:
                print("    ", g, flush=True)
    n, bad = sum(r["stellen"] for r in out), sum(len(r["gründe"]) for r in out)
    print(f"\nzusammen: {n} Störungen, {bad} Ausfälle = {100 * bad / max(1, n):.1f} %  ({time.time() - t0:.0f} s)")
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
