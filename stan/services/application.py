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

# ---------------- Heutige Fassung ----------------
# Das Modell liest alles einmal, schreibt den Brieftext einmal und nennt beim Prüfen nur Änderungen. Was in jeder Bewerbung gleich gebaut ist, setzt das Programm ein.
READ = "Werte die Stellenanzeige aus und gleiche sie mit dem Lebenslauf ab. Angaben zur Person nur aus dem Lebenslauf, zur Stelle nur aus der Anzeige. Was nicht dasteht, bleibt leer."
FIELDS = {
    "name": "Vor- und Nachname der sich bewerbenden Person",
    "absender": "deren Anschrift, Telefon und Mailadresse, je eine Zeile, ohne den Namen",
    "ort": "deren Wohnort, nur der Ort",
    "firma": "Name der Firma, darunter Ansprechperson und Anschrift, soweit genannt, je eine Zeile",
    "betreff": "Bewerbung als … (Stelle wie in der Anzeige), Referenznummer nur, wenn sie wörtlich dasteht",
    "anrede": "Sehr geehrte Frau … / Sehr geehrter Herr … mit Komma am Ende. Ohne genannte Person: Sehr geehrte Damen und Herren,",
    "mail": "Mailadresse für die Bewerbung, leer, wenn keine genannt ist",
    "passungen": "die 4 stärksten Passungen zwischen Anforderung und Lebenslauf, je eine kurze Zeile",
    "luecken": "ehrlich, was fehlt",
}
BODY = ("Schreibe den Text des Anschreibens: 3–4 Absätze, Sie-Form, höchstens eine Seite. Nur diese Absätze: Briefkopf, Datum, Betreff, Anrede, Gruß und Name setzt das Programm "
        "davor und dahinter. Halte dich an die Bewerbungsregeln und die Humanizer-Regeln, soweit sie vorliegen. Fehlt eine Angabe, lass sie weg, keine Platzhalter." + RULE)
CHECK = "Prüfe den Entwurf Satz für Satz: Was der Lebenslauf nicht belegt, streichen oder berichtigen. Was gegen die Bewerbungsregeln oder die Humanizer-Regeln verstößt, umformulieren."
LETTER = "{schritt1.name}\n{schritt1.absender}\n\n{schritt1.firma}\n\n{schritt1.ort}, {heute}\n\n**{schritt1.betreff}**\n\n{schritt1.anrede}\n\n{schritt3}\n\nMit freundlichen Grüßen\n\n{schritt1.name}"
MAIL = ("{schritt1.anrede}\n\nanbei sende ich Ihnen meine {schritt1.betreff}. Anschreiben und Lebenslauf finden Sie im Anhang.\n\nÜber Ihre Rückmeldung freue ich mich.\n\n"
        "Mit freundlichen Grüßen\n{schritt1.name}")


def find_documents(app, scope: str = "owner") -> dict:
    found: dict[str, str] = {}
    for m in app.documents.list(scope):
        names = " ".join([m.get("title") or "", m.get("filename") or ""] + (m.get("aliases") or [])).lower()
        for key, rx in WANTED.items():
            if re.search(rx, names):
                if key == "lebenslauf" and whose(app, scope, m["document_id"]):
                    continue  # liegt hier, gehört aber jemand anderem
                found[key] = m["document_id"]  # das neueste gewinnt
    return found


def whose(app, scope: str, doc_id: str) -> str | None:
    """Der Bereich, zu dem ein Lebenslauf nach dem Namen darin gehört, wenn es ein anderer ist."""
    try:
        return app.people.belongs_to("\n".join(s["text"] for s in app.documents.segments(scope, doc_id)[:4]), scope)
    except Exception:
        return None


