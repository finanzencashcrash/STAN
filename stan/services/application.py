"""Fertiger Ablauf „bewerbung“: Stellenanzeige -> Anschreiben als PDF -> Gmail-Entwurf mit PDF und Lebenslauf im Anhang.

Wird fest angelegt statt vom Modell zusammengebaut (kleine Modelle scheitern an langen Abläufen). Nutzt die
vorhandenen Dokumente Lebenslauf, Bewerbungsautomatisierung und Humanizer. Danach normal änderbar (Skill).
"""

from __future__ import annotations

import re

NAME = "bewerbung"
TITLE = "Bewerbung: Anschreiben und Gmail-Entwurf"
WANTED = {"lebenslauf": r"lebenslauf|\bcv\b|curriculum", "regeln": r"bewerbungsautomat|bewerbungs-?(regeln|pipeline)",
          "stil": r"humanizer"}
RULE = " Erfinde nichts: Angaben zur Person stammen nur aus dem Lebenslauf."
SUBJECT = ("Gib nur eine Betreffzeile für die Bewerbung aus, ohne Anführungszeichen. Eine Referenznummer nur, wenn sie wörtlich "
           "in der Auswertung steht.")
DRAFT = ("Schreibe das Anschreiben (höchstens eine Seite, Sie-Form). Aufbau in dieser Reihenfolge: Absender aus dem Lebenslauf, Firma, "
         "Ort und heutiges Datum, Betreff fett, Anrede, 3–4 Absätze, Gruß, Name. Halte dich an die Bewerbungsregeln, soweit sie "
         "vorliegen. Fehlt eine Angabe, lass sie weg, keine Platzhalter." + RULE)
FINAL = ("Prüfe den Entwurf gegen den Lebenslauf und streiche Unbelegtes. Überarbeite den Stil nach den Humanizer-Regeln, soweit sie "
         "vorliegen. Gib nur das fertige Anschreiben aus, vollständig mit Absender, Firma, Datum und Betreff über der Anrede.")
# Vorgaben der ersten Fassung: Nur wer sie nicht selbst geändert hat, bekommt beim Aktualisieren die neuen
OLD_TEXTS = {
    "Gib nur eine Betreffzeile für die Bewerbung aus, ohne Anführungszeichen.": SUBJECT,
    "Schreibe das Anschreiben (höchstens eine Seite, Sie-Form, mit Anrede und Gruß). Halte dich an die Bewerbungsregeln, soweit "
    "sie vorliegen." + RULE: DRAFT,
    "Prüfe den Entwurf gegen den Lebenslauf und streiche Unbelegtes. Überarbeite den Stil nach den Humanizer-Regeln, soweit sie "
    "vorliegen. Gib nur das fertige Anschreiben aus.": FINAL}


OLD_PDF_BIND = {"content": "schritt5", "format": "=pdf", "filename": "=Anschreiben"}
PDF_BIND = {**OLD_PDF_BIND, "filename": "schritt3"}  # Betreff als Name: Bei mehreren Bewerbungen hießen sonst alle Dateien gleich


def find_documents(app, scope: str = "owner") -> dict:
    found: dict[str, str] = {}
    for m in app.documents.list(scope):
        names = " ".join([m.get("title") or "", m.get("filename") or ""] + (m.get("aliases") or [])).lower()
        for key, rx in WANTED.items():
            if re.search(rx, names):
                found[key] = m["document_id"]  # das neueste gewinnt
    return found


def _delivery(cv: str) -> list[dict]:
    """Anschreiben als PDF, kurze Begleitmail, Gmail-Entwurf mit PDF und Lebenslauf im Anhang."""
    return [
        {"title": "PDF", "tool": "create_file", "uses": ["schritt1"],
         "bind": PDF_BIND,
         "instruction": "Anschreiben als PDF ablegen."},
        {"title": "Begleitmail", "uses": ["schritt1", "schritt5"],
         "instruction": "Schreibe die kurze Begleitmail zur Bewerbung (3–4 Sätze, Sie-Form, gleiche Anrede und gleicher Name wie im "
                        "Anschreiben): Bewerbung um welche Stelle, Unterlagen im Anhang, Freude über Rückmeldung. Kein Betreff, keine "
                        "Platzhalter, nur der Mailtext."},
        {"title": "Gmail-Entwurf", "tool": "mail_draft", "uses": ["schritt1"],
         "bind": {"subject": "schritt3", "body": "schritt7", "attachments": f"schritt6,{cv}"},
         "instruction": "Fülle 'to' nur aus, wenn in Schritt 1 eine Bewerbungs-Mailadresse steht. Sonst leeres Objekt."},
    ]


