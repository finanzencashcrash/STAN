"""Monate Alltag im Zeitraffer: Wird STAN mit der Zeit unzuverlässig, langsam oder voll?

    python bench/dauer.py [--tage 60] [--start 2027-03-01] [--saat 1] [--tree andere/fassung] [--json datei] [--zeigen]

Ein Owner schreibt jeden Tag, bekommt Mails, hat Termine, verschiebt und löscht welche, stellt Erinnerungen und legt Dokumente ab. Der PC stürzt alle paar Tage mitten in einem Schreibvorgang ab, ist nachts manchmal
und einmal mehrere Tage aus, Internet und Modell fallen stundenweise aus, die Uhr wird auf Sommerzeit gestellt. Der Prüfstand führt daneben Buch, was genau einmal kommen muss: jede Antwort, jede
Erinnerung zur richtigen Zeit, jeder Terminhinweis, jede wichtige Mail, das Briefing, der Wochenplan, jede Prüfaufgabe. Am Ende vergleicht er. Dazu je Woche: Zeit für eine Nachricht, Größe der
Anfrage ans Modell, Speicher, offene Dateien, Fäden und Datenbanken. Echt ist alles auf STANs Seite, gespielt sind Modell, WhatsApp und Google.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import uhr  # noqa: E402  zuerst: stellt die Uhr

import argparse  # noqa: E402
import collections  # noqa: E402
import importlib.util  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import statistics  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--tage", type=int, default=60)
ap.add_argument("--start", default="2027-03-01")
ap.add_argument("--saat", type=int, default=1)
ap.add_argument("--schritt", type=int, default=10, help="Minuten je Schritt")
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--json")
ap.add_argument("--ruhig", action="store_true", help="ohne Abstürze und Neustarts: zeigt, was ein einzelner Prozess über die Zeit ansammelt")
ap.add_argument("--zeigen", action="store_true")
args = ap.parse_args()
sys.path[:0] = [args.tree]

import httpx  # noqa: E402

from spielmodell import actions, attach, fill  # noqa: E402
import stan  # noqa: E402
from stan import sqlite as connections  # noqa: E402

# Google und WhatsApp sind für jede geprüfte Fassung dieselbe Nachbildung, sonst mäße der Vergleich die Nachbildung mit
spec = importlib.util.spec_from_file_location("stan.sandbox", HERE.parent / "stan" / "sandbox.py")
sandbox = sys.modules["stan.sandbox"] = stan.sandbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sandbox)
from stan.app import App  # noqa: E402
from stan.channels.base import Inbound  # noqa: E402
from stan.config import load_config  # noqa: E402
from stan.services.worker import Worker  # noqa: E402
from strom import B, Gone, wire  # noqa: E402

wire(connections, sandbox)

TZ, ME = ZoneInfo("Europe/Berlin"), "491700000001"
ASK = re.compile(r"\b(erinner|termin|merke|aufgabe|blick|suche|frage)-(\d+)(?:-(\d+))?\b")
FAILED = re.compile(r'Genau das hast du schon|"fehler"|nicht ausgeführt|unklar|fehlgeschlagen|nicht erreichbar')
TOOL = {"erinner": "set_reminder", "termin": "calendar_add", "merke": "remember", "aufgabe": "add_task", "blick": "calendar_list", "suche": "search"}


def now() -> datetime:
    return datetime.now(TZ)


def local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, TZ)


# ---------------- Das Modell ----------------
def model(props, schema, messages, body):
    can, said = actions(schema), "\n".join(m["content"] for m in messages if isinstance(m["content"], str))
    if "maengel" in props:
        return {"maengel": []}
    if "antwort_noetig" in props:
        n = re.findall(r"wichtig-(\d+)", messages[-1]["content"])
        return {"kategorie": "persönlich" if n else "info", "wichtig": bool(n), "antwort_noetig": False, "zusammenfassung": f"Wichtig ist Vorgang {n[0]}." if n else "Nichts weiter.",
                **{k: "" for k in ("frist", "termin_titel", "termin_datum", "termin_start", "termin_ende", "termin_ort")}}
    if props and all(re.fullmatch(r"n\d+", k) for k in props):
        return {k: {"bleibt": "nichts", "eintraege": []} for k in props}
    if "report" in can:
        return {**fill(can["report"]), "action": "report", "relevant": "Tageszahl" in said, "text": f"Prüfung vom {now():%d.%m.%Y %H:%M}: alles in Ordnung." if "Tageszahl" in said else ""}
    if "answer" in can:
        start = max((i for i, m in enumerate(messages) if m["role"] == "user" and "\nNachricht: " in m["content"]), default=len(messages) - 1)
        asked = ASK.findall(messages[start]["content"].split("\nNachricht: ")[-1] + "\n".join(m["content"] for m in messages[start + 1:] if m["content"].startswith("[Gerade eben")))
        before = messages[start]["content"].split("nicht wiederholen: ")[1].split("\n")[0] if "nicht wiederholen: " in messages[start]["content"] else ""
        done = {n for a, b in zip(messages[start + 1:], messages[start + 2:]) if a["role"] == "assistant" for n in re.findall(r"nr(\d+)\b", a["content"]) if not FAILED.search(b["content"][:600])}
        tried = collections.Counter(n for m in messages[start + 1:] if m["role"] == "assistant" for n in re.findall(r"nr(\d+)\b", m["content"]))
        gone = [n for kind, n, _ in asked if kind != "frage" and n not in done and f"nr{n}" not in before and tried[n] > 1]  # zweimal probiert, es geht nicht: Das sagt er auch
        for kind, n, more in asked:
            if kind == "frage" or n in done or n in gone or f"nr{n}" in before:
                continue
            word, t = f"nr{n}", local(int(more or 0))
            a = {"erinner": {"text": f"Denk an {word}", "date": f"{t:%Y-%m-%d}", "time": f"{t:%H:%M}"}, "termin": {"title": f"Treffen {word}", "date": f"{t:%Y-%m-%d}", "start": f"{t:%H:%M}"}, "merke": {"text": f"Vorgang {word} gehört zu Ordner {int(n) % 7}"},
                 "aufgabe": {"section": "Aufgaben", "text": f"Erledigen {word}"}, "blick": {"query": word}, "suche": {"query": f"Vorgang {word}"}}[kind]
            return {"action": TOOL[kind], "args": a}
        stand = can["answer"]["properties"].get("stand", {}).get("enum", ["auskunft"])
        return {"action": "answer", "text": " ".join([f"R{n}!" for _, n, _ in asked] + [f"Ging gerade nicht: V{n}." for n in gone]) or "Ja.", "stand": "auskunft" if "auskunft" in stand else stand[0]}
    if not schema:
        start = max((i for i, m in enumerate(messages) if m["role"] == "user" and "\nNachricht: " in m["content"]), default=len(messages) - 1)
        asked = ASK.findall("\n".join(m["content"] for m in messages[start:] if m["role"] == "user"))
        bad = [n for a, b in zip(messages[start + 1:], messages[start + 2:]) if a["role"] == "assistant" and FAILED.search(b["content"][:600]) for n in re.findall(r"nr(\d+)\b", a["content"])]
        return " ".join([f"R{n}!" for n in dict.fromkeys(n for _, n, _ in asked)] + [f"Ging gerade nicht: V{n}." for n in dict.fromkeys(bad)]) or "In Ordnung."
    return None


class Phone:
    keyed = True

    def __init__(self):
        self.got, self.keys = [], set()

    def send_text(self, to, text, key=None):
        B.tick("vor WhatsApp")
        if key is None or key not in self.keys:
            self.keys.add(key)
            self.got.append((time.time(), text))
        B.tick("nach WhatsApp")

    def send_media(self, to, name, data, mime, caption="", key=None):
        self.send_text(to, f"[Datei {name}]", key)

    def replier(self, to):
        return lambda text: self.send_text(to, text)

    def owner_target(self):
        return ME

    def status(self):
        return "open"

    def connected(self):
        return True


class Notes(logging.Handler):
    """Was STAN ins Protokoll schreibt, wenn etwas nicht stimmt."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.seen = collections.Counter()

    def emit(self, r):
        text = re.sub(r"\d+", "#", r.getMessage())[:110]
        self.seen[f"{r.levelname} {r.name}: {text}" + (f" ({type(r.exc_info[1]).__name__}: {str(r.exc_info[1])[:80]})" if r.exc_info and r.exc_info[1] else "")] += 1