def for_person(app, scope: str, cv: str | None = None) -> tuple[dict | None, str]:
    """Ablauf für eine andere Person, nur mit ihren Unterlagen: (Ablauf, Grund warum nicht). Die Bewerbungsregeln des Owners bleiben bei ihm, es entsteht auch kein Entwurf in seinem Postfach."""
    name, docs = app.people.name(scope), find_documents(app, scope)
    if cv:
        if not app.documents.manifest(scope, cv):
            return None, f"Dokument {cv} gibt es hier nicht"
        if other := whose(app, scope, cv):
            return None, f"In {cv} steht oben ein anderer Name ({'der des Besitzers' if other == 'owner' else 'eine andere Person'}). Das ist nicht der Lebenslauf von {name}, damit wird keine Bewerbung geschrieben."
        docs["lebenslauf"] = cv
    if "lebenslauf" not in docs:
        return None, f"Es fehlt der Lebenslauf von {name}. Bitte als Datei mit „Lebenslauf“ im Namen schicken, oder lebenslauf = D… angeben, wenn er unter anderem Namen da ist."
    sk = build(app, docs)
    steps = [s for s in sk["steps"] if s.get("tool") != "mail_draft"]
    steps[-1] = {**steps[-1], "text": "Text für die Mail dazu:\n\n" + MAIL, "show": True}
    return {**sk, "title": "Bewerbung", "steps": steps}, ""


def _old_delivery(cv: str) -> list[dict]:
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
    """Früher angelegten Ablauf erneuern. Hat der Owner Schritte selbst geändert, bleiben sie, und es kommt nur dazu, was sie nicht berührt.
    Ein erster Schritt, der nur noch von create_file redet, ist keine Vorgabe, sondern ein misslungener Umbau durch das Modell (28.12.2026: je Bewerbung sechs Briefe statt einem)."""
    from .skills import pretends
    sk = app.skills.get(NAME) if app.cfg.skills.enabled else None
    if not sk or sk.get("kind") or [s["title"] for s in sk["steps"][1:5]] != OLD_TITLES[1:5]:
        return False
    app.skills.fared(NAME, fest=True)
    first, docs = sk["steps"][0], _documents_of(sk["steps"])
    if "lebenslauf" not in docs or first["title"] != OLD_TITLES[0] and not pretends(first):
        return False
    if pretends(first):
        docs |= _wanted_look(app, first, docs)
        first = _former(docs)[0]
    steps = [{**s, "instruction": OLD_TEXTS.get(s.get("instruction"), s.get("instruction"))} for s in (first, *sk["steps"][1:])]
    if len(steps) == 6 and (steps[5].get("bind") or {}) == {"subject": "schritt3", "body": "schritt5"}:
        steps[4]["show"] = True
        steps[5:] = _old_delivery(docs["lebenslauf"])
    for s in steps:
        if s.get("tool") == "create_file" and s.get("bind") == OLD_PDF_BIND:
            s["bind"] = PDF_BIND
    if [{**s, "show": True} for s in steps] == [{**s, "show": True} for s in _former(docs)]:
        steps = build(app, docs)["steps"]
    elif steps[4]["instruction"] == FINAL and "schritt4" in (steps[4].get("uses") or []) and not steps[4].get("tool"):
        steps[4] |= {"revise": "schritt4", "instruction": REVISE}
    if steps == sk["steps"]:
        return False
    new = {**{k: v for k, v in sk.items() if k not in ("version", "updated_at", "created_at")}, "steps": steps, "documents": list(dict.fromkeys([*(sk.get("documents") or []), docs["lebenslauf"]]))}
    return app.executor.run("skill.save", {"skill": new}, role="owner").ok


def _wanted_look(app, step: dict, docs: dict) -> dict:
    """Die Vorlage, die in dem missglückten Schritt stand, gilt weiter: für das Aussehen der PDF. Nimmt das Programm sie ohnehin, braucht es nichts."""
    from ..documents.ops import own_letter
    named = [d for d in re.findall(r"\bD\d{1,6}\b", step.get("instruction") or "") if d not in docs.values()]
    look = next((d for d in named if (app.documents.manifest("owner", d) or {}).get("source_kind") in ("pdf", "docx")), None)
    return {"vorlage": look} if look and look != own_letter(app, "owner") else {}


OLD_TITLES = ["Anzeige auswerten", "Abgleich", "Betreff", "Entwurf", "Anschreiben", "Gmail-Entwurf"]
REVISE = "Prüfe den Entwurf gegen den Lebenslauf und streiche Unbelegtes. Überarbeite den Stil nach den Humanizer-Regeln, soweit sie vorliegen."


