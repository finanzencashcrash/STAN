"""Prompt-Cache warm halten (CPU: das Einlesen des Prompts ist der teuerste Teil).

- Start: gesicherte Slots laden; wo das nicht geht, den festen Systemprompt einmal vorberechnen.
- Hat sich der feste Anfang geändert (Update, neu Gemerktes, neuer Skill), liest STAN ihn samt Verlauf in Ruhe neu ein,
  damit nicht die nächste Nachricht darauf wartet.
- Laufend (Worker) und beim Beenden: Slots sichern, damit ein Neustart keinen Kaltstart bedeutet.
Alles ist best effort: Fehler werden protokolliert, blockieren aber nie den Betrieb.
"""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace

from ..util import sha256_bytes

log = logging.getLogger("stan.warm")


def slot_file(slot: int) -> str:
    return f"stan-slot{slot}.bin"


def warm_mark(conv, system: str) -> str:
    return f"{conv.conv_id}:{sha256_bytes(system.encode())}"


def refresh(app) -> bool:
    """Das letzte Gespräch vorab einlesen, wenn der gesicherte Stand nicht mehr passt."""
    conv = app.sessions.latest("owner", "owner")
    if not conv or not app.cfg.llm.warmup:
        return False
    mark = warm_mark(conv, app.agent.static_prompt(conv))
    if getattr(app, "warm_mark", None) == mark:
        return False
    messages = app.agent.warm_messages(conv)
    if messages[-1]["role"] != "user":
        messages.append({"role": "user", "content": "."})
    app.llm.chat(messages, slot=conv.slot(app.cfg.llm.slots), max_tokens=1, priority="background", preempt=False)
    app.warm_mark = mark
    log.info("Gespräch neu eingelesen: %s", conv.conv_id)
    return True


def startup(app, wait_s: float = 120) -> dict:
    try:
        return _startup(app, wait_s)
    finally:
        app.warm_done = True  # auch nach einem Fehler: Hintergrundaufgaben warten darauf


def _startup(app, wait_s: float) -> dict:
    cfg = app.cfg.llm
    deadline = time.monotonic() + wait_s
    while not app.llm.health().get("ok"):
        if time.monotonic() > deadline:
            log.info("Vorwärmen übersprungen: llama-server nicht bereit")
            return {"bereit": False}
        time.sleep(3)
    out = {"geladen": [], "vorgewärmt": []}
    owner = SimpleNamespace(role="owner", scope="owner")
    system = app.agent.static_prompt(owner)  # samt Werkzeugliste, sonst zahlt die erste Nachricht das Einlesen doch
    for slot in range(max(1, cfg.slots)):
        if cfg.persist_slots and app.llm.slot_action(slot, "restore", slot_file(slot)):
            out["geladen"].append(slot)
            continue
        if cfg.warmup and slot < max(1, cfg.slots - 1):  # der letzte Slot gehört der Hintergrundarbeit
            try:
                app.llm.chat([{"role": "system", "content": system}, {"role": "user", "content": "."}],
                             slot=slot, max_tokens=1, priority="background", preempt=False)
                out["vorgewärmt"].append(slot)
            except Exception as exc:
                log.info("Vorwärmen Slot %s fehlgeschlagen: %s", slot, exc)
    row = app.db.one("SELECT value FROM meta WHERE key='warm_mark'")
    app.warm_mark = row["value"] if row and out["geladen"] else None  # nach einem Update passt die Sicherung nicht mehr
    try:
        refresh(app)
    except Exception as exc:
        log.info("Gespräch nicht vorab eingelesen: %s", exc)
    log.info("Prompt-Cache: %s", out)
    return out


def save_all(app, wait_s: float = 10) -> list[int]:
    if not app.cfg.llm.persist_slots or not getattr(app, "warm_done", False):
        return []
    saved = [s for s in range(max(1, app.cfg.llm.slots)) if app.llm.slot_action(s, "save", slot_file(s), wait_s=wait_s)]
    if saved:
        with app.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('warm_mark', ?)", (getattr(app, "warm_mark", None) or "",))
        log.info("Slots gesichert: %s", saved)
    return saved
