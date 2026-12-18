"""Deterministisches Routing zuerst (Blueprint §9.1): Befehle, Antwortmodus, Aufgabenklasse.

Kein zusätzliches Router-Modell. Bei Mehrdeutigkeit wird die Klasse "general" mit einem mittleren
Werkzeugsatz gewählt – das Hauptmodell entscheidet dann selbst.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MODES = {"kurz": ("Antworte in höchstens 3 Sätzen.", 300), "schnell": ("Antworte in einer knappen Zeile.", 120),
         "detail": ("Antworte ausführlich und strukturiert.", 2000)}


@dataclass
class Route:
    text: str
    task_class: str
    mode: str | None
    mode_hint: str
    max_tokens: int | None
    command: str | None = None
    command_args: str = ""


COMMANDS = {"neu", "reset", "status", "stop", "weiter", "ok", "nein", "docs", "dokumente", "alias", "hilfe", "help",
            "freigaben", "briefing", "aufgaben"}

RULES: list[tuple[str, str]] = [
    (r"\b(sende|schick|schreib)\w*\b.*\b(an|whatsapp|nachricht)\b", "message"),
    (r"\b(nenn|benenn|alias|heißt ab jetzt|umbenennen)\w*\b", "documents"),
    (r"\b(welche|liste|zeig)\w*\b.*\b(dokumente|dateien|uploads)\b", "documents"),
    (r"^(merk dir|notier|vermerk|erinner mich|halte fest)\b", "memory"),
    (r"\b(trade|trades|trading|journal|drawdown|profit factor|trefferquote|mt5)\w*\b", "trading"),
    (r"\b(npv|kapitalwert|irr|zins|rendite|annuität|tilgung|positionsgröße|position size|rechne|berechne|was wäre wenn|szenario)\w*\b|\d\s*[\+\*/×]\s*\d|\d\s+-\s+\d", "calc"),
    (r"\b(note|noten|ects|schnitt|durchschnitt|summe|tabelle|excel|spalte|zeile|zelle|sheet|budget|ausgaben|kalorien|csv|wie viele|anzahl|maximal|minimal)\w*\b", "table"),
    (r"\b(merk dir|notier|vermerk|erinner|aufgabe|deadline|frist|termin|ereignis|event|entschied|entscheidung|bestanden|beworben)\w*\b", "memory"),
    (r"\b(plan|priorisier|wochenplan|lernplan|was steht an|was muss ich|todo|projekt)\w*\b", "planning"),
    (r"\b(mein profil|über mich|identität|meine ziele|kommunikationsstil)\b", "identity"),
    (r"\b(was steht|laut|quelle|seite|dokument|skript|pdf|vertrag|zeig die stelle|definition|erklär|was ist|was sind|wie funktioniert|zusammenfass)\w*\b", "knowledge"),
]

SMALLTALK = re.compile(r"^\s*(hi|hallo|hey|moin|servus|guten (morgen|tag|abend)|danke|dankeschön|ok|okay|super|"
                       r"alles klar|gute nacht|wie geht'?s( dir)?)\W*$", re.I)


def route(text: str, has_attachment: bool = False, working_set_has_tables: bool = False) -> Route:
    raw = text.strip()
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
    for pat, cls in RULES:
        if re.search(pat, low):
            if cls == "knowledge" and working_set_has_tables and re.search(r"\b(note|tabelle|excel|wert)\w*", low):
                cls = "table"
            return Route(raw, cls, mode, hint, max_tokens)
    return Route(raw, "general", mode, hint, max_tokens)
