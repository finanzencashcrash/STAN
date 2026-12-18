"""Betriebsoperationen: STOP, Suchindex-Rebuild, Briefing, Backup."""

from __future__ import annotations

from ..ops.executor import Operation, OperationError, OpResult


def _stop_set(app, args, scope):
    """STOP setzen – neue Mutationen gesperrt. Worker darf melden, nur Owner hebt auf."""
    app.stop.set(args.get("reason", "ohne Begründung"), args.get("actor", "unbekannt"))
    return OpResult({"stop": True}, target_ref="core/STOP")


def _stop_clear(app, args, scope):
    """STOP aufheben (nur Owner)."""
    app.stop.clear()
    return OpResult({"stop": False}, target_ref="core/STOP")


def _search_rebuild(app, args, scope):
    """Suchindex des Scopes aus kanonischen Quellen neu aufbauen."""
    return OpResult(app.search(scope).rebuild(), target_ref=f"db/search/{scope}.sqlite")


def _briefing(app, args, scope):
    """Lokales Briefing (Open-Loop-Radar) schreiben."""
    from .briefing import write_briefing
    path, changed = write_briefing(app)
    return OpResult({"path": str(path), "changed": changed}, target_ref=str(path.relative_to(app.layout.root)))


def _backup(app, args, scope):
    """Borg-Backup mit Mount-/UUID-Prüfung ausführen."""
    from .backup import BackupError, run_backup
    try:
        return OpResult(run_backup(app), target_ref="backup")
    except BackupError as exc:
        raise OperationError(str(exc)) from exc


def register(ex) -> None:
    empty = {"type": "object", "additionalProperties": False, "properties": {}}
    ex.register(Operation("stop.set", {"type": "object", "additionalProperties": False, "properties": {
        "reason": {"type": "string"}, "actor": {"type": "string"}}}, _stop_set,
        roles={"owner", "runtime", "system"}, allowed_during_stop=True))
    ex.register(Operation("stop.clear", empty, _stop_clear, roles={"owner"}, allowed_during_stop=True))
    ex.register(Operation("search.rebuild", empty, _search_rebuild, roles={"owner", "maintenance", "system"},
                          allowed_during_stop=True))
    ex.register(Operation("briefing.write", empty, _briefing, roles={"owner", "system"}))
    ex.register(Operation("backup.run", empty, _backup, roles={"owner", "maintenance", "system"},
                          allowed_during_stop=True, side_effects=["Backupmedium"]))
