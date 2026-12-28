"""Was passiert, wenn etwas schiefgeht? Viele kurze Gespräche, in jedes wird an zufälliger Stelle eine Störung eingebaut.

    python bench/stoerung.py [--laeufe 60] [--tree andere/fassung] [--json datei] [--nur modell_weg] [--zeigen]

Gut gegangen ist eine Nachricht nur, wenn sie genau einmal richtig beantwortet ist und das Gewünschte genau einmal getan wurde, ohne dass der Owner etwas
wiederholen muss. Alles andere zählt als Ausfall, auch eine höfliche Fehlermeldung.
Echt sind Programm, Datenbanken, Warteschlangen und der Client zum Modell. Nachgestellt sind Modell, WhatsApp und Google; die Uhr läuft schneller.
"""

from __future__ import annotations

import argparse
import collections
import faulthandler
import json
import logging
import multiprocessing as mp
import random
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

FAST = 200  # so viel schneller läuft die Uhr
_sleep, _mono = time.sleep, time.monotonic
_m0 = _mono()
time.sleep = lambda s: _sleep(min(s / FAST, 1))
time.monotonic = lambda: _m0 + (_mono() - _m0) * FAST

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--laeufe", type=int, default=60)
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--json")
ap.add_argument("--nur")
ap.add_argument("--zeigen", action="store_true")
args = ap.parse_args()
sys.path[:0] = [args.tree, str(HERE)]

import httpx  # noqa: E402

from stan.app import App  # noqa: E402
from stan.channels.base import Inbound  # noqa: E402
from stan.config import load_config  # noqa: E402
from stan.llm.client import LLMClient  # noqa: E402
from stan.sandbox import FakeNet  # noqa: E402
from stan.services.worker import Worker  # noqa: E402

ME = "491700000001"
KINDS = {"erinner": "set_reminder", "termin": "calendar_add", "merke": "remember", "aufgabe": "add_task", "blick": "calendar_list", "frage": None}
ASK = re.compile(r"\b(erinner|termin|merke|aufgabe|blick|frage)-(\d+)\b")
FAULTS = ["keine", "modell_weg", "modell_reisst_ab", "modell_fehler", "modell_muell", "modell_haengt", "modell_lange_weg",
          "whatsapp_weg", "whatsapp_unklar", "absturz", "absturz_doppelt", "platte_voll", "google_weg", "google_unklar", "doppelt_zugestellt", "fehler_im_programm"]


class Crash(BaseException):
    """Prozess weg: Kein except-Zweig bekommt das mit."""


class World:
    """Alles, was einen Neustart von STAN überlebt: die Außenwelt."""

    def __init__(self, folder: Path, fault: str, rng: random.Random):
        self.folder, self.fault, self.rng = folder, fault, rng
        self.net, self.sent, self.keys, self.log = FakeNet(), [], set(), []
        self.calls = collections.Counter()
        self.left = 1 if fault != "absturz_doppelt" else 2  # so oft schlägt die Störung zu
        self.at = {"modell": rng.randint(1, 5), "senden": rng.randint(1, 3), "google": 1 if fault == "google_unklar" else rng.randint(1, 3), "stelle": rng.randint(1, 90), "platte": rng.randint(1, 60), "fehler": rng.randint(1, 25)}
        self.until = 0.0
        self.lock = threading.RLock()
        cfg = folder / "cfg"
        cfg.mkdir(parents=True)
        (cfg / "stan.yaml").write_text(
            f"root: {folder / 'root'}\nowner_name: Timo Beispiel\nwhatsapp: {{enabled: true, owner_numbers: ['{ME}'], debounce_s: 0, progress_after_s: 0}}\n"
            "google: {enabled: true}\nvision: {enabled: false}\n", encoding="utf-8")
        (cfg / "google_client.json").write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
        (cfg / "google_token.json").write_text(json.dumps({"refresh_token": "r", "access_token": "a", "expires_at": 0}))

    def hits(self, what: str) -> bool:
        with self.lock:
            self.calls[what] += 1
            if self.left > 0 and self.calls[what] >= self.at[what]:
                self.left -= 1
                self.log.append(f"Störung bei {what} {self.calls[what]}")
                return True
        return False

    # ---------- Modell ----------
    def model(self, req: httpx.Request) -> httpx.Response:
        now, f = time.monotonic(), self.fault
        if now < self.until:
            if f in ("modell_weg", "modell_lange_weg", "modell_reisst_ab"):
                raise httpx.ConnectError("Connection refused")
            if f == "modell_fehler" and req.url.path != "/health":
                return httpx.Response(500, text="internal error")
        if self.until and f in ("modell_weg", "modell_reisst_ab") and now < self.until + 30:  # lädt noch
            return httpx.Response(503, json={"error": {"message": "Loading model"}})
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/props":
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 32768}})
        if req.url.path != "/v1/chat/completions":
            return httpx.Response(200, json={})
        body = json.loads(req.content)
        if f.startswith("modell") and body["max_tokens"] > 1 and self.hits("modell"):
            if f == "modell_weg":
                self.until = now + self.rng.uniform(20, 90)
                raise httpx.ConnectError("Connection refused")
            if f == "modell_lange_weg":
                self.until = now + self.rng.uniform(1000, 3000)
                raise httpx.ConnectError("Connection refused")
            if f == "modell_reisst_ab":
                self.until = now + self.rng.uniform(5, 60)
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            if f == "modell_fehler":
                self.until = now + self.rng.uniform(0, 20)
                return httpx.Response(500, text="internal error")
            if f == "modell_haengt":
                time.sleep(600)
                raise httpx.ReadTimeout("timed out")
            self.left += self.rng.random() < 0.5  # Müll kommt auch mal zweimal
            text = self.rng.choice(["", '{"action": "ans', "Klar, mache ich!", '{"action": "gibtsnicht", "args": {}}', "{}", "null", '{"action": "answer", "text": ""}'])
            return self._said(text)
        return self._said(think(body))

    @staticmethod
    def _said(text: str) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 100, "completion_tokens": 10}, "timings": {}})

    # ---------- Google ----------
    def web(self, req: httpx.Request) -> httpx.Response:
        if self.fault == "google_weg" and time.monotonic() < self.until:
            raise httpx.ConnectError("Network is unreachable")
        if self.fault == "google_weg" and self.hits("google"):
            self.until = time.monotonic() + self.rng.uniform(5, 40)
            raise httpx.ConnectError("Network is unreachable")
        out = self.net.handler(req)
        if self.fault == "google_unklar" and req.method == "POST" and not req.url.path.endswith("/token") and self.hits("google"):
            raise httpx.ReadTimeout("timed out")  # angekommen, aber die Antwort ging verloren
        return out


