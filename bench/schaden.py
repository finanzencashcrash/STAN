"""Beschädigte Dateien: Übersteht STAN jede einzelne kaputte Datei in seinem Datenordner und in seinen Einstellungen?

    python bench/schaden.py [--tree andere/fassung] [--nur wort] [--teil 0/4] [--json datei] [--zeigen]

Ein STAN mit Gedächtnis, Terminen, Verlauf, Dokumenten, Erinnerungen, Verträgen und einem eigenen Ablauf läuft einen Tag lang und wird beendet. Dann wird eine einzige Datei beschädigt: geleert, in der
Mitte abgeschnitten, mit Müll überschrieben, gelöscht oder (bei YAML und JSON) mit einem Wert an der falschen Stelle versehen. Danach startet er neu. Er muss anlaufen, auf eine Nachricht antworten, eine
fällige Erinnerung zustellen, und was er sich gemerkt hatte, muss noch da sein. Fehlt etwas, muss er es von sich aus sagen. Gespielt sind nur Modell, WhatsApp und Google.
"""

from __future__ import annotations

import argparse
import collections
import copy
import json
import logging
import random
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--nur", default="")
ap.add_argument("--teil", default="0/1")
ap.add_argument("--json")
ap.add_argument("--zeigen", action="store_true")
ap.add_argument("--saat", type=int, default=0)
ap.add_argument("--ohne-netz", action="store_true", help="Selbstheilung aus: Was halten die Leser allein aus?")
args = ap.parse_args()
sys.path[:0] = [args.tree, str(HERE), str(HERE.parent / "tests")]
import stan  # noqa: E402

assert Path(stan.__file__).resolve().is_relative_to(Path(args.tree).resolve())
logging.disable(logging.CRITICAL)
from conftest import FakeLLM  # noqa: E402
from stan import evaluate, sandbox  # noqa: E402
from stan.app import App  # noqa: E402

if args.ohne_netz:
    from stan.ops import keep
    keep.root = keep.settings = lambda *_: None
from stan.channels.base import Inbound  # noqa: E402
from stan.services.worker import Worker  # noqa: E402
from stan.util import BERLIN  # noqa: E402

import httpx  # noqa: E402
import yaml  # noqa: E402

ME = "491700000001"
REMEMBERED = {"gedächtnis": "Nussallergie", "aufgabe": "Reifen wechseln", "erinnerung": "Tabletten nehmen", "vertrag": "Fitnessstudio", "verlauf": "Wie war das mit der Balkontür", "dokument": "Mietvertrag",
              "ablauf": "wochenbericht", "ereignis": "Klausur bestanden", "prüfaufgabe": "Preis ansehen"}


def fill(e) -> None:
    """Ein Tag, an dem einiges zusammenkommt."""
    run = lambda op, a: (r := e.app.executor.run(op, a, role="owner")).ok or sys.exit(f"{op}: {r.message}")
    run("fact.add", {"text": "Nussallergie seit der Kindheit"})
    run("active.add", {"section": "Aufgaben", "text": "Reifen wechseln"})
    run("event.append", {"date": "2026-12-01", "type": "exam", "domain": "studium", "description": "Klausur bestanden"})
    e.app.reminders.create("owner", "Tabletten nehmen", datetime.now(BERLIN) + timedelta(days=2), "daily")
    e.app.reminders.create("owner", "Müll rausbringen", datetime.now(BERLIN) + timedelta(minutes=1))
    e.app.db.conn.execute("UPDATE reminders SET due_ts=? WHERE text LIKE 'Müll%'", (int(time.time()) + 3,))
    e.app.contracts.add("Fitnessstudio")
    e.app.checks.create({"title": "Preis ansehen", "instruction": "Sieh nach dem Preis.", "kind": "daily", "time": f"{datetime.now(BERLIN) - timedelta(hours=1):%H:%M}"}, e.conv().conv_id)
    e.app.skills.save({"name": "wochenbericht", "title": "Wochenbericht", "goal": "Die Woche in fünf Sätzen", "input": "Zeitraum", "steps": [{"title": "Schreiben", "instruction": "Fasse die Woche zusammen."}]})
    for i in range(6):
        e.app.sessions.add(e.conv().conv_id, "user", f"Wie war das mit der Balkontür, Teil {i}?")
        e.app.sessions.add(e.conv().conv_id, "assistant", "Die klemmt bei Regen.")
    w = Worker(e.app)
    for _ in range(3):
        w.timers()
        w.jobs()


