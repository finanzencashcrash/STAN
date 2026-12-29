"""Derselbe Ablauf für viele Eingaben, bestellt als Auftrag im Hintergrund: Wie lange rechnet der PC, und was kommt heraus?

    python bench/nacht.py [--n 21] [--saat 1] [--tree ORDNER] [--ablauf kaputt|heute] [--modell einzeln|wechsel|liste] [--zeigen]

Nachgestellt ist die Nacht vom 28. auf den 29.12.2026: 21 Bewerbungen, 5,5 Stunden. Gelaufen ist dort nicht die Liste, sondern ein Auftrag, der denselben Ablauf 21-mal einzeln startete, und der Ablauf
war von STAN selbst umgebaut (Schritt 1 schrieb schon den ganzen Brief). Die Ausrutscher des gespielten Modells sind so häufig wie in jener Nacht (journalctl): fremde Schriftzeichen in 20 von 147 langen
Texten, das Ergebnis im Vermerk statt im Ergebnis in 13 von 34 Abgleichen, „nicht möglich“ als Text statt als Meldung, jede siebte Anzeige inzwischen offline. Echt ist alles auf STANs Seite, die Zeit
rechnet sim.py mit dem gemessenen Tempo (hier 105 lesen, 13,3 schreiben: Mittel jener Nacht).
"""
import argparse
import json
import logging
import os
import random
import re
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--tree", default=str(Path(__file__).resolve().parents[1]))
ap.add_argument("--n", type=int, default=21)
ap.add_argument("--saat", type=int, default=1)
ap.add_argument("--ablauf", default="kaputt", choices=["kaputt", "heute"])
ap.add_argument("--modell", default="einzeln", choices=["einzeln", "wechsel", "liste"], help="einzeln: startet den Ablauf je Eintrag und bleibt dabei. wechsel: beginnt einzeln und folgt dann dem Hinweis. liste: nimmt gleich die Liste")
ap.add_argument("--ohne", action="store_true", help="ohne Ausrutscher des Modells")
ap.add_argument("--zeigen", action="store_true")
args = ap.parse_args()
sys.path[:0] = [args.tree, str(Path(__file__).resolve().parent)]
os.environ["HOME"] = tempfile.mkdtemp(prefix="nacht-heim-")

import sim  # noqa: E402

sim.READ, sim.WRITE = 105.0, 13.3
from sim import SimLLM, nothing  # noqa: E402
from stan import evaluate  # noqa: E402
from stan.sandbox import add_document  # noqa: E402
from stan.services import application, job  # noqa: E402
from stan.services.worker import Worker  # noqa: E402

logging.disable(logging.CRITICAL)
R = random.Random(args.saat)
OLD = os.path.abspath(args.tree) != str(Path(__file__).resolve().parents[1])
FIRMS = [f"{a}{b} GmbH" for a in ("Nord", "Hafen", "Förde", "Elb", "Küsten", "Wind", "Anker") for b in ("werk", "licht", "handel", "technik")]
CV = ("Lebenslauf\nKim Muster\nMusterweg 1, 24103 Kiel\n0431 555010\nkim@muster.example\n\nStudium Betriebswirtschaft seit 2024. Praktikum im Einkauf 2025: Bestellungen geprüft, Lieferanten verglichen.\n"
      + "Werkstudent Projektbüro: Termine gepflegt, Berichte geschrieben, Budget überwacht. Kenntnisse in Excel und Projektplanung.\n" * 18)
RULES = "Bewerbungsregeln\nKurz, konkret, ohne Floskeln. " + "Jeder Absatz braucht einen Beleg aus dem Lebenslauf und einen Bezug zur Anzeige. " * 40
STYLE = "Humanizer\nNatürlich schreiben. " + "Vermeide Füllwörter, wechsle die Satzlänge, schreibe aktiv. " * 45
SAMPLE = "# Anschreiben Muster\n\nKim Muster\nMusterweg 1\n24103 Kiel\n\nSehr geehrte Damen und Herren,\n\nhiermit bewerbe ich mich.\n\nMit freundlichen Grüßen\n\nKim Muster"
PARTS = ["Im Praktikum im Einkauf habe ich Bestellungen geprüft und Lieferanten verglichen, das hat mir gezeigt, wie wichtig saubere Zahlen für gute Entscheidungen sind.",
         "Im Projektbüro pflege ich heute Termine, schreibe Berichte und überwache das Budget, dabei stimme ich mich jede Woche mit mehreren Abteilungen ab.",
         "Excel und Projektplanung gehören für mich zum Alltag, Auswertungen baue ich so auf, dass sie auch jemand versteht, der nicht jeden Tag damit arbeitet.",
         "Mein Studium der Betriebswirtschaft läuft seit 2024 in Kiel, neben den Vorlesungen kann ich regelmäßig und verlässlich arbeiten."]


