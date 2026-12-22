"""Deterministisches Routing zuerst (Blueprint §9.1): Befehle, Antwortmodus, Aufgabenklasse.

Kein zusätzliches Router-Modell. Bei Mehrdeutigkeit wird die Klasse "general" mit einem mittleren
Werkzeugsatz gewählt – das Hauptmodell entscheidet dann selbst.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MODES = {"kurz": ("Max 3 short lines.", 300), "schnell": ("One line.", 120),
         "detail": ("Detailed and structured, still no fluff.", 2000)}


@dataclass
class Route:
    text: str
    task_class: str
    mode: str | None
    mode_hint: str
    max_tokens: int | None
    command: str | None = None
    command_args: str = ""
    # Bei Folge-Nachrichten („ja mach“): Text des vorigen Auftrags, damit Werkzeugauswahl und Kontext passen
    topic: str = ""


COMMANDS = {"neu", "reset", "status", "stop", "weiter", "ok", "nein", "docs", "dokumente", "alias", "hilfe", "help",
            "freigaben", "briefing", "aufgaben", "senden", "lernen", "karten", "mails", "termine", "wetter", "news",
            "erinnerungen", "woche", "recherche", "skill", "skills", "checks", "check"}

# Ansprache „Stan, …“ / „Hey Stan …“ wird entfernt – der Name ist fest, der Rest ist die eigentliche Nachricht.
ADDRESS = re.compile(r"^\s*(?:(?:hey|hi|hallo|moin|servus|ok|okay|sag mal)[\s,]+)?stan\b[\s,:!.?-]*", re.I)

# Vor allen anderen Regeln: „erinnere mich morgen an den Termin“ ist eine Erinnerung, kein Kalenderauftrag
_REP = (r"(jede[nsrm]? (tag|morgen|abend|woche|monat|stunde|montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag)|"
        r"täglich|werktags|wöchentlich|monatlich|stündlich|regelmäßig|immer wieder|alle \d+ (minuten|stunden|tage)|"
        r"montags|dienstags|mittwochs|donnerstags|freitags|samstags|sonntags|jeden morgen)")
_PRUEF = (r"(prüf\w*|überprüf\w*|check\w*|kontrollier\w*|überwach\w*|beobacht\w*|schau\w*( nach)?|such\w*|"
          r"sieh nach|fass\w*.{0,30}zusammen|werte\w* .{0,30}aus|durchsuch\w*)")

PRE_RULES: list[tuple[str, str]] = [
    # Wiederkehrende Prüfaufgaben („prüf jeden Freitag …“); reine „erinnere mich“-Sätze bleiben Erinnerungen
    (rf"^(?!.*\berinner)(?=.*\b{_REP}\b)(?=.*\b{_PRUEF}\b)|\bprüfaufgaben?\b|\bheartbeat\w*|"
     r"\b(überwach|behalt\w*)\b.{0,60}\b(im auge|für mich)\b|\bhalt\w*\b.{0,40}\bim auge\b|"
     r"\bsag (mir )?bescheid,? (wenn|sobald|falls)\b", "checks"),
    (r"\b(was (hab|habe|hatte) ich (dir )?.{0,40}\b(gesagt|geschrieben|geschickt|erzählt)|hatten wir (schon|mal|über)|"
     r"haben wir (über|schon)\b.{0,40}(gesprochen|geredet|besprochen)|worüber haben wir|erinnerst du dich|chatverlauf|"
     r"im chat (gesagt|geschrieben)|du hattest (gesagt|geschrieben))", "history"),
    (r"^(erinner\w* mich|remind me)\b|\b(erinner\w* mich|weck mich)\b.{0,60}\b(um|morgen|übermorgen|heute|in \d+|"
     r"am|jeden|jede|täglich|wöchentlich|montags?|dienstags?|mittwochs?|donnerstags?|freitags?|samstags?|sonntags?|"
     r"\d{1,2}[:.]\d{2}|\d{1,2} uhr)|\berinnerung(en)?\b", "reminder"),
    # Eigene Abläufe bauen/ändern: „erstelle eine Automatisierung …“, „optimiere den Bewerbungsworkflow“
    (r"automatisier|automation|workflow|\bskills?\b|\b(erstell|bau|leg|richt|ergänz|optimier|überarbeit|änder|"
     r"verbesser)\w*\b.{0,60}\b(ablauf|abläufe|routine)\w*|\b(optimier|ergänz|überarbeit|verbesser|erweiter)\w*\b"
     r".{0,60}\b(fehlende\w*|funktion\w*|schritte?)\b", "skill"),
]

# Regeln, die nur greifen, wenn der passende Connector eingerichtet ist (feature, muster, klasse)
FEATURE_RULES: list[tuple[str, str, str]] = [
    ("github", r"\bgithub\b|\bgit-?repo", "skill"),
    ("learning", r"^(lernen|lern mit mir|frag mich ab|abfrage|quiz)\b|\b(frag mich\b.{0,40}\bab|lass uns lernen|"
                 r"(lern|kartei)karten abfragen|abfragen bitte)\b", "quiz"),
    ("learning", r"\b(lernkarte|karteikarte|lernstand|lernfortschritt)\w*", "learning"),
    ("google", r"\b(e-?mails?|mails?|gmail|posteingang|postfach|entw[uü]rfe?|antwortentwurf|ent\d+|m\d+)\b", "mail"),
    ("google", r"\b(kalender\w*|termin\w*|meeting|verabredung|eintragen|trag\w*\b.{0,60}\bein|was (hab|habe) ich (heute|morgen|"
               r"übermorgen|am|diese woche|nächste woche)|wann (ist|hab|habe)|was steht\b.{0,25}\ban|tagesplan|k\d+)\b", "calendar"),
    ("weather", r"\b(wetter|regen\w*|regnet|schnee\w*|temperatur|sonnig|regenschirm|schirm|gewitter|wie warm|wie kalt)\b",
     "weather"),
    ("news", r"\b(news|schlagzeilen|neuigkeiten|was gibt'?s neues)\b", "news"),
    ("web", r"^(recherchier\w*|recherche zu|mach (mir )?eine recherche)\b|\b(recherchier\w*|recherche)\b.{0,30}"
            r"\b(im hintergrund|gründlich|ausführlich)\b", "research"),
    ("web", r"\b(such\w*\b.{0,40}\b(im netz|im internet|im web|online)|im internet|im netz|recherchier\w*|google mal|"
            r"websuche|webseite)\b|https?://", "web"),
]

RULES: list[tuple[str, str]] = [
    (r"\b(sende|schick|schreib)\w*\b.*\b(an|whatsapp|nachricht)\b", "message"),
    (r"\b(nenn|benenn|alias|heißt ab jetzt|umbenennen)\w*\b", "documents"),
    (r"\b(welche|liste|zeig)\w*\b.*\b(dokumente|dateien|uploads)\b", "documents"),
    (r"^(merk dir|notier|vermerk|erinner mich|halte fest)\b", "memory"),
    (r"\b(trade|trades|trading|journal|drawdown|profit factor|trefferquote|mt5)\w*\b", "trading"),
    (r"\b(npv|kapitalwert|irr|zins|rendite|annuität|tilgung|positionsgröße|position size|rechne|berechne|was wäre wenn|szenario)\w*\b|\d\s*[\+\*/×]\s*\d|\d\s+-\s+\d", "calc"),
    (r"\b(note|noten|ects|schnitt|durchschnitt|summe|tabelle|excel|spalte|zeile|zelle|sheet|budget|ausgaben|kalorien|csv|wie viele|anzahl|maximal|minimal)\w*\b", "table"),
    (r"\b(merk dir|notier|vermerk|erinner|aufgabe|deadline|frist|termin|ereignis|event|entschied|entscheidung|bestanden|beworben)\w*\b", "memory"),
    (r"\b(plan|priorisier|wochenplan|lernplan|was steht\b.{0,25}\ban\b|was muss ich|todo|projekt)\w*\b", "planning"),
    (r"\b(mein profil|über mich|identität|meine ziele|kommunikationsstil)\b", "identity"),
    (r"\b(was steht|laut|quelle|seite|dokument|skript|pdf|vertrag|zeig die stelle|definition|erklär|was ist|was sind|wie funktioniert|zusammenfass)\w*\b", "knowledge"),
]

SMALLTALK = re.compile(r"^\s*(hi|hallo|hey|moin|servus|guten (morgen|tag|abend)|danke|dankeschön|ok|okay|super|"
                       r"alles klar|gute nacht|wie geht'?s( dir)?)\W*$", re.I)


def route(text: str, has_attachment: bool = False, working_set_has_tables: bool = False,
          features: set[str] | frozenset[str] = frozenset()) -> Route:
    raw = text.strip()
    stripped = ADDRESS.sub("", raw, count=1).strip()
    raw = stripped if stripped else ("hallo" if ADDRESS.match(raw) else raw)
    mode, hint, max_tokens = None, "", None
    m = re.match(r"^(kurz|schnell|detail)\s*:\s*", raw, re.I)
    if m:
        mode = m.group(1).lower()
        hint, max_tokens = MODES[mode]
        raw = raw[m.end():]
    cm = re.match(r"^[/!](\w+)\s*(.*)$", raw, re.S)
    if cm and cm.group(1).lower() in COMMANDS:
        return Route(raw, "command", mode, hint, max_tokens, cm.group(1).lower(), cm.group(2).strip())
    om = re.match(r"^(ok|ja|freigeben|nein|ablehnen)\s+([A-Z2-9]{5})\s*$", raw, re.I)
    if om:
        return Route(raw, "command", mode, hint, max_tokens, "ok" if om.group(1).lower() in ("ok", "ja", "freigeben")
                     else "nein", om.group(2).upper())
    if SMALLTALK.match(raw) and not has_attachment:
        return Route(raw, "chat", mode, hint, max_tokens)
    low = raw.lower()
    for pat, cls in PRE_RULES:
        if re.search(pat, low):
            return Route(raw, cls, mode, hint, max_tokens)
    for feat, pat, cls in FEATURE_RULES:
        if feat in features and re.search(pat, low):
            return Route(raw, cls, mode, hint, max_tokens)
    for pat, cls in RULES:
        if re.search(pat, low):
            if cls == "knowledge" and working_set_has_tables and re.search(r"\b(note|tabelle|excel|wert)\w*", low):
                cls = "table"
            return Route(raw, cls, mode, hint, max_tokens)
    return Route(raw, "general", mode, hint, max_tokens)


# Bestätigungen und kurze Anstöße, die sich auf den vorigen Turn beziehen
FOLLOWUP = re.compile(
    r"^\s*((ja|jo|jep|jup|yes|ok|okay|klar|gerne?|bitte|genau|richtig|passt|einverstanden|unbedingt|"
    r"auf jeden fall|mach|machs|mach'?s|mach das|mach mal|mach weiter|tu das|tus|los|leg los|weiter|nur zu|"
    r"und|und\?|hallo|nochmal|noch mal|versuch'?s? (es )?nochmal|probier'?s? nochmal|jetzt|sofort|"
    r"go|do it|ausführen|eintragen|anlegen|senden|schicken|löschen|erledigen|umsetzen|setz (es|das|sie) um|"
    r"doch( (kannst|sollst) (du|das)( das| schon)?)?|du (kannst|sollst) das( doch)?|fang an|mach einfach|einfach machen|frag nicht( jedes mal| immer| mehr| nach| so viel)?|nicht fragen|"
    r"hör auf zu fragen|ohne (nach)?fragen|alles|alle|beides|überarbeite (es|das|sie|ihn)|"
    r"überarbeiten|ergänzen|optimieren|verbessern)[\s,.!?]*)+$", re.I)
# Am Ablauf weiterbauen: bleibt im Bau-Modus, auch ohne „Skill“/„Workflow“ im Satz
IMPROVE = re.compile(r"\b(optimier|ergänz|überarbeit|verbesser|erweiter|änder|korrigier|anpass|pass\w* an|füg\w* hinzu|"
                     r"fehlt|fehlend|nimm|streich|kürz|schritt)\w*", re.I)
# Klassen, deren Werkzeuge ein Folge-„ja“ nicht verlieren darf
NO_INHERIT = {"chat", "general", "command", "quiz", "research", "history", "kairos"}


def is_followup(text: str, last_assistant: str, last_class: str | None, current_class: str,
                announced: bool = False) -> bool:
    """Bezieht sich die Nachricht auf den vorigen Turn (Bestätigung oder Antwort auf eine Rückfrage)?"""
    if not last_class or last_class in NO_INHERIT or current_class not in ("chat", "general"):
        return False
    t = text.strip()
    last = (last_assistant or "").strip()
    asked = bool(last) and "?" in last.splitlines()[-1]
    if last_class == "skill" and current_class == "general" and IMPROVE.search(t):
        return True
    if current_class == "chat":  # „ok“/„okay“ ist nur nach Rückfrage oder bloßer Ankündigung ein Auftrag
        return bool(FOLLOWUP.match(t)) and (asked or announced)
    if FOLLOWUP.match(t):
        return True
    # Kurze Antwort auf eine Rückfrage („um 15 Uhr“, „der Zahnarzt“)
    return asked and len(t.split()) <= 12
