"""Ein Büro voller Zusammenhänge: Findet STAN mit einer einzigen Suche, was auf Mail, Kalender, Bewerbungsliste, Kontakte, Verträge und Dokumente verteilt ist?

    python bench/zusammenhang.py [--tree andere/fassung] [--firmen 40] [--zeigen 5] [--json datei]

Jede Firma hat einen Ansprechpartner, eine Bewerbung, eine Mail, einen Termin und ein Anschreiben, dazu kommen Verträge und Dokumente ohne Bezug. Die Fragen nennen nur eine Seite („Wann ist der
Termin mit der Firma, bei der Frau Sommer arbeitet?“), die Antwort steht auf der anderen. Alle Namen sind erfunden und für jede Saat andere. Gezählt wird, wie viele der nötigen Angaben im
Ergebnis eines Aufrufs von `search` stehen, so wie das Modell es zu lesen bekommt, und wie viele Token das sind.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--tree", default=str(Path(__file__).resolve().parent.parent))
ap.add_argument("--firmen", type=int, default=40)
ap.add_argument("--saat", type=int, default=7)
ap.add_argument("--zeigen", type=int, default=0)
ap.add_argument("--json")
args = ap.parse_args()
sys.path[:0] = [args.tree]
A, B = "Nor Hel Bal Tre Kas Lum Ver Dor Fin Gal Sol Mar Rin Tav Pel Zen".split(), "dano vatec lindo mira questo rado kente bona fero lago nisto varo pente culo sarda tovi".split()
FIRST, LAST = "Anna Jonas Mira Paul Lea Emil Nora Felix Ida Hannes Clara Tom Greta Oskar Jule Leo".split(), [a + b for a in "Brand Kess Lind Alt Hohen Stein Brück Wald".split() for b in "mann feld hoff meier bach rodt".split()]
JOB = ["Werkstudent Controlling", "Praktikum Einkauf", "Trainee Logistik", "Werkstudent Datenanalyse", "Praktikum Marketing", "Assistenz Projektleitung"]
PLACE = ["Hafenstraße 4", "Lindenallee 12", "Marktplatz 1", "Werkstraße 30", "Kanalweg 8"]


def build(e, rnd):
    from stan.connectors.google import TZ
    from stan.sandbox import add_document
    app, net, firms = e
    names = rnd.sample([a + b for a in A for b in B], args.firmen)
    people = [(rnd.choice(FIRST), last) for last in rnd.sample(LAST, args.firmen)]
    now = datetime.now(TZ).replace(minute=0, second=0, microsecond=0)
    for i, (firm, (first, last)) in enumerate(zip(names, people)):
        f = {"firma": firm, "person": f"{first} {last}", "stelle": rnd.choice(JOB), "ort": rnd.choice(PLACE), "wann": now + timedelta(days=2 + i % 25, hours=i % 7), "gehalt": f"{rnd.randint(15, 24)},{rnd.randint(10, 99)} Euro"}
        mail = f"{first}.{last}@{firm}.de".lower()
        net.google.add_mail(f"m{i}", f"{f['person']} <{mail}>", rnd.choice(["Ihre Unterlagen", "Nächster Schritt", "Rückmeldung"]),
                            f"Guten Tag,\n\nvielen Dank für Ihre Unterlagen. Wir zahlen {f['gehalt']} je Stunde. Bitte bringen Sie zum Gespräch ein Zeugnis mit.\n\nViele Grüße\n{f['person']}\n{firm} GmbH")
        net.google.add_event(f"k{i}", f"Gespräch {firm}", f["wann"])
        net.google.events[f"k{i}"]["location"] = f["ort"]
        app.applications.add(f"{firm} GmbH", f["stelle"], "gespräch")
        app.executor.run("contact.upsert", {"contact_id": f"{first}_{last}".lower(), "data": {"name": f["person"], "email": mail}}, role="owner")
        add_document(app, f"Anschreiben_{firm}.txt", f"Bewerbung als {f['stelle']} bei der {firm} GmbH. Ich habe drei Jahre im Lager gearbeitet und kann ab dem ersten Tag im Schichtbetrieb helfen.".encode())
        firms.append(f)
    for i in range(args.firmen):
        add_document(app, f"Notiz {i}.txt", f"Protokoll {i}: Das Gespräch über den Umzug wurde verschoben, der Termin für die Wohnung steht noch nicht fest. Ansprechpartner ist die Hausverwaltung.".encode())
    for m in app.google.mail_list("in:inbox", 100):
        app.google.mail_get(m["handle"])
    app.google.events(now, now + timedelta(days=40))


def questions(f: dict) -> list[tuple[str, list[str]]]:
    day, last = f"{f['wann']:%d.%m.%Y}", f["person"].split()[-1]
    return [(f"Wann und wo ist das Gespräch bei der Firma, bei der {f['person']} arbeitet?", [day, f["ort"]]),
            (f"Was zahlt {f['firma']} und wer hat mir geschrieben?", [f["gehalt"], f["person"]]),
            (f"Auf welche Stelle habe ich mich bei der Firma von {last} beworben und wann ist der Termin?", [f["stelle"], day]),
            (f"wie steht es bei {f['firma'].lower()}", ["gespräch", f["stelle"], day]),
            (f"Welche Mailadresse hat mein Ansprechpartner bei {f['firma']}?", [f"{f['person'].split()[0]}.{last}@{f['firma']}.de".lower()])]


if __name__ == "__main__":
    from stan.agent.sessions import Conversation
    from stan.agent.tools import TOOLS, TurnContext
    from stan.sandbox import make_app
    with tempfile.TemporaryDirectory() as d:
        app, net, _ = make_app(Path(d))
        firms: list[dict] = []
        build((app, net, firms), random.Random(args.saat))
        parts, whole, tokens, times, missed = [], [], [], [], []
        for f in firms:
            for q, want in questions(f):
                ctx = TurnContext(app=app, scope="owner", role="owner", conv=Conversation("c", "cli", "x", "owner", "owner", ""))
                t0 = time.perf_counter()
                seen = TOOLS["search"].run(ctx, {"query": q})
                times.append(1000 * (time.perf_counter() - t0))
                hits = [w.lower() in seen.lower() for w in want]
                parts.append(sum(hits) / len(hits))
                whole.append(all(hits))
                tokens.append(len(seen) / 3)
                if not all(hits):
                    missed.append((q, [w for w, h in zip(want, hits) if not h], seen))
    out = {"fragen": len(whole), "anteil_der_angaben": round(statistics.mean(parts), 4), "alles_in_einer_suche": round(statistics.mean(whole), 4), "token_je_ergebnis": round(statistics.mean(tokens)), "ms_median": round(statistics.median(times), 1)}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    for q, lost, seen in missed[:args.zeigen]:
        print("-", q, "| fehlt:", lost, "\n ", seen[:1500])
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False))