class Life:
    def __init__(self, folder: Path):
        self.rng, self.folder, self.phone, self.net = random.Random(args.saat), folder, Phone(), sandbox.FakeNet()
        self.g = self.net.google
        self.g.messages.clear(), self.g.events.clear()
        self.nr, self.crashes, self.offline, self.dumb = 0, 0, 0.0, 0.0
        self.held: list[Inbound] = []  # was der WhatsApp-Helfer noch auf seiner Platte hat (sidecar/whatsapp/lib.mjs, Relay)
        self.again: set[str] = set()  # was er nach einem Absturz noch einmal gebracht hat
        self.log = Notes()
        logging.getLogger().addHandler(self.log)
        logging.getLogger("httpx").setLevel(logging.ERROR)
        self.want: dict[str, dict] = {}  # Nummer -> was dazu kommen muss
        self.on: list[list[float]] = []  # wann STAN lief
        cfg = folder / "cfg"
        cfg.mkdir(parents=True)
        (cfg / "stan.yaml").write_text(f"root: {folder / 'root'}\nowner_name: Timo Beispiel\nwhatsapp: {{enabled: true, owner_numbers: ['{ME}'], debounce_s: 0, progress_after_s: 0, daily_briefing: true, weekly_plan: true}}\n"
                                       "google: {enabled: true}\nvision: {enabled: false}\n", encoding="utf-8")
        (cfg / "google_client.json").write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
        (cfg / "google_token.json").write_text(json.dumps({"refresh_token": "r", "access_token": "a", "expires_at": 0}))
        self.app = None
        self.boot()
        c = self.app.checks
        conv = self.app.sessions.get_or_create("whatsapp", ME, "owner", "owner").conv_id
        for title, more in (("Tageszahl täglich", {"kind": "daily", "time": "18:20"}), ("Tageszahl nachts", {"kind": "daily", "time": "02:30"}), ("Tageszahl montags", {"kind": "weekly", "tage": ["Mo"], "time": "08:40"})):
            c.create({"title": title, "instruction": f"{title}: Nenne die Tageszahl.", "notify": "always", **more}, conv)
        self.app.reminders.create("owner", "Tabletten nehmen", now().replace(hour=2, minute=30, second=0) + timedelta(days=1), "daily")

    # ---------------- der PC ----------------
    def boot(self) -> None:
        self.app = app = App(load_config(self.folder / "cfg" / "stan.yaml"))

        def web(req):
            if time.time() < self.offline:
                raise httpx.ConnectError("Network is unreachable")
            return self.net.handler(req)
        app.http_transport = httpx.MockTransport(web)
        app.cfg.llm.persist_slots = False
        self.played = attach(app, model)
        inner = app.llm._http

        def llm(req):
            if time.time() < self.dumb:
                raise httpx.ConnectError("Connection refused")
            return self.played(req)
        app.llm._http = app.llm._bg_http = httpx.Client(base_url="http://llm", transport=httpx.MockTransport(llm))
        inner.close()
        app.channels.register("whatsapp", self.phone)
        app.warm_done = True
        app.resources.admit_heavy = lambda *a, **k: (True, "")
        app.resources.background_paused = lambda: False
        self.worker = Worker(app)
        getattr(self.worker, "resume", app.ledger.release_all)()
        app.channels.resume()
        self.on.append([time.time(), 0.0])

    def cut(self) -> None:
        """Strom weg."""
        end = uhr.real_mono() + 5
        while B.dead and self.app.channels._busy and uhr.real_mono() < end:  # wer noch läuft, merkt es beim nächsten Schreiben
            uhr.real_sleep(0.002)
        B.on = B.dead = False
        self.on[-1][1] = time.time()
        for db in [self.app.db, self.app.sessions, self.app.channels.post, *self.app.__dict__.get("_search", {}).values()]:
            try:
                db.conn.close()
            except Exception:
                pass
        self.app = None

    def was_on(self, a: float, b: float, least: float = 0) -> float | None:
        """Der erste Augenblick zwischen a und b, in dem STAN lief (mindestens so viele Sekunden am Stück)."""
        for x, y in self.on:
            if min(y or time.time(), b) - max(a, x) > least:
                return max(a, x)
        return None

    def settle(self) -> None:
        ch, end = self.app.channels, uhr.real_mono() + 20
        while uhr.real_mono() < end:
            if B.dead:
                raise Gone
            if not ch._busy and all(q.empty() for q in ch._queues.values()) and not ch.post.left():
                return
            uhr.real_sleep(0.002)
        raise RuntimeError("Gespräch hängt")

    def live(self, do) -> None:
        try:
            do()
        except Gone:
            self.crashes += 1
            self.cut()
            uhr.advance(60)
            self.boot()
            self.again |= {m.message_id[1:] for m in self.held}
            self.hand_over()
            self.settle()

    def hand_over(self) -> None:
        """Der Helfer bringt eine Nachricht so oft, bis STAN sie angenommen hat. Kommt sie dadurch doppelt an, erkennt STAN sie an ihrer Kennung."""
        while self.held:
            self.app.channels.submit(self.held[0], self.phone.replier(ME))
            self.held.pop(0)

    def work(self) -> None:
        self.worker.timers()
        for _ in range(4):
            self.worker.jobs()

    # ---------------- der Alltag ----------------
    def write(self) -> None:
        r, self.nr = self.rng, self.nr + 1
        kind = r.choices(["erinner", "termin", "merke", "aufgabe", "blick", "suche", "frage"], [5, 3, 1, 1, 2, 2, 3])[0]
        at = (now() + timedelta(minutes=r.choice([15, 40, 120, 600, 1500, 4000, 9000]))).replace(second=0, microsecond=0)
        text = f"{kind}-{self.nr}" + (f"-{int(at.timestamp())}" if kind in ("erinner", "termin") else "")
        self.want[str(self.nr)] = {"art": kind, "gefragt": time.time(), "um": at.timestamp()}
        t0 = uhr.real_mono()
        self.held.append(Inbound("whatsapp", ME, text, message_id=f"m{self.nr}", reply_to=ME))
        self.hand_over()
        self.settle()
        self.speed.append(1000 * (uhr.real_mono() - t0))
        self.size.append(max((sum(len(m["content"]) for m in b["messages"]) for p, b in self.played.asked[-6:] if b["messages"]), default=0) // 3)
        del self.played.asked[:-6]  # sonst misst der Speicher den Prüfstand mit

    def mail(self) -> None:
        r, self.nr = self.rng, self.nr + 1
        kind = r.choices(["werbung", "egal", "wichtig"], [6, 2, 2])[0]
        self.g.add_mail(f"x{self.nr}", f"Person{self.nr} Muster <p{self.nr}@firma{self.nr % 40}.example>", f"{kind}-{self.nr}", f"Guten Tag, es geht um {kind}-{self.nr}.", bulk=kind == "werbung")
        if kind != "werbung":
            self.want[str(self.nr)] = {"art": f"mail_{kind}", "um": time.time()}

    def event(self) -> None:
        r, self.nr = self.rng, self.nr + 1
        at = (now() + timedelta(minutes=r.choice([90, 700, 3000, 8000]))).replace(second=0, microsecond=0)
        self.g.add_event(f"e{self.nr}", f"Verabredung nr{self.nr}", at)
        self.want[str(self.nr)] = {"art": "kalender", "um": at.timestamp(), "seit": time.time()}

    def change(self) -> None:
        """Der Owner verschiebt oder löscht selbst etwas im Kalender."""
        far = [n for n, w in self.want.items() if w["art"] == "kalender" and w["um"] > time.time() + 7200 and f"e{n}" in self.g.events]
        if not far:
            return
        n = self.rng.choice(far)
        if self.rng.random() < 0.5:
            del self.g.events[f"e{n}"]
            self.want[n]["art"] = "gelöscht"
        else:
            at = local(self.want[n]["um"]) + timedelta(days=1, hours=1)
            self.g.add_event(f"e{n}", f"Verabredung nr{n}", at)
            self.want[n].update(um=at.timestamp(), seit=time.time())

    def run(self) -> dict:
        r, end = self.rng, now() + timedelta(days=args.tage)
        self.speed, self.size, self.weeks = [], [], []
        self.ticks: list[float] = []
        away = now() + timedelta(days=args.tage // 2)  # ein paar Tage verreist
        week = now() + timedelta(days=7)
        while now() < end:
            t = now()
            if t >= away and not args.ruhig:
                away = end + timedelta(days=9)
                self.cut()
                for _ in range(4 * 24 * 60 // args.schritt):
                    uhr.advance(60 * args.schritt)
                    if r.random() < 0.05:
                        self.mail()
                self.boot()
            if t.hour == 23 and r.random() < 0.05 and not args.ruhig:  # nachts aus
                self.cut()
                uhr.advance(3600 * r.uniform(6, 9))
                self.boot()
            if 7 <= t.hour < 23:
                p = args.schritt / 60
                for chance, do in ((0.35, self.write), (0.5, self.mail), (0.08, self.event), (0.05, self.change)):
                    if r.random() < chance * p:
                        self.live(do)
            if r.random() < 0.0006 * args.schritt:
                self.offline = time.time() + 3600 * r.uniform(0.2, 4)
            if r.random() < 0.0003 * args.schritt:
                self.dumb = time.time() + 3600 * r.uniform(0.1, 1)
            if r.random() < 0.0005 * args.schritt and not args.ruhig:  # Absturz: irgendwo in den nächsten Minuten, mitten in dem, was gerade geschieht
                B.on, B.at, B.n, B.places = True, r.randint(1, 60), 0, []
            t0 = uhr.real_mono()
            self.live(self.work)
            self.ticks.append(1000 * (uhr.real_mono() - t0))
            uhr.advance(60 * args.schritt)
            if now() >= week:
                week += timedelta(days=7)
                self.week()
        self.offline = self.dumb = 0
        B.on = False
        for _ in range(12):  # was noch offen ist, darf fertig werden
            self.worker.timers()
            for _ in range(10):
                self.worker.jobs()
            uhr.advance(600)
        self.settle()
        return self.judge(end)

    def week(self) -> None:
        import resource
        files = {p.name: p.stat().st_size for p in (self.folder / "root").rglob("*.sqlite")}
        rss = int(re.search(r"VmRSS:\s+(\d+)", Path("/proc/self/status").read_text())[1]) // 1024 if os.path.exists("/proc/self/status") else resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
        self.weeks.append({"ms_nachricht": round(statistics.median(self.speed or [0]), 1), "ms_nachricht_max": round(max(self.speed or [0]), 1), "ms_schritt": round(statistics.median(self.ticks), 1), "token_anfrage": round(statistics.median(self.size or [0])),
                           "speicher_mb": rss, "fäden": threading.active_count(), "dateien": len(os.listdir("/proc/self/fd")) if os.path.exists("/proc/self/fd") else 0, "datenbanken_mb": round(sum(files.values()) / 1e6, 1)})
        self.speed, self.size, self.ticks = [], [], []

    # ---------------- Abrechnung ----------------
    def judge(self, end: datetime) -> dict:
        bad, n = [], collections.Counter()
        got = self.phone.got
        text = [(t, x) for t, x in got]

        def check(kind, ok, what):
            n[kind] += 1
            if not ok:
                bad.append(f"{kind}: {what}")

        def near(times, soll, late):
            return len(times) == 1 and soll - 60 <= times[0] <= late
        S = 60 * args.schritt
        for _, x in text:
            for nr in re.findall(r"Ging gerade nicht: V(\d+)\.", x):
                self.want[nr]["art"] = "ging nicht"
        for nr, w in self.want.items():
            hits = lambda pat: [t for t, x in text if re.search(pat, x)]
            said = hits(rf"\bR{nr}!") if "gefragt" in w else []
            trace = f" ({'nach einem Absturz noch einmal zugestellt, ' if nr in self.again else ''}beantwortet {[f'{local(t):%d.%m. %H:%M}' for t in said]})"
            if "gefragt" in w:
                check("Antwort", len(said) == 1, f"{w['art']}-{nr} vom {local(w['gefragt']):%d.%m. %H:%M}: {len(said)} Antworten{trace}")
            if w["art"] == "erinner" and w["um"] < end.timestamp():
                a, on = hits(rf"^(\(von [^)]*\)\n)?Erinnerung: Denk an nr{nr}\b"), self.was_on(w["um"], end.timestamp() + 7200, 2 * S)
                ready = max([on or 0, *said[:1]])  # war das Modell so lange weg, dass er den Auftrag erst danach lesen konnte, zählt ab da
                check("Erinnerung", near(a, w["um"], ready + 3 * S), f"nr{nr} für {local(w['um']):%d.%m. %H:%M}: kam {[f'{local(t):%d.%m. %H:%M}' for t in a]}{trace}")
            if w["art"] in ("termin", "kalender") and w["um"] < end.timestamp():
                a, on = hits(rf"In \d+ Min\.: (Treffen|Verabredung) nr{nr}\b"), self.was_on(max(w["um"] - 3600, w.get("gefragt", 0)), w["um"], 2 * S)
                known = w["um"] - 24 * 3600 - 2 * S  # ohne Netz weiß STAN von einem Termin nur, wenn er vorher schon im Kalender stand
                net = not any(x < w["um"] and y > w["um"] - 3600 for x, y in self.dark) or w.get("seit", time.time()) < known
                if on and net:
                    check("Terminhinweis", len(a) == 1 and w["um"] - 3700 <= a[0] <= w["um"], f"nr{nr} um {local(w['um']):%d.%m. %H:%M}: kam {[f'{local(t):%d.%m. %H:%M}' for t in a]}{trace}")
                else:
                    check("Terminhinweis", len(a) <= 1, f"nr{nr}: {len(a)}-mal")
            if w["art"] == "gelöscht":
                check("gelöschter Termin", not hits(rf"In \d+ Min\.: Verabredung nr{nr}\b"), f"nr{nr} trotzdem gemeldet")
            if w["art"] == "mail_wichtig" and w["um"] < end.timestamp():
                a = hits(rf"Betreff: wichtig-{nr}\b")
                check("wichtige Mail", len(a) == 1, f"{nr} vom {local(w['um']):%d.%m. %H:%M}: {len(a)}-mal gemeldet")
            if w["art"] == "mail_egal":
                check("unwichtige Mail", not hits(rf"Betreff: egal-{nr}\b"), f"{nr} gemeldet")
        check("Werbung", not [x for _, x in text if "Betreff: werbung-" in x], "Werbung gemeldet")
        per_day = lambda pat: collections.Counter(f"{local(t):%Y-%m-%d}" for t, x in text if re.search(pat, x))
        brief, plan, pills = per_day(r"^(\(von [^)]*\)\n)?Briefing \d"), per_day(r"^(\(von [^)]*\)\n)?(Dein Wochenplan|Wochenplan|Woche )"), per_day(r"Erinnerung: Tabletten nehmen")
        runs = {k: per_day(p) for k, p in (("täglich", r"Tageszahl täglich"), ("nachts", r"Tageszahl nachts"), ("montags", r"Tageszahl montags"))}
        self.counts = {"ging nicht": sum(w["art"] == "ging nicht" for w in self.want.values()), "briefing": sum(brief.values()), "wochenplan": sum(plan.values()), **{k: sum(v.values()) for k, v in runs.items()}}
        same = {r["dedupe_key"].split(":")[1] for r in self.app.db.query("SELECT dedupe_key FROM tasks WHERE kind='briefing' AND status='done'")}  # gelaufen; sagt es dasselbe wie zuletzt, bleibt es mit Absicht aus
        empty = {f"{local(t):%Y-%m-%d}": "Nichts Offenes" in x for t, x in text if re.match(r"(\(von [^)]*\)\n)?Briefing \d", x)}

        def due_run(key, title):
            """Lief STAN zur vorigen Uhrzeit nicht, holt er den Lauf nach: Dann sind an diesem Tag zwei richtig."""
            return {1, 2} if any(y and f"{local(y):%Y-%m-%d}" < key for x, y in self.on if f"{local(x):%Y-%m-%d}" == key or y) and any(f"{local(x):%Y-%m-%d}" == key for x, _ in self.on) else {1}
        d = local(self.on[0][0]).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        while d + timedelta(days=1) <= end:
            key, nxt = f"{d:%Y-%m-%d}", d + timedelta(days=1)
            up = lambda h, m=0: self.was_on((d.replace(hour=h, minute=m)).timestamp(), nxt.timestamp() - 3 * S, 2 * S)
            quiet = not any(x < nxt.timestamp() and y > d.timestamp() for x, y in self.dark + self.mute)
            last = key in same and [v for k, v in sorted(empty.items()) if k < key][-1:] != [False]
            check("Briefing", brief[key] == 1 or brief[key] == 0 and (last or not (up(7) and quiet)), f"{key}: {brief[key]}")
            check("Tägliche Erinnerung", pills[key] == 1 if up(2, 30) else pills[key] <= 1, f"{key}: {pills[key]}")
            for k, (h, m) in (("täglich", (18, 20)), ("nachts", (2, 30))):
                check("Prüfaufgabe", runs[k][key] in due_run(key, k) if up(h, m) and quiet else runs[k][key] <= 2, f"{k} {key}: {runs[k][key]}")
            if d.weekday() == 0:
                check("Prüfaufgabe", runs["montags"][key] in due_run(key, "montags") if up(8, 40) and quiet else runs["montags"][key] <= 1, f"montags {key}: {runs['montags'][key]}")
            if d.weekday() == 6:
                check("Wochenplan", plan[key] == 1 if up(18) and quiet else plan[key] <= 1, f"{key}: {plan[key]}")
            d = nxt
        left = [dict(r) for r in self.app.db.query("SELECT kind, status, last_error FROM tasks WHERE status NOT IN ('done','cancelled')")]
        check("Liegengebliebenes", not left, f"{left[:4]}")
        known = re.compile(r"\bR\d+!|Erinnerung: |In \d+ Min\.|Neue Mail|Briefing|Woche|Prüf|Tageszahl|Sprachmodell startet|Sprachmodell antwortet nicht|Google ist seit \d+ Stunden nicht erreichbar|Datei ")
        strange = [x[:200] for _, x in text if not known.search(x)]
        check("Sonstiges", not strange, f"{len(strange)} unerwartete Meldungen, etwa {strange[:3]}")
        return {"tage": args.tage, "erwartet": sum(n.values()), "ausfälle": len(bad), "arten": dict(n), "gründe": bad, "wochen": self.weeks, "nachgeliefert": len(self.again), "neustarts": len(self.on) - 1, "abstürze": self.crashes, "protokoll": self.log.seen.most_common(12), "gezählt": self.counts}

    dark: list = []  # Internet aus
    mute: list = []  # Modell aus


def main() -> None:
    threading.excepthook = lambda a: None if isinstance(a.exc_value, Exception) else None
    uhr.set_to(datetime.fromisoformat(args.start).replace(hour=6, tzinfo=TZ))
    folder, t0 = Path(tempfile.mkdtemp(prefix="dauer")), uhr.real_mono()
    try:
        life = Life(folder / "x")
        Life.__setattr__ = _watch
        out = life.run()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    out["dauer_s"] = round(uhr.real_mono() - t0)
    print(f"{out['tage']} Tage, {out['neustarts']} Neustarts, davon {out['abstürze']} Abstürze mittendrin: {out['erwartet']} Dinge geprüft, {out['ausfälle']} nicht richtig ({out['dauer_s']} s)")
    print("  " + ", ".join(f"{k} {v}" for k, v in out["arten"].items()), out["gezählt"])
    for i, w in enumerate(out["wochen"], 1):
        print(f"  Woche {i}: {w}")
    if args.zeigen:
        for x in out["gründe"][:40]:
            print("   -", x)
        for k, v in out["protokoll"]:
            print(f"   {v}x {k}")
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=1))


def _watch(self, name, value):
    """Ausfallzeiten mitschreiben, damit die Abrechnung sie kennt."""
    if name in ("offline", "dumb") and value:
        (self.dark if name == "offline" else self.mute).append((time.time(), value))
    object.__setattr__(self, name, value)


if __name__ == "__main__":
    main()
