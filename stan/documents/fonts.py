"""Schriften: Was ein Vorbild benutzt, muss auf diesem PC auch da sein, sonst sieht der Nachbau anders aus.

Fehlt eine, holt STAN sie einmal bei Google Fonts (frei lizenziert, übertragen wird nur ihr Name) und legt sie zu den Schriften des Benutzers. Damit haben sie auch LibreOffice
und alle anderen Programme. Für Schriften, die es nur zu kaufen gibt, steht dort meist ein Doppelgänger mit denselben Maßen: Zeilen brechen dann genauso um wie im Original."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from pathlib import Path

log = logging.getLogger("stan.fonts")

TWINS = {"arial": "Arimo", "helvetica": "Arimo", "liberation sans": "Arimo", "times new roman": "Tinos", "times": "Tinos", "liberation serif": "Tinos",
         "courier new": "Cousine", "courier": "Cousine", "calibri": "Carlito", "cambria": "Caladea", "georgia": "Gelasio"}
BUILT_IN = ("nimbus sans", "charis sil")  # bringt das PDF-Programm selbst mit, als sans-serif und serif
SECOND = {"arimo": "Liberation Sans", "tinos": "Liberation Serif", "cousine": "Liberation Mono"}  # dieselben Maße, auf fast jedem Linux vorhanden
CSS_URL = "https://fonts.googleapis.com/css2"
CUTS = (("normal", "normal", "0,400"), ("bold", "normal", "0,700"), ("normal", "italic", "1,400"), ("bold", "italic", "1,700"))
AGAIN_S = 6 * 3600  # so lange wird nach einem Fehlschlag nicht noch einmal gefragt
_tried: dict[str, float] = {}


def folder() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "fonts" / "stan"


def _own(family: str) -> dict[tuple[str, str], str]:
    stem = re.sub(r"\W+", "", family)
    return {(w, s): str(f) for w, s, _ in CUTS if (f := folder() / f"{stem}-{w}-{s}.ttf").exists()}


def _installed(family: str) -> dict[tuple[str, str], str]:
    out = {}
    for weight, style, _ in CUTS:
        try:
            got = subprocess.run(["fc-match", "-f", "%{file}|%{family}", f"{family}:{'bold' if weight == 'bold' else 'regular'}:{'italic' if style == 'italic' else 'roman'}"],
                                 capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            return {}
        file, _, names = got.partition("|")
        if family.replace(" ", "").lower() in {n.replace(" ", "").lower() for n in names.split(",")} and file.lower().endswith((".ttf", ".otf")):
            out[weight, style] = file
    if len(set(out.values())) < len(out):  # eine Datei für alle Schnitte (variable Schrift): Fett käme damit nicht fett heraus
        return {}
    return out if ("normal", "normal") in out else {}


def _names(family: str) -> list[str]:
    """Die Schrift selbst, dann Doppelgänger mit denselben Maßen."""
    if family.lower() in BUILT_IN:
        return []
    twin = TWINS.get(family.lower(), "")
    return [x for x in dict.fromkeys([family, twin, SECOND.get((twin or family).lower(), "")]) if x]


def files(family: str) -> dict[tuple[str, str], str]:
    """(Stärke, Lage) -> Datei. Leer, wenn es weder die Schrift noch einen Doppelgänger gibt."""
    return next((got for name in _names(family) if (got := _own(name) or _installed(name))), {})


def wanted(css: str) -> list[str]:
    return list(dict.fromkeys(m.strip() for m in re.findall(r"font-family\s*:\s*[\"']([^\"']{3,40})[\"']", css or "")))


def provide(app, css: str) -> None:
    """Dafür sorgen, dass die Schriften einer Gestaltung da sind. Ohne Netz bleibt es beim Doppelgänger, und später wird es noch einmal versucht."""
    for family in wanted(css):
        name = next((x for x in _names(family) if _own(x) or _installed(x)), "")
        if name in (family, TWINS.get(family.lower())) and name:
            continue
        for x in _names(family)[:2]:
            if time.time() - _tried.get(x, 0) > AGAIN_S and _fetched(app, x):
                break


def _fetched(app, family: str) -> bool:
    _tried[family] = time.time()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 ]{2,40}", family) or not app.cfg.online.fetch_enabled:
        return False
    try:
        with app.http(timeout=20) as h:
            r = h.get(CSS_URL, params={"family": f"{family}:ital,wght@" + ";".join(c for _, _, c in CUTS)})
            if r.status_code == 400:  # nicht jede Schrift hat alle vier Schnitte
                r = h.get(CSS_URL, params={"family": f"{family}:wght@400;700"})
            if r.status_code != 200:
                log.info("Schrift %s gibt es dort nicht (%s)", family, r.status_code)
                return False
            got = {}
            for block in re.findall(r"@font-face\s*\{([^}]*)\}", r.text):
                url = re.search(r"url\((https://fonts\.gstatic\.com/[^)]+\.ttf)\)", block)
                cut = ("bold" if "font-weight: 700" in block else "normal", "italic" if "font-style: italic" in block else "normal")
                if url and len(data := h.get(url[1]).content) > 5000 and data[:4] in (b"\0\1\0\0", b"true", b"OTTO"):
                    got[cut] = data
    except Exception as exc:  # kein Netz: kein Grund, einen Brief nicht zu schreiben
        log.info("Schrift %s nicht geholt: %s", family, exc)
        return False
    if ("normal", "normal") not in got:
        return False
    folder().mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"\W+", "", family)
    for (weight, style), data in got.items():
        tmp = folder() / f".{os.getpid()}.tmp"
        tmp.write_bytes(data)
        tmp.replace(folder() / f"{stem}-{weight}-{style}.ttf")
    log.info("Schrift %s eingerichtet (%d Schnitte)", family, len(got))
    return True