def think(body: dict) -> str:
    """Ein vernünftiges Modell: macht der Reihe nach, was verlangt ist, und liest die Ergebnisse."""
    msgs = body["messages"]
    start = max((i for i, m in enumerate(msgs) if m["role"] == "user" and "\nNachricht: " in m["content"]), default=len(msgs) - 1)
    now = msgs[start]["content"]
    said = now.split("\nNachricht: ")[-1] + "\n".join(m["content"] for m in msgs[start + 1:] if m["content"].startswith("[Gerade eben"))
    before = now.split("nicht wiederholen: ")[1].split("\n")[0] if "nicht wiederholen: " in now else ""
    todo, done, failed, tries = [], [], [], collections.Counter()
    for a, b in zip(msgs[start + 1:], msgs[start + 2:]):
        if a["role"] == "assistant" and a["content"].startswith("{"):
            for n in re.findall(r"nr(\d+)\b", a["content"]):
                bad = re.search(r'"fehler"|nicht ausgeführt|unklar|fehlgeschlagen|Genau das hast du', b["content"][:600])
                tries[n] += 1
                (failed if bad else done).append(n)
    for kind, n in ASK.findall(said):
        if n in done or kind == "frage" or f"nr{n}" in before and "unklar" not in before.split(f"nr{n}")[1][:120]:
            continue
        todo.append((kind, n))
    names = [n for _, n in ASK.findall(said)]
    if "response_format" not in body:
        return " ".join([*(f"R{n}!" for n in names if n not in [x for _, x in todo]), *(f"Bei {n} hat es nicht geklappt." for _, n in todo)]) or "Ja."
    for kind, n in todo:
        if tries[n] < 2:
            word = f"nr{n}" + " " * tries[n]
            a = {"erinner": {"text": word, "in_minutes": 600}, "termin": {"title": word, "date": "2031-03-04", "start": "10:00"}, "merke": {"text": f"Merksatz {word}"},
                 "aufgabe": {"section": "Aufgaben", "text": f"Erledigen {word}"}, "blick": {"query": word}}[kind]
            return json.dumps({"action": KINDS[kind], "args": a}, ensure_ascii=False)
    open_ = [n for _, n in todo]
    text = " ".join([*(f"R{n}!" for n in names if n not in open_), *(f"Bei {n} hat es nicht geklappt." for n in open_)]) or "Ja."
    schema = json.dumps(body["response_format"])
    return json.dumps({"action": "answer", "text": text, **({"stand": "auskunft"} if '"stand"' in schema else {})}, ensure_ascii=False)


