"""Dauerbeschuss: Wo bricht das Programm unter Eingaben, an die niemand gedacht hat?

    python bench/beschuss.py [--sekunden 50] [--saat 1] [--teil werkzeuge|dateien|schreiben|rechnen|eingaenge] [--tree andere/fassung] [--json datei] [--zeigen]

- werkzeuge: jedes Werkzeug mit zufälligen Eingaben, die zu seiner Beschreibung passen. Ausfall ist jeder Programmfehler (statt einer Antwort, mit der das
  Modell weiterarbeiten kann) und jeder Aufruf über 20 s.
- dateien: echte Dateien aller Formate, zufällig beschädigt. Ausfall ist alles außer „gelesen“ und einer verständlichen Ablehnung.
- schreiben: Diagramme, Dokumente, Folien und Tabellen aus Unsinn erzeugen, Tabellen per Bedingung ändern und mit derselben Änderung an einer einfachen Liste vergleichen.
- rechnen: Ausdrücke, deren Ergebnis unabhängig nachgerechnet wird. Ausfall ist jedes falsche Ergebnis.
- eingaenge: Unsinn an jeder Tür von außen: Weboberfläche, Kairos, WhatsApp-Eingang, Nachrichten und Schrägstrich-Befehle, Terminal. Ausfall ist jeder Absturz, jeder Serverfehler, jede
  rohe Programmmeldung und jeder Aufruf über 20 s.
Gleiche Saat, gleiche Eingaben: So lassen sich zwei Fassungen vergleichen. Alles läuft in Wegwerfordnern mit nachgestellter Außenwelt.
"""

from __future__ import annotations

import argparse
import collections
import csv
import io
import json
import logging
import multiprocessing as mp
import os
import random
import re
import signal
import sys
import tempfile
import time
import traceback
import zipfile
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--sekunden", type=float, default=50)
ap.add_argument("--saat", type=int, default=1)
ap.add_argument("--teil")
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--json")
ap.add_argument("--zeigen", action="store_true")
args = ap.parse_args()
sys.path[:0] = [args.tree, str(HERE.parent / "tests")]
import stan  # noqa: E402  zuerst: tests/conftest.py stellt sonst die eigene Fassung voran

assert Path(stan.__file__).resolve().is_relative_to(Path(args.tree).resolve()), f"falsche Fassung geladen: {stan.__file__}"
SLOW = 20
WORDS = ["Miete", "Zahnarzt", "", " ", "äöüß", "😀", "a" * 300, "%", "'; DROP TABLE x;--", "\x00", "\n\n", "D1", "null", "../../etc/passwd", "(", "[a-", "\\", "*", "\"", "€ 1.234,56",
         "31.02.2027", "٣", "\u202e", "<b>x</b>", "{}", "{0}", "%s", "heute", "nächsten Freitag um 9", "https://x.example/a?b=c", "NEAR(", "AND", "-1", "1e999", "𝔘"]
DATES = ["2027-01-15", "2027-02-29", "2027-13-01", "0001-01-01", "9999-12-31", "2026-12-27", "2028-02-29", "2027-03-28", "2026-10-25"]
TIMES = ["09:00", "00:00", "23:59", "24:00", "02:30"]


SHAPES = [*DATES, *TIMES, *(f"{d}{x}{t}" for d in DATES for t in TIMES[:4] for x in "T "), "abc", "ABC_KEY", "x1", "D1", "https://x.example/a", "http://museum.example/zeiten?x=ä b",
          "https://[::1", "a@b.example", "e1", "f1e2", "a/b", "0123456789ab", "491570000000", "M1", "K1", "L1", "L99999999999999999999", "in:inbox", "00", "#1", "1", "${x}", "s1"]
RAW = re.compile(r"\b(ValueError|TypeError|KeyError|IndexError|AttributeError|OverflowError|UnicodeError|UnicodeEncodeError|UnicodeDecodeError|OSError|RecursionError|AssertionError|"
                 r"IntegrityError|OperationalError|InvalidURL|InvalidOperation|ZeroDivisionError|NotImplementedError|BadZipFile|XMLSyntaxError|error): ")