def body(firm: str) -> str:
    return "\n\n".join(f"{p} Genau das möchte ich bei der {firm} einbringen, denn Ihre Anzeige beschreibt eine Aufgabe, in der Ordnung und Freude am Umgang mit Menschen zusammenkommen. "
                       f"Besonders reizt mich {x}, weil ich darin schnell Verantwortung übernehmen und mitlernen kann." for p, x in zip(PARTS, ("die Arbeit im Team", "der Kontakt zu Kunden", "die Nähe zur Praxis", "der Standort Kiel")))


def letter(firm: str, i: int) -> str:
    return (f"Kim Muster\nMusterweg 1, 24103 Kiel\n0431 555010\nkim@muster.example\n\n{firm}\nPersonalabteilung\n\nKiel, {TODAY}\n\n**Bewerbung als Projektassistenz bei der {firm}**\n\nSehr geehrte Damen und Herren,\n\n"
            f"{body(firm)}\n\nMit freundlichen Grüßen\n\nKim Muster")


def firm_in(text: str) -> tuple[str, int]:
    """Um welche Firma es in diesem Lauf geht: Das steht in der Eingabe, daneben liegen vielleicht andere."""
    for part in (*re.findall(r'<daten name="Eingabe[^>]*>\n(.*?)\n</daten>', text, re.S), *re.findall(r"<eintrag>\n(.*?)\n</eintrag>", text, re.S), text):
        if at := [(part.find(f), i) for i, f in enumerate(FIRMS) if f in part]:
            return FIRMS[min(at)[1]], min(at)[1]
    return "", 0


