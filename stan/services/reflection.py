"""Monatliche Reflection (Blueprint §14): offene Resultate, fällige Reviews, Muster. Erzeugt nur einen Bericht
mit Belegen und Vorschlägen – ändert weder Identität, Ontologie noch Ziele."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from ..paths import safe_write_bytes
from ..util import BERLIN


def build_reflection(app, days: int = 31) -> tuple[str, str]:
    now = datetime.now(BERLIN)
    since = (now - timedelta(days=days)).date().isoformat()
    events = [e for e in app.memory.events("owner") if str(e.get("date", "")) >= since]
    decisions = app.memory.decisions("owner")
    open_dec = [d for d in decisions if d.get("result_status") == "open"]
    due = [d for d in open_dec if d.get("review_date") and str(d["review_date"]) <= now.date().isoformat()]
    by_domain = Counter(e.get("domain") for e in events)
    by_type = Counter(e.get("type") for e in events)
    lines = [f"# Reflection {now.strftime('%Y-%m')}", "", f"Zeitraum ab {since}", "",
             f"## Events ({len(events)})"]
    lines += [f"- {d}: {n}" for d, n in by_domain.most_common()] or ["- keine"]
    lines += ["", "### Nach Typ"] + [f"- {t}: {n}" for t, n in by_type.most_common()]
    no_outcome = [e for e in events if not e.get("outcome")]
    if no_outcome:
        lines += ["", "## Events ohne festgehaltenes Ergebnis"] + [f"- {e['date']} {e['type']}: {e['description'][:100]} ({e['event_id']})"
                                                                 for e in no_outcome[:20]]
    lines += ["", f"## Offene Entscheidungen ({len(open_dec)})"]
    lines += [f"- {d.get('title')} ({d.get('decision_id')}), Review {d.get('review_date') or 'ohne Termin'}" for d in open_dec[:20]]
    if due:
        lines += ["", "## Review fällig – bitte Ergebnis/Rating ergänzen"] + [f"- {d.get('title')} ({d.get('decision_id')})" for d in due]
    lines += ["", "## Vorschläge", "- Fehlende Ergebnisse nachtragen (Events/Decisions).",
              "- Aktiven Kontext prüfen; Änderungen nur nach deiner Bestätigung.", ""]
    rel = f"implementation/reports/reflection-{now.strftime('%Y-%m')}.md"
    return rel, "\n".join(lines)


def write_reflection(app) -> str:
    rel, text = build_reflection(app)
    safe_write_bytes(app.layout.root, rel, text.encode())
    return rel
