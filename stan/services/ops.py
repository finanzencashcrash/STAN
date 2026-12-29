"""Betriebsoperationen: STOP, Suchindex-Rebuild, Briefing, Backup."""

from __future__ import annotations

import json
from datetime import date

from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import DIRECT, ORDERED, below, reviewed
from ..ops.words import plain
from .applications import STATES
from .contracts import CATEGORIES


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
    app.selfcheck  # legt die Tabelle an, falls noch nie etwas gelernt wurde
    with app.db.tx() as c:
        if not c.execute("DELETE FROM lessons WHERE id=?", (a["nr"],)).rowcount:
            raise OperationError(f"Lehre {a['nr']} gibt es nicht")
    return OpResult({"gelöscht": a["nr"]})


# ---------------- Bewerbungen und Verträge ----------------
def _application(app, a, scope):
    ap, was = app.applications, a["was"]
    if was == "eintragen":
        if not a.get("firma"):
            raise OperationError("firma fehlt")
        x, new = ap.add(a["firma"], a.get("stelle", ""), a.get("stand", "gefunden"), link=a.get("link"), notiz=a.get("notiz"), seit=a.get("datum"))
        return OpResult({"id": x["nr"], "titel": ap.name(x), "stand": x["stand"], "neu": new}, target_ref=x["nr"])
    x = ap.get(a["nr"]) if a.get("nr") else None
    if not x:
        raise OperationError(f"Bewerbung {a.get('nr', '')} gibt es nicht. was=zeigen nennt die Nummern")
    if was == "loeschen":
        ap.remove(x)
        return OpResult({"gelöscht": ap.name(x)}, target_ref=x["nr"])
    x = ap.change(x, force=True, **{k: a.get(k) for k in ("firma", "stelle", "link", "stand", "notiz")}, seit=a.get("datum"))
    return OpResult({"id": x["nr"], "titel": ap.name(x), "stand": x["stand"]}, target_ref=x["nr"])


def _contract(app, a, scope):
    ct, was = app.contracts, a["was"]
    if was == "auswerten":
        did = (a.get("document_id") or "").upper()
        if not did or not app.documents.manifest("owner", did):
            raise OperationError("document_id fehlt oder gibt es nicht")
        if app.ledger.under_way(f"auszug:{did}"):
            return OpResult({"hinweis": "Läuft schon"})
        app.ledger.add("statement", {"document_id": did}, priority=5, dedupe_key=f"auszug:{did}")
        return OpResult({**app.control.when("statement", {"document_id": did}), "hinweis": "Läuft im Hintergrund, das Ergebnis kommt von selbst."}, target_ref=did)
    for k in ("kuendigen_bis", "laeuft_bis"):
        if a.get(k):
            try:
                date.fromisoformat(a[k])
            except ValueError:
                raise OperationError(f"Datum {a[k]} gibt es nicht") from None
    vals = {k: a.get(k) for k in ("name", "kategorie", "kuendigen_bis", "laeuft_bis", "frist_tage", "verlaengert_monate", "status", "notiz")} | {
        "cent": round(a["betrag"] * 100) if a.get("betrag") is not None else None, "monate": a.get("alle_monate")}
    if was == "eintragen":
        if not a.get("name"):
            raise OperationError("name fehlt")
        x = ct.add(**vals)
    else:
        x = ct.get(a["nr"]) if a.get("nr") else None
        if not x:
            raise OperationError(f"Vertrag {a.get('nr', '')} gibt es nicht. was=zeigen nennt die Nummern")
        if was == "loeschen":
            ct.remove(x)
            return OpResult({"gelöscht": x["name"]}, target_ref=x["nr"])
        x = ct.change(x, **vals, erinnert="")
    d = ct.deadline(x)
    return OpResult({"id": x["nr"], "titel": x["name"], "kosten": ct.price(x), "status": x["status"], "kündigen_bis": d.isoformat() if d else "unbekannt",
                     **({"hinweis": "STAN erinnert drei Wochen und drei Tage vorher"} if d else {})}, target_ref=x["nr"])


