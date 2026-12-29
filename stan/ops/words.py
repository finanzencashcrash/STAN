"""Angaben einer Aktion so, wie man sie jemandem sagt. Eine Freigabefrage zeigt nie Programmschreibweise."""

from __future__ import annotations

import re
from difflib import SequenceMatcher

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


def changed(old: str, new: str, around: int = 8) -> str:
    """Was an einem Text anders wird, Stelle für Stelle mit ein paar Wörtern davor und danach. Leer: nichts. Wer ein Wort ändern lässt, soll nicht zwei Seiten vergleichen müssen."""
    if old.strip() == new.strip():
        return ""
    a, b = re.findall(r"\S+\s*", old), re.findall(r"\S+\s*", new)
    m = SequenceMatcher(None, [x.strip() for x in a], [x.strip() for x in b], autojunk=False)
    spots = [g for g in m.get_grouped_opcodes(around) if any(o[0] != "equal" for o in g)]
    if not spots:
        return "Nur Absätze und Leerzeichen."
    if len(spots) > 8 or m.ratio() < 0.4:
        return new.strip()

    def cut(words: list[str], i: int, j: int) -> str:
        return f"{'… ' if i else ''}{' '.join(''.join(words[i:j]).split())}{' …' if j < len(words) else ''}" if j > i else "(nichts)"
    return "\n\n".join(f"Bisher: {cut(a, g[0][1], g[-1][2])}\nNeu: {cut(b, g[0][3], g[-1][4])}" for g in spots)