def close(app) -> None:
    def tried(fn):
        try:
            return fn()
        except Exception:
            return None
    for x in filter(None, (app.db, tried(lambda: app.sessions), tried(lambda: app.channels.post), *app.__dict__.get("_search", {}).values(), getattr(app, "keep", None))):
        try:
            x.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass
        try:
            x.close() if hasattr(x, "_hand") else x.conn.close()
        except Exception:
            pass


def wrong(data, rng):
    """Ein Wert an der falschen Stelle: Zahl statt Liste, Text statt Zahl."""
    spots = []

    def walk(x, path):
        spots.append(path)
        for k, v in x.items() if isinstance(x, dict) else enumerate(x) if isinstance(x, list) else ():
            walk(v, [*path, k])
    walk(data, [])
    path = rng.choice([s for s in spots if s] or [[]])
    if not path:
        return ["falsch"]
    out = copy.deepcopy(data)
    at = out
    for k in path[:-1]:
        at = at[k]
    was = at[path[-1]]
    at[path[-1]] = rng.choice([x for x in ("Unsinn", 7, ["a", 3], {"b": None}, None, True) if type(x) is not type(was)])
    return out


def damage(p: Path, kind: str, rng) -> bool:
    data = p.read_bytes()
    if kind == "weg":
        p.unlink()
    elif kind == "leer":
        p.write_bytes(b"")
    elif kind == "halb":
        p.write_bytes(data[:len(data) // 2])
    elif kind == "müll":
        a = len(data) // 3
        p.write_bytes(data[:a] + rng.randbytes(max(16, len(data) // 3)) + data[2 * a:])
    else:
        try:
            tree = yaml.safe_load(data)
        except yaml.YAMLError:
            return False
        if not isinstance(tree, (dict, list)) or not tree:
            return False
        bad = wrong(tree, rng)
        p.write_text(json.dumps(bad) if p.suffix == ".json" else yaml.safe_dump(bad, allow_unicode=True), encoding="utf-8")
    return p.exists() is (kind == "weg") or not p.exists() or p.read_bytes() != data


def there(app) -> dict:
    """Was er noch weiß."""
    def look(fn):
        try:
            return str(fn())
        except Exception as exc:
            return f"Fehler {type(exc).__name__}"
    conv = lambda: app.sessions.get_or_create("whatsapp", ME, "owner", "owner").conv_id
    all_ = {"gedächtnis": look(lambda: app.memory.facts()), "aufgabe": look(lambda: app.memory.open_items()), "erinnerung": look(lambda: app.reminders.list("owner")), "vertrag": look(lambda: app.contracts.list()),
            "verlauf": look(lambda: app.sessions.history(conv(), 50)), "dokument": look(lambda: [d["title"] for d in app.documents.list("owner")]), "ablauf": look(lambda: app.skills.list()),
            "ereignis": look(lambda: app.memory.events()), "prüfaufgabe": look(lambda: app.checks.list())}
    return {k: REMEMBERED[k] in v for k, v in all_.items()}


def trial(base: Path, google: dict, victim: str, kind: str, rng, full: dict) -> str:
    folder = Path(tempfile.mkdtemp(prefix="schaden"))
    app = None
    try:
        shutil.copytree(base, folder / "x")
        cfg = folder / "x" / "cfg" / "stan.yaml"
        cfg.write_text(cfg.read_text().replace(str(base), str(folder / "x")))
        try:  # er lief hier schon einmal
            from stan.ops import keep
            (k := keep.settings(cfg)) and k.close()
        except ImportError:
            pass
        if not damage(folder / "x" / victim, kind, rng):
            return "–"
        net, wa = sandbox.FakeNet(), sandbox.FakeWhatsApp()
        net.google.__dict__.update(copy.deepcopy(google))
        net.google.expected = 0
        try:
            import os
            os.environ["STAN_ROOT"] = str(folder / "x" / "root") if victim.endswith("stan.yaml") and args.tree != str(HERE.parent) else ""
            if not os.environ["STAN_ROOT"]:
                del os.environ["STAN_ROOT"]
            app = App.from_config(str(cfg))
            app.http_transport = httpx.MockTransport(net.handler)
            app.__dict__["llm"] = llm = FakeLLM()
            llm.steps = [{"action": "answer", "text": "Moin zurück."}] * 3
            app.web._check_url = lambda url: url
            wa.replier = lambda to: (lambda text: wa.send_text(to, text))
            app.channels.register("whatsapp", wa)
            app.warm_done = True
            w = Worker(app)
            getattr(w, "resume", app.ledger.release_all)()
            app.channels.resume()
        except Exception as exc:
            return f"startet nicht: {type(exc).__name__}: {str(exc)[:90]}"
        app.channels.submit(Inbound("whatsapp", ME, "Moin", message_id="neu", reply_to=ME), wa.replier(ME))
        end = time.monotonic() + 8
        while time.monotonic() < end and not any("Moin zurück" in t for t in wa.texts):
            time.sleep(0.01)
        if not any("Moin zurück" in t for t in wa.texts):
            return f"antwortet nicht: {[t[:90] for t in wa.texts][:2]}"
        app.db.conn.execute("DELETE FROM meta WHERE key LIKE 'tick:%'")
        app.db.conn.execute("UPDATE reminders SET due_ts=? WHERE text LIKE 'Müll%'", (int(time.time()) - 5,)) if app.db.one("SELECT 1 FROM sqlite_master WHERE name='reminders'") else None
        try:
            for _ in range(3):
                w.timers()
                w.jobs()
        except Exception as exc:
            return f"Uhr steht: {type(exc).__name__}: {str(exc)[:90]}"
        now = there(app)
        lost = [k for k, v in now.items() if full[k] and not v]
        if not any("Müll rausbringen" in t for t in wa.texts):
            lost.append("fällige Erinnerung")
        said = [t for t in wa.texts if re.search(r"beschädigt|kaputt|nicht lesbar|unleserlich|Schaden", t)]
        if lost:
            return f"{'verloren und gesagt' if said else 'still verloren'}: {', '.join(lost)}"
        return ""
    finally:
        if app:
            close(app)
        shutil.rmtree(folder, ignore_errors=True)


def main() -> None:
    t0, base = time.monotonic(), Path(tempfile.mkdtemp(prefix="schadenb"))
    e = evaluate.Env(base / "v", llm=FakeLLM())
    e.wa.replier = lambda to: (lambda text: e.wa.send_text(to, text))
    fill(e)
    full, google = there(e.app), copy.deepcopy(dict(e.g.__dict__))
    if not all(full.values()):
        sys.exit(f"Vorlage unvollständig: {full}")
    close(e.app)
    base = base / "v"
    files = sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file() and not p.name.endswith(("-shm", "-wal")) and args.nur in str(p))
    todo = [(f, k, n) for f in files for k in ("leer", "halb", "müll", "weg", *(["typ"] * 6 if f.endswith((".yaml", ".json")) else [])) for n in [0]]
    i, n = map(int, args.teil.split("/"))
    out, kinds = [], collections.Counter()
    for j, (f, k, _) in enumerate(todo):
        if j % n != i:
            continue
        got = trial(base, google, f, k, random.Random(j + 10_000 * args.saat), full)
        if got == "–":
            continue
        kinds[got.split(":")[0] or "gut"] += 1
        out.append((f, k, got))
        if got and args.zeigen:
            print(f"  {re.sub(r'[0-9a-f]{64}', '…', f)} {k}: {got}", flush=True)
    shutil.rmtree(base.parent, ignore_errors=True)
    bad = sum(v for k, v in kinds.items() if k not in ("gut", "verloren und gesagt"))
    print(f"\n{len(files)} Dateien, {len(out)} Schäden, {bad} nicht überstanden = {100 * bad / max(1, len(out)):.1f} %  {dict(kinds)}  ({time.monotonic() - t0:.0f} s)")
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
