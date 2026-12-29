"""Angaben einer Aktion so, wie man sie jemandem sagt. Eine Freigabefrage zeigt nie Programmschreibweise."""

from __future__ import annotations

from .undo import WHAT

NAMES = {"title": "Titel", "titel": "Titel", "instruction": "Auftrag", "text": "Text", "name": "Name", "when": "Wann", "wann": "Wann", "date": "Tag", "time": "Uhrzeit", "repeat": "Wiederholung", "repeat_until": "Bis",
         "status": "Stand", "ziel": "Ziel", "pruefung": "Prüfung", "kapitel": "Kapitel", "kurse": "Kurse", "gewicht": "Gewicht", "alle_minuten": "Abstand in Minuten", "fragen_am_tag": "Mal am Tag", "fragen": "Fragen auf einmal",
         "von": "Von", "bis": "Bis", "tage": "Tage", "pause_bis": "Pause bis", "an": "Läuft", "art": "Art", "document_id": "Dokument", "phone": "Telefon", "email": "Mail", "notes": "Notiz", "reason": "Grund", "id": "Nummer",
         "reminder": "Erinnerung", "alle": "Jedes wievielte Mal", "skill": "Ablauf", "person": "Person", "zurueck": "Zurückholen", "result": "Ergebnis"}


def value(v) -> str:
    if isinstance(v, bool):
        return "ja" if v else "nein"
    if isinstance(v, dict):
        return ", ".join(f"{NAMES.get(k, k)} {value(x)}" for k, x in v.items() if x not in (None, "", []))
    return ", ".join(value(x) for x in v) if isinstance(v, (list, tuple)) else str(v)


def in_words(args: dict) -> str:
    return "\n".join(f"{NAMES.get(k, k.replace('_', ' ').capitalize())}: {value(v)}" for k, v in args.items() if v not in (None, "", [], {}) and k not in ("conv_id", "was"))


def plain(name: str, args: dict) -> tuple[str, str]:
    """Für jede Aktion, die sich nicht selbst beschreibt."""
    return WHAT.get(name, name.replace(".", " ")), in_words(args)
