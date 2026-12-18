"""Owner-kontrollierter STOP (Blueprint §6.5) und Start-Reconciliation (§8.3)."""

from __future__ import annotations

import json
from pathlib import Path

from ..util import atomic_write_text, iso


class Stop:
    def __init__(self, stop_file: Path):
        self.path = Path(stop_file)

    def active(self) -> bool:
        return self.path.exists()

    def reason(self) -> str | None:
        return self.path.read_text(encoding="utf-8").strip() if self.path.exists() else None

    def set(self, reason: str, actor: str) -> None:
        atomic_write_text(self.path, f"{iso()} {actor}: {reason}\n")

    def clear(self) -> None:
        if self.path.exists():
            self.path.unlink()


def reconcile(app) -> dict:
    """Offene Intents nach Absturz abgleichen. Nichts wird blind wiederholt."""
    report = {"resolved_committed": 0, "resolved_failed": 0, "outcome_unknown": 0}
    rows = app.db.query("SELECT * FROM executions WHERE state='intent'")
    for r in rows:
        op = app.executor.ops.get(r["operation"])
        state = "outcome_unknown"
        if r["after_sha256"]:
            state = "committed"
        elif op and not op.external and op.target_state and r["args_json"]:
            try:
                _, current = op.target_state(app, json.loads(r["args_json"]), r["scope"])
                if current == r["expected_before_sha256"]:
                    state = "failed"  # Ziel unverändert: Mutation hat nicht stattgefunden
            except Exception:
                pass
        with app.db.tx() as c:
            c.execute("UPDATE executions SET state=?, error=COALESCE(error,'reconciled after restart'), updated_at=? "
                      "WHERE execution_id=? AND state='intent'", (state, iso(), r["execution_id"]))
        key = {"committed": "resolved_committed", "failed": "resolved_failed"}.get(state, "outcome_unknown")
        report[key] += 1
        try:
            app.audit.write(actor_role="system", operation="reconcile", scope=r["scope"], status=state,
                            execution_id=r["execution_id"], target_ref=r["target_ref"])
        except Exception:
            pass
    # Tasks, die beim Crash liefen und keine Lease mehr haben, zurück auf ready (Fencing schützt).
    with app.db.tx() as c:
        c.execute("UPDATE tasks SET status='ready', updated_at=? WHERE status='running' AND task_id NOT IN "
                  "(SELECT task_id FROM leases)", (iso(),))
    return report