def where(exc: BaseException) -> str:
    """Die unterste eigene Zeile: daran zeigt sich, ob zwei Ausfälle derselbe Fehler sind."""
    own = [f for f in traceback.extract_tb(exc.__traceback__) if f"{os.sep}stan{os.sep}" in f.filename and "site-packages" not in f.filename]
    spot = f"{own[-1].filename.split(os.sep + 'stan' + os.sep)[-1]}:{own[-1].lineno}" if own else "?"
    return f"{type(exc).__name__} in {spot}: {str(exc)[:90]}"


# ---------------- Eingaben nach Beschreibung ----------------
def value(s: dict, r: random.Random, depth: int = 0):
    if "const" in s:
        return s["const"]
    if s.get("enum"):
        return r.choice(s["enum"])
    for k in ("anyOf", "oneOf"):
        if s.get(k):
            return value(r.choice(s[k]), r, depth)
    kind = s.get("type", "string")
    if isinstance(kind, list):
        kind = r.choice(kind)
    if kind == "object":
        props, need = s.get("properties") or {}, set(s.get("required") or [])
        out = {k: value(p, r, depth + 1) for k, p in props.items() if k in need or r.random() < 0.45}
        if not props and depth < 3:
            out = {r.choice(["expression", "rate", "cashflows", "values", "a"]): r.choice([1, "x", None, [1, "b"], {}]) for _ in range(r.randint(0, 3))}
        return out
    if kind == "array":
        return [value(s.get("items") or {}, r, depth + 1) for _ in range(r.randint(s.get("minItems", 0), min(s.get("maxItems", 3), max(3, s.get("minItems", 0)))))]
    if kind == "boolean":
        return r.random() < 0.5
    if kind in ("integer", "number"):
        lo, hi = s.get("minimum", -10**6), s.get("maximum", 10**6)
        x = r.choice([lo, hi, r.uniform(lo, hi), min(hi, max(lo, 0)), min(hi, max(lo, 1))])
        return int(x) if kind == "integer" else x
    if kind == "null":
        return None
    if pat := s.get("pattern"):
        fits = [t for t in SHAPES if re.search(pat, t)]
        if fits:
            return r.choice(fits)
    text = r.choice([*WORDS, *DATES, "Hallo Welt"]) if r.random() < 0.8 else " ".join(r.choice(WORDS) for _ in range(r.randint(2, 30)))
    text = text[:s.get("maxLength", 4000)]
    return text if len(text) >= s.get("minLength", 0) else "x" * s["minLength"]


class Hangs(BaseException):
    """Kein except-Zweig soll das schlucken."""


def watch() -> None:
    """Jeder Aufruf hat SLOW Sekunden. Danach bricht er an genau der Stelle ab, an der er hängt."""
    def stop(*_):
        raise Hangs(f"hängt über {SLOW} s")
    signal.signal(signal.SIGALRM, stop)


class Catch(logging.Handler):
    """Was run_tool als Programmfehler ins Protokoll schreibt, ist einer."""
    def __init__(self):
        super().__init__(logging.ERROR)
        self.got: list[str] = []

    def emit(self, rec):
        if rec.exc_info:
            self.got.append(where(rec.exc_info[1]))


# lädt aus dem Netz, startet einen Dienst oder arbeitet lange im Hintergrund: hier nicht gemeint
SKIP = {"browser", "research", "ads_scan", "job_search", "erweiterung", "pc_shell"}


def tools(seed: int, seconds: float, out) -> None:
    from conftest import FakeLLM
    from stan.agent.tools import TOOLS, TurnContext, run_tool, tools_for
    from stan.evaluate import Env
    r, catch = random.Random(seed), Catch()
    logging.getLogger("stan").addHandler(catch)
    logging.getLogger("stan").propagate = False
    watch()
    end, n, bad = time.monotonic() + seconds, 0, []
    while time.monotonic() < end:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            os.environ["HOME"] = d
            env = Env(Path(d) / "app", llm=FakeLLM())
            app = env.app
            for _ in range(250):
                if time.monotonic() > end:
                    break
                name = r.choice([t.name for t in tools_for(app, "owner") if t.name not in SKIP])
                ctx = TurnContext(app, env.conv(), "owner", "owner", 1800, touched_docs=[], actions=[])
                a, before = {}, len(catch.got)
                signal.alarm(SLOW)
                try:
                    a = value(TOOLS[name].schema(ctx), r)
                    a.pop("tool", None)
                    res = run_tool(ctx, name, a)
                    res.encode("utf-8")
                    if len(catch.got) == before and (m := RAW.search(res)):  # kein Absturz, aber eine Meldung, mit der niemand etwas anfangen kann
                        catch.got.append(f"rohe Meldung {m[1]}: {res[max(0, m.start() - 60):m.end() + 80]}")
                except (Exception, Hangs) as exc:  # noqa: BLE001
                    catch.got.append(where(exc))
                signal.alarm(0)
                n += 1
                bad += [(name, why, json.dumps(a, ensure_ascii=False)[:300]) for why in catch.got[before:]]
            app.close() if hasattr(app, "close") else None
    out.put(("werkzeuge", n, bad))
    out.close()
    out.join_thread()
    os._exit(0)  # offene Fäden der Wegwerf-Apps nicht abwarten


