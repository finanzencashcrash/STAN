"""Fertiger Ablauf „bewerbung“: Stellenanzeige -> Anschreiben -> Gmail-Entwurf.

Wird fest angelegt statt vom Modell zusammengebaut (kleine Modelle scheitern an langen Abläufen). Nutzt die
vorhandenen Dokumente Lebenslauf, Bewerbungsautomatisierung und Humanizer. Danach normal änderbar (Skill).
"""

from __future__ import annotations

import re

NAME = "bewerbung"
TITLE = "Bewerbung: Anschreiben und Gmail-Entwurf"
BUILD = re.compile(r"(?=.*(automati|workflow|\bskill|ablauf))(?=.*(anschreiben|bewerb|stellenanzeige|stellenausschreibung))",
                   re.I | re.S)
AD = re.compile(r"^\s*stellen(anzeige|ausschreibung)\b", re.I)
WANTED = {"lebenslauf": r"lebenslauf|\bcv\b|curriculum", "regeln": r"bewerbungsautomat|bewerbungs-?(regeln|pipeline)",
          "stil": r"humanizer"}
RULE = " Erfinde nichts: Angaben zur Person stammen nur aus dem Lebenslauf."


def find_documents(app, scope: str = "owner") -> dict:
    found: dict[str, str] = {}
    for m in app.documents.list(scope):
        names = " ".join([m.get("title") or "", m.get("filename") or ""] + (m.get("aliases") or [])).lower()
        for key, rx in WANTED.items():
            if re.search(rx, names):
                found[key] = m["document_id"]  # das neueste gewinnt
    return found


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
         "instruction": "Gib nur eine Betreffzeile für die Bewerbung aus, ohne Anführungszeichen."},
        {"title": "Entwurf", "uses": ["schritt1", "schritt2", cv, *rules],
         "instruction": "Schreibe das Anschreiben (höchstens eine Seite, Sie-Form, mit Anrede und Gruß). Halte dich an "
                        "die Bewerbungsregeln, soweit sie vorliegen." + RULE},
        {"title": "Anschreiben", "uses": ["schritt4", cv, *style],
         "instruction": "Prüfe den Entwurf gegen den Lebenslauf und streiche Unbelegtes. Überarbeite den Stil nach den "
                        "Humanizer-Regeln, soweit sie vorliegen. Gib nur das fertige Anschreiben aus."},
        {"title": "Gmail-Entwurf", "tool": "mail_draft", "uses": ["schritt1"], "bind": {"subject": "schritt3", "body": "schritt5"},
         "instruction": "Fülle nur 'to' aus, und nur wenn in Schritt 1 eine Bewerbungs-Mailadresse steht. Kein reply_to."},
    ]
    return {"name": NAME, "title": TITLE, "goal": "Aus einer Stellenanzeige ein belegtes "
            "Anschreiben erstellen und als Entwurf in Gmail ablegen.", "input": "Text oder Link der Stellenanzeige",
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
            + "\nSchick mir eine Nachricht, die mit „Stellenanzeige:“ beginnt, dahinter der Text oder Link. Du bekommst das "
            "Anschreiben, und in Gmail liegt ein Entwurf. Gesendet wird nichts. /skill bewerbung zeigt die Schritte.")
