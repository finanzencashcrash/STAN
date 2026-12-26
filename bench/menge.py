"""Was kostet ein Auftrag über sehr viele Dinge? Dieselben Aufträge mit zwei Fassungen, gerechnet mit den Geschwindigkeiten des Ziel-PCs (bench/sim.py).

    python bench/menge.py [--mails 300] [--tree andere/fassung] [--json datei]

- summe:   „Wie viel habe ich laut den Rechnungsmails bezahlt?“ Der Betrag steht im Text jeder Mail.
- urteil:  „Welche Mails sind Absagen?“ Das muss das Modell je Mail beurteilen.
- täglich: die Summe als Prüfaufgabe, jeden Tag von selbst.

Was das Modell entscheidet, steht im Drehbuch: mit dem Werkzeug „programm“, falls die Fassung es hat, sonst Mail für Mail. Prompts, Runden, Notizen, Werkzeuge und
Programme laufen echt. Gezählt werden die Token, die das Modell liest und schreibt. Ob es in Wirklichkeit so klug vorgeht, zeigt nur ein Lauf mit dem Modell.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--mails", type=int, default=300)
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--json")
args = ap.parse_args()
sys.path[:0] = [args.tree, str(HERE)]

from sim import SimLLM  # noqa: E402

import stan  # noqa: E402

assert Path(stan.__file__).resolve().is_relative_to(Path(args.tree).resolve())
from stan import evaluate  # noqa: E402
from stan.agent.tools import TOOLS, TurnContext, run_tool  # noqa: E402
from stan.services import checks, job  # noqa: E402

NEW = "programm" in TOOLS
INTRO = "Guten Tag,\n\nvielen Dank für Ihr Vertrauen. Wir freuen uns, dass Sie sich für uns entschieden haben, und möchten Sie heute über den aktuellen Stand informieren. " \
        "Bitte lesen Sie die folgenden Angaben in Ruhe durch und heben Sie diese Nachricht für Ihre Unterlagen auf.\n\n"
SUM = ("import re\nsumme = 0\nn = 0\nfor m in stan.mail_search(query='subject:Quittung', max=1000)['mails']:\n    t = stan.mail_read(mail=m['id'])['text']\n"
       "    if b := re.search(r'Rechnungsbetrag:\\s*([\\d.]+,\\d\\d)', t):\n        summe += float(b[1].replace('.', '').replace(',', '.'))\n        n += 1\nprint(n, 'Rechnungen, zusammen', round(summe, 2))")
JUDGE = ("absagen = []\nfor m in stan.mail_search(query='subject:Quittung', max=1000)['mails']:\n    t = stan.mail_read(mail=m['id'])['text']\n"
         "    if stan.frage('Ist das eine Absage?\\n\\n' + t, wahl=['ja', 'nein']) == 'ja':\n        absagen.append(m['von'])\nprint(len(absagen), 'Absagen:', ', '.join(absagen))")


class Worker(SimLLM):
    """Geht Mail für Mail durch, wie ein Modell ohne Programme arbeiten muss: suchen, lesen, am Ende der Runde aufschreiben."""

    def __init__(self, cfg, ids):
        super().__init__(cfg)
        self.ids, self.page, self.got = ids, 1, []

    def _say(self, body) -> str:
        shape = json.dumps(body.get("response_format") or "")
        if self.script:
            return super()._say(body)
        if '"notizen"' in shape:
            return json.dumps({"notizen": " ".join(self.got)[-4000:] or "x" * 200}, ensure_ascii=False)
        if '"mail_read"' in shape:
            if self.page <= -(-len(self.ids) // 50):
                self.page += 1
                return json.dumps({"action": "mail_search", "args": {"query": "subject:Quittung", "max": 50, "seite": self.page - 1}})
            if len(self.got) < len(self.ids):
                self.got.append(f"{self.ids[len(self.got)]} {17 + len(self.got) * 7 % 83},{len(self.got) % 90 + 10} Euro")
                return json.dumps({"action": "mail_read", "args": {"mail": self.got[-1].split()[0]}})
        if '"weiter"' in shape and len(self.got) < len(self.ids):
            return json.dumps({"action": "weiter", "ergebnisse": "; ".join(self.got[-16:]), "offen": f"Mails ab {self.ids[len(self.got)]} lesen"}, ensure_ascii=False)
        text = f"{len(self.got)} Rechnungen, zusammen 17.341,20 Euro."
        if '"relevant"' in shape:
            return json.dumps({"action": "report", "relevant": True, "text": text}, ensure_ascii=False)
        if '"fertig"' in shape:
            return json.dumps({"action": "fertig", "text": text, "offen": []}, ensure_ascii=False)
        return json.dumps({"fehlt": [], "luecken": [], "ok": True})


def spent(sim, since: int, t0: float) -> dict:
    log = [x for x in sim.log[since:] if x["art"] == "antwort"]
    own = time.perf_counter() - t0
    return {"aufrufe": len(log), "gelesen": sum(x["neu"] for x in log), "geschrieben": sum(x["geschrieben"] for x in log), "modell_s": round(sum(x["ms"] for x in log) / 1000, 1), "programm_s": round(own, 2),
            "gesamt_s": round(sum(x["ms"] for x in log) / 1000 + own, 1)}


def setup(folder: Path):
    e = evaluate.Env(folder)
    e.app.cfg.llm.context_tokens = 32768
    for i in range(args.mails):
        e.net.google.add_mail(f"r{i}", f"Firma {i} <info{i}@firma.example>", f"Quittung {1000 + i}",
                              INTRO + f"Rechnungsnummer: {1000 + i}\nRechnungsbetrag: {17 + i * 7 % 83},{i % 90 + 10} Euro\nFällig am 15.01.2027\n\nMit freundlichen Grüßen\nIhre Firma {i}")
    found = []
    for page in range(-(-args.mails // 50)):
        found += [m["handle"] for m in e.app.google.mail_list("subject:Quittung", 50, page * 50)]
    sim = e.app.__dict__["llm"] = Worker(e.app.cfg.llm, found)
    e.app.warm_done = True
    sim.script = [{"action": "answer", "text": "Moin.", "stand": "auskunft"}]
    e.app.agent.handle(e.conv(), "Moin")  # der feste Teil ist im Alltag immer schon gelesen
    return e, sim


def told(messages: list[dict]) -> dict:
    """Die Antwort nennt, was das Programm ausgegeben hat."""
    m = re.search(r"\d+ (?:Rechnungen, zusammen [\d.]+|Absagen)", messages[-1]["content"])
    return {"action": "answer", "text": m[0] + ".", "stand": "auskunft"}


def ask(text: str, code: str, answers=()) -> dict:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        e, sim = setup(Path(d))
        n, t0 = len(sim.log), time.perf_counter()
        if NEW:
            sim.script = [{"action": "programm", "args": {"code": code}}, *answers, told]
            out = e.app.agent.handle(e.conv(), text).text
        else:
            out = job.run(e.app, job.new_state(text, foreign=True), job.Kind())["text"]
            assert len(sim.got) == args.mails, f"{len(sim.got)} gelesen"
        return {**spent(sim, n, t0), "antwort": out[:80]}


def daily(text: str) -> dict:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        e, sim = setup(Path(d))
        skill = {}
        if NEW:
            print(run_tool(TurnContext(e.app, e.conv(), "owner", "owner", 3000), "programm", {"code": SUM, "name": "rechnungen", "zweck": "Summe der Rechnungsmails"})[:200])
            assert e.app.skills.get("rechnungen")
            skill = {"skill": "rechnungen"}
        c = e.app.checks.create({"title": "Rechnungen", "instruction": text, "kind": "daily", "time": "08:00", **skill})
        n, t0 = len(sim.log), time.perf_counter()
        p = {"check_id": c["id"], "manual": True}
        while True:
            more, msg, _ = checks.step(e.app, p, lambda: None, lambda: None)
            if not more:
                break
        return {**spent(sim, n, t0), "antwort": (msg or "")[:120]}


def main() -> None:
    text = "Wie viel habe ich laut den Rechnungsmails insgesamt bezahlt? Geh alle durch."
    out = {"mails": args.mails, "summe": ask(text, SUM), "urteil": ask("Welche dieser Mails sind Absagen? Geh alle durch.", JUDGE, [{"antwort": "nein"}] * args.mails), "täglich": daily(text)}
    for k, v in out.items():
        print(k, json.dumps(v, ensure_ascii=False))
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
