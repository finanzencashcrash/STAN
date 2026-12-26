"""Bewerbungen mit dem fertigen Ablauf und eine Bewerbungsmail: Wie lange rechnet der PC daran? Kein Modell nötig, das Tempo ist nachgestellt (sim.py).

python bench/bewerbung.py [--tree ORDNER]   (--tree: dieselbe Messung mit einer anderen Fassung)
"""
import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--tree", default=str(Path(__file__).resolve().parents[1]))
sys.path[:0] = [ap.parse_args().tree, str(Path(__file__).resolve().parent)]

from sim import SimLLM  # noqa: E402
from stan import evaluate  # noqa: E402
from stan.sandbox import add_document  # noqa: E402
from stan.services import mailwatch  # noqa: E402
from stan.services.application import install  # noqa: E402

try:
    from stan.services.flow import run_skill
except ImportError:
    from stan.services.skills import run_skill

FIRMS = ["Nordlicht", "Hafenwerk", "Kompass"]
AD = "Werkstudent Projektmanagement (m/w/d) bei der {f} GmbH in Kiel. Bewerbung an karriere@{f}.example, Ansprechperson Frau Petersen.\n" + (
    "Wir suchen für unser Team in Kiel eine engagierte Person, die Prozesse versteht, sauber dokumentiert und gern mit Kunden spricht. " * 20)
CV = ("Lebenslauf Kim Muster, Weg 1, 24114 Kiel. Studium Betriebswirtschaft seit 2024. Praktikum im Einkauf 2025. Kenntnisse in Excel und Projektplanung. "
      + "Stationen und Aufgaben ausführlich beschrieben, mit Zeitraum und Ergebnis. " * 35)
RULES = "Bewerbungsregeln: kurz, konkret, ohne Floskeln. " + "Jeder Absatz braucht einen Beleg aus dem Lebenslauf und einen Bezug zur Anzeige. " * 40
STYLE = "Humanizer: natürlich schreiben. " + "Vermeide Aufzählungen im Satz, vermeide Füllwörter und wechsle die Satzlänge. " * 45
PARTS = ["im Einkauf habe ich gelernt, wie man Abläufe ordnet, Zahlen prüft und mit Lieferanten verlässlich spricht. ", "Genau das brauchen Sie für Ihr Team in Kiel. "]
BODY = "\n\n".join("".join(f"Punkt {'abcd'[k]}{'xyz'[j]}: " + "".join(PARTS) for j in range(3)) for k in range(4))
NEEDS, FITS = "Prozesse verstehen, sauber dokumentieren, Kundenkontakt. " * 6, "- Praktikum im Einkauf passt zu Prozessen und Lieferanten.\n" * 8
SUBJECT, HELLO = "Bewerbung als Werkstudent Projektmanagement", "Sehr geehrte Frau Petersen,"


def answers(f: str):
    """Dieselben Inhalte in beiden Fassungen. Beim Prüfen ändern beide vier Stellen."""
    head = f"Kim Muster\nWeg 1\n24114 Kiel\n\n{f} GmbH\nKiel\n\n**{SUBJECT}**\n\n{HELLO}\n\n"
    letter = head + BODY + "\n\nMit freundlichen Grüßen\nKim Muster"
    facts = {"fehlt": "", "name": "Kim Muster", "absender": "Weg 1\n24114 Kiel", "ort": "Kiel", "firma": f"{f} GmbH\nFrau Petersen\nKiel", "betreff": SUBJECT, "anrede": HELLO, "mail": f"karriere@{f.lower()}.example", "passungen": FITS, "luecken": "wenig Erfahrung mit Projektsoftware."}
    fixes = [{"alt": f"Punkt {k}x: im Einkauf habe ich gelernt, wie man Abläufe ordnet,", "neu": "Im Einkauf habe ich 2025 gelernt, Abläufe zu ordnen,"} for k in "abcd"]
    old = [f"Firma: {f} GmbH\nStelle: Werkstudent Projektmanagement\nAnsprechperson: Frau Petersen\nMail: karriere@{f}.example\nAnforderungen: {NEEDS}", f"Passungen:\n{FITS}Lücken:\n- wenig Erfahrung mit Projektsoftware.",
           SUBJECT, letter, letter, f"{HELLO}\n\nhiermit bewerbe ich mich als Werkstudent Projektmanagement. Anschreiben und Lebenslauf finden Sie im Anhang. Über eine Rückmeldung freue ich mich.\n\nMit freundlichen Grüßen\nKim Muster",
           {"to": f"karriere@{f.lower()}.example"}]
    return [facts, BODY, {"aenderungen": fixes}], old


def total(sim, start):
    log = [x for x in sim.log[start:] if x["art"] == "antwort"]
    return f"{len(log)} Anfragen, liest {sum(x['neu'] for x in log):>5}, schreibt {sum(x['geschrieben'] for x in log):>4} Token, {sum(x['ms'] for x in log) / 1000:6.1f} s"


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        e = evaluate.Env(Path(d))
        e.app.cfg.llm.context_tokens = 32768
        for n, t in (("Lebenslauf.txt", CV), ("Bewerbungsautomatisierung.txt", RULES), ("Humanizer.txt", STYLE)):
            add_document(e.app, n, t.encode())
        install(e.app)
        sim = e.app.__dict__["llm"] = SimLLM(e.app.cfg.llm)
        new = "revise" in json.dumps(e.app.skills.get("bewerbung"))
        for f in FIRMS:
            at = len(sim.log)
            sim.script = [(lambda m, s=s: s) for s in answers(f)[0 if new else 1]]
            r = run_skill(e.app, "owner", "bewerbung", AD.replace("{f}", f))
            assert not r["error"] and not sim.script, (r["error"], len(sim.script))
            print(f"Bewerbung {f:<10}", total(sim, at))
            if f == FIRMS[0] and new:
                assert len(re.findall("Im Einkauf habe ich 2025", r["final"])) == 4
        # Antwort einer Firma: einordnen, Antwort entwerfen, Bewerbungsliste nachtragen
        body = "Sehr geehrte Frau Muster,\n\nvielen Dank für Ihre Bewerbung. " + "Wir möchten Sie gern kennenlernen und schildern Ihnen hier den Ablauf des Gesprächs und die Unterlagen, die wir noch brauchen. " * 25
        info = {"id": "x1", "handle": "M1", "from": "Hafenwerk <hr@hafenwerk.example>", "from_name": "Hafenwerk", "to": "kim@example.com", "date": "2026-12-20", "subject": "Ihre Bewerbung", "body": body, "bulk": False, "attachments": []}
        e.app.google.mail_get = lambda h: dict(info)
        e.app.google.ref = lambda *a, **k: "M1"
        at = len(sim.log)
        sim.script = [(lambda m, s=s: s) for s in (
            {"kategorie": "bewerbung", "wichtig": True, "antwort_noetig": True, "zusammenfassung": "Einladung zum Gespräch bei Hafenwerk.", "frist": "", "termin_titel": "", "termin_datum": "", "termin_start": "", "termin_ende": "", "termin_ort": ""},
            "Sehr geehrte Damen und Herren,\n\nvielen Dank für die Einladung, ich freue mich auf das Gespräch und schicke die Unterlagen gleich mit.\n\nMit freundlichen Grüßen\nKim",
            {"art": "neu", "nr": 0, "firma": "Hafenwerk", "stelle": "Werkstudent", "stand": "gespräch", "beleg": "Wir möchten Sie gern kennenlernen"})]
        mailwatch.triage(e.app, "M1")
        assert not sim.script
        print("Mail mit Antwortentwurf", total(sim, at))


if __name__ == "__main__":
    main()