class Night(SimLLM):
    """Antwortet je nach verlangter Form und Anweisung, mit den Ausrutschern der Nacht."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.why, self.todo, self.fails, self.sent = Counter(), [], Counter(), 0

    def _say(self, req) -> str:
        m = req["messages"]
        schema = ((req.get("response_format") or {}).get("json_schema") or {}).get("schema") or {}
        props, last = schema.get("properties", {}), str(m[-1]["content"])
        full = "\n".join(str(x["content"]) for x in m)
        kind, got = self._answer(schema, props, last, full, m)
        self.why[kind] += 1
        self.kind = kind
        return got if isinstance(got, str) else json.dumps(got, ensure_ascii=False)

    def _answer(self, schema, props, last, full, m):
        if "oneOf" in schema:
            return self._step(schema, m, full)
        if "maengel" in props:
            return "Blick", {"maengel": [{"stelle": "Besonders reizt mich der Standort Kiel", "was": "Der Satz ist etwas allgemein, ein Bezug zur Aufgabe wäre stärker. Das ist aber nicht falsch und kann so bleiben.", "schwer": False}] * 3}
        if "aenderungen" in props and "inhalt" not in props:
            return self._mend(last, m)
        if "stellen" in props:
            return "Zeichen berichtigt", {"stellen": [x.split(". ", 1)[1].replace("经验 ", "") for x in last.split("\n") if "经验" in x]}
        if "ist" in props:
            return "zählt es?", {"ist": "fertiges Ergebnis"}
        if "ergebnis" in props:
            return self._written(props, last, full)
        if "firma" in props:  # die Angaben in einem Zug
            f, i = firm_in(full)
            return "Angaben", {**{k: "" for k in props}, "name": "Kim Muster", "absender": "Musterweg 1, 24103 Kiel\n0431 555010\nkim@muster.example", "ort": "Kiel", "firma": f"{f}\nPersonalabteilung",
                               "betreff": f"Bewerbung als Projektassistenz bei der {f}", "anrede": "Sehr geehrte Damen und Herren,", "mail": f"jobs{i}@firma{i}.example" if f"jobs{i}@" in full else "",
                               "passungen": "Praktikum im Einkauf 2025\nWerkstudent Projektbüro\nExcel\nStudium Betriebswirtschaft", "luecken": "wenig Erfahrung mit Projektsoftware"}
        if "to" in props and "subject" not in props:
            f, i = firm_in(full)
            return "Empfänger", {"to": f"jobs{i}@firma{i}.example"} if f"jobs{i}@firma{i}.example" in full else {}
        if "unterlagen" in props:
            return "Plan", nothing(schema)
        return "sonst", nothing(schema)

    def _slip(self, text: str) -> str:
        """Ein chinesisches Wort mitten im Satz: 20 von 147 langen Texten."""
        if args.ohne or len(text) < 1200 or R.random() >= 20 / 147:
            return text
        k = text.find("Alltag") if "Alltag" in text else text.find("Studium")
        return text[:k] + "经验 " + text[k:]

    @staticmethod
    def _note(props) -> dict:
        """Der Vermerk, den niemand liest: In jener Nacht war er bei jedem Text bis zur erlaubten Länge voll (Texte um 900 Token, der Brief selbst 500)."""
        most = (props.get("vermerk") or {}).get("maxLength", 0)
        return {"vermerk": ("Skill-Check: 9/10. Belegt durch den Lebenslauf, Floskeln gestrichen, Satzlängen gewechselt, Bezug zur Anzeige geprüft. " * 14)[:most]} if most else {}

    def _written(self, props, last, full):
        step = re.findall(r"Schritt \d+ von \d+: ([^\n]+)", last)
        step = step[-1] if step else ""
        f, i = firm_in(full)
        gone = "nicht lesbar" in full and "Aufgaben:" not in full
        empty = {k: "" for k in props}
        lost = not args.ohne
        if gone and "Schritt 1 von" in last or not f:
            if "fehlt" in props:  # die neue Fassung hat dafür ein eigenes Feld
                return "geht nicht", {**empty, "fehlt": "die Stellenanzeige, die Seite ist nicht mehr da"}
            return "geht nicht", {**empty, "ergebnis": "BLOCKED: Keine Angaben erstellbar, die Stellenanzeige fehlt."}
        if step == "Abgleich":
            text = "- Praktikum im Einkauf 2025 passt zu Bestellungen und Lieferanten.\n- Werkstudent im Projektbüro passt zu Terminen und Budget.\n- Excel und Projektplanung sind belegt.\n- Studium Betriebswirtschaft seit 2024.\n" + "Lücke: Erfahrung mit Projektsoftware steht nicht im Lebenslauf und wird nicht behauptet.\n" * 6
            if lost and "vermerk" in props and R.random() < 13 / 34:
                return "Ergebnis im Vermerk", {**empty, "vermerk": text}
            return "Abgleich", {**empty, "ergebnis": text, **self._note(props)}
        if step == "Betreff":
            return "Betreff", {**empty, "ergebnis": f"Bewerbung als Projektassistenz bei der {f}"}
        if step == "Begleitmail":
            return "Begleitmail", {**empty, "ergebnis": f"Sehr geehrte Damen und Herren,\n\nanbei meine Bewerbung als Projektassistenz bei der {f}. Anschreiben und Lebenslauf finden Sie im Anhang.\n\nÜber Ihre Rückmeldung freue ich mich.\n\nMit freundlichen Grüßen\nKim Muster"}
        if step == "Anschreiben erstellen und als PDF speichern" and lost and (x := R.random()) < 7 / 58:
            if x < 3 / 58 or "vermerk" not in props:
                return "Vorlage fehlt", {**empty, "ergebnis": "FEHLT: D9 (Vorlage, Muster-Anschreiben), nicht im Dokumentenkontext bereitgestellt."} if "fehlt" not in props else {**empty, "fehlt": "D9 (Vorlage)"}
            return "Ergebnis im Vermerk", {**empty, "vermerk": "PDF erstellt mit create_file(filename, format=pdf, vorlage=D9). " * 8}
        if step == "Anschreiben erstellen und als PDF speichern":
            f_ = letter(f, i).replace("Praktikum im Einkauf habe ich", "Praktikum im Einkauf habe ich für 48.300 Euro")
            return "Brief", {**empty, "ergebnis": self._slip(f_), **self._note(props)}
        text = self._slip(body(f) if step == "Entwurf" and "setzt das Programm" in last else letter(f, i))
        return "Brief", {**empty, "ergebnis": text, **self._note(props)}

    def _mend(self, last, m):
        if "fremde Schriftzeichen" in last or "经验" in last:  # die Stelle allein berichtigen
            return "Zeichen berichtigt", {"aenderungen": [{"alt": x, "neu": x.replace("经验 ", "").replace("经验", "")} for x in re.findall(r"\S+ \S*经验\S*(?: \S+){1,2}|经验(?: \S+){2}", str(m[-2]["content"]) + last)[:1]]}
        if "48.300" in last:
            return "Zahl berichtigt", {"aenderungen": [{"alt": "habe ich für 48.300 Euro", "neu": "habe ich"}]}
        if "Prüfung" in last or "Prüfe" in last:
            f, _ = firm_in("\n".join(str(x["content"]) for x in m))
            return "Prüfung", {"aenderungen": [{"alt": "Besonders reizt mich der Standort Kiel, weil", "neu": "Mich reizt auch der Standort Kiel, weil"}, {"alt": "gehören für mich zum Alltag, Auswertungen", "neu": "nutze ich täglich, Auswertungen"}]}
        return "nichts zu ändern", {"aenderungen": []}

    # ---------------- Der Auftrag ----------------
    def _step(self, schema, m, full):
        """So ging das Modell in der Nacht vor: Liste lesen, dann je Stelle ein Aufruf, bei Fehlern noch einmal, zum Schluss nachsehen."""
        acts = {v["properties"]["action"].get("const"): v for v in schema["oneOf"]}
        done = next((k for k in ("fertig", "report") if k in acts), None)
        if set(acts) <= {done, "weiter"}:
            return ("Bericht", {"action": done, "text": REPORT, "offen": []}) if not self.todo else ("Notizen", {"action": "weiter", "ergebnisse": f"{args.n - len(self.todo)} Bewerbungen sind angelegt, Stellen aus {LIST}.", "offen": f"{len(self.todo)} Bewerbungen"})
        out = str(m[-1]["content"])
        if self.sent and "skill_run" in str(m[-2]["content"])[:60] and not out.startswith("[Gerade"):
            self._after(out)
        if "read_document" in acts and '"read_document"' not in full and "read_document D" not in full:
            return "Liste lesen", {"action": "read_document", "args": {"document_id": LIST}}
        if not self.todo:
            return "Bericht", {"action": done, "text": REPORT, "offen": []}
        fields = acts["skill_run"]["properties"]["args"].get("properties", {}) if "skill_run" in acts else {}
        many = next((k for k in ("eingaben", "inputs") if k in fields), None)
        if (args.modell == "liste" or args.modell == "wechsel" and "work_list (ablauf" in full) and ("work_list" in acts or many):
            left, self.sent = list(self.todo), 1
            if many:
                self.now = left
                return "alle auf einmal", {"action": "skill_run", "args": {"name": "bewerbung", many: [ITEMS[i] for i in left]}}
            self.todo = []
            return "alle auf einmal", {"action": "work_list", "args": {"titel": "Bewerbungen", "eintraege": [ITEMS[i] for i in left], "ablauf": "bewerbung"}}
        self.now, self.sent = [self.todo[0]], 1
        n = self.fails[self.todo[0]]
        return "Ablauf starten", {"action": "skill_run", "args": {"name": "bewerbung", "input": ITEMS[self.todo[0]] + (f"\nVersuch {n + 1}" if n else "")}}

    def _after(self, out: str) -> None:
        i = self.now[0]
        if out.startswith("Noch nicht ausgeführt"):
            return
        if len(self.now) > 1:
            self.todo = []
        elif '"fehler"' in out[:4000] and self.fails[i] < 4:
            self.fails[i] += 1
        elif i in self.todo:
            self.todo.remove(i)


now = __import__("datetime").datetime.now()
TODAY = f"{now.day}. {['Januar', 'Februar', 'März', 'April', 'Mai', 'Juni', 'Juli', 'August', 'September', 'Oktober', 'November', 'Dezember'][now.month - 1]} {now.year}"
REPORT = "Alle Bewerbungen sind fertig, je Stelle ein PDF und ein Entwurf."


def ad(i: int) -> str:
    return f"Projektassistenz (m/w/d) bei der {FIRMS[i]} in Kiel. Bewerbung an jobs{i}@firma{i}.example.\nAufgaben: " + "Termine pflegen, Berichte schreiben, Budget überwachen, mit Lieferanten sprechen, Zahlen prüfen. " * 22


def broken(app) -> None:
    """Die Vorgeschichte: angelegt, benutzt, dann von STAN selbst umgebaut (Fassung 5 aus der Nacht)."""
    docs = application.find_documents(app)
    first = {"name": "bewerbung", "title": application.TITLE, "goal": "Aus einer Stellenanzeige ein belegtes Anschreiben erstellen und als Entwurf in Gmail ablegen.", "input": "Text oder Link der Stellenanzeige",
             "trigger": ["stellenanzeige"], "documents": list(docs.values()), "steps": application._former(docs)}
    path = app.layout.root / "skills" / "bewerbung.json"
    (path.parent / ".history").mkdir(parents=True, exist_ok=True)
    stamp = {"created_at": "2026-12-22T11:50:37Z", "updated_at": "2026-12-28T09:56:33Z"}
    write = "Stellenanzeige lesen. Anschreiben korrigieren (Rechtschreibung, Grammatik, Zeichensetzung). Prüfen ob Firma, Stelle, Ansprechpartner zur Ausschreibung passen – nichts erfinden. "
    one = {"title": "Anschreiben erstellen und als PDF speichern", "uses": ["eingabe"], "instruction": write + f"Dann PDF erstellen mit create_file(filename, format=pdf, content=…, vorlage={SAMPLE_ID} (Vorlage – Briefkopf, Layout, Adresse, "
           "Telefonnummer, Datumszeile, Firmenanschrift, Betreffzeile – NIEMALS Times New Roman))."}
    for v, steps in ((3, first["steps"]), (4, [{**one, "instruction": write + "Dann PDF erstellen mit create_file."}, *first["steps"][1:]]), (5, [one, *first["steps"][1:]])):
        (path if v == 5 else path.parent / ".history" / f"bewerbung-v{v}.json").write_text(json.dumps({**first, "steps": steps, "version": v, **stamp}, ensure_ascii=False, indent=2), encoding="utf-8")


with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
    e = evaluate.Env(Path(d))
    app = e.app
    app.cfg.llm.context_tokens = 32768
    app.warm_done = True
    for name, t in (("Lebenslauf Kim Muster.txt", CV), ("Bewerbungsautomatisierung.txt", RULES), ("Humanizer.txt", STYLE)):
        add_document(app, name, t.encode())
    SAMPLE_ID = add_document(app, "Anschreiben Vorlage.md", SAMPLE.encode())
    for m in app.documents.list("owner"):  # nur der eine Lebenslauf
        if m["filename"] == "Lebenslauf.docx":
            app.executor.run("document.hide", {"document_id": m["document_id"]}, scope="owner", role="owner")
    for i in range(args.n):
        e.net.pages[f"https://jobs.example/{i}"] = f"<html><title>Projektassistenz bei {FIRMS[i]}</title><body><p>{ad(i)}</p></body></html>"
    # Die Suche der Vortage: Jede Anzeige wurde schon einmal gelesen
    from stan.agent.tools import TurnContext, run_tool
    ctx = TurnContext(app, e.conv(), "owner", "owner", 3000, touched_docs=[])
    for i in range(args.n):
        run_tool(ctx, "web_open", {"url": f"https://jobs.example/{i}"})
    LIST = add_document(app, "Stellenliste.md", ("# Stellen\n\n| Nr | Firma | Stelle | Link |\n|---|---|---|---|\n" + "\n".join(f"| {i + 1} | {FIRMS[i]} | Projektassistenz | https://jobs.example/{i} |" for i in range(args.n))).encode())
    gone = [i for i in range(args.n) if i % 7 == 3]
    for i in gone:
        del e.net.pages[f"https://jobs.example/{i}"]
    ITEMS = [f"{FIRMS[i]}, Projektassistenz: https://jobs.example/{i}" for i in range(args.n)]
    if args.ablauf == "kaputt":
        broken(app)
        application.upgrade(app)  # was jedes Update tut
        if hasattr(app.skills, "heal"):
            app.skills.heal()
    else:
        application.install(app)
    sim_ = app.__dict__["llm"] = Night(app.cfg.llm)
    sim_.todo = list(range(args.n))
    before = {m["document_id"] for m in app.documents.list("owner")}
    with app.db.tx() as c:
        c.execute("DELETE FROM tasks")
    job.start(app, f"Schreib für alle {args.n} Stellen aus der Stellenliste {LIST} eine Bewerbung mit dem Ablauf bewerbung.", e.conv(), foreign=False, words=f"die {args.n} komplett neu einmal durch den Bewerbungsskill durcharbeiten")
    e.wa.texts.clear()
    e.wa.files.clear()
    w = Worker(app)
    for _ in range(400):
        with app.db.tx() as c:
            c.execute("UPDATE tasks SET not_before=NULL")
        if not (got := app.ledger.acquire(w.owner, kinds=["job", "work_list", "skill_run"], lease_s=600)):
            break
        w.run_task(*got)
    app.channels.flush(force=True) if hasattr(app.channels, "flush") else None
    # ---------------- Was kam heraus? ----------------
    log = [x for x in sim_.log if x["art"] == "antwort"]
    mins = sum(x["ms"] for x in log) / 60_000
    drafts = [e.g.mail(d) for d in e.g.drafts]
    good, bad = set(), []
    for m in drafts:
        files = {p.get_filename(): p.get_payload(decode=True) for p in m.iter_attachments()}
        to, subject, text = str(m["To"] or ""), str(m["Subject"] or ""), m.get_body(("plain",)).get_content() if m.get_body(("plain",)) else ""
        i = next((i for i in range(args.n) if FIRMS[i] in subject), None)
        why = [x for x, off in (("Unsinn im Betreff oder Text", i is None or "BLOCKED" in subject + text or "FEHLT" in subject + text), ("Empfänger", i is not None and f"jobs{i}@firma{i}.example" not in to),
                                ("Lebenslauf fehlt", not any("Lebenslauf" in (n or "") for n in files)), ("PDF fehlt", not any((n or "").endswith(".pdf") for n in files)), ("doppelt", i in good)) if off]
        bad += [why] if why else []
        good |= {i} if not why else set()
    new = [m for m in app.documents.list("owner") if m["document_id"] not in before]
    side = [f[1] if isinstance(f, (tuple, list)) and len(f) > 1 else f for f in e.wa.files]
    out = {"stand": "alt" if OLD else "neu", "ablauf": args.ablauf, "modell": args.modell, "saat": args.saat, "n": args.n, "minuten": round(mins, 1), "anfragen": len(log), "gelesen": sum(x["neu"] for x in log),
           "geschrieben": sum(x["geschrieben"] for x in log), "lange_texte": sum(x["geschrieben"] > 500 for x in log), "richtig": len(good), "falsch_oder_doppelt": len(bad), "warum": dict(Counter(x for y in bad for x in y)),
           "md_dateien_geschickt": sum(str(x).endswith(".md") for x in side), "nachrichten": len(e.wa.texts), "offen": [r["status"] for r in app.db.query("SELECT status FROM tasks WHERE kind IN ('job','work_list') AND status NOT IN ('done','succeeded')")]}
    print(json.dumps(out, ensure_ascii=False))
    if args.zeigen:
        print(dict(sim_.why))
        for t in e.wa.texts:
            print("—", str(t[1] if isinstance(t, tuple) else t)[:1500])
        print([m["title"] for m in new][:60])
shutil.rmtree(os.environ["HOME"], ignore_errors=True)
