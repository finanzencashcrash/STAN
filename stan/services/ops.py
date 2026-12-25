"""Betriebsoperationen: STOP, Suchindex-Rebuild, Briefing, Backup."""

from __future__ import annotations

from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import DIRECT, below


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


def _update(app, a, scope):
    from .update import UpdateError, start
    try:
        return OpResult({"antwort": start(app)})
    except UpdateError as exc:
        raise OperationError(str(exc)) from exc


def _forget_lesson(app, a, scope):
    with app.db.tx() as c:
        if not c.execute("DELETE FROM lessons WHERE id=?", (a["nr"],)).rowcount:
            raise OperationError(f"Lehre {a['nr']} gibt es nicht")
    return OpResult({"gelöscht": a["nr"]})


def register(ex) -> None:
    ex.register(Operation("self.update", {"type": "object", "additionalProperties": False, "properties": {}}, _update, roles={"owner", "runtime"}, approval=below(DIRECT),
                          describe=lambda app, a, scope: ("STAN aktualisieren und neu starten", "Holt die neue Fassung vom eigenen Repository."), side_effects=["Neustart"]))
    ex.register(Operation("self.forget_lesson", {"type": "object", "additionalProperties": False, "required": ["nr"], "properties": {"nr": {"type": "integer", "minimum": 1}}},
                          _forget_lesson, roles={"owner", "runtime"}, side_effects=["Lehre löschen"]))
    register_reminders(ex)
    from .checks import register as register_checks
    register_checks(ex)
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


# ---------------- Erinnerungen ----------------
def _reminder_create(app, a, scope):
    from datetime import timedelta
    from .reminders import parse_when
    from ..util import utcnow
    try:
        when = parse_when(a)
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    if when < utcnow() - timedelta(minutes=1) and not a.get("recur"):
        raise OperationError("Zeitpunkt liegt in der Vergangenheit")
    if (a.get("alle") or a.get("bis")) and not a.get("recur"):
        raise OperationError("alle und bis brauchen dazu recur (daily, weekly, monthly, yearly)")
    if a.get("bis") and a["bis"] < f"{when:%Y-%m-%d}":
        raise OperationError("bis liegt vor dem ersten Termin")
    r = app.reminders.create(scope, a["text"], when, a.get("recur"), a.get("alle") or 1, a.get("bis"))
    return OpResult(r, target_ref=f"reminder:{r['id']}")


def _reminder_change(app, args, scope):
    from datetime import datetime
    from ..util import BERLIN, utcnow
    from .reminders import parse_when
    row = next((r for r in app.reminders.list(scope, 500) if r["id"] == args["id"].upper()), None)
    if not row:
        raise OperationError(f"Erinnerung {args['id']} nicht gefunden")
    when = None
    if args.get("in_minutes") or args.get("date") or args.get("time"):  # nur Tag oder nur Uhrzeit genannt: das andere bleibt
        old = datetime.fromtimestamp(row["due_ts"], BERLIN)
        when = parse_when({"in_minutes": args.get("in_minutes"), "date": args.get("date") or f"{old:%Y-%m-%d}", "time": args.get("time") or f"{old:%H:%M}"})
        if when <= utcnow():
            raise OperationError("Der Zeitpunkt liegt in der Vergangenheit")
    return OpResult(app.reminders.change(scope, args["id"], text=args.get("text"), when=when, recur=args.get("recur"), every=args.get("alle"), until=args.get("bis")), target_ref=f"reminder:{args['id']}")


def _reminder_cancel(app, a, scope):
    if not app.reminders.cancel(scope, a["id"]):
        raise OperationError(f"Keine aktive Erinnerung {a['id']}")
    return OpResult({"gelöscht": a["id"].upper()}, target_ref=f"reminder:{a['id'].upper()}")


def register_reminders(ex) -> None:
    from .reminders import RECUR
    ex.register(Operation("reminder.create", {
        "type": "object", "additionalProperties": False, "required": ["text"],
        "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 500},
                       "date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                       "time": {"type": "string", "pattern": r"^([01]\d|2[0-3]):[0-5]\d$"},
                       "in_minutes": {"type": "integer", "minimum": 1, "maximum": 525600},
                       "recur": {"enum": RECUR}, "alle": {"type": "integer", "minimum": 1, "maximum": 99}, "bis": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}}},
        _reminder_create, roles={"owner", "runtime"}, side_effects=["Erinnerung planen"]))
    ex.register(Operation("reminder.change", {
        "type": "object", "additionalProperties": False, "required": ["id"], "minProperties": 2,
        "properties": {"id": {"type": "string", "pattern": r"^[Rr]\d{1,8}$"}, "text": {"type": "string", "minLength": 1, "maxLength": 500},
                       "date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}, "time": {"type": "string", "pattern": r"^([01]\d|2[0-3]):[0-5]\d$"},
                       "in_minutes": {"type": "integer", "minimum": 1, "maximum": 525600}, "recur": {"enum": ["once", *RECUR]}, "alle": {"type": "integer", "minimum": 1, "maximum": 99}, "bis": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}}},
        _reminder_change, roles={"owner", "runtime"}, side_effects=["Erinnerung ändern"]))
    ex.register(Operation("reminder.cancel", {
        "type": "object", "additionalProperties": False, "required": ["id"],
        "properties": {"id": {"type": "string", "pattern": r"^[Rr]\d{1,8}$"}}},
        _reminder_cancel, roles={"owner", "runtime"}, side_effects=["Erinnerung löschen"]))
