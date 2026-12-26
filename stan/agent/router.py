"""Form der Nachricht: Schrägstrich-Befehl, Freigabecode, Antwortlänge, Anrede. Worum es geht, entscheidet das Modell."""

from __future__ import annotations

import re
from dataclasses import dataclass

MODES = {"kurz": ("Max 3 short lines.", 300), "schnell": ("One line.", 120),
         "detail": ("Detailed and structured, still no fluff.", 2000)}


@dataclass
class Route:
    text: str
    mode: str | None = None
    mode_hint: str = ""
    max_tokens: int | None = None
    command: str | None = None
    command_args: str = ""


COMMANDS = {"neu", "reset", "status", "stop", "weiter", "ok", "nein", "docs", "dokumente", "alias", "hilfe", "help",
            "freigaben", "briefing", "aufgaben", "senden", "lernen", "karten", "mails", "termine", "wetter", "news",
            "erinnerungen", "zurueck", "woche", "recherche", "skill", "skills", "checks", "check", "update", "bericht"}
# Ansprache „Stan, …“ / „Hey Stan …“ wird entfernt – der Name ist fest, der Rest ist die eigentliche Nachricht.
ADDRESS = re.compile(r"^\s*(?:(?:hey|hi|hallo|moin|servus|ok|okay|sag mal)[\s,]+)?stan\b[\s,:!.?-]*", re.I)


def route(text: str) -> Route:
    raw = text.strip()
    raw = ADDRESS.sub("", raw, count=1).strip() or raw
    mode, hint, max_tokens = None, "", None
    m = re.match(r"^(kurz|schnell|detail)\s*:\s*", raw, re.I)
    if m:
        mode = m.group(1).lower()
        hint, max_tokens = MODES[mode]
        raw = raw[m.end():]
    cm = re.match(r"^[/!](\w+)\s*(.*)$", raw, re.S)
    if cm:
        name = cm.group(1).lower().replace("ü", "ue")
        return Route(raw, mode, hint, max_tokens, name if name in COMMANDS else "hilfe", cm.group(2).strip())
    om = re.match(r"^(ok|ja|freigeben|nein|ablehnen)\s+([A-Z2-9]{5})\s*$", raw, re.I)
    if om:
        return Route(raw, mode, hint, max_tokens, "ok" if om.group(1).lower() in ("ok", "ja", "freigeben") else "nein",
                     om.group(2).upper())
    return Route(raw, mode, hint, max_tokens)