class Phone:
    """WhatsApp samt Helfer: erkennt Wiederholungen an der Kennung."""
    keyed = True

    def __init__(self, w: World, p: "Process"):
        self.w, self.p = w, p

    def send_text(self, to, text, key=None):
        self.p.tick()
        w = self.w
        if w.fault == "whatsapp_weg" and time.monotonic() < w.until:
            raise RuntimeError("Senden fehlgeschlagen: getrennt")
        if w.fault.startswith("whatsapp") and w.hits("senden"):
            w.until = time.monotonic() + w.rng.uniform(5, 400)
            if w.fault == "whatsapp_weg":
                raise RuntimeError("Senden fehlgeschlagen: getrennt")
            self._arrive(text, key)
            raise TimeoutError("Sidecar-Timeout beim Senden – Zustellung unklar")
        self._arrive(text, key)
        self.p.tick()

    def _arrive(self, text, key):
        with self.w.lock:
            if key and key in self.w.keys:
                return
            self.w.keys.add(key)
            self.w.sent.append(text)

    def replier(self, to):
        return lambda text: self.send_text(to, text)

    def owner_target(self):
        return ME

    def typing(self, *a):
        pass

    def status(self):
        return "open"

    def connected(self):
        return True


class Process:
    """Ein laufender STAN. dead = Strom weg, ab da bewirkt er nichts mehr."""

    def __init__(self, w: World):
        self.w, self.dead = w, False
        self.app = app = App(load_config(w.folder / "cfg" / "stan.yaml"))
        app.http_transport = httpx.MockTransport(w.web)
        app.cfg.llm.persist_slots = False
        llm = LLMClient(app.cfg.llm)
        llm._http = llm._bg_http = httpx.Client(base_url="http://llm", transport=httpx.MockTransport(self._llm))
        app.__dict__["llm"] = llm
        app.channels.register("whatsapp", Phone(w, self))
        app.warm_done = True
        for obj, names in ((app.executor, ("run", "settle" if hasattr(app.executor, "settle") else "_set_state")), (app.sessions, ("add",)), (app.channels.post, ("put", "begin", "done", "queue", "sent", "failed", "waiting"))):
            for name in names:
                self._wrap(obj, name)
        self.worker = Worker(app)
        app.channels.resume()

    def _llm(self, req):
        self.tick()
        return self.w.model(req)

    def _wrap(self, obj, name):
        real = getattr(obj, name)

        def run(*a, **kw):
            self.tick()
            if self.w.fault == "fehler_im_programm" and name in ("run", "add", "waiting") and self.w.hits("fehler"):
                raise RuntimeError("unerwarteter Fehler")
            out = real(*a, **kw)
            self.tick()
            return out
        setattr(obj, name, run)

    def tick(self):
        w = self.w
        if not self.dead and w.fault.startswith("absturz") and w.hits("stelle"):
            self.dead = True
            w.at["stelle"] = w.calls["stelle"] + w.rng.randint(1, 40)
        if self.dead:
            raise Crash
        if w.fault == "platte_voll" and w.hits("platte"):
            self.disk(full=True)
            threading.Timer(w.rng.uniform(5, 60) / FAST, self.disk).start()

    def disk(self, full: bool = False):
        for db in (self.app.db, self.app.sessions, self.app.channels.post):
            for _ in range(200):
                try:
                    n = db.conn.execute("PRAGMA page_count").fetchone()[0] if full else 1073741823
                    db.conn.execute(f"PRAGMA max_page_count={n}")
                    break
                except Exception:
                    _sleep(0.005)

    def idle(self) -> bool:
        ch = self.app.channels
        return not ch._busy and all(q.empty() for q in ch._queues.values()) and not ch.post.left() and not ch.post._do("SELECT 1 FROM ausgang LIMIT 1")


