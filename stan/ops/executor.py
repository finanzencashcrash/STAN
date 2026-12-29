"""Kontrollierter Executor (Blueprint §6.4, §8.2).

Jede schreibende Wirkung läuft über eine registrierte Operation mit festem Namen, JSON-Schema für
Argumente, erlaubten Rollen und Freigabepflicht. Ablauf:

  STOP-Prüfung -> Schema -> Rolle/Scope -> Freigabe (Revision + Hash + Zielzustand, atomarer Claim)
  -> Fencing -> durable Intent + Audit -> Ausführung -> Ergebnis + Audit

Befehle auf dem PC gibt es nur über pc.shell (stan/connectors/pc.py): Nachsehen abgeschottet, Ändern mit Freigabe. Sonst werden Argumente nie zu Shellstrings.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

import jsonschema

from ..schemas import fits
from ..util import CALL, RUN, disk_full, iso, new_id, payload_hash, reason
from . import undo
from .approvals import Approval, ApprovalError
from .audit import AuditError
from .journal import BROKEN_OFF, NOTHING
from .ledger import Lease, LeaseLost
from .work import WORK, Later

log = logging.getLogger("stan.executor")

ROLES = {"owner", "runtime", "shared", "maintenance", "system"}


class OperationError(Exception):
    """Fachlicher Fehler: Operation wurde nicht ausgeführt, kein Seiteneffekt."""


class ExternalUncertain(Exception):
    """Externe Wirkung unklar (z. B. Timeout nach Senden) -> outcome_unknown, kein Auto-Retry."""


@dataclass
class OpResult:
    data: Any = None
    target_ref: str | None = None
    after_hash: str | None = None


@dataclass
class Operation:
    name: str
    args_schema: dict
    run: Callable[[Any, dict, str], OpResult]
    roles: set[str] = field(default_factory=lambda: {"owner", "runtime"})
    # "never" | "always" | Callable(app, args, scope, role) -> bool
    approval: Any = "never"
    external: bool = False
    # Zweimal ausgeführt ist wie einmal (gleiche Datei, gleicher Inhalt): darf nach einem Neustart mitten darin einfach noch einmal laufen
    repeatable: bool = False
    allowed_during_stop: bool = False
    # Steht die Wirkung schon da? Klärt nach einem Absturz oder einer verlorenen Antwort, ob es noch gewirkt hat. (app, args, scope, seit wann) -> das Ergebnis,
    # wie run es geliefert hätte, oder None = hat nicht gewirkt
    applied: Callable[[Any, dict, str, str], dict | None] | None = None
    # Wie sich das zurückdrehen lässt, wenn STAN zwischen Wirkung und Mitschrift abgestürzt ist: (args, Ergebnis) -> Schritte wie in ops/undo.py
    steps_of: Callable[[dict, dict], list[dict]] | None = None
    describe: Callable[[Any, dict, str], tuple[str, str]] | None = None
    # liefert (target_ref, sha256 des aktuellen Zielzustands oder None)
    target_state: Callable[[Any, dict, str], tuple[str | None, str | None]] | None = None
    side_effects: list[str] = field(default_factory=list)
    # Worum es geht („skill:bewerbung“, „entwurf:ENT5“), wenn der Aufruf das Ganze neu festlegt: Eine ältere offene Freigabe dazu ist damit überholt
    about: Callable[[dict], str | None] | None = None


@dataclass
class ExecResult:
    status: str  # done | approval_required | blocked | failed | outcome_unknown
    data: Any = None
    message: str = ""
    approval: Approval | None = None
    execution_id: str | None = None
    undo: int | None = None  # Nummer, unter der sich das zurückdrehen lässt (ops/undo.py)

    @property
    def ok(self) -> bool:
        return self.status == "done"


@dataclass
class _Execution:
    """Eine Ausführung mit ihren Spuren in Datenbank und Audit."""
    app: Any
    op: Operation
    args: dict
    scope: str
    role: str
    task_id: str | None
    approval_id: str | None
    target_ref: str | None
    before: str | None
    id: str = field(default_factory=lambda: new_id("exe"))

    def begin(self, lease: Lease | None, now: str, after: str | None = None) -> None:
        """Freigabe einlösen und die Absicht festhalten, bevor etwas passiert: Nach einem Absturz ist klar, was gerade lief."""
        app, name = self.app, self.op.name
        with app.db.tx() as c:
            if self.approval_id is not None:
                app.approvals.claim(self.approval_id, operation=name, args=self.args, scope=self.scope, execution_id=self.id, current_target_sha256=self.before, resumed=after is not None)
            if lease is not None:
                app.ledger.check_fence(lease)
            c.execute("INSERT INTO executions(execution_id, task_id, operation, scope, args_sha256, args_json, target_ref, expected_before_sha256, approval_id, fencing_token, state, "
                      "code_version, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (self.id, self.task_id, name, self.scope, payload_hash(self.args), json.dumps(self.args, ensure_ascii=False, default=str), self.target_ref, self.before, self.approval_id,
                       lease.fencing_token if lease else None, "intent", app.code_version, now, now))
        self._write("intent")

    def _write(self, status: str, after: str | None = None, error: str | None = None, target: str | None = None) -> None:
        self.app.audit.write(actor_role=self.role, operation=self.op.name, scope=self.scope, status=status, task_id=self.task_id, execution_id=self.id, target_ref=target or self.target_ref,
                             before_hash=self.before, after_hash=after, approval_ref=self.approval_id, error_class=error)

    def audit(self, status: str, after: str | None = None, error: str | None = None, target: str | None = None) -> bool:
        try:
            self._write(status, after, error, target)
            return True
        except AuditError:
            return False

    def state(self, state: str, error: str | None, after: str | None = None, result: Any = None) -> None:
        """Das Ergebnis wird nur für Hintergrundaufgaben aufgehoben: Dort fragt nach einem Neustart jemand danach."""
        self.app.executor.settle(self.id, state, error, after, result if self.task_id else None)

    def gave_way(self) -> None:
        """Ein Ausfall mitten in der Aktion: Alles zurück, der nächste Anlauf führt sie aus. Geht selbst das gerade nicht, holt es der nächste Anlauf oder der Neustart nach."""
        try:
            self.app.executor.broken_off(self.id)
        except (Exception, Later) as exc:
            log.warning("%s später zurückgerollt: %s", self.op.name, exc)

    def ended(self, state: str, exc: Exception, message: str, detail: str | None = None) -> ExecResult:
        with self.app.db.tx():
            self.state(state, detail or message)
            if state == "failed":
                self.app.journal.done(self.id)
        self.audit(state, error=type(exc).__name__)
        return ExecResult(state, message=message, execution_id=self.id)


class Executor:
    def __init__(self, app):
        self.app = app
        self.ops: dict[str, Operation] = {}

    def register(self, op: Operation) -> None:
        if op.name in self.ops:
            raise ValueError(f"Operation doppelt registriert: {op.name}")
        self.ops[op.name] = op

    def needs_approval(self, op: Operation, args: dict, scope: str, role: str) -> bool:
        if role == "owner" and op.approval != "always" and not getattr(op.approval, "reviewed", False):
            return False
        if op.approval == "never":
            return False
        if op.approval == "always":
            return True
        return bool(op.approval(self.app, args, scope, role))

    def run(self, name: str, args: dict, *, scope: str = "owner", role: str = "runtime",
            task_id: str | None = None, approval_id: str | None = None, lease: Lease | None = None, _again: bool = True) -> ExecResult:
        """Prüfen, wenn nötig fragen, Absicht festhalten, ausführen, Ergebnis festhalten. Nichts davon lässt sich überspringen."""
        work = WORK.get()
        if work and _again and approval_id is None and RUN.get() is None and task_id in (None, work.id):  # eine Aktion der laufenden Hintergrundaufgabe: Was ihr letzter Anlauf schon getan hat, gilt
            return work.run(name, args, payload_hash(args), lambda a: self._run(name, a, scope=scope, role=role, task_id=work.id, lease=lease))
        return self._run(name, args, scope=scope, role=role, task_id=task_id, approval_id=approval_id, lease=lease, _again=_again)

    def _run(self, name: str, args: dict, *, scope: str, role: str, task_id: str | None, approval_id: str | None = None, lease: Lease | None = None, _again: bool = True) -> ExecResult:
        app, op = self.app, self.ops.get(name)
        if why := self._refused(op, name, args, scope, role):
            return ExecResult("blocked", message=why)
        if approval_id and (row := app.db.one("SELECT * FROM executions WHERE approval_id=? AND state!='failed' ORDER BY rowid DESC LIMIT 1", (approval_id,))):
            if row["args_sha256"] == payload_hash(args) and row["operation"] == name and row["scope"] == scope and (r := self._settled(row)):  # das „ja“ galt schon einmal (Neustart, zweimal gedrückt)
                return r
        after = self._broken_off(name, args)
        try:
            target_ref, before = op.target_state(app, args, scope) if op.target_state and not after else (None, None)
            ask = approval_id is None and self.needs_approval(op, args, scope, role)
            told = (op.describe(app, args, scope) if op.describe else (name, json.dumps(args, ensure_ascii=False, indent=2))) if ask else None
        except Exception as exc:  # Ziel/Vorschau nicht ermittelbar -> nichts ausführen, nichts freigeben
            return ExecResult("failed", message=reason(exc))
        if told:
            appr = app.approvals.request(operation=name, args=args, scope=scope, summary=told[0], preview=told[1], target_state_sha256=before)
            self._overtaken(op, args, scope, keep=appr.approval_id)
            return ExecResult("approval_required", approval=appr, message=f"Freigabe nötig: {told[0]} (Code {appr.short_code})")

        x = _Execution(app, op, args, scope, role, task_id, approval_id, target_ref, before)
        try:
            return self._do(x, lease, after, _again)
        except Later:
            x.gave_way()
            raise

    def _do(self, x: _Execution, lease: Lease | None, after: str | None, _again: bool) -> ExecResult:
        app, op, name, args, scope, role, task_id, approval_id, now = self.app, x.op, x.op.name, x.args, x.scope, x.role, x.task_id, x.approval_id, iso()
        try:
            x.begin(lease, now, after)
        except (ApprovalError, LeaseLost) as exc:
            return ExecResult("blocked", message=str(exc))
        except AuditError as exc:
            x.state("failed", f"audit: {exc}")
            return ExecResult("blocked", message="Audit nicht möglich – Aktion blockiert")
        kept = app.undo
        try:
            token = CALL.set(payload_hash(args))
            try:
                with app.journal.running(x.id, after), undo.paused() if name in undo.NEVER else undo.recording() as steps:
                    res = op.run(app, args, scope)
            finally:
                CALL.reset(token)
        except OperationError as exc:
            return x.ended("failed", exc, str(exc))
        except ExternalUncertain as exc:
            there = self._there(op, args, scope, now)
            if there:
                x.state("committed", "Antwort verloren, Wirkung gefunden", result=there)
                x.audit("committed")
                return ExecResult("done", data=there, execution_id=x.id, undo=self._number(x.id, name, args, scope, there))
            if approval_id is None and _again and (there is False or op.repeatable):  # nicht angekommen, oder doppelt schadet nicht
                x.state("failed", str(exc))
                return self._run(name, args, scope=scope, role=role, task_id=task_id, lease=lease, _again=False)
            return x.ended("outcome_unknown", exc, f"Ergebnis unklar: {exc}", str(exc))
        except Exception as exc:
            disk_full(exc)
            return x.ended("outcome_unknown" if op.external else "failed", exc, reason(exc), f"{type(exc).__name__}: {exc}")
        with app.db.tx():  # ab hier gilt es, mit allem, was dazugehört
            x.state("committed", None, res.after_hash, res.data)
            nr = kept.keep(x.id, name, args, scope, res.data, steps) if steps else None
            app.journal.done(x.id)
            noted = x.audit("committed", res.after_hash, target=res.target_ref)
        if RUN.get() is None and (more := app.journal.follow(x.id)) and isinstance(res.data, dict):
            res.data.update(more)
        self._overtaken(op, args, scope)
        app.audit.mirror()
        if not noted:
            return ExecResult("outcome_unknown", data=res.data, execution_id=x.id, message="ausgeführt, aber Audit fehlgeschlagen – Incident")
        return ExecResult("done", data=res.data, execution_id=x.id, undo=nr)

    def _broken_off(self, name: str, args: dict) -> str | None:
        """Die unterbrochene Ausführung, die dieser Aufruf fortsetzt: dieselbe Aktion mit denselben Angaben, die schon etwas festgelegt hatte."""
        row = self.app.db.one("SELECT execution_id FROM executions e WHERE operation=? AND args_sha256=? AND state='failed' AND EXISTS (SELECT 1 FROM journal j WHERE j.exe=e.execution_id AND j.art='fest') "
                              "ORDER BY rowid DESC LIMIT 1", (name, payload_hash(args)))
        return row["execution_id"] if row else None

    def _refused(self, op: Operation | None, name: str, args: dict, scope: str, role: str) -> str:
        """Grund, warum das hier gar nicht geht, oder leer."""
        if not op:
            return f"unbekannte Operation {name}"
        if role not in op.roles:
            return f"Rolle {role} darf {name} nicht ausführen"
        if role == "shared" and scope == "owner":
            return "Shared-Rolle hat keinen Owner-Scope"
        if self.app.stop.active() and not op.allowed_during_stop:
            return "STOP aktiv – keine neuen Mutationen"
        try:
            fits(args, op.args_schema)
        except jsonschema.ValidationError as exc:
            if exc.validator == "required":
                return f"Es fehlt die Angabe {', '.join(k for k in exc.validator_value if k not in exc.instance)}"
            if exc.validator == "minProperties":
                return "Es fehlt, was geändert werden soll"
            where = ".".join(map(str, exc.absolute_path))
            return f"Argumente ungültig: {where + ': ' if where else ''}{exc.message}"
        return ""

    def _overtaken(self, op: Operation, args: dict, scope: str, keep: str = "") -> None:
        """Ältere offene Freigaben zu derselben Sache zurückziehen, sonst stünden zwei Fassungen nebeneinander zur Wahl und die alte könnte die neue überschreiben."""
        if not (what := op.about(args) if op.about else None):
            return
        old = []
        for a in self.app.approvals.pending():
            other = self.ops.get(a.operation)
            if a.approval_id != keep and a.scope == scope and other and other.about and other.about(a.payload["args"]) == what:
                old.append(a.approval_id)
        self.app.approvals.withdraw(old, "überholt")

    def once(self, name: str, args: dict, *, task_id: str, nth: int = 0, **kw) -> ExecResult:
        """Wie run, aber für einen Arbeitsschritt (task_id) nur ein einziges Mal: Wird der Schritt nach einem Neustart noch einmal angefangen,
        kommt das Ergebnis vom ersten Mal zurück, statt dass etwas doppelt entsteht. nth: die wievielte Ausführung dieser Art im Schritt."""
        row = self.app.db.one("SELECT * FROM executions WHERE task_id=? AND operation=? AND state!='failed' ORDER BY rowid LIMIT 1 OFFSET ?", (task_id, name, nth))
        if row and (r := self._settled(row)):
            return r
        if row:  # beim zweiten Anlauf können die Angaben schon andere sein: Zu Ende gebracht wird, was der erste angefangen hat
            args = json.loads(row["args_json"] or "null") or args
        return self.run(name, args, task_id=task_id, **kw)

    def again(self, name: str, args: dict, *, turn: str, since: int, **kw) -> ExecResult:
        """Wie run, aber für eine Nachricht, die nach einem Abbruch noch einmal bearbeitet wird (turn): Was beim ersten Mal (bis since) mit genau denselben
        Angaben schon ausgeführt wurde, kommt als Ergebnis zurück, statt ein zweites Mal zu passieren."""
        row = self.app.db.one("SELECT * FROM executions WHERE task_id=? AND operation=? AND args_sha256=? AND state!='failed' AND rowid<=? ORDER BY rowid DESC LIMIT 1",
                              (turn, name, payload_hash(args), since))
        if row and (r := self._settled(row)):
            if r.status == "outcome_unknown":
                self.settle(row["execution_id"], "failed", "vom Modell geprüft")  # der nächste Aufruf mit denselben Angaben ist bewusst
            return r
        return self.run(name, args, task_id=turn, **kw)

    def found(self, name: str, task_id: str) -> ExecResult | None:
        """Was aus einem früheren Anlauf dieses Arbeitsschritts geworden ist, ohne ihn zu wiederholen. None: nichts. outcome_unknown: gerade nicht festzustellen."""
        row = self.app.db.one("SELECT * FROM executions WHERE task_id=? AND operation=? AND state!='failed' ORDER BY rowid LIMIT 1", (task_id, name))
        return self._settled(row) if row else None

    def outcome(self, execution_id: str) -> ExecResult | None:
        """Was aus genau dieser früheren Ausführung geworden ist (wie _settled)."""
        return self._settled(self.app.db.one("SELECT * FROM executions WHERE execution_id=?", (execution_id,)))

    def broken_off(self, execution_id: str) -> bool:
        """Eine Ausführung, die mittendrin endete: Auf der Platte ist danach alles wie vorher. Was außer Haus ging, klärt der nächste Anlauf (_settled). Wahr, wenn nur STANs eigene Seite betroffen war."""
        row = self.app.db.one("SELECT operation FROM executions WHERE execution_id=?", (execution_id,))
        op = self.ops.get(row["operation"])
        local = bool(op) and not op.external
        self.app.journal.back(execution_id)
        self.settle(execution_id, "failed" if local else "outcome_unknown", BROKEN_OFF if local else "mittendrin unterbrochen")
        return local

    def _settled(self, row) -> ExecResult | None:
        """Was aus einer früheren Ausführung geworden ist. None: Sie hat nicht (oder nicht ganz) gewirkt und darf jetzt noch einmal laufen."""
        if row["state"] == "intent":  # ein Ausfall, bei dem auch das Zurückrollen nicht mehr ging
            self.broken_off(row["execution_id"])
            row = self.app.db.one("SELECT * FROM executions WHERE execution_id=?", (row["execution_id"],))
        if row["state"] == "failed":
            return None
        if row["state"] == "committed":
            self.app.journal.follow(row["execution_id"])
            return self._again(row)
        name, args = row["operation"], json.loads(row["args_json"] or "{}")
        op = self.ops.get(name)
        there = self._there(op, args, row["scope"], row["created_at"]) if op else None
        if there:
            self.settle(row["execution_id"], "committed", "Wirkung nach Neustart gefunden", None, there)
            return ExecResult("done", data=there, execution_id=row["execution_id"], undo=self._number(row["execution_id"], name, args, row["scope"], there))
        if there is False or op and (op.repeatable or not op.applied and self.app.journal.untouched(row["execution_id"])):
            self.settle(row["execution_id"], "failed", NOTHING if there is False else BROKEN_OFF)
            return None
        return ExecResult("outcome_unknown", execution_id=row["execution_id"],
                          message="Lief gerade, als STAN neu gestartet wurde. Ob es noch gewirkt hat, ist offen: erst nachsehen, dann erst wiederholen")

    def _again(self, row) -> ExecResult:
        """Das Ergebnis vom ersten Mal, samt der Nummer zum Zurückdrehen."""
        data = json.loads(row["result_json"] or "{}")
        return ExecResult("done", data=data, execution_id=row["execution_id"], undo=self._number(row["execution_id"], row["operation"], json.loads(row["args_json"] or "{}"), row["scope"], data))

    def _number(self, execution_id: str, name: str, args: dict, scope: str, data) -> int | None:
        """Unter welcher Nummer sich eine wiedergefundene Wirkung zurückdrehen lässt. Fehlt die Mitschrift, wird sie nachgeholt."""
        if had := self.app.db.one("SELECT nr, weg FROM undo WHERE execution_id=?", (execution_id,)):
            return None if had["weg"] else had["nr"]
        op = self.ops.get(name)
        steps = op.steps_of(args, data) if op and op.steps_of and isinstance(data, dict) else []
        return self.app.undo.keep(execution_id, name, args, scope, data, steps) if steps else None

    def _there(self, op: Operation, args: dict, scope: str, since: str) -> dict | bool | None:
        """Hat eine unklare Ausführung gewirkt? Dann ihr Ergebnis. False = nein, None = lässt sich nicht feststellen."""
        try:
            return (op.applied(self.app, args, scope, since) or False) if op.applied else None
        except Exception:
            return None

    def settle(self, execution_id: str, state: str, error: str | None, after: str | None = None, result: Any = None) -> None:
        with self.app.db.tx() as c:
            if state == "failed" and error in (BROKEN_OFF, NOTHING):  # die Freigabe dafür ist nicht verbraucht
                c.execute("UPDATE approvals SET consumed_by_execution_id=NULL WHERE consumed_by_execution_id=?", (execution_id,))
            c.execute("UPDATE executions SET state=?, error=?, after_sha256=COALESCE(?, after_sha256), result_json=?, updated_at=? WHERE execution_id=?",
                      (state, error, after, None if result is None else json.dumps(result, ensure_ascii=False, default=str), iso(), execution_id))
