"""Owner-kontrollierter STOP (Blueprint §6.5) und Start-Reconciliation (§8.3)."""

from __future__ import annotations

from pathlib import Path

from ..util import atomic_write_text, changing, iso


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
            changing(self.path)
            self.path.unlink()


def reconcile(app) -> dict:
    """Beim Start: Was beim Absturz gerade lief, wird auf der Platte zurückgerollt und darf dann noch einmal laufen. Was außer Haus ging, klärt der nächste Anlauf (Executor._settled)."""
    from .journal import BROKEN_OFF
    report = {"zurückgerollt": 0, "offen": 0}
    for r in app.db.query("SELECT * FROM executions WHERE state='intent' ORDER BY rowid DESC"):
        op, exe = app.executor.ops.get(r["operation"]), r["execution_id"]
        app.journal.back(exe)
        local = bool(op) and not op.external
        app.executor.settle(exe, "failed" if local else "outcome_unknown", BROKEN_OFF if local else "durch einen Neustart unterbrochen")
        report["zurückgerollt" if local else "offen"] += 1
        try:
            app.audit.write(actor_role="system", operation="reconcile", scope=r["scope"], status="failed" if local else "outcome_unknown", execution_id=exe, target_ref=r["target_ref"])
        except Exception:
            pass
    # Tasks, die beim Crash liefen und keine Lease mehr haben, zurück auf ready (Fencing schützt).
    with app.db.tx() as c:
        c.execute("UPDATE tasks SET status='ready', updated_at=? WHERE status='running' AND task_id NOT IN "
                  "(SELECT task_id FROM leases)", (iso(),))
    return report
