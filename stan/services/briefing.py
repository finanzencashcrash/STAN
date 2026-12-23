"""Open-Loop-Radar und Briefing (E05) – deterministisch aus kanonischen Dateien, ohne LLM.

Sammelt: Deadlines aus active_context, Reviewtermine offener Entscheidungen, offene Freigaben, Review-Inbox,
needs_review-Dokumente, blockierte Tasks. Schreibt briefings/<datum>.md nur, wenn sich der Inhalt geändert hat
(kein Spam bei unverändertem Zustand).
"""

from __future__ import annotations

import re
from datetime import date, datetime

from ..paths import safe_write_bytes
from ..util import BERLIN, read_yaml, sha256_bytes, utcnow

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
    inbox = read_yaml(app.layout.root / "staging" / "review_inbox.yaml", {"items": []}) or {"items": []}
    for it in inbox.get("items", []):
        if it.get("status") == "open":
            out["review_inbox"].append(f"{it.get('type')}: {it.get('title') or it.get('key')}")
    for m in app.documents.list("owner"):
        if m.get("status") in ("needs_review", "failed"):
            out["dokumente_prüfen"].append(app.documents.catalog_line(m))
    for t in app.ledger.list("blocked", 20) + app.ledger.list("outcome_unknown", 20):
        label = {"compile_document": "Dokument aufbereiten", "make_cards": "Lernkarten erstellen", "mail_triage": "Mail einordnen",
                 "research": "Recherche", "check_run": "Prüfaufgabe"}.get(t.kind, t.kind)
        out["blockiert"].append(f"{label} hängt: {(t.last_error or t.status)[:80]} (sag „hol das nach“ oder „verwirf das“)")
    return out


def _extras(app) -> list[str]:
    """Kalender, Wetter, Lernen, News – nur wenn eingerichtet; Ausfälle blockieren das Briefing nie."""
    out: list[str] = []
    try:
        if app.cfg.google.enabled and app.google.connected():
            evs = app.google.today_and_tomorrow()
            if evs:
                out.append("\nKalender heute/morgen")
                out += [f"• {e['when']}: {e['title']}" for e in evs[:10]]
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


def build_briefing(app) -> str:
    loops = open_loops(app)
    titles = {"überfällig": "Überfällig", "bald_fällig": "Bald fällig", "entscheidungen_review": "Entscheidungsreviews",
              "freigaben": "Offene Freigaben", "review_inbox": "Review-Inbox", "dokumente_prüfen": "Dokumente prüfen",
              "blockiert": "Blockiert"}
    lines = [f"Briefing {datetime.now(BERLIN).strftime('%d.%m.%Y')}"]
    for k, items in loops.items():
        if items:
            lines.append(f"\n{titles[k]}")
            lines += [f"• {x}" for x in items[:10]]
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
