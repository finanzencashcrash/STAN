"""Prompt-Cache warm halten (CPU: das Einlesen des Prompts ist der teuerste Teil).

- Start: gesicherte Slots laden; wo das nicht geht, den festen Systemprompt einmal vorberechnen.
- Laufend (Worker) und beim Beenden: Slots sichern, damit ein Neustart keinen Kaltstart bedeutet.
Alles ist best effort: Fehler werden protokolliert, blockieren aber nie den Betrieb.
"""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace

log = logging.getLogger("stan.warm")


def slot_file(slot: int) -> str:
    return f"stan-slot{slot}.bin"


def startup(app, wait_s: float = 120) -> dict:
    cfg = app.cfg.llm
    deadline = time.monotonic() + wait_s
    while not app.llm.health().get("ok"):
        if time.monotonic() > deadline:
            log.info("Vorwärmen übersprungen: llama-server nicht bereit")
            app.warm_done = True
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
                             slot=slot, max_tokens=1, priority="background")
                out["vorgewärmt"].append(slot)
            except Exception as exc:
                log.info("Vorwärmen Slot %s fehlgeschlagen: %s", slot, exc)
    log.info("Prompt-Cache: %s", out)
    app.warm_done = True  # erst ab jetzt darf gesichert werden, sonst überschreibt ein leerer Slot die Sicherung
    return out


def save_all(app, wait_s: float = 10) -> list[int]:
    if not app.cfg.llm.persist_slots or not getattr(app, "warm_done", False):
        return []
    saved = [s for s in range(max(1, app.cfg.llm.slots)) if app.llm.slot_action(s, "save", slot_file(s), wait_s=wait_s)]
    if saved:
        log.info("Slots gesichert: %s", saved)
    return saved
