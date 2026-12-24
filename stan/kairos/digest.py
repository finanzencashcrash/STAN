"""Kairos-Stand in kurze, verständliche WhatsApp-Texte übersetzen (deterministisch, ohne Sprachmodell)."""

from __future__ import annotations

from datetime import date, datetime

from ..util import BERLIN

WT = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def _d(s: str | None) -> str:
    if not s:
        return ""
    try:
        x = date.fromisoformat(s[:10])
    except ValueError:
        return s
    return f"{WT[x.weekday()]} {x.strftime('%d.%m.')}"


def _eur(cents) -> str:
    try:
        return f"{int(cents) / 100:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")
    except (TypeError, ValueError):
        return ""


def stand(received: datetime) -> str:
    loc = received.astimezone(BERLIN)
    now = datetime.now(BERLIN)
    if loc.date() == now.date():
        return f"Stand von Kairos: heute {loc.strftime('%H:%M')}"
    if (now.date() - loc.date()).days == 1:
        return f"Stand von Kairos: gestern {loc.strftime('%H:%M')}"
    return f"Stand von Kairos: {loc.strftime('%d.%m. %H:%M')}"


def plan_for_today(snap: dict) -> dict:
    """Der Stand ist morgens oft von gestern: Dann ist „morgen“ von damals der heutige Plan."""
    today = datetime.now(BERLIN).date().isoformat()
    return next((p for p in (snap.get("dayPlan"), snap.get("tomorrowPlan")) if p and (p.get("date") or "")[:10] == today), {})


def day_plan(plan: dict, label: str = "Heute") -> str:
    if not plan:
        return f"{label}: kein Tagesplan im Stand."
    if plan.get("date") and plan["date"][:10] < datetime.now(BERLIN).date().isoformat():
        label = "Älterer Tagesplan"
    L = [f"{label} ({_d(plan.get('date'))}), Arbeitszeit {plan.get('workStart', '')}–{plan.get('workEnd', '')}:"]
    rows = [(e.get("from", ""), f"{e.get('from', '')}–{e.get('to', '')} {e.get('title', '')}") for e in plan.get("events") or []]
    rows += [(s.get("from", ""), f"{s.get('from', '')}–{s.get('to', '')} {s.get('title', '')} ({s.get('why', '')})")
             for s in plan.get("suggestions") or []]
    for _, txt in sorted(rows):
        L.append(f"• {txt}")
    if len(L) == 1:
        L.append("• nichts geplant")
    if plan.get("overbooked"):
        L.append("Mehr Aufgaben als freie Zeit – etwas schieben oder abgeben.")
    return "\n".join(L)


def tasks(snap: dict, mode: str = "offen") -> str:
    today = datetime.now(BERLIN).date().isoformat()
    ts = snap.get("tasks") or []
    if mode == "ueberfaellig":
        sel = [t for t in ts if t.get("dueDate") and t["dueDate"] < today]
        head = f"Überfällig ({len(sel)}):"
    elif mode == "warten":
        sel = [t for t in ts if t.get("kind") in ("waiting", "callback")]
        head = f"Warte auf / Rückrufe ({len(sel)}):"
    elif mode == "fokus":
        sel = [t for t in ts if (t.get("wipSlot") or 0) > 0]
        head = f"Im Fokus ({len(sel)}):"
    else:
        sel = ts
        head = f"Offene Aufgaben ({len(sel)}):"
    if not sel:
        return head + "\n• keine"
    lines = [head]
    for t in sel[:15]:
        extra = []
        if t.get("dueDate"):
            extra.append(("überfällig seit " if t["dueDate"] < today else "fällig ") + _d(t["dueDate"]))
        if t.get("waitingOn"):
            extra.append(f"wartet auf {t['waitingOn']}")
        if t.get("remindOn"):
            extra.append(f"nachfassen {_d(t['remindOn'])}")
        lines.append(f"• {t.get('title', '')} – {t.get('project', '')}" + (f" ({', '.join(extra)})" if extra else ""))
    if len(sel) > 15:
        lines.append(f"… und {len(sel) - 15} weitere")
    return "\n".join(lines)


def deadlines(snap: dict) -> str:
    t = snap.get("today") or {}
    L = []
    for c in t.get("contracts") or []:
        dd = c.get("daysToDeadline")
        when = "Frist verstrichen" if (dd is not None and dd < 0) or c.get("level") == "passed" else f"Kündigungsfrist in {dd} Tagen ({_d(c.get('noticeDeadline'))})"
        L.append(f"• Vertrag {c.get('title', '')}: {when}")
    for i in t.get("invoices") or []:
        what = "fällig" if i.get("dueOn") else "nachfassen"
        L.append(f"• Rechnung {i.get('number', '')} {i.get('company') or ''} {_eur(i.get('amountCents'))}: {what} "
                 f"{_d(i.get('dueOn') or i.get('followUpOn'))}".rstrip())
    for p in t.get("people") or []:
        n = p.get("inDays")
        when = "heute" if n == 0 else "morgen" if n == 1 else f"in {n} Tagen"
        L.append(f"• {'Geburtstag' if p.get('kind') == 'birthday' else 'Jubiläum'} {p.get('name', '')} {when}")
    for m in (snap.get("milestones") or [])[:5]:
        L.append(f"• Meilenstein {m.get('title', '')} ({m.get('project', '')}) {_d(m.get('dueDate'))}")
    return "Fristen & Persönliches:\n" + ("\n".join(L) if L else "• nichts Dringendes")


def overview(snap: dict) -> str:
    t = snap.get("today") or {}
    today = datetime.now(BERLIN).date().isoformat()
    ts = snap.get("tasks") or []
    over = sum(1 for x in ts if x.get("dueDate") and x["dueDate"] < today)
    due = sum(1 for x in ts if x.get("dueDate") == today)
    wait = sum(1 for x in ts if x.get("kind") in ("waiting", "callback"))
    parts = [f"{due} heute fällig", f"{over} überfällig", f"{wait} warten/Rückrufe"]
    if t.get("inbox"):
        parts.append(f"{t['inbox']} im Eingang")
    return "Kairos: " + ", ".join(parts) + "."


def briefing_section(snap: dict, received: datetime) -> str:
    """Nur, was heute zählt: kein Plan von gestern, keine Zeile voller Nullen."""
    plan = plan_for_today(snap)
    text = overview(snap)
    parts = ([text] if any(ch in "123456789" for ch in text) else []) + ([day_plan(plan, "Tagesplan")] if plan else [])
    return "\n".join(["\n", *parts, stand(received)]) if parts else ""


def week_section(snap: dict, received: datetime) -> str:
    wb = (snap.get("weekBriefing") or "").strip()
    return "\n\nKairos – Woche\n" + (wb[:2500] if wb else "kein Wochenüberblick im Stand") + "\n" + stand(received)


def task_context(snap: dict, limit: int = 60) -> str:
    """Kompakte Aufgabenliste für Fragen an das Sprachmodell (nur im Owner-Gespräch, nicht gespeichert)."""
    rows = []
    for t in (snap.get("tasks") or [])[:limit]:
        rows.append(" | ".join(str(x) for x in (t.get("title", ""), t.get("project", ""), t.get("kind", ""),
                                                 t.get("dueDate") or "-", t.get("waitingOn") or "", t.get("status", ""))))
    return "Titel | Projekt | Art | fällig | wartet auf | Status\n" + "\n".join(rows)
