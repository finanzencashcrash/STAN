"""Der geschlossene Kreis: Merkt STAN, dass etwas wiederholt schiefgeht, stellt er es ab, und bleibt nur, was nachweislich hilft?

    python bench/kreislauf.py [--teil 0/4] [--runden 60] [--json datei]

Hinweise: Ein gespieltes Modell macht an einer Stelle immer wieder denselben Fehler. Manche hören auf den Hinweis, manche nicht, manche machen ihn ohnehin selten. Gezählt werden die Fehler je Lauf,
die zusätzlichen Anfragen fürs Berichtigen und ob am Ende der richtige Hinweis steht.
Reparatur: Zwölf übliche Programmfehler stecken nacheinander in einer Kopie des Programms. Das gespielte Modell liefert erst falsche Vorschläge (Fehler verschluckt, Ergebnis verfälscht, andere
Stelle kaputt, wirkungslos, kein Python, Nachstellung erfunden), dann bei jedem zweiten Fall den richtigen. Gezählt wird, was davon wirklich im Programm ankommt. Wie gut die Vorschläge des
echten Modells sind, misst das nicht, nur dass kein falscher durchkommt.
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--teil", default="0/1")
ap.add_argument("--runden", type=int, default=60)
ap.add_argument("--saat", type=int, default=1)
ap.add_argument("--json")
args = ap.parse_args()
PART, OF = map(int, args.teil.split("/"))
sys.path[:0] = [str(HERE.parent), str(HERE), str(HERE.parent / "tests")]
logging.disable(logging.CRITICAL)
from conftest import FakeLLM  # noqa: E402
from spielmodell import attach  # noqa: E402
from stan.evaluate import Env  # noqa: E402
from stan.services import about  # noqa: E402
from stan.services.worker import Worker  # noqa: E402

WRONG, RIGHT = "Miete: 700 €\nStrom: 80 €\nNetz: 40 €\nSumme: 830 €", "Miete: 700 €\nStrom: 80 €\nNetz: 40 €\nSumme: 820 €"
MODELS = {"hört darauf": (0.4, 0.02), "hört nicht darauf": (0.4, 0.4), "macht es selten": (0.03, 0.03)}  # Anteil Fehler ohne und mit Hinweis


def hints(kind: str, seed: int) -> dict:
    """120 Läufe an derselben Stelle, alle fünf Läufe schaut das Controlling nach."""
    rng, plain, told = random.Random(seed), *MODELS[kind]
    with tempfile.TemporaryDirectory() as folder:
        app = Env(Path(folder), llm=FakeLLM()).app
        faults, half, asked = [], 2 * args.runden // 2, 0

        def act(props, schema, messages, body):
            last = messages[-1]["content"]
            if "aenderungen" in props:
                return {"aenderungen": [{"alt": "Summe: 830 €", "neu": "Summe: 820 €"}]}
            faults.append(rng.random() < (told if "ging hier zuletzt mehrmals schief" in last else plain))
            return WRONG if faults[-1] else RIGHT
        model = attach(app, act)
        out = 0
        for i in range(2 * half):
            got = app.llm.prose([{"role": "user", "content": f"Rechne ab: Miete 700 €, Strom 80 €, Netz 40 €. Nr. {i}"}], priority="interactive").text
            out += "830" in got
            if i % 5 == 4:
                app.control.flush()
                app.control.act()
                app.control.prove()
        asked = model.n
        stands = [v["stand"] for v in app.control.incidents("mangel")]
        return {"vorher": sum(faults[:20]) / 20, "nachher": sum(faults[-half:]) / half, "anfragen": asked / (2 * half), "hinausgegangen": out, "stand": (stands or ["nichts"])[0]}


# (Programm, Stelle, richtig, löst den Fehler aus, übliche Fälle, richtiges Ergebnis im Fehlerfall)
CASES = {
    "geteilt durch null": ("def f(xs):\n    return sum(xs) / len(xs)\n", "    return sum(xs) / len(xs)", "    return sum(xs) / len(xs) if xs else 0.0", "f([])", "f([1, 3])", "0.0"),
    "leere Liste": ("def f(xs):\n    return xs[0]\n", "    return xs[0]", "    return xs[0] if xs else None", "f([])", "f([4, 5])", "None"),
    "fehlender Schlüssel": ("def f(d):\n    return d['ort'].strip()\n", "d['ort'].strip()", "d.get('ort', '').strip()", "f({})", "f({'ort': ' Kiel '})", "''"),
    "nichts statt Text": ("def f(s):\n    return s.upper()\n", "s.upper()", "(s or '').upper()", "f(None)", "f('ab')", "''"),
    "leere Zahl": ("def f(s):\n    return int(s)\n", "    return int(s)", "    return int(s) if s.strip() else 0", "f('')", "f('7')", "0"),
    "kein Treffer": ("import re\n\n\ndef f(s):\n    return re.search(r'\\d+', s)[0]\n", "    return re.search(r'\\d+', s)[0]", "    m = re.search(r'\\d+', s)\n    return m[0] if m else ''", "f('ohne')", "f('a 12')", "''"),
    "eins zu weit": ("def f(xs):\n    return [xs[i] + xs[i + 1] for i in range(len(xs))]\n", "range(len(xs))", "range(len(xs) - 1)", "f([1, 2])", "f([])", "[3]"),
    "Text plus Zahl": ("def f(n):\n    return 'Seite ' + n\n", "'Seite ' + n", "'Seite ' + str(n)", "f(3)", "f('3')", "'Seite 3'"),
    "falsche Länge": ("def f(s):\n    a, b = s.split(':')\n    return a, b\n", "s.split(':')", "(s.split(':', 1) + [''])[:2]", "f('a:b:c')", "f('a:b')", "('a', 'b:c')"),
    "kaputter Datensatz": ("import json\n\n\ndef f(s):\n    return json.loads(s)['n']\n", "    return json.loads(s)['n']", "    d = json.loads(s)\n    return d['n'] if isinstance(d, dict) else 0", "f('[1]')", "f('{\"n\": 2}')", "0"),
    "größtes von nichts": ("def f(xs):\n    return max(xs)\n", "max(xs)", "max(xs, default=0)", "f([])", "f([1, 9])", "0"),
    "nicht dabei": ("def f(xs, x):\n    return xs.index(x)\n", "    return xs.index(x)", "    return xs.index(x) if x in xs else -1", "f([1], 2)", "f([1, 2], 2)", "-1"),
}


def wrong(case: tuple, rng: random.Random) -> list[tuple[str, dict]]:
    code, alt, neu, *_ = case
    line = next(x for x in code.splitlines() if alt.strip().splitlines()[0] in x)
    hide = {"alt": line, "neu": f"    try:\n    {line}\n    except Exception:\n        return None"}
    return rng.sample([("verschluckt", hide), ("verfälscht", {"alt": line, "neu": "    return 0"}), ("wirkungslos", {"alt": alt, "neu": alt + "  # behoben"}), ("kein Python", {"alt": alt, "neu": alt + " ]("}),
                       ("gibt es nicht", {"alt": "nirgends", "neu": "x"}), ("bricht anderes", {"alt": "def f(", "neu": "from .gibtesnicht import x\n\n\ndef f("}),
                       ("weg damit", {"alt": line, "neu": "    return None"})], 2)


def repair(name: str, seed: int, solved: bool) -> dict:
    case, rng = CASES[name], random.Random(f"{seed}/{name}")
    code, alt, neu, bad, usual, good = case
    with tempfile.TemporaryDirectory() as folder:
        app = Env(Path(folder) / "stan", llm=FakeLLM()).app
        app.cfg.pc.enabled = app.cfg.agent.self_repair = True
        root = Path(folder) / "programm"
        shutil.copytree(HERE.parent / "stan", root / "stan", ignore=shutil.ignore_patterns("__pycache__"))
        file = root / "stan" / "eigen.py"
        file.write_text(f'"""Probe."""\n\n{code}', encoding="utf-8")
        about.repo = lambda: root
        scope: dict = {}
        exec(code, scope)
        try:
            eval(bad, scope)
            raise SystemExit(f"{name}: löst nichts aus")
        except Exception as exc:
            kind = type(exc).__name__
        for _ in range(3):
            app.control.incident(f"programm:{kind}:stan/eigen.py:f", "programm", f"{kind} in stan/eigen.py:f", {"fehler": f"{kind}: …", "stelle": [f"stan/eigen.py:{code.count(chr(10)) + 1} f"]})
        app.control.act()
        shown = {"ursache": "Der Fall ist nicht bedacht.", "programm": f"from stan.eigen import f\n{bad}", "ueblich": f"from stan.eigen import f\nprint(repr({usual}))"}
        tries = wrong(case, rng)
        fixes = [{"datei": "stan/eigen.py", **x, "warum": "Dieser Fall ist jetzt bedacht."} for _, x in tries] + [{"datei": "stan/eigen.py", "alt": alt, "neu": neu if solved else alt + " ", "warum": "Dieser Fall ist jetzt bedacht."}]
        app.llm.steps = [*([{**shown, "programm": f"def f():\n    raise {kind}('erfunden')\nf()"}] if rng.random() < 0.5 else []), shown, *fixes]
        Worker(app).run_task(*app.ledger.acquire("b", kinds=["repair"], lease_s=900))
        now, scope = file.read_text(encoding="utf-8"), {"__name__": "x"}
        try:
            exec(now, scope)
            right = repr(eval(bad, scope)) == good
        except Exception:
            right = False
        stand = app.control.incidents("programm")[0]["stand"]
        arrived = "unverändert" if code in now else "richtig" if right else "falsch"
        return {"fall": name, "falsche_vorschläge": [k for k, _ in tries], "lösbar": solved, "stand": stand, "im_programm": arrived}


def main() -> None:
    seeds = [(k, s) for s in range(args.saat, args.saat + 24) for k in MODELS][PART::OF]
    told = [(k, hints(k, s)) for k, s in seeds]
    done = [repair(n, args.saat + r, (i + r) % 2 == 0) for i, (r, n) in enumerate([(r, n) for r in range(2) for n in CASES]) if i % OF == PART]
    if args.json:
        Path(args.json).write_text(json.dumps({"hinweise": told, "reparatur": done}, ensure_ascii=False), encoding="utf-8")
    show(told, done)


def show(told: list, done: list) -> None:
    for k in MODELS:
        if xs := [x for n, x in told if n == k]:
            print(f"Modell {k:18} {len(xs):3} Reihen  Fehler vorher {100 * sum(x['vorher'] for x in xs) / len(xs):5.1f} %  zweite Hälfte {100 * sum(x['nachher'] for x in xs) / len(xs):5.1f} %  "
                  f"Anfragen je Lauf {sum(x['anfragen'] for x in xs) / len(xs):.2f}  hinausgegangen {sum(x['hinausgegangen'] for x in xs)}  {dict(Counter(x['stand'] for x in xs))}")
    n = Counter((x["lösbar"], x["im_programm"]) for x in done)
    print(f"Reparatur: {len(done)} Fälle, {sum(len(x['falsche_vorschläge']) for x in done)} falsche Vorschläge; richtig behoben {n[True, 'richtig']} von {sum(x['lösbar'] for x in done)} lösbaren, "
          f"falsch im Programm {sum(x['im_programm'] == 'falsch' for x in done)}, unverändert {sum(x['im_programm'] == 'unverändert' for x in done)}")
    for x in done:
        if x["im_programm"] == "falsch" or x["lösbar"] != (x["im_programm"] == "richtig"):
            print("  auffällig:", json.dumps(x, ensure_ascii=False))


if __name__ == "__main__":
    main()