DAY = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}
APPLICATION = {"nr": {"type": "string", "pattern": r"^[Bb]\d{1,6}$"}, "firma": {"type": "string", "minLength": 1, "maxLength": 100}, "stelle": {"type": "string", "maxLength": 140}, "link": {"type": "string", "maxLength": 500},
               "stand": {"enum": STATES}, "datum": DAY, "notiz": {"type": "string", "maxLength": 400}}
CONTRACT = {"nr": {"type": "string", "pattern": r"^[Vv]\d{1,6}$"}, "document_id": {"type": "string", "pattern": r"^[Dd]\d{1,7}$"}, "name": {"type": "string", "minLength": 1, "maxLength": 80}, "kategorie": {"enum": CATEGORIES},
            "betrag": {"type": "number", "minimum": 0, "maximum": 100000}, "alle_monate": {"type": "integer", "minimum": 1, "maximum": 60}, "kuendigen_bis": DAY, "laeuft_bis": DAY,
            "frist_tage": {"type": "integer", "minimum": 0, "maximum": 400}, "verlaengert_monate": {"type": "integer", "minimum": 0, "maximum": 60}, "status": {"enum": ["aktiv", "gekündigt"]}, "notiz": {"type": "string", "maxLength": 400}}


def register(ex) -> None:
    for name, fn, args, extra in (("application.write", _application, APPLICATION, []), ("contract.write", _contract, CONTRACT, ["auswerten"])):
        ex.register(Operation(name, {"type": "object", "additionalProperties": False, "required": ["was"], "properties": {"was": {"enum": [*extra, "eintragen", "aendern", "loeschen"]}, **args}},
                              fn, roles={"owner", "runtime"}, approval=below(ORDERED), describe=lambda app, a, scope, what=name: (f"{plain(what, a)[0]}: {a['was']}", plain(what, a)[1]), side_effects=[name]))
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

    def recurring(app, a, scope) -> bool:
        return a.get("recur") not in (None, "once") or any(r["id"] == a["id"].upper() and r.get("recur") for r in app.reminders.list(scope, 500))

    ex.register(Operation("reminder.create", {
        "type": "object", "additionalProperties": False, "required": ["text"],
        "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 500},
                       "date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                       "time": {"type": "string", "pattern": r"^([01]\d|2[0-3]):[0-5]\d$"},
                       "in_minutes": {"type": "integer", "minimum": 1, "maximum": 525600},
                       "recur": {"enum": RECUR}, "alle": {"type": "integer", "minimum": 1, "maximum": 99}, "bis": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}}},
        _reminder_create, roles={"owner", "runtime", "shared"}, approval=reviewed(lambda app, a, scope: a.get("recur")), side_effects=["Erinnerung planen"],
        applied=lambda app, a, s, since: app.reminders.since(s, a["text"], since)))
    ex.register(Operation("reminder.change", {
        "type": "object", "additionalProperties": False, "required": ["id"], "minProperties": 2,
        "properties": {"id": {"type": "string", "pattern": r"^[Rr]\d{1,8}$"}, "text": {"type": "string", "minLength": 1, "maxLength": 500},
                       "date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}, "time": {"type": "string", "pattern": r"^([01]\d|2[0-3]):[0-5]\d$"},
                       "in_minutes": {"type": "integer", "minimum": 1, "maximum": 525600}, "recur": {"enum": ["once", *RECUR]}, "alle": {"type": "integer", "minimum": 1, "maximum": 99}, "bis": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}}},
        _reminder_change, roles={"owner", "runtime", "shared"}, approval=reviewed(recurring), side_effects=["Erinnerung ändern"],
        about=lambda a: f"erinnerung:{a['id'].upper()}:{','.join(sorted(a))}"))
    ex.register(Operation("reminder.cancel", {
        "type": "object", "additionalProperties": False, "required": ["id"],
        "properties": {"id": {"type": "string", "pattern": r"^[Rr]\d{1,8}$"}}},
        _reminder_cancel, roles={"owner", "runtime", "shared"}, approval=reviewed(recurring), side_effects=["Erinnerung löschen"]))