def play(folder: Path, fault: str, seed: int) -> dict:
    rng = random.Random(f"{fault}{seed}")
    w = World(folder, fault, rng)
    p = None
    asked = [(rng.choice(["termin", "blick"] if fault.startswith("google") else list(KINDS)), seed * 10 + i) for i in range(4)]

    def alive() -> Process:
        nonlocal p
        for _ in range(20):
            if p and not p.dead:
                return p
            try:
                p = Process(w)
            except Crash:  # schon beim Hochfahren wieder weg
                p = None
                _sleep(0.01)
        raise RuntimeError("STAN kommt nicht mehr hoch")

    def deliver(m: Inbound):
        for _ in range(300):  # der WhatsApp-Helfer hebt jede Nachricht auf, bis STAN sie angenommen hat
            q = alive()
            try:
                q.app.channels.submit(m, q.app.channels.get("whatsapp").replier(ME))
                return
            except Crash:
                pass
            except Exception:
                _sleep(0.01)

    def pause(s):
        end = _mono() + s
        while _mono() < end:
            q = alive()
            try:
                q.app.channels.post._do("UPDATE ausgang SET naechster=naechster-2")  # Wartezeiten vergehen auch hier schneller
                q.worker.timers()
            except (Crash, Exception):
                pass
            _sleep(0.01)
    for i, (kind, n) in enumerate(asked):
        m = Inbound("whatsapp", ME, f"{kind}-{n}", message_id=f"m{n}", reply_to=ME)
        deliver(m)
        if fault == "doppelt_zugestellt":
            deliver(m)
        pause(rng.choice([0, 0.02, 0.15, 0.3]))
    if fault == "doppelt_zugestellt":
        deliver(m)
    end = _mono() + (25 if fault == "modell_lange_weg" else 6)
    calm = 0
    while _mono() < end and calm < 3:
        pause(0.02)
        try:
            calm = calm + 1 if alive().idle() else 0
        except (Crash, Exception):
            calm = 0
    app = alive().app
    texts = [f["text"] for f in app.memory.facts()] + [t for _, t in app.memory.open_items()] + [r["text"] for r in app.reminders.list("owner")] + [x["summary"] for x in w.net.google.events.values()]
    rows, said = [], "\n".join(w.sent)
    for kind, n in asked:
        answers = len(re.findall(rf"\bR{n}!", said))
        done = sum(bool(re.search(rf"\bnr{n}\b", t)) for t in texts)
        want = 0 if kind in ("blick", "frage") else 1
        state = "gut" if answers == 1 and done == want else "doppelt" if answers > 1 or done > want else "still verloren" if not answers and done < want and not re.search(rf"\b{n}\b", said) else \
            "keine Antwort" if not answers else "nicht getan"
        rows.append({"art": kind, "nr": n, "stand": state, "antworten": answers, "getan": done})
    return {"stoerung": fault, "seed": seed, "traf": bool(w.log), "zeilen": rows, "gesagt": w.sent, "log": w.log}


def job(x) -> dict:
    fault, seed = x
    logging.disable(logging.CRITICAL)
    faulthandler.dump_traceback_later(40, exit=True)  # ein Hänger des Prüfstands soll auffallen
    threading.excepthook = lambda a: None
    folder = Path(tempfile.mkdtemp(prefix="stoer"))
    try:
        return play(folder / "x", fault, seed)
    except BaseException as exc:
        return {"stoerung": fault, "seed": seed, "traf": True, "zeilen": [{"art": "?", "nr": 0, "stand": f"Prüfstand: {type(exc).__name__}: {exc}"[:200]}], "gesagt": [], "log": []}
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    faults = [args.nur] if args.nur else FAULTS
    t0 = _mono()
    with mp.Pool(6, maxtasksperchild=25) as pool:
        got = [r for r in pool.imap_unordered(job, [(f, s) for s in range(args.laeufe) for f in faults]) if r["traf"] or r["stoerung"] in ("keine", "doppelt_zugestellt")]
    out = {}
    for f in faults:
        rows = [z for r in got if r["stoerung"] == f for z in r["zeilen"]]
        c = collections.Counter(z["stand"] for z in rows)
        out[f] = {"nachrichten": len(rows), "gut": c["gut"], "ausfall_prozent": round(100 * (1 - c["gut"] / len(rows)), 2) if rows else None, **{k: v for k, v in c.items() if k != "gut"}}
        print(f"{f:<20} {len(rows):>5} Nachrichten, Ausfall {out[f]['ausfall_prozent']!s:>6} %  {dict((k, v) for k, v in c.items() if k != 'gut') or ''}")
    n, good = sum(x["nachrichten"] for x in out.values()), sum(x["gut"] for x in out.values())
    out["zusammen"] = {"nachrichten": n, "gut": good, "ausfall_prozent": round(100 * (1 - good / max(n, 1)), 3)}
    print(f"\nzusammen: {n} Nachrichten, {n - good} Ausfälle = {100 * (1 - good / max(n, 1)):.2f} %   ({_mono() - t0:.0f} s)")
    if args.zeigen:
        for r in sorted(got, key=lambda r: (r["stoerung"], r["seed"])):
            if any(z["stand"] != "gut" for z in r["zeilen"]):
                print(r["stoerung"], r["seed"], r["log"], [(z["art"], z["nr"], z["stand"], z.get("antworten"), z.get("getan")) for z in r["zeilen"] if z["stand"] != "gut"], [t[:110] for t in r["gesagt"]])
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=1))
