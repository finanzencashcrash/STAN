"""System-Cockpit (E07): Queue, Fehler, Blocker, Speicher, Latenz, Indexstand, Backup, STOP."""

from __future__ import annotations

from .radar import stale_knowledge


def status(app) -> dict:
    llm = app.llm.health()
    s = {
        "stop": app.stop.reason(),
        "llm": llm,
        "llm_last": app.llm.last.stats() if app.llm.last else None,
        "embedder": (app.embedder.health() if app.embedder else "deaktiviert"),
        "tasks": app.ledger.counts(),
        "outbox_pending": app.outbox.pending_count(),
        "outbox_failed": len(app.outbox.failed()),
        "approvals_pending": len(app.approvals.pending()),
        "documents": len(app.documents.look("owner").ids),
        "knowledge": len(app.memory.knowledge_list("owner")),
        "events": len(app.memory.events("owner")),
        "stale_knowledge": len(stale_knowledge(app)),
        "search": app.search("owner").stats(),
        "resources": app.resources.snapshot(),
        "warnings": app.resources.warnings(),
        "audit_chain_ok": app.audit.verify_chain()[0],
        "last_backup": (app.db.one("SELECT value FROM meta WHERE key='last_backup'") or {"value": None})["value"],
        "channels": app.channels.status(),
        "code_version": app.code_version[:12],
    }
    return s


def abilities(app) -> dict[str, bool]:
    """Was gerade wirklich eingerichtet ist – damit fehlende Bausteine auffallen, bevor man sie braucht."""
    from ..connectors import browser
    from ..documents import ocr
    return {"Scans lesen": bool(ocr.engine()), "Skript-Webseiten": bool(browser.find()), "Sprachnachrichten": app.voice.can_transcribe(),
            "Mail/Kalender": bool(app.cfg.google.enabled and app.google.connected()), "Websuche": bool(app.cfg.online.searxng_url),
            "Bilder": bool(app.vision.enabled), "PC (abgeschottet nachsehen)": bool(app.cfg.pc.enabled and app.pc.sandbox),
            "GitHub/Skills": bool(app.cfg.github.enabled and app.cfg.skills.enabled)}


def working_on(app) -> list[str]:
    """Woran STAN im Hintergrund sitzt und wann dabei zuletzt etwas passiert ist: So ist ein langer Auftrag von einem hängenden zu unterscheiden."""
    from datetime import datetime
    from ..util import BERLIN, first
    from .briefing import ORDERED, task_title
    states = {"running": "in Arbeit", "ready": "ist gleich wieder dran", "retry_wait": "neuer Versuch folgt", "blocked": "hängt", "outcome_unknown": "Ausgang unklar"}
    out = []
    for t in app.ledger.unfinished().values():
        if t.kind in ORDERED:
            moved = app.db.one("SELECT updated_at FROM tasks WHERE task_id=?", (t.task_id,))["updated_at"]
            steps = f", {len(t.payload['log'])} Schritte" if t.kind == "job" and t.payload.get("log") else ""
            out.append(f"• {task_title(app, t)}: {states[t.status]}{steps}, zuletzt {datetime.fromisoformat(moved).astimezone(BERLIN):%d.%m. %H:%M}"
                       + (f" ({t.last_error[:120]})" if t.last_error and t.status not in ("running", "ready") else ""))
    return first(out, 10)


def status_text(app) -> str:
    s = status(app)
    lines = ["STAN Status"]
    lines.append(f"• STOP: {'AKTIV – ' + s['stop'] if s['stop'] else 'aus'}")
    lines.append(f"• LLM: {'ok' if s['llm'].get('ok') else 'GESTÖRT: ' + str(s['llm'].get('status'))}"
                 + (f" (ctx {s['llm'].get('n_ctx')})" if s['llm'].get('n_ctx') else ""))
    if s["llm_last"]:
        lines.append(f"  letzter Aufruf: {s['llm_last']}")
    lines += working_on(app)
    if late := app.channels.undelivered():
        lines.append(f"• Fertig, aber noch nicht zugestellt: {late}")
    lines.append(f"• Tasks: {s['tasks'] or 'keine'} · Outbox offen {s['outbox_pending']}, fehlerhaft {s['outbox_failed']}")
    lines.append(f"• Freigaben offen: {s['approvals_pending']}")
    lines.append(f"• Wissen: {s['documents']} Dokumente, {s['knowledge']} Knowledge, {s['events']} Events, "
                 f"{s['stale_knowledge']} veraltet")
    r = s["resources"]
    lines.append(f"• RAM frei {r['mem_available_pct']} % · Platte frei {r['disk_free_pct']} % · Load {r['load1']}")
    lines.append(f"• Audit-Kette: {'ok' if s['audit_chain_ok'] else 'GEBROCHEN'} · letztes Backup: {s['last_backup'] or 'nie'}")
    lines.append(f"• Kanäle: {s['channels']}")
    lines.append("• Kann: " + " · ".join(f"{k} {'ja' if v else 'NEIN'}" for k, v in abilities(app).items()))
    for w in s["warnings"]:
        lines.append(f"Warnung: {w}")
    return "\n".join(lines)


def write_status_file(app) -> None:
    from ..paths import safe_write_bytes
    safe_write_bytes(app.layout.root, "implementation/status.md", (status_text(app) + "\n").encode())