def _documents_of(steps: list[dict]) -> dict:
    """Welche Dokumente die frühere Fassung benutzt, nach ihrer Aufgabe."""
    cv = next((r for r in steps[1].get("uses") or [] if r.startswith("D")), None)
    out = {"lebenslauf": cv} if cv else {}
    for key, step in (("regeln", steps[3]), ("stil", steps[4])):
        if d := next((r for r in step.get("uses") or [] if r.startswith("D") and r != cv), None):
            out[key] = d
    return out


def _former(docs: dict) -> list[dict]:
    """Die Schritte, wie sie bis Dezember 2026 angelegt wurden."""
    cv, rules, style = docs["lebenslauf"], [docs["regeln"]] if "regeln" in docs else [], [docs["stil"]] if "stil" in docs else []
    return [
        {"title": "Anzeige auswerten", "uses": ["eingabe"], "instruction": "Nenne knapp: Firma, Stelle, Ansprechperson, Bewerbungs-Mailadresse, wichtigste Anforderungen."},
        {"title": "Abgleich", "uses": ["schritt1", cv], "instruction": "Liste die 4 stärksten belegten Passungen und ehrlich die Lücken." + RULE},
        {"title": "Betreff", "uses": ["schritt1"], "instruction": SUBJECT},
        {"title": "Entwurf", "uses": ["schritt1", "schritt2", cv, *rules], "instruction": DRAFT},
        {"title": "Anschreiben", "uses": ["schritt4", cv, *style], "show": True, "instruction": FINAL},
        *_old_delivery(cv)]


def build(app, docs: dict) -> dict:
    cv = docs["lebenslauf"]
    more = [docs[k] for k in ("regeln", "stil") if k in docs]
    steps = [
        {"title": "Anzeige und Abgleich", "uses": ["eingabe", cv], "instruction": READ, "fields": FIELDS},
        {"title": "Entwurf", "uses": ["schritt1", cv, *more], "instruction": BODY},
        {"title": "Prüfung", "uses": [cv, *more], "revise": "schritt2", "instruction": CHECK},
        {"title": "Anschreiben", "text": LETTER, "show": True},
        {"title": "PDF", "tool": "create_file", "bind": {"content": "schritt4", "format": "=pdf", "filename": "schritt1.betreff", **({"vorlage": docs["vorlage"]} if "vorlage" in docs else {})}},
        {"title": "Begleitmail", "text": MAIL},
        {"title": "Gmail-Entwurf", "tool": "mail_draft", "bind": {"to": "schritt1.mail", "subject": "schritt1.betreff", "body": "schritt6", "attachments": f"schritt5,{cv}"}},
    ]
    return {"name": NAME, "title": TITLE, "goal": "Aus einer Stellenanzeige ein belegtes "
            "Anschreiben als PDF erstellen und mit Lebenslauf als Entwurf in Gmail ablegen.", "input": "Text oder Link der Stellenanzeige",
            "trigger": ["stellenanzeige", "stellenausschreibung"], "documents": list(dict.fromkeys([cv, *more])),
            "steps": steps}


def install(app) -> str:
    docs = find_documents(app)
    if "lebenslauf" not in docs:
        return "Für die Bewerbungs-Automatisierung fehlt mir dein Lebenslauf. Schick ihn mir als Datei mit „Lebenslauf“ im Namen."
    res = app.executor.run("skill.save", {"skill": build(app, docs)}, role="owner")
    if not res.ok:
        return f"Ablauf nicht angelegt: {res.message}"
    app.skills.fared(NAME, fest=True)
    used = ", ".join(f"{k} {v}" for k, v in docs.items())
    missing = [n for n, k in (("Bewerbungsregeln", "regeln"), ("Humanizer", "stil")) if k not in docs]
    return (f"Angelegt: Ablauf „bewerbung“ (nutzt {used})." + (f" Nicht gefunden: {', '.join(missing)}." if missing else "")
            + "\nSchick mir eine Stellenanzeige (Text oder Link) und sag, dass du dich bewerben willst. Du bekommst das "
            "Anschreiben als PDF, und in Gmail liegt ein Entwurf mit Anschreiben und Lebenslauf im Anhang. Gesendet wird nichts. /skill bewerbung zeigt die Schritte.")
