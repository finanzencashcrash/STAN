"""Wie lange wartet der Owner? Ein Tag mit STAN, durchgerechnet mit den gemessenen Geschwindigkeiten seines PCs (bench/sim.py).

    python bench/tempo.py [--json datei] [--tree andere/fassung]

Gespielt werden 30 Nachrichten mit den Pausen dazwischen: Plaudern, Kalender, Mails, Dokumente, Merken, Nachfragen, Meldungen von STAN zwischendurch.
Was das Modell sagt, steht im Drehbuch (bei einfachen Änderungen Tat und Antwort in einem Zug, wenn die Fassung das kann); alles andere (Prompt bauen, Werkzeuge, Datenbank) läuft echt und wird mit der Uhr gemessen.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--json")
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--zeilen", action="store_true")
args = ap.parse_args()
sys.path[:0] = [args.tree, str(HERE)]

from sim import SimLLM  # noqa: E402

from stan import evaluate  # noqa: E402
from stan.llm import warm  # noqa: E402
from stan.sandbox import add_document  # noqa: E402

LONG = "Das ist eine gewöhnliche Antwort mit zwei, drei Sätzen. Sie nennt das Ergebnis zuerst und danach, was dafür wichtig ist. Mehr steht nicht darin, weil er es kurz mag."


def say(text=LONG, stand="auskunft"):
    return {"action": "answer", "text": text, "stand": stand}


def use(name, **a):
    return {"action": name, "args": a}


# Pause davor in Sekunden, Nachricht, was das Modell tut. „!“ = Meldung von STAN statt einer Nachricht
DAY = [
    (3600, "Moin, alles klar bei dir?", [say("Bestens. Und bei dir?")]),
    (25, "Joa, was steht heute an?", [use("calendar_list", **{"from": "2026-12-25", "to": "2026-12-26"}), say()]),
    (40, "Und morgen?", [say("Morgen um 14 Uhr Gruppentreffen Statistik, sonst nichts.")]),
    (90, "Was wollte der Keller von mir?", [use("mail_search", query="Keller"), use("mail_read", mail="M1"), say()]),
    (30, "Bis wann genau?", [say("Bis zum 22. Januar 2027.", "nicht_gefunden"), say("Bis zum 22. Januar 2027.", "nicht_gefunden")]),
    (15, "Okay erinner mich am 15.1. daran", [use("set_reminder", text="Projektarbeit abgeben", date="2027-01-15", time="09:00"), say("Mach ich, am 15. Januar um 9 Uhr.", "ausgefuehrt")]),
    (1200, "!Neue Mail von Stadtwerke: Rechnung Dezember, 84,20 Euro, fällig am 05.01.2027.", []),
    (300, "Trag die Rechnung als Aufgabe ein", [use("add_task", section="Aufgaben", text="Stadtwerke 84,20 Euro überweisen", due_words="fällig am 05.01.2027", due="2027-01-05"), say("Steht drin, fällig am 5. Januar.", "ausgefuehrt")]),
    (20, "Danke dir", [say("Gern.")]),
    (1800, "Wie hoch ist meine Kaution in der Wohnung?", [use("search", query="Kaution Mietvertrag"), say("1.837,50 Euro [D2].")]),
    (35, "Und die Kündigungsfrist?", [use("search", query="Kündigungsfrist"), say("Fünf Monate zum Quartalsende [D2].")]),
    (60, "Merk dir dass ich im Sommer ausziehen will", [use("remember", text="Will im Sommer 2027 aus der Wohnung ausziehen"), say("Gemerkt.", "ausgefuehrt")]),
    (20, "Wann müsste ich dann kündigen?", [say("Spätestens Ende Januar zum 30. Juni. Die Frist sind fünf Monate zum Quartalsende.")]),
    (2400, "Was ist mein Schnitt?", [use("table_query", dataset_id="T1", sql="SELECT avg(note) FROM t1"), say("1,77 über drei Module.")]),
    (45, "Welches Fach zieht mich runter?", [say("Mikroökonomie mit 2,3.")]),
    (600, "Hat das Schifffahrtsmuseum heute offen?", [use("web_open", url="https://museum.example/zeiten"), say("Ja, bis 18 Uhr. 7 Euro, ermäßigt 4.")]),
    (30, "Lohnt sich das?", [say("Für zwei Stunden ja, vor allem mit Führung am Sonntag. Allein wegen der Boote eher nicht.")]),
    (5, "Trag mir das für Sonntag 11 Uhr ein", [use("calendar_add", title="Schifffahrtsmuseum", date="2026-12-27", start="11:00"), say("Steht im Kalender, Sonntag 11 Uhr.", "ausgefuehrt")]),
    (3000, "!Erinnerung: Wäsche aus der Maschine holen.", []),
    (120, "Erledigt", [say("Notiert.")]),
    (900, "Schreib dem Keller dass ich pünktlich abgebe", [use("mail_draft", to="keller@uni.example", subject="Projektarbeit", body="Guten Tag,\n\nich gebe die Projektarbeit pünktlich ab.\n\nViele Grüße", reply_to="M1"), say("Entwurf liegt bereit.")]),
    (40, "Mach es etwas förmlicher", [use("mail_draft", to="keller@uni.example", subject="Projektarbeit", body="Sehr geehrter Herr Dr. Keller,\n\nhiermit bestätige ich, dass ich die Projektarbeit fristgerecht einreiche.\n\nMit freundlichen Grüßen", reply_to="M1"), say("Ist förmlicher.")]),
    (7200, "Hab ich morgen vormittag Zeit?", [use("calendar_list", **{"from": "2026-12-26", "to": "2026-12-27"}), say("Ja, bis 14 Uhr frei.")]),
    (25, "Gut, dann geh ich laufen", [say("Bei drei Grad und Regen. Respekt.")]),
    (10, "Haha ja muss halt", [say("Muss es nicht, aber der Statistik wegen verstehe ich die Flucht.")]),
    (5400, "Fass mir den Mietvertrag kurz zusammen", [use("read_document", document_id="D2"), say("Kaltmiete 612,50 Euro, Kaution 1.837,50 Euro, Kündigung fünf Monate zum Quartalsende. Der Rest sind übliche Regeln zu Hausordnung, Reinigung und Instandhaltung. " + LONG)]),
    (60, "Ist die Frist überhaupt zulässig?", [say(LONG * 2, "nicht_gefunden"), say(LONG * 2, "nicht_gefunden")]),
    (1500, "Was hab ich noch offen?", [say("Die Rechnung der Stadtwerke bis 5. Januar und die Projektarbeit bis 22. Januar.")]),
    (30, "Stadtwerke ist bezahlt", [use("task_done", text="Stadtwerke"), say("Abgehakt.", "ausgefuehrt")]),
    (600, "Gute Nacht", [say("Gute Nacht.")]),
]
try:  # Kann die Fassung Tat und Antwort in einem Zug, spielt das Modell es so
    from stan.agent.steps import ONE_GO
except ImportError:
    ONE_GO = set()


def at_once(script: list) -> list:
    if len(script) == 2 and script[0].get("action") in ONE_GO and script[1].get("stand") == "ausgefuehrt":
        return [{**script[0], "antwort": script[1]["text"]}]
    return script


FACTS = ["Studiert BWL in Kiel", "Trinkt keinen Kaffee", "Ist gegen Nüsse allergisch", "Fährt Fahrrad", "Arbeitet dienstags und donnerstags", "Mag kurze Antworten", "Will Projektleiter werden",
         "Hat eine Schwester", "Kocht gern asiatisch", "Trainiert dreimal die Woche", "Bevorzugt Termine nachmittags", "Lernt am besten morgens"]


def play(folder: Path) -> list[dict]:
    e = evaluate.Env(folder)
    app = e.app
    app.cfg.llm.context_tokens = 32768  # wie auf dem PC
    sim = app.__dict__["llm"] = SimLLM(app.cfg.llm)
    app.warm_done = True
    for i, f in enumerate(FACTS):
        app.executor.run("memory.remember", {"text": f}, scope="owner", role="runtime")
    for i in range(12):
        add_document(app, f"Notizen{i}.txt", f"Vorlesung {i}: Kostenrechnung, Deckungsbeitrag, Break-even und Wohnung, Miete, Termin.".encode())
    rows = []
    for pause, text, script in DAY:
        sim.budget_ms = pause * 1000.0
        try:
            warm.refresh(app)  # was STAN in der Pause von selbst tut
        except Exception:
            pass
        if text.startswith("!"):
            app.sessions.add(e.conv().conv_id, "assistant", text[1:], {"announce": False, "notice": True})
            continue
        sim.script, n0 = at_once(list(script)), len(sim.log)
        t0 = time.perf_counter()
        reply = app.agent.handle(e.conv(), text)
        py = (time.perf_counter() - t0) * 1000
        calls = [x for x in sim.log[n0:] if x["art"] == "antwort"]
        rows.append({"text": text, "aufrufe": len(calls), "gelesen": sum(x["neu"] for x in calls), "geschrieben": sum(x["geschrieben"] for x in calls),
                     "bis_erstes_wort_s": round((calls[0]["ms"] - calls[0]["geschrieben"] / 14.2 * 1000 + py) / 1000, 2) if calls else round(py / 1000, 3), "programm_ms": round(py, 1),
                     "lesen_s": round(sum(x["neu"] for x in calls) / 128 + 0.15 * len(calls), 2), "schreiben_s": round(sum(x["geschrieben"] for x in calls) / 14.2, 2),
                     "gesamt_s": round((sum(x["ms"] for x in calls) + py) / 1000, 2), "antwort": reply.text[:60]})
    return rows


with tempfile.TemporaryDirectory() as d:
    rows = play(Path(d))
if args.zeilen:
    for r in rows:
        print(f"{r['text'][:38]:<38} {r['aufrufe']} Aufr. gelesen {r['gelesen']:>6} geschr. {r['geschrieben']:>4}  1. Wort {r['bis_erstes_wort_s']:>6.1f}s  gesamt {r['gesamt_s']:>6.1f}s  Programm {r['programm_ms']:>5.0f}ms | {r['antwort']!r}")
out = {k: {"median": round(statistics.median(r[k] for r in rows), 2), "mittel": round(statistics.mean(r[k] for r in rows), 2), "max": max(r[k] for r in rows), "summe": round(sum(r[k] for r in rows), 1)}
       for k in ("gesamt_s", "bis_erstes_wort_s", "lesen_s", "schreiben_s", "programm_ms", "gelesen", "geschrieben", "aufrufe")}
print(json.dumps(out, indent=1, ensure_ascii=False))
if args.json:
    Path(args.json).write_text(json.dumps({"zusammen": out, "zeilen": rows}, ensure_ascii=False, indent=1))