# ---------------- Eingänge ----------------
CLI_SKIP = {"serve", "chat", "init", "passwd", "eval", "kairos", "tune", "bench", "google", "push", "identity", "erweiterung", "doctor", "worker", "compile", "ask", "backup"}  # fragen am Bildschirm, laufen endlos, richten den PC ein oder brauchen das Modell
KEYS = ["text", "from", "message_id", "is_group", "chat_id", "self_chat", "reply_jid", "quoted", "media", "probe", "version", "tasks", "milestones", "acks", "id", "inboxIds", "alias", "approve", "payload_sha256",
        "active", "reason", "title", "dueDate", "status", "b64", "data_b64", "filename", "voice", "too_large", "remindOn", "kind", "waitingOn", "project"]


def junk(r: random.Random, depth: int = 0):
    """Irgendein JSON-Wert, gern mit Feldnamen, die es wirklich gibt."""
    kind = r.random()
    if depth < 3 and kind < .25:
        return {r.choice(KEYS): junk(r, depth + 1) for _ in range(r.randint(0, 5))}
    if depth < 3 and kind < .35:
        return [junk(r, depth + 1) for _ in range(r.randint(0, 3))]
    return r.choice([None, True, False, 0, -1, 1, 10**18, 1.5, "", *r.sample(WORDS, 4), *r.sample(SHAPES, 4)])


def plausible(r: random.Random) -> dict:
    """Eine echte WhatsApp-Meldung oder ein echter Kairos-Stand mit ein paar falschen Feldern."""
    good = r.choice([{"from": r.choice(["4915700000000", "4915799999999", "4915700000001"]), "text": r.choice([*WORDS, *SHAPES]), "message_id": f"m{r.random()}", "chat_id": "1@s.whatsapp.net", "is_group": False,
                      "self_chat": r.random() < .3, "reply_jid": "4915700000000@s.whatsapp.net", "quoted": {"text": "STAN: ja"}, "media": r.choice([{}, {"filename": "a.txt", "data_b64": "SGFsbG8=", "voice": False}])},
                     {"version": 1, "exportedAt": "2026-12-28T10:00:00Z", "tasks": [{"id": "t1", "title": "Steuer", "project": "Privat", "kind": "task", "dueDate": "2026-12-20", "status": "todo"}], "milestones": []}])
    good = json.loads(json.dumps(good))
    for _ in range(r.randint(0, 3)):
        at = good
        while isinstance(at, (dict, list)) and at:
            k = r.choice(list(at) if isinstance(at, dict) else range(len(at)))
            if not isinstance(at[k], (dict, list)) or r.random() < .4:
                at[k] = junk(r, 2)
                break
            at = at[k]
    return good


