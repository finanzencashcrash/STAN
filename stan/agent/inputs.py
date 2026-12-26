"""Eingaben eines Werkzeugs, bevor es sie bekommt: Unsichtbares entfernen und Daten prüfen, die es im Kalender nicht gibt.

An einer Stelle für alle Werkzeuge. Die Grammatik des Modells lässt den 29.02.2027 oder den 13. Monat zu, weil sie nur die Schreibweise kennt.
"""

from __future__ import annotations

import calendar
import re
from datetime import date

FIRST, LAST = 1900, 2200
MONTHS = ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember")
_HIDDEN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")
_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?")


class InputError(Exception):
    """Mit dieser Eingabe geht es nicht. Der Text sagt, warum und was stattdessen."""


def clean(value):
    if isinstance(value, str):
        return _HIDDEN.sub("", value)
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    return [clean(v) for v in value] if isinstance(value, list) else value


def date_fields(schema: dict) -> frozenset[str]:
    """Felder, die laut Beschreibung ein Datum sind."""
    found: set[str] = set()

    def walk(s, name: str = "") -> None:
        if isinstance(s, dict):
            if isinstance(p := s.get("pattern"), str) and r"\d{4}-\d{2}" in p:
                found.add(name)
            for k, v in (s.get("properties") or {}).items():
                walk(v, k)
            for k in ("items", "anyOf", "oneOf", "allOf"):
                walk(s.get(k), name)
        elif isinstance(s, list):
            for x in s:
                walk(x, name)
    walk(schema)
    return frozenset(found)


def check_dates(value, fields: frozenset[str], name: str = "") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            check_dates(v, fields, k)
    elif isinstance(value, list):
        for v in value:
            check_dates(v, fields, name)
    elif isinstance(value, str) and name in fields and (m := _DATE.fullmatch(value.strip())):
        y, mo, d = int(m[1]), int(m[2]), int(m[3])
        if not FIRST <= y <= LAST:
            raise InputError(f"{name}: Das Jahr {y} liegt außerhalb von {FIRST} bis {LAST}")
        if not 1 <= mo <= 12:
            raise InputError(f"{name}: Einen {mo}. Monat gibt es nicht ({value})")
        days = calendar.monthrange(y, mo)[1]
        if not 1 <= d <= days:
            raise InputError(f"{name}: Den {d:02d}.{mo:02d}.{y} gibt es nicht, der {MONTHS[mo - 1]} {y} hat {days} Tage. Der letzte ist der {date(y, mo, days):%Y-%m-%d}")
        if m[4] and (int(m[4]) > 23 or int(m[5]) > 59):
            raise InputError(f"{name}: Die Uhrzeit {m[4]}:{m[5]} gibt es nicht")
