"""Kontrollierter Executor (Blueprint §6.4, §8.2).

Jede schreibende Wirkung läuft über eine registrierte Operation mit festem Namen, JSON-Schema für
Argumente, erlaubten Rollen und Freigabepflicht. Ablauf:

  STOP-Prüfung -> Schema -> Rolle/Scope -> Freigabe (Revision + Hash + Zielzustand, atomarer Claim)
  -> Fencing -> durable Intent + Audit -> Ausführung -> Ergebnis + Audit

Befehle auf dem PC gibt es nur über pc.shell (stan/connectors/pc.py): Nachsehen abgeschottet, Ändern mit Freigabe. Sonst werden Argumente nie zu Shellstrings.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

import jsonschema

from ..schemas import fits
from ..util import iso, new_id, payload_hash
from .approvals import Approval, ApprovalError
from .audit import AuditError
from .ledger import Lease, LeaseLost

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

    @property
    def ok(self) -> bool:
        return self.status == "done"


class Executor:
    def __init__(self, app):
        self.app = app
        self.ops: dict[str, Operation] = {}

    def register(self, op: Operation) -> None:
        jsonschema.Draft202012Validator.check_schema(op.args_schema)
        if op.name in self.ops:
            raise ValueError(f"Operation doppelt registriert: {op.name}")
        self.ops[op.name] = op

    def needs_approval(self, op: Operation, args: dict, scope: str, role: str) -> bool:
        if role == "owner" and op.approval != "always":
            return False
        if op.approval == "never":
            return False
        if op.approval == "always":
            return True
        return bool(op.approval(self.app, args, scope, role))

    def run(self, name: str, args: dict, *, scope: str = "owner", role: str = "runtime",
            task_id: str | None = None, approval_id: str | None = None, lease: Lease | None = None, _again: bool = True) -> ExecResult:
        app = self.app
        op = self.ops.get(name)
        if not op:
            return ExecResult("blocked", message=f"unbekannte Operation {name}")
        if role not in op.roles:
            return ExecResult("blocked", message=f"Rolle {role} darf {name} nicht ausführen")
        if role == "shared" and scope == "owner":
            return ExecResult("blocked", message="Shared-Rolle hat keinen Owner-Scope")
        if app.stop.active() and not op.allowed_during_stop:
            return ExecResult("blocked", message="STOP aktiv – keine neuen Mutationen")
        try:
            fits(args, op.args_schema)
        except jsonschema.ValidationError as exc:
            missing = [k for k in exc.validator_value if k not in exc.instance] if exc.validator == "required" else []
            where = ".".join(map(str, exc.absolute_path))
            return ExecResult("blocked", message=f"Es fehlt die Angabe {', '.join(missing)}" if missing else "Es fehlt, was geändert werden soll" if exc.validator == "minProperties"
                              else f"Argumente ungültig: {where + ': ' if where else ''}{exc.message}")

        try:
            target_ref, before = (op.target_state(app, args, scope) if op.target_state else (None, None))
            if approval_id is None and self.needs_approval(op, args, scope, role):
                summary, preview = (op.describe(app, args, scope) if op.describe
                                    else (name, json.dumps(args, ensure_ascii=False, indent=2)))
            else:
                summary = None
        except Exception as exc:  # Ziel/Vorschau nicht ermittelbar -> nichts ausführen, nichts freigeben
            msg = str(exc) if isinstance(exc, OperationError) else f"{type(exc).__name__}: {exc}"
            return ExecResult("failed", message=f"Vorprüfung fehlgeschlagen: {msg}")

        if summary is not None:
            appr = app.approvals.request(operation=name, args=args, scope=scope, summary=summary, preview=preview,
                                         target_state_sha256=before)
            self._overtaken(op, args, scope, keep=appr.approval_id)
            return ExecResult("approval_required", approval=appr,
                              message=f"Freigabe nötig: {summary} (Code {appr.short_code})")

        execution_id = new_id("exe")
        if approval_id is not None:
            try:
                app.approvals.claim(approval_id, operation=name, args=args, scope=scope, execution_id=execution_id,
                                    current_target_sha256=before)
            except ApprovalError as exc:
                return ExecResult("blocked", message=str(exc))
        if lease is not None:
            try:
                app.ledger.check_fence(lease)
            except LeaseLost as exc:
                return ExecResult("blocked", message=str(exc))

        # durable Intent vor der Mutation
        now = iso()
        try:
            with app.db.tx() as c:
                c.execute("INSERT INTO executions(execution_id, task_id, operation, scope, args_sha256, args_json, target_ref, "
                          "expected_before_sha256, approval_id, fencing_token, state, code_version, created_at, "
                          "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (execution_id, task_id, name, scope, payload_hash(args),
                           json.dumps(args, ensure_ascii=False, default=str), target_ref, before, approval_id,
                           lease.fencing_token if lease else None, "intent", app.code_version, now, now))
            app.audit.write(actor_role=role, operation=name, scope=scope, status="intent", task_id=task_id,
                            execution_id=execution_id, target_ref=target_ref, before_hash=before,
                            approval_ref=approval_id)
        except AuditError as exc:
            self._set_state(execution_id, "failed", f"audit: {exc}")
            return ExecResult("blocked", message="Audit nicht möglich – Aktion blockiert")

        try:
            res = op.run(app, args, scope)
        except OperationError as exc:
            self._set_state(execution_id, "failed", str(exc))
            self._audit_safe(role, name, scope, "failed", task_id, execution_id, target_ref, before, None,
                             approval_id, "OperationError")
            return ExecResult("failed", message=str(exc), execution_id=execution_id)
        except ExternalUncertain as exc:
            there = self._there(op, args, scope, now)
            if there:
                self._set_state(execution_id, "committed", "Antwort verloren, Wirkung gefunden", None, there if task_id else None)
                self._audit_safe(role, name, scope, "committed", task_id, execution_id, target_ref, before, None, approval_id, None)
                return ExecResult("done", data=there, execution_id=execution_id)
            if approval_id is None and _again and (there is False or op.repeatable):  # nicht angekommen, oder doppelt schadet nicht
                self._set_state(execution_id, "failed", str(exc))
                return self.run(name, args, scope=scope, role=role, task_id=task_id, lease=lease, _again=False)
            self._set_state(execution_id, "outcome_unknown", str(exc))
            self._audit_safe(role, name, scope, "outcome_unknown", task_id, execution_id, target_ref, before, None,
                             approval_id, "ExternalUncertain")
            return ExecResult("outcome_unknown", message=f"Ergebnis unklar: {exc}", execution_id=execution_id)
        except Exception as exc:
            state = "outcome_unknown" if op.external else "failed"
            self._set_state(execution_id, state, f"{type(exc).__name__}: {exc}")
            self._audit_safe(role, name, scope, state, task_id, execution_id, target_ref, before, None,
                             approval_id, type(exc).__name__)
            return ExecResult(state, message=f"{type(exc).__name__}: {exc}", execution_id=execution_id)

        self._set_state(execution_id, "committed", None, res.after_hash, res.data if task_id else None)
        self._overtaken(op, args, scope)
        ok = self._audit_safe(role, name, scope, "committed", task_id, execution_id, res.target_ref or target_ref,
                              before, res.after_hash, approval_id, None)
        if not ok:
            return ExecResult("outcome_unknown", data=res.data, execution_id=execution_id,
                              message="ausgeführt, aber Audit fehlgeschlagen – Incident")
        return ExecResult("done", data=res.data, execution_id=execution_id)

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
        if row and row["state"] != "committed":
            there = self._there(self.ops[name], args, row["scope"], row["created_at"]) if row["args_sha256"] == payload_hash(args) else None
            if there:
                self._set_state(row["execution_id"], "committed", "Wirkung nach Neustart gefunden", None, there)
                return ExecResult("done", data=there, execution_id=row["execution_id"])
            if there is False:
                self._set_state(row["execution_id"], "failed", "hatte nicht gewirkt")
                row = None
        if row and row["state"] == "committed":
            return ExecResult("done", data=json.loads(row["result_json"] or "{}"), execution_id=row["execution_id"])
        if row and not self.ops[name].repeatable:
            return ExecResult("outcome_unknown", execution_id=row["execution_id"],
                              message="Lief gerade, als STAN neu gestartet wurde. Ob es noch gewirkt hat, ist offen: erst nachsehen, dann erst wiederholen")
        return self.run(name, args, task_id=task_id, **kw)

    def again(self, name: str, args: dict, *, turn: str, since: int, **kw) -> ExecResult:
        """Wie run, aber für eine Nachricht, die nach einem Abbruch noch einmal bearbeitet wird (turn): Was beim ersten Mal (bis since) mit genau denselben
        Angaben schon ausgeführt wurde, kommt als Ergebnis zurück, statt ein zweites Mal zu passieren."""
        op = self.ops.get(name)
        row = op and self.app.db.one("SELECT * FROM executions WHERE task_id=? AND operation=? AND args_sha256=? AND state!='failed' AND rowid<=? ORDER BY rowid DESC LIMIT 1",
                                     (turn, name, payload_hash(args), since))
        if row and row["state"] != "committed":
            there = self._there(op, args, row["scope"], row["created_at"])
            if there:
                self._set_state(row["execution_id"], "committed", "Wirkung nach Neustart gefunden", None, there)
                return ExecResult("done", data=there, execution_id=row["execution_id"])
            row = row if there is None else None
        if row and row["state"] == "committed":
            return ExecResult("done", data=json.loads(row["result_json"] or "{}"), execution_id=row["execution_id"])
        if row and not op.repeatable:
            self._set_state(row["execution_id"], "failed", "vom Modell geprüft")  # der nächste Aufruf mit denselben Angaben ist bewusst
            return ExecResult("outcome_unknown", execution_id=row["execution_id"],
                              message="Lief gerade, als STAN neu gestartet wurde. Ob es noch gewirkt hat, ist offen: erst nachsehen, dann erst wiederholen")
        return self.run(name, args, task_id=turn, **kw)

    def _there(self, op: Operation, args: dict, scope: str, since: str) -> dict | bool | None:
        """Hat eine unklare Ausführung gewirkt? Dann ihr Ergebnis. False = nein, None = lässt sich nicht feststellen."""
        try:
            return (op.applied(self.app, args, scope, since) or False) if op.applied else None
        except Exception:
            return None

    def _set_state(self, execution_id: str, state: str, error: str | None, after: str | None = None, result: Any = None) -> None:
        with self.app.db.tx() as c:
            c.execute("UPDATE executions SET state=?, error=?, after_sha256=COALESCE(?, after_sha256), result_json=?, updated_at=? WHERE execution_id=?",
                      (state, error, after, None if result is None else json.dumps(result, ensure_ascii=False, default=str), iso(), execution_id))

    def _audit_safe(self, role, name, scope, status, task_id, execution_id, target_ref, before, after, approval_id,
                    error_class) -> bool:
        try:
            self.app.audit.write(actor_role=role, operation=name, scope=scope, status=status, task_id=task_id,
                                 execution_id=execution_id, target_ref=target_ref, before_hash=before,
                                 after_hash=after, approval_ref=approval_id, error_class=error_class)
            return True
        except AuditError:
            return False

    def capabilities(self) -> list[dict]:
        """Capability-Registry (Blueprint E04) aus den registrierten Operationen."""
        out = []
        for op in self.ops.values():
            out.append({
                "id": op.name, "version": self.app.code_version[:12], "purpose": (op.run.__doc__ or op.name).strip(),
                "input_schema_ref": f"op:{op.name}:args", "output_schema_ref": f"op:{op.name}:result",
                "side_effects": op.side_effects, "allowed_scopes": ["owner", "person_*"] if "shared" in op.roles
                else ["owner"], "allowed_paths": [], "network_targets": ["whatsapp-sidecar"] if op.external else [],
                "secret_refs": [], "approval_type": "per_action" if op.approval != "never" else "package",
                "timeout_seconds": 120, "status": "implemented", "test_refs": [],
            })
        return out
