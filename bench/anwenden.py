"""Verknüpftes Wissen anwenden: Liegt dem Modell beim Arbeiten vor, was STAN an anderer Stelle längst weiß?

    python bench/anwenden.py [--tree andere/fassung] [--saat 1] [--nur mail,liste] [--json datei]

Ein STAN mit rund 330 Einträgen: Kontakte, Termine, Verträge, Bewerbungen, Dokumente, Ereignisse. Dann kommt Arbeit, die davon etwas braucht, ohne es zu sagen: eine Mail von jemandem, dessen
Firma im Kalender steht; ein Listeneintrag mit einem Firmennamen; ein Ablauf, ein Auftrag, eine Prüfung, eine Frage im Chat. Gemessen wird für jeden Weg, ob die nötige Angabe in dem steht,
was das Modell zu lesen bekommt, bevor es zum ersten Mal schreibt, und wie viele Zeichen das kostet. Dazu Arbeit, zu der nichts passt: Dort darf nichts dazukommen.
Ob das Modell die Angabe dann auch nutzt, misst das nicht.
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--saat", type=int, default=1)
ap.add_argument("--je", type=int, default=12)
ap.add_argument("--nur", default="")
ap.add_argument("--json")
args = ap.parse_args()
sys.path[:0] = [args.tree, str(HERE)]
import stan  # noqa: E402

assert Path(stan.__file__).resolve().is_relative_to(Path(args.tree).resolve())
logging.disable(logging.CRITICAL)
from spielmodell import attach  # noqa: E402
from stan.evaluate import Env  # noqa: E402
from stan.services.worker import Worker  # noqa: E402
from stan.util import BERLIN, fold  # noqa: E402

R = random.Random(args.saat)
A, B = "b br d dr f fl g gr h j k kl l m n p r s sch st t tr v w z".split(), "a e i o u au ei".split()


def word(n: int = 3) -> str:
    return "".join(R.choice(A) + R.choice(B) for _ in range(n)).capitalize() + R.choice("nrlst")


def fill(e) -> list[dict]:
    """Der Bestand, und zu jeder Firma, was zusammengehört."""
    app, firms = e.app, []

    def run(op: str, a: dict) -> None:
        if not (r := app.executor.run(op, a, role="owner")).ok:
            raise SystemExit(f"{op}: {r.message}")
    now = datetime.now(BERLIN).replace(minute=0, second=0, microsecond=0)
    for i in range(60):
        f = {"firma": word(), "name": f"{word(2)} {word(3)}", "telefon": f"0431 {R.randint(100000, 999999)}", "raum": f"Raum {R.randint(100, 999)}{R.choice('abcdef')}",
             "tag": now + timedelta(days=R.randint(2, 60)), "stelle": f"{word(2)}planer"}
        f["mail"] = f"{fold(f['name'].split()[1])}@{fold(f['firma'])}.example"
        run("contact.upsert", {"contact_id": f"kontakt_{i}", "data": {"name": f["name"], "firma": f["firma"], "mail": f["mail"], "telefon": f["telefon"]}})
        for title, where in ((f"Gespräch {f['firma']}", f["raum"]), (f"{word()} {word()}", word())):
            app.google.ref("event", f"ev{i}{title}", {"title": title, "start": f["tag"].isoformat(), "when": f"{f['tag']:%d.%m.%Y %H:%M}", "location": where})
        app.applications.add(f["firma"], f["stelle"], "beworben")
        app.contracts.add(word())
        run("event.append", {"date": f"2026-{R.randint(1, 12):02}-{R.randint(1, 28):02}", "type": "other", "domain": "studium", "description": f"{word()} mit {word()} besprochen"})
        firms.append(f)
    return firms


# Weg -> (Arbeit anlegen, was das Modell dafür vor sich haben muss)
def mail(e, f, i):
    e.g.add_mail(f"m{i}", f"{f['name']} <{f['mail']}>", "Unser Termin", "Guten Tag,\n\npasst es Ihnen dann wie besprochen? Und wo treffen wir uns noch einmal?\n\nViele Grüße")
    e.app.cfg.google.auto_drafts = True
    e.app.ledger.add("mail_triage", {"mail": next(m["handle"] for m in e.app.google.mail_list("in:inbox", 40) if f["mail"] in str(m))}, priority=4)
    return [f["raum"], f"{f['tag']:%d.%m.%Y}"]


def liste(e, f, i):
    from stan.services import worklist
    e.app.ledger.add("work_list", worklist.new("Briefe", [f"Brief an {f['firma']}, bedanken und den Termin bestätigen"], "Schreib je Eintrag den Text des Briefs, mit Ansprechpartner.", None, words=""), priority=4)
    return [f["name"], f"{f['tag']:%d.%m.%Y}"]


def ablauf(e, f, i):
    if not e.app.skills.get("zusage"):
        e.app.skills.save({"name": "zusage", "title": "Zusage schreiben", "goal": "Eine kurze Zusage", "input": "Anlass", "trigger": ["zusage"], "documents": [],
                           "steps": [{"title": "Schreiben", "instruction": "Schreib die Zusage mit Ansprechpartner und Tag.", "uses": ["eingabe"]}]})
    e.app.ledger.add("skill_run", {"name": "zusage", "input": f"Zusage für das Gespräch bei {f['firma']}", "documents": [], "conv_id": e.conv().conv_id}, priority=4)
    return [f["name"], f"{f['tag']:%d.%m.%Y}"]


def auftrag(e, f, i):
    from stan.services import job
    job.start(e.app, f"Bereite mich auf das Gespräch bei {f['firma']} vor.", e.conv(), words="")
    return [f"{f['tag']:%d.%m.%Y}", f["name"], f["stelle"]]


def pruefung(e, f, i):
    c = e.app.checks.create({"title": f"Stand {f['firma']}", "instruction": f"Sieh nach, ob sich bei {f['firma']} etwas getan hat.", "kind": "once", "date": "2027-06-01", "time": "18:00"}, e.conv().conv_id)
    e.app.ledger.add("check_run", {"check_id": c["id"], "manual": True}, priority=4, max_attempts=1)
    return [f["stelle"], f"{f['tag']:%d.%m.%Y}"]


def chat(e, f, i):
    e.app.agent.handle(e.conv(), R.choice([f"Wen kann ich bei {f['firma']} anrufen und wann bin ich da?", f"wann ist das gespräch bei {f['firma'].lower()} und wer ist da mein ansprechpartner"]))
    return [f"{f['tag']:%d.%m.%Y}", f["name"]]


def person(e, f, i):
    e.app.agent.handle(e.conv(), f"Sag {f['name']} Bescheid, dass ich mich verspäte.")
    return [f["mail"], f["raum"]]


def ohne(e, f, i):
    """Nichts im Bestand passt."""
    e.app.agent.handle(e.conv(), R.choice([f"Was hältst du von {word()}?", "Schreib mir ein Gedicht über den Herbst", "Wie lange kocht man Kartoffeln?", f"Übersetze: {word()} ist schön"]))
    return []


WAYS = {"Mail": mail, "Liste": liste, "Ablauf": ablauf, "Auftrag": auftrag, "Prüfung": pruefung, "Chat": chat, "Chat, Person": person, "nichts Passendes": ohne}
MARK = ("Aus deinem eigenen Notizbuch", "Vorab gefundene Belege")


def measure(name: str, firms: list, e) -> dict:
    need = there = whole = chars = blocks = 0
    took = []
    for i in range(args.je):
        f, first = firms[(i * 7 + len(name)) % len(firms)], []

        def act(props, schema, messages, body):
            first.append("\n".join(m["content"] for m in messages if isinstance(m["content"], str)))
        attach(e.app, act)
        t0 = time.perf_counter()
        want = WAYS[name](e, f, f"{name}{i}")
        if not first:
            for _ in range(3):
                if got := e.app.ledger.acquire("b", kinds=["mail_triage", "work_list", "skill_run", "job", "check_run"], lease_s=600):
                    Worker(e.app).run_task(*got)
                if any(f["firma"] in x or fold(f["firma"]) in x for x in first):
                    break
            for t in e.app.ledger.unfinished().values():
                e.app.ledger.set_status(t.task_id, "cancelled")
        took.append(time.perf_counter() - t0)
        seen = first[0] if name in ("Chat", "Chat, Person", "nichts Passendes", "Auftrag", "Prüfung", "Mail") else next((x for x in first if "Erledige ihn jetzt" in x or "Schritt 1 von" in x), first[0] if first else "")
        got = [w in seen for w in want]
        need, there, whole = need + len(want), there + sum(got), whole + (bool(want) and all(got))
        block = next((seen[seen.index(m):].split("\n\n")[0] for m in MARK if m in seen), "")
        chars, blocks = chars + len(block), blocks + bool(block)
    return {"weg": name, "arbeiten": args.je, "angaben": need, "davon_da": there, "alles_da": whole, "zeichen": round(chars / args.je), "mit_absatz": blocks, "s_je_arbeit": round(sum(took) / len(took), 3)}


def main() -> None:
    out = []
    for name in WAYS:
        if args.nur and name.lower() not in args.nur.lower().split(","):
            continue
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            e = Env(Path(folder) / "stan")
            out.append(measure(name, fill(e), e))
        x = out[-1]
        print(f"{x['weg']:18} nötige Angaben da: {x['davon_da']:3} von {x['angaben']:3}   alles da: {x['alles_da']:3} von {x['arbeiten']}   {x['zeichen']:5} Zeichen dazu, in {x['mit_absatz']} von {x['arbeiten']}", flush=True)
    real = [x for x in out if x["angaben"]]
    if real:
        print(f"zusammen: {sum(x['davon_da'] for x in real)} von {sum(x['angaben'] for x in real)} Angaben, alles da bei {sum(x['alles_da'] for x in real)} von {sum(x['arbeiten'] for x in real)} Arbeiten")
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
