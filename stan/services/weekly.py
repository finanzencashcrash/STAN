"""Wochenplan (sonntags oder /woche): deterministische Übersicht, optional drei Prioritäten vom Modell.

Quellen: Kalender der nächsten 7 Tage, Fristen aus active_context, Erinnerungen, fällige Lernkarten,
Mails mit Antwortbedarf, offene Freigaben. Fällt eine Quelle aus, bleibt der Rest stehen.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

from ..util import BERLIN, first

log = logging.getLogger("stan.weekly")

PRIO_SYSTEM = """You are STAN. From the week overview pick the 3 most important priorities. German output.
- Exactly 3 lines, each starting with "1." "2." "3.", max 12 words each.
- Concrete (what, by when). Deadlines and exams first. No emojis, no intro."""


def week_sections(app, days: int = 7) -> list[tuple[str, list[str]]]:
    now = datetime.now(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)
    out: list[tuple[str, list[str]]] = []
    try:
        if app.cfg.google.enabled and app.google.connected():
            evs = app.google.events(now, now + timedelta(days=days + 1), max_results=40)
            out.append(("Termine", [f"{e['when']}: {e['title']}" for e in evs]))
    except Exception as exc:
        out.append(("Termine", [f"nicht abrufbar ({exc.__class__.__name__})"]))
    try:
        from .briefing import open_loops
        loops = open_loops(app, horizon_days=days)
        out.append(("Fristen", loops["überfällig"] + loops["bald_fällig"] + loops["entscheidungen_review"]))
        out.append(("Offene Freigaben", loops["freigaben"]))
    except Exception as exc:
        log.warning("open_loops: %s", exc)
    try:
        horizon = (now + timedelta(days=days + 1)).timestamp()
        out.append(("Erinnerungen", [f"{r['id']} {r['wann']}: {r['text']}" for r in app.reminders.list("owner")
                                     if r["due_ts"] < horizon]))
    except Exception as exc:
        log.warning("reminders: %s", exc)
    try:
        rows = app.db.query("SELECT handle, data FROM ext_refs WHERE kind='mail' ORDER BY created_at DESC LIMIT 200")
        need = []
        for r in rows:
            d = json.loads(r["data"])
            if d.get("antwort_noetig") and app.google.waiting_for_reply(r["handle"]):
                need.append(f"{r['handle']} {d.get('from', '')[:40]}: {d.get('subject', '')[:70]}")
        out.append(("Mails mit Antwortbedarf", need))
        if app.google.connected():
            out.append(("Noch ohne Antwort auf deine Mail", [f"{m['handle']} {m['to'][:40]}: {m['subject'][:70]}" for m in app.google.unanswered(days=21, limit=6)]))
    except Exception:
        pass
    try:
        if app.cfg.learning.enabled:
            n = app.learning.stats("owner")["fällig_gesamt"]
            out.append(("Lernen", [f"{n} Karten fällig"] if n else []))
    except Exception:
        pass
    return [(t, items) for t, items in out if items]


def build_week(app, with_priorities: bool = True) -> str:
    start = datetime.now(BERLIN)
    head = f"Wochenplan ab {start.strftime('%d.%m.')}"
    secs = week_sections(app)
    if not secs:
        return head + "\nNichts eingetragen. Entweder eine ruhige Woche oder ein sehr optimistischer Kalender."
    body = "\n".join(f"\n{t}\n" + "\n".join(f"• {x}" for x in first(items, 15)) for t, items in secs)
    prio = ""
    if with_priorities:
        try:
            comp = app.llm.chat([{"role": "system", "content": PRIO_SYSTEM}, {"role": "user", "content": body[:5000]}],
                                max_tokens=150, priority="background", wait_s=900)
            lines = [ln.strip() for ln in (comp.text or "").splitlines() if ln.strip()[:2] in ("1.", "2.", "3.")]
            if lines:
                prio = "\nPrioritäten\n" + "\n".join(lines[:3]) + "\n"
        except Exception as exc:
            log.info("Prioritäten übersprungen: %s", exc)
    return head + "\n" + prio + body