def entrances(seed: int, seconds: float, out) -> None:
    import contextlib
    from urllib.parse import quote
    import httpx
    from conftest import FakeLLM
    from fastapi.testclient import TestClient
    from stan import cli
    from stan.agent.router import COMMANDS
    from stan.channels.whatsapp import WhatsAppChannel
    from stan.evaluate import Env
    from stan.kairos.server import create_api
    from stan.services import update
    from stan.web.auth import hash_password
    from stan.web.server import create_app
    r, catch = random.Random(seed), Catch()
    logging.getLogger("stan").addHandler(catch)
    logging.getLogger("stan").propagate = False
    logging.disable(logging.NOTSET)
    update.launch = lambda *a, **k: None
    watch()
    word, pw = lambda: r.choice([*WORDS, *SHAPES]), hash_password("ein-langes-passwort")
    end, n, bad = time.monotonic() + seconds, 0, []

    def web(env, api, kairos, csrf):
        h = {"x-csrf": csrf} if r.random() < .95 else {}
        path = r.choice(["/api/session", "/api/history", "/api/documents", "/api/documents/{}", "/api/documents/{}/file", "/api/approvals", "/api/status", "/api/whatsapp/qr", "/icons/{}", "/"]).replace("{}", quote(word(), safe=""))
        if r.random() < .3:
            return path, "", lambda: api.get(path, params={"locator": word()}, headers=h)
        body = r.choice([lambda: json.dumps(junk(r)), lambda: json.dumps(plausible(r)), word, lambda: ""])().encode("utf-8", "replace")
        if r.random() < .35:
            path = r.choice(["ping", "outbox", "snapshot", "snapshot", "outbox/ack", "outbox/ack"])

            def abgleich():
                hd = {"Authorization": "Bearer t"}
                got = kairos.get(f"/kairos/v1/{path}", headers=hd) if path in ("ping", "outbox") else kairos.post(f"/kairos/v1/{path}", headers=hd, content=body)
                if got.status_code == 200 and path == "snapshot":  # angenommen heißt: Briefing, Wochenplan, Erinnerungen und Fragen kommen damit zurecht
                    k = env.app.kairos
                    for part in (k.briefing_section, k.week_section, k.remind, *(lambda i=i: k.answer(i) for i in ("plan", "morgen", "aufgaben", "ueberfaellig", "warten", "fokus", "fristen", "woche"))):
                        part()
                return got
            return f"kairos {path}", body.decode("utf-8", "replace"), abgleich
        path = r.choice(["/api/chat", "/api/reset", "/api/documents/D1/alias", "/api/approvals/x", "/api/stop", "/internal/whatsapp/inbound", "/internal/whatsapp/inbound", "/internal/whatsapp/inbound", "/login"])
        if path in ("/api/chat", "/login"):
            field = {"text": word()} if path == "/api/chat" else {"password": word()}
            more = {"files": {"files": (word() or "x", word().encode("utf-8", "replace"), "text/plain")}} if r.random() < .3 else {}
            return path, str(field), lambda: api.post(path, data=field, headers=h, **more)
        return path, body.decode("utf-8", "replace"), lambda: api.post(path, content=body, headers={**h, "x-stan-token": "s"})

    while time.monotonic() < end:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            os.environ["HOME"] = d
            env = Env(Path(d) / "app", llm=FakeLLM())
            app = env.app
            app.cfg.web.password_hash, app.cfg.kairos.enabled = pw, True
            app.cfg.secrets = {**(app.cfg.secrets or {}), "STAN_KAIROS_TOKEN": "t", "STAN_SIDECAR_TOKEN": "s", "STAN_WEB_SECRET": "w" * 32}
            wa = WhatsAppChannel(app)
            wa._http = httpx.Client(base_url="http://sidecar", transport=httpx.MockTransport(lambda q: httpx.Response(200, json={"state": "open", "phone": "4915700000000"})))
            app.channels.register("whatsapp", wa)
            api, kairos = TestClient(create_app(app), client=("127.0.0.1", 5)), TestClient(create_api(app), client=("127.0.0.1", 5))
            api.post("/login", data={"password": "ein-langes-passwort"})
            csrf = api.get("/api/session").json()["csrf"]
            old, cli._app = cli._app, lambda a: app
            names = [c for c in next(a for a in cli.parser()._actions if a.dest == "cmd").choices.items() if c[0] not in CLI_SKIP]
            (Path(d) / "x.txt").write_text("Hallo")
            for _ in range(120):
                if time.monotonic() > end:
                    break
                before, what, given = len(catch.got), "", ""
                signal.alarm(SLOW)
                try:
                    kind = r.random()
                    if kind < .55:
                        what, given, ask = web(env, api, kairos, csrf)
                        got = ask()
                        if got.status_code >= 500:
                            catch.got.append(f"HTTP {got.status_code} {what}")
                        text = got.text if what in ("/api/chat", "/api/approvals/x") or got.status_code >= 400 else ""
                    elif kind < .8:
                        given = f"/{r.choice(sorted(COMMANDS))} {word()}{r.choice(['', ' ' + word()])}" if r.random() < .8 else word()
                        what = f"Befehl {given.split()[0]}" if given.startswith("/") else "Nachricht"
                        text = app.agent.handle(env.conv(), given, [("a.txt", b"x")] if r.random() < .05 else []).text
                        text.encode("utf-8")
                    else:
                        name, sub = r.choice(names)
                        argv = [name]
                        for a in sub._actions:
                            if a.dest == "help" or a.nargs != "+" and (a.option_strings or a.nargs in ("?", "*")) and r.random() < .6:
                                continue
                            val = r.choice([str(x) for x in a.choices]) if a.choices else str(r.choice([0, 1, 3, -1])) if a.type is int else r.choice([word(), str(Path(d) / "x.txt"), "owner", "D1"])
                            argv += [*a.option_strings[:1], *([] if a.nargs == 0 else [val.replace("\x00", "")])]  # das Nullzeichen kann in keinem Terminalbefehl stehen
                        what, given, shown = f"stan {name}", " ".join(argv), io.StringIO()
                        with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown), contextlib.chdir(d):
                            try:
                                cli.main(argv)
                            except SystemExit:  # falsch benutzt: argparse erklärt es
                                pass
                        text = shown.getvalue()
                    if len(catch.got) == before and (m := RAW.search(text)):
                        catch.got.append(f"rohe Meldung {m[1]}: {text[max(0, m.start() - 60):m.end() + 80]}")
                except (Exception, Hangs) as exc:  # noqa: BLE001
                    catch.got.append(where(exc))
                signal.alarm(0)
                n += 1
                bad += [(what, why, given[:300]) for why in catch.got[before:]]
            cli._app = old
    out.put(("eingaenge", n, bad))
    out.close()
    out.join_thread()
    os._exit(0)