def upgrade(app) -> bool:
    """Früher angelegten Ablauf (ohne PDF und Anhänge) ergänzen. Eigene Änderungen an den ersten fünf Schritten bleiben."""
    sk = app.skills.get(NAME) if app.cfg.skills.enabled else None
    if not sk or sk.get("kind") == "anleitung":
        return False
    if [s["title"] for s in sk["steps"]] != OLD_TITLES:
        pdf = [s for s in sk["steps"] if s.get("tool") == "create_file" and s.get("bind") == OLD_PDF_BIND]
        if not pdf or len(sk["steps"]) < 3 or sk["steps"][2]["title"] != "Betreff":
            return False
        pdf[0]["bind"] = PDF_BIND
        return app.executor.run("skill.save", {"skill": {k: v for k, v in sk.items() if k not in ("version", "updated_at", "created_at")}}, role="owner").ok
    docs = find_documents(app)
    cv = docs.get("lebenslauf")
    if not cv or (sk["steps"][5].get("bind") or {}) != {"subject": "schritt3", "body": "schritt5"}:
        return False
    steps = [{**s, "instruction": OLD_TEXTS.get(s["instruction"], s["instruction"])} for s in sk["steps"][:5]]
    steps[4]["show"] = True
    sk = {**sk, "steps": steps + _delivery(cv), "documents": list(dict.fromkeys([*(sk.get("documents") or []), cv]))}
    return app.executor.run("skill.save", {"skill": {k: v for k, v in sk.items() if k not in ("version", "updated_at", "created_at")}},
                            role="owner").ok


OLD_TITLES = ["Anzeige auswerten", "Abgleich", "Betreff", "Entwurf", "Anschreiben", "Gmail-Entwurf"]


def build(app, docs: dict) -> dict:
    cv = docs["lebenslauf"]
    rules = [docs["regeln"]] if "regeln" in docs else []
    style = [docs["stil"]] if "stil" in docs else []
    steps = [
        {"title": "Anzeige auswerten", "uses": ["eingabe"],
         "instruction": "Nenne knapp: Firma, Stelle, Ansprechperson, Bewerbungs-Mailadresse, wichtigste Anforderungen."},
        {"title": "Abgleich", "uses": ["schritt1", cv],
         "instruction": "Liste die 4 stärksten belegten Passungen und ehrlich die Lücken." + RULE},
        {"title": "Betreff", "uses": ["schritt1"],
         "instruction": SUBJECT},
        {"title": "Entwurf", "uses": ["schritt1", "schritt2", cv, *rules],
         "instruction": DRAFT},
        {"title": "Anschreiben", "uses": ["schritt4", cv, *style], "show": True,
         "instruction": FINAL},
        *_delivery(cv),
    ]
    return {"name": NAME, "title": TITLE, "goal": "Aus einer Stellenanzeige ein belegtes "
            "Anschreiben als PDF erstellen und mit Lebenslauf als Entwurf in Gmail ablegen.", "input": "Text oder Link der Stellenanzeige",
            "trigger": ["stellenanzeige", "stellenausschreibung"], "documents": list(dict.fromkeys([cv, *rules, *style])),
            "steps": steps}


def install(app) -> str:
    docs = find_documents(app)
    if "lebenslauf" not in docs:
        return "Für die Bewerbungs-Automatisierung fehlt mir dein Lebenslauf. Schick ihn mir als Datei mit „Lebenslauf“ im Namen."
    res = app.executor.run("skill.save", {"skill": build(app, docs)}, role="owner")
    if not res.ok:
        return f"Ablauf nicht angelegt: {res.message}"
    used = ", ".join(f"{k} {v}" for k, v in docs.items())
    missing = [n for n, k in (("Bewerbungsregeln", "regeln"), ("Humanizer", "stil")) if k not in docs]
    return (f"Angelegt: Ablauf „bewerbung“ (nutzt {used})." + (f" Nicht gefunden: {', '.join(missing)}." if missing else "")
            + "\nSchick mir eine Stellenanzeige (Text oder Link) und sag, dass du dich bewerben willst. Du bekommst das "
            "Anschreiben als PDF, und in Gmail liegt ein Entwurf mit Anschreiben und Lebenslauf im Anhang. Gesendet wird nichts. /skill bewerbung zeigt die Schritte.")
