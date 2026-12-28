"""Open-Loop-Radar und Briefing (E05) – deterministisch aus kanonischen Dateien, ohne LLM.

Sammelt: Deadlines aus active_context, Reviewtermine offener Entscheidungen, offene Freigaben, Review-Inbox,
nicht lesbare Dokumente, blockierte Tasks. Schreibt briefings/<datum>.md nur, wenn sich der Inhalt geändert hat
(kein Spam bei unverändertem Zustand).
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from ..documents.pipeline import UNREADABLE
from ..ops.ledger import PAUSED
from ..paths import safe_write_bytes
from ..util import BERLIN, first, parse_iso, read_yaml, sha256_bytes, utcnow

DATE_PATTERNS = [(re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "ymd"), (re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b"), "dmy")]


def _parse_date(s: str) -> date | None:
    for rx, kind in DATE_PATTERNS:
        m = rx.search(s)
        if m:
            try:
                if kind == "ymd":
                    return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            except ValueError:
                return None
    return None


def open_loops(app, horizon_days: int = 14) -> dict:
    today = utcnow().astimezone(BERLIN).date()
    out: dict[str, list[str]] = {"überfällig": [], "bald_fällig": [], "entscheidungen_review": [], "freigaben": [],
                                 "review_inbox": [], "dokumente_prüfen": [], "blockiert": []}
    for line in app.memory.active_context().splitlines():
        if not line.strip().startswith("-"):
            continue
        d = _parse_date(line)
        if not d:
            continue
        delta = (d - today).days
        if delta < 0:
            out["überfällig"].append(f"{line.strip()[2:]} ({-delta} Tage drüber)")
        elif delta <= horizon_days:
            out["bald_fällig"].append(f"{line.strip()[2:]} (in {delta} Tagen)")
    for dcs in app.memory.decisions("owner"):
        rd = dcs.get("review_date")
        if rd and dcs.get("result_status") == "open":
            d = _parse_date(str(rd))
            if d and (d - today).days <= horizon_days:
                out["entscheidungen_review"].append(f"{dcs.get('title')} – Review {rd}")
    for a in app.approvals.pending():
        out["freigaben"].append(f"[{a.short_code}] {a.summary}")
    inbox = {"items": [], **read_yaml(app.layout.root / "staging" / "review_inbox.yaml", {}, {"items": [{"created_at": ""}]})}
    for it in inbox.get("items", []):
        if it.get("status") == "open" and _news_today(app, f"review:{it.get('key') or it.get('created_at')}", today.isoformat()):
            out["review_inbox"].append(review_line(it))
    for m in app.documents.look("owner").active:
        if m.get("status") in UNREADABLE and _news_today(app, f"dokument:{m['document_id']}", today.isoformat()):
            out["dokumente_prüfen"].append(f"{m['document_id']} {m.get('title')}" + (f" ({m['warnings'][0]})" if m.get("warnings") else ""))
    for t in app.ledger.list("blocked", 20) + app.ledger.list("outcome_unknown", 20):
        if t.scope != "owner" or t.kind in OWN_UPKEEP or (t.last_error or "").startswith(PAUSED) or (app.ledger.healing(t) and t.kind not in ORDERED) or not _news_today(app, t.task_id, today.isoformat()):
            continue
        out["blockiert"].append(f"{task_title(app, t)}: {(t.last_error or 'Ausgang unklar')[:80]}")
    return out


# Eigene Hauswirtschaft kommt beim nächsten Mal von selbst wieder; Bestelltes soll der Owner gleich erfahren
OWN_UPKEEP = ("briefing", "weekly_plan", "ahead", "learn", "reflection", "course", "lessons", "application_mail")
ORDERED = ("research", "make_cards", "skill_run", "check_run", "work_list", "job", "statement")


def task_title(app, t) -> str:
    """Hintergrundaufgabe so benannt, dass man sie wiedererkennt."""
    p = t.payload
    doc = app.documents.manifest(t.scope, p["document_id"]) if p.get("document_id") else None
    name = (doc or {}).get("title") or p.get("document_id")
    if t.kind == "check_run":
        name = (app.checks.get(p.get("check_id")) or {}).get("title")
    label = {"compile_document": "Dokument aufbereiten", "make_cards": "Lernkarten erstellen", "course": "Lernkurs vorbereiten", "mail_triage": "Mail einordnen",
             "research": "Recherche", "check_run": "Prüfung", "skill_run": "Ablauf", "learn": "Aus Gesprächen lernen", "lessons": "Aus einem Auftrag lernen", "application_mail": "Bewerbungsstand", "statement": "Kontoauszug auswerten", "ahead": "Mitdenken",
             "backup": "Backup", "briefing": "Briefing", "weekly_plan": "Wochenplan", "reflection": "Monatsrückblick", "work_list": "Liste", "job": "Auftrag"}.get(t.kind, "Aufgabe")
    if t.kind == "job":
        from .job import title
        name = f"{title(p)} (Runde {p['round']})"
    if t.kind == "work_list":
        name = f"{p['title']}, {sum(e.get('state') in ('erledigt', 'zurück') for e in p.get('stand') or [])} von {len(p['items'])} fertig"
    name = name or p.get("topic") or p.get("name") or p.get("mail")
    return f"{label} „{name}“" if name else label


def review_line(it: dict) -> str:
    name = it.get("title") or it.get("key")
    if it.get("type") != "document_changed":
        return str(name)
    moved = [f"{label} {', '.join(it.get(old, [])[:4]) or '–'} → {', '.join(it.get(new, [])[:4]) or '–'}"
             for label, old, new in (("Daten", "dates_removed", "dates_added"), ("Zahlen", "numbers_removed", "numbers_added")) if it.get(old) or it.get(new)]
    return f"{name} ({it['new']} ersetzt {it['old']})" + (f": {'; '.join(moved)}" if moved else "")


def _news_today(app, task_id: str, today: str) -> bool:
    """Jedes Problem steht an genau einem Tag im Briefing, nicht jeden Morgen aufs Neue."""
    key = f"gemeldet:{task_id}"
    row = app.db.one("SELECT value FROM meta WHERE key=?", (key,))
    if not row:
        with app.db.tx() as c:
            c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (key, today))
    return not row or row["value"] == today


def _on(e: dict, day) -> bool:
    start, end = (datetime.fromisoformat(e[k] or e["start"]).astimezone(BERLIN) for k in ("start", "end"))
    return start.date() <= day <= max(start, end - timedelta(seconds=1)).date()


def _event(e: dict, day) -> str:
    """Eine Zeile, wie man sie sich selbst aufschreiben würde: 09:00–10:00 Zahnarzt, Kiel."""
    start, end = (datetime.fromisoformat(e[k] or e["start"]).astimezone(BERLIN) for k in ("start", "end"))
    a, b = f"{start:%H:%M}" if start.date() == day else "", f"{end:%H:%M}" if end.date() == day else ""
    clock = "ganztägig" if e["all_day"] or not a and not b else f"{a}–{b}" if a and b else f"ab {a}" if a else f"bis {b}"
    return f"{clock} {e['title']}" + (f", {e['location']}" if e.get("location") else "")


def _extras(app) -> list[str]:
    """Kalender, Wetter, Lernen, News – nur wenn eingerichtet; Ausfälle blockieren das Briefing nie."""
    out: list[str] = []
    try:
        if app.cfg.google.enabled and app.google.connected():
            now = datetime.now(BERLIN)
            evs = [e for e in app.google.today_and_tomorrow() if e["all_day"] or datetime.fromisoformat(e["end"] or e["start"]) > now]  # was heute früh schon vorbei ist, braucht niemand mehr
            for name, day in (("Heute", now.date()), ("Morgen", now.date() + timedelta(days=1))):  # der Tag gehört in den Text: Sonst wäre das Briefing von heute dasselbe wie das von gestern und bliebe aus
                if here := [_event(e, day) for e in evs if _on(e, day)]:
                    out += [f"\n{name} im Kalender", *(f"• {x}" for x in first(here, 12))]
    except Exception as exc:
        out.append(f"\nKalender nicht abrufbar ({exc.__class__.__name__})")
    try:
        if app.cfg.online.weather_place or app.cfg.online.weather_lat is not None:
            out.append(f"\nWetter: {app.web.weather_line()}")
    except Exception:
        pass
    try:
        if app.cfg.learning.enabled:
            n = app.learning.stats("owner")["fällig_gesamt"]
            if n:
                out.append(f"\nLernen: {n} Karten fällig – „lernen“")
    except Exception:
        pass
    try:
        if app.cfg.online.news_feeds:
            items = app.web.recent_news(hours=24, limit=5)
            if items:
                out.append("\nNews")
                out += [f"• {n['title']}" for n in items]
    except Exception:
        pass
    return out


def _machine(app) -> list[str]:
    """Was dem Owner sonst erst auffällt, wenn es zu spät ist: volle Platte, kein Backup, Liegengebliebenes."""
    out = list(app.resources.warnings())
    bk = app.cfg.backup
    if bk.enabled and bk.repo:
        row = app.db.one("SELECT value FROM meta WHERE key='last_backup'")
        days = (datetime.now(BERLIN) - parse_iso(row["value"])).days if row else None
        if days is None or days >= 3:
            out.append("Es gibt noch kein Backup" if days is None else f"Letztes Backup vor {days} Tagen")
    return out


def build_briefing(app) -> str:
    loops = open_loops(app)
    titles = {"überfällig": "Überfällig", "bald_fällig": "Bald fällig", "entscheidungen_review": "Entscheidungsreviews",
              "freigaben": "Offene Freigaben", "review_inbox": "Hat sich geändert", "dokumente_prüfen": "Konnte ich nicht lesen",
              "blockiert": "Hat nicht geklappt"}
    lines = [f"Briefing {datetime.now(BERLIN).strftime('%d.%m.%Y')}"]
    for k, items in loops.items():
        if items:
            lines.append(f"\n{titles[k]}")
            lines += [f"• {x}" for x in first(items, 12)]
    machine = _machine(app)
    if machine:
        lines += ["\nAm PC", *(f"• {x}" for x in machine)]
    extras = _extras(app)
    if len(lines) == 1 and not extras:
        lines.append("Nichts Offenes. Beunruhigend ruhig.")
    return "\n".join(lines + extras)


def write_briefing(app):
    text = build_briefing(app)
    day = datetime.now(BERLIN).strftime("%Y-%m-%d")
    rel = f"briefings/{day}.md"
    p = app.layout.root / rel
    body_hash = sha256_bytes(text.split("\n", 1)[-1].encode())
    last = app.db.one("SELECT value FROM meta WHERE key='briefing_hash'")
    changed = not last or last["value"] != body_hash
    if changed:
        safe_write_bytes(app.layout.root, rel, (text + "\n").encode())
        with app.db.tx() as c:
            c.execute("INSERT INTO meta(key, value) VALUES ('briefing_hash', ?) ON CONFLICT(key) DO UPDATE SET value=?",
                      (body_hash, body_hash))
    return p, changed