# ---------------- Dateien ----------------
def packed(parts: dict[str, str]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return out.getvalue()


def originals() -> dict[str, bytes]:
    from stan.documents.make import make
    md = "# Bericht\n\nEin Absatz mit **Fett** und Umlauten äöü.\n\n| Modul | Note |\n|---|---|\n| Statistik | 1,7 |\n| Recht | 2,3 |\n\n- eins\n- zwei\n"
    files = {f"a.{k}": make(k, md) for k in ("pdf", "docx", "xlsx")}
    A = "http://schemas.openxmlformats.org/drawingml/2006/main"
    files["a.pptx"] = packed({"ppt/presentation.xml": "<p/>", "ppt/slides/slide1.xml": f'<s xmlns:a="{A}"><a:p><a:r><a:t>Titel</a:t></a:r></a:p></s>',
                              "ppt/notesSlides/notesSlide1.xml": f'<s xmlns:a="{A}"><a:p><a:r><a:t>Notiz</a:t></a:r></a:p></s>'})
    files |= {"a.csv": b"Datum;Betrag\n01.02.2027;1.234,56\n02.02.2027;-3,10\n", "a.html": b"<html><body><h1>T</h1><table><tr><td>1</td></tr></table><p>x</p></body></html>",
              "a.md": md.encode(), "a.txt": "Grüße\n".encode("cp1252"), "a.json": b'{"a": [1, 2, {"b": null}]}'}
    mail = ("From: A <a@b.example>\nTo: c@d.example\nSubject: =?utf-8?q?Gr=C3=BC=C3=9Fe?=\nDate: Mon, 4 Jan 2027 10:00:00 +0100\nMIME-Version: 1.0\n"
            "Content-Type: text/plain; charset=utf-8\n\nHallo, Treffen am Montag.\n")
    ics = "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:1\nDTSTART:20270115T090000Z\nDTEND:20270115T100000Z\nSUMMARY:Zahnarzt\nEND:VEVENT\nEND:VCALENDAR\n"
    vcf = "BEGIN:VCARD\nVERSION:3.0\nFN:Erika Muster\nTEL:+49 431 1\nEMAIL:e@m.example\nEND:VCARD\n"
    epub = packed({"mimetype": "application/epub+zip", "META-INF/container.xml": '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>',
                   "c.opf": '<package><metadata/><manifest><item id="1" href="1.xhtml"/></manifest><spine><itemref idref="1"/></spine></package>',
                   "1.xhtml": "<html><body><h1>Kapitel 1</h1><p>Text</p></body></html>"})
    sys.path.insert(0, str(HERE.parent / "tests"))
    import samples
    files |= {name: build() for name, build in samples.ALL.items()}
    return files | {"a.eml": mail.encode(), "a.ics": ics.encode(), "a.vcf": vcf.encode(), "a.epub": epub, "a.zip": packed({"brief.txt": "Hallo", "t.csv": "a;b\n1;2\n"})}


def damage(data: bytes, r: random.Random) -> bytes:
    how = r.randint(0, 7)
    if how == 0:
        return data[:r.randint(0, len(data))]
    if how == 1:
        i = r.randint(0, len(data))
        return data[:i] + r.randbytes(r.randint(1, 200)) + data[i:]
    if how == 2 and data[:2] == b"PK":  # ein Teil im Inneren kaputt, die Hülle heil: der häufigste Fall bei echten Dateien
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as a, zipfile.ZipFile(out, "w") as b:
            names = a.namelist()
            hit = r.choice(names)
            for n in names:
                x = a.read(n)
                if n == hit:
                    if r.random() < 0.3:
                        continue
                    x = damage(x, r)
                b.writestr(n, x)
        return out.getvalue()
    if how == 3:
        i, j = sorted((r.randint(0, len(data)), r.randint(0, len(data))))
        return data[:i] + data[j:]
    if how == 4:
        return data.replace(*r.choice([(b"0", b"-"), (b"1", b"99999999999"), (b"<", b"&"), (b">", b""), (b"/", b"\x00"), (b"\n", b""), (b"a", b"\xff")]))
    if how == 5:
        i, j = sorted((r.randint(0, len(data)), r.randint(0, len(data))))
        return data[:j] + data[i:j] * r.randint(1, 5) + data[j:]
    x = bytearray(data)
    for _ in range(r.randint(1, 30)):
        if x:
            x[r.randrange(len(x))] = r.randrange(256)
    return bytes(x)


def files(seed: int, seconds: float, out) -> None:
    logging.disable(logging.CRITICAL)
    from stan.documents import office
    from stan.documents.parsers import ParseError, parse
    os.environ["PATH"], office.find = "/nirgends", lambda: None  # LibreOffice selbst wird hier nicht geprüft
    r, base = random.Random(seed), originals()
    watch()
    end, n, bad = time.monotonic() + seconds, 0, []
    while time.monotonic() < end:
        name = r.choice(list(base))
        data = damage(base[name], r)
        signal.alarm(SLOW)
        try:
            p = parse(data, name)
            for t in p.tables:
                assert all(len(row) <= len(t.columns) for row in t.rows), "Zeile breiter als die Tabelle"
            "".join(s.text for s in p.segments).encode("utf-8")
        except ParseError as exc:
            if type(exc.__cause__).__name__ == "GaveUp":  # der Helfer hing fest oder stürzte ab: STAN läuft weiter, die Datei bleibt aber ungelesen
                bad.append((name, where(exc), f"Saat {seed}, Nr. {n}"))
        except (Exception, Hangs) as exc:  # noqa: BLE001
            bad.append((name, where(exc), f"Saat {seed}, Nr. {n}"))
        signal.alarm(0)
        n += 1
    out.put(("dateien", n, bad))


# ---------------- Schreiben ----------------
def _markdown(r: random.Random) -> str:
    bits = ["# {}", "## {}", "- {}", "1. {}", "{}", "**{}**", "| {} | {} |", "|---|---|", "Notiz: {}", "![{}](D1)", "> {}", "```", "", "  - {}", "| {} |"]
    return "\n".join(re.sub(r"\{\}", lambda _: r.choice(WORDS), r.choice(bits)) for _ in range(r.randint(0, 40)))


def _chart(r: random.Random) -> str:
    from stan.documents.chart import KINDS, annotate, annotation, draw
    cell = lambda: r.choice([*WORDS, *DATES, None, 0, -5, 1e9, 1e-9, 3, 7.5, "1.234,56", "12 %"] if r.random() < 0.3 else [r.randint(-50, 5000), r.uniform(0, 1)])  # noqa: E731
    wide = r.randint(1, 6)
    rows = [[r.choice([f"P{i}", DATES[i % 9], i]) if j == 0 else cell() for j in range(wide)] for i in range(r.randint(0, 40))]
    try:
        png = draw([f"s{j}" for j in range(wide)], rows, r.choice(["", *KINDS]), r.choice(WORDS), r.choice(["", "€", "%", "kg", "x" * 50]))
    except ValueError:
        return "abgelehnt"
    assert png[:4] == b"\x89PNG" and annotation(annotate(png, "Zahlen")) == "Zahlen"
    return "bild"


def _table(r: random.Random) -> str:
    """Eine Änderung per Bedingung, verglichen mit derselben Änderung an einer einfachen Python-Liste."""
    import openpyxl
    from types import SimpleNamespace
    from stan.tables import change
    names = ["name", "wert", "ort"]
    odd = ["", ";", "'", "\n", "ü"]
    rows = [[f"n{i % 7}{r.choice(odd)}", r.randint(-99, 999), r.choice(["Kiel", "Köln, Süd", "a\"b", "007"])] for i in range(r.randint(1, 30))]
    kind = r.choice(["csv", "xlsx"])
    if kind == "csv":
        out = io.StringIO()
        csv.writer(out, delimiter=r.choice(";,")).writerows([names, *rows])
        data = out.getvalue().encode(r.choice(["utf-8", "cp1252", "utf-8-sig"]))
    else:
        wb, out = openpyxl.Workbook(), io.BytesIO()
        for row in [names, *rows]:
            wb.active.append(row)
        wb.save(out)
        data = out.getvalue()
    table = change.table_of(data, f"t.{kind}", kind, "Sheet")
    ds = SimpleNamespace(dataset_id="T1", sql_table="t", columns=[{"sql": n, "type": "REAL" if n == "wert" else "TEXT"} for n in names])
    n, how = r.randint(-99, 999), r.choice(["weg", "neu", "setzen"])
    sql = {"weg": f"DELETE FROM T1 WHERE wert > {n}", "neu": f"INSERT INTO T1 (name, wert) VALUES ('Neu', {n}), ('O''Neil', 1)", "setzen": f"UPDATE T1 SET wert = {n}, ort = 'Bonn' WHERE ort = 'Kiel'"}[how]
    want = {"weg": [x for x in rows if x[1] <= n], "neu": [*rows, ["Neu", n, ""], ["O'Neil", 1, ""]], "setzen": [[x[0], n, "Bonn"] if x[2] == "Kiel" else x for x in rows]}[how]
    ch = change.run(sql, ds, table, {})
    if ch:
        data = change.in_csv(data, table, ch) if kind == "csv" else change.in_xlsx(data, table, ch)[0]
    if kind == "csv":
        text = data.decode("utf-8-sig") if data[:3] == b"\xef\xbb\xbf" or _is_utf8(data) else data.decode("cp1252")
        got = list(csv.reader(io.StringIO(text), delimiter=text[text.index("name") + 4]))
    else:
        got = [["" if v is None else v for v in x] for x in openpyxl.load_workbook(io.BytesIO(data)).active.iter_rows(values_only=True)]
    assert [[str(v) for v in x] for x in got] == [[str(v) for v in x] for x in [names, *want]], f"{kind} {how}: Inhalt stimmt nicht"
    return how


def _is_utf8(data: bytes) -> bool:
    try:
        return bool(data.decode("utf-8")) or True
    except UnicodeDecodeError:
        return False


def _document(r: random.Random) -> str:
    from stan.documents.make import FORMATS, make
    from stan.documents.parsers import parse
    fmt = r.choice([f for f in FORMATS if f in ("pdf", "docx", "pptx", "xlsx", "csv")])
    try:
        data = make(fmt, _markdown(r), "", load=lambda ref: PNG)
    except ValueError:
        return "abgelehnt"
    parse(data, f"a.{fmt}")  # was STAN schreibt, muss er auch wieder lesen können
    return fmt


PNG = b""


def writes(seed: int, seconds: float, out) -> None:
    """Diagramme, Dokumente und Folien aus Unsinn, Tabellen per Bedingung ändern."""
    global PNG
    from stan.documents.chart import draw
    logging.disable(logging.CRITICAL)
    PNG = draw(["a", "b"], [["x", 1], ["y", 2]])
    r, end, n, bad = random.Random(seed), time.monotonic() + seconds, 0, []
    watch()
    while time.monotonic() < end:
        what, state = r.choice([_chart, _table, _table, _document]), r.getstate()
        signal.alarm(SLOW)
        try:
            what(r)
        except (Exception, Hangs) as exc:  # noqa: BLE001
            bad.append((what.__name__[1:], where(exc), f"Saat {seed}, Nr. {n}, {hash(state) % 10**6}"))
        signal.alarm(0)
        n += 1
    out.put(("schreiben", n, bad))


# ---------------- Rechnen ----------------
def term(r: random.Random, depth: int = 0) -> tuple[str, Fraction]:
    """Ein Ausdruck und sein genauer Wert, gerechnet in Brüchen."""
    if depth > 3 or r.random() < 0.3:
        x = r.choice([str(r.randint(0, 5000)), f"{r.randint(0, 999)}.{r.randint(0, 99):02d}", f"0.{r.randint(1, 9)}"])
        return x, Fraction(x)
    a, b = term(r, depth + 1), term(r, depth + 1)
    op = r.choice("+-*/")
    if op == "/" and b[1] == 0:
        op = "+"
    return f"({a[0]}{op}{b[0]})", {"+": a[1] + b[1], "-": a[1] - b[1], "*": a[1] * b[1], "/": a[1] / b[1] if b[1] else 0}[op]


def maths(seed: int, seconds: float, out) -> None:
    from stan.calc.finance import CalcError, run
    r, end, n, bad = random.Random(seed), time.monotonic() + seconds, 0, []
    while time.monotonic() < end and n < 60_000:
        text, true = term(r)
        if len(text) > 380:
            continue
        n += 1
        try:
            got = run("expression", {"expression": text})
            said = next(str(v) for k, v in got.items() if k in ("ergebnis", "result", "wert"))
            if abs(Fraction(said) - true) > max(Fraction(1, 10**8), abs(true) * Fraction(1, 10**9)):
                bad.append(("expression", "falsches Ergebnis", f"{text} = {float(true)}, gesagt {said}"))
        except CalcError as exc:
            bad.append(("expression", f"abgelehnt: {exc}", text))
        except Exception as exc:  # noqa: BLE001
            bad.append(("expression", where(exc), text))
    out.put(("rechnen", n, bad))


def bound(k: int, n: int) -> float:
    """Obere Grenze der Ausfallrate (95 %): was die Zahl der Versuche überhaupt belegen kann. Ohne Ausfall gilt die Dreierregel."""
    return (3.0 if k == 0 else k + 1.96 * k**0.5 + 2) / n if n else 1.0


def main() -> None:
    parts = {"werkzeuge": (tools, 2), "dateien": (files, 1), "schreiben": (writes, 1), "rechnen": (maths, 1), "eingaenge": (entrances, 2)}
    q, jobs = mp.Queue(), []
    for i, (name, (fn, copies)) in enumerate(parts.items()):
        if args.teil in (None, name):
            jobs += [mp.Process(target=fn, args=(args.saat * 1000 + i * 100 + c, args.sekunden, q)) for c in range(copies)]
    for j in jobs:
        j.start()
    got = [q.get(timeout=args.sekunden + 3 * SLOW) for _ in jobs]
    for j in jobs:
        j.join()
    report = {}
    for name in parts:
        rows = [g for g in got if g[0] == name]
        if not rows:
            continue
        n, bad = sum(g[1] for g in rows), [b for g in rows for b in g[2]]
        kinds = collections.Counter((b[0], b[1]) for b in bad)
        places = {re.sub(r": .*", "", why) for _, why in kinds}
        report[name] = {"versuche": n, "ausfaelle": len(bad), "verschiedene_fehler": len(places), "rate": len(bad) / n if n else None, "hoechstens": bound(len(bad), n)}
        print(f"{name:<10} {n:>7} Versuche, {len(bad):>5} Ausfälle ({100 * len(bad) / max(1, n):.3f} %, höchstens {100 * bound(len(bad), n):.3f} %), {len(places)} verschiedene Stellen")
        if args.zeigen:
            for (what, why), c in kinds.most_common(40):
                example = next(b[2] for b in bad if (b[0], b[1]) == (what, why))
                print(f"   {c:>4}x {what}: {why}\n         {example[:220]!r}")
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
