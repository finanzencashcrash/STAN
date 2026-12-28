"""Prompt-Cache warm halten (CPU: das Einlesen des Prompts ist der teuerste Teil).

- Start: gesicherte Slots laden; wo das nicht geht, den festen Systemprompt einmal vorberechnen.
- Nach jeder Antwort und jeder Meldung liest STAN voraus, was vor der nächsten Nachricht schon feststeht (agent/standing.py). Kommt sie mittendrin,
  bricht er ab; das bis dahin Gelesene bleibt.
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


def refresh(app) -> bool:
    """Vorauslesen: Alles, was vor der nächsten Nachricht schon feststeht, liest das Modell jetzt. Gibt es nichts Neues, passiert nichts."""
    conv = app.sessions.latest("owner", "owner")
    if not conv or not app.cfg.llm.warmup:
        return False
    with app.channels.turn(f"{conv.channel}:{conv.peer}"):  # nicht mitten in einer Antwort
        messages = app.agent.warm_messages(conv)
    slot = conv.slot(app.cfg.llm.slots)
    mark = f"{slot}:{sha256_bytes(repr(messages).encode())}"
    if getattr(app, "warm_mark", None) == mark:
        return False
    app.llm.chat(messages, slot=slot, max_tokens=1, priority="ahead", wait_s=300, checked="liest nur voraus, schreibt nichts")
    app.warm_mark = mark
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
        if cfg.warmup and slot < max(1, cfg.slots - 1) and not app.sessions.latest("owner", "owner"):  # der letzte Slot gehört der Hintergrundarbeit
            try:
                app.llm.chat([{"role": "system", "content": system}, {"role": "user", "content": "."}],
                             slot=slot, max_tokens=1, priority="background", preempt=False, checked="liest nur voraus, schreibt nichts")
                out["vorgewärmt"].append(slot)
            except Exception as exc:
                log.info("Vorwärmen Slot %s fehlgeschlagen: %s", slot, exc)
    app.warm_mark = None  # immer einmal vorauslesen: Passt die Sicherung, dauert es einen Augenblick, sonst wartet wenigstens nicht die erste Nachricht darauf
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
        log.info("Slots gesichert: %s", saved)
    return saved
