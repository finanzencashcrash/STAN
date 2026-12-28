"""Task-Ledger mit Leases und monotonen Fencing-Tokens (Blueprint §8.1).

Zustände: planned -> ready -> running -> done | blocked | cancelled | waiting_approval |
retry_wait -> ready | outcome_unknown.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta

from ..util import iso, new_id, utcnow
from .db import Database
from .work import WORK, Work

STATES = {"planned", "ready", "running", "waiting_approval", "retry_wait", "blocked", "done", "cancelled",
          "outcome_unknown"}


# Alles, was STAN im Hintergrund erledigt
KINDS = ["mail_triage", "compile_document", "make_cards", "course", "research", "skill_run", "person_order", "check_run", "learn", "ahead", "reflection", "briefing",
         "weekly_plan", "backup", "work_list", "job", "lessons", "application_mail", "statement"]


# Arbeiten in Runden mit gespeichertem Stand: Dazwischen kommt immer etwas anderes dran
ROUNDS = {"job", "work_list", "check_run"}
# Kommen ohne Sprachmodell aus und laufen auch, wenn es gerade nicht erreichbar ist
WITHOUT_MODEL = ["reflection", "briefing", "backup"]


REGULAR = ("ahead", "check_run")  # kommt zu seiner Zeit von selbst wieder
CRASHES = 3  # so oft darf eine Aufgabe STAN an derselben Stelle mitreißen, dann bleibt sie liegen
PAUSED = "angehalten"  # so beginnt der Grund, wenn jemand oder STAN selbst eine Aufgabe mit Absicht anhält


class LeaseLost(Exception):
    pass


@dataclass
class Task:
    task_id: str
    kind: str
    scope: str
    status: str
    payload: dict
    attempts: int
    max_attempts: int
    approval_id: str | None
    last_error: str | None
    result: dict | None
    created_at: str

    @classmethod
    def from_row(cls, r) -> "Task":
        return cls(r["task_id"], r["kind"], r["scope"], r["status"], json.loads(r["payload"]), r["attempts"],
                   r["max_attempts"], r["approval_id"], r["last_error"],
                   json.loads(r["result"]) if r["result"] else None, r["created_at"])


@dataclass
class Lease:
    task_id: str
    owner: str
    fencing_token: int


class Ledger:
    def __init__(self, db: Database):
        self.db = db

    def add(self, kind: str, payload: dict, *, scope: str = "owner", priority: int = 5, status: str = "ready",
            dedupe_key: str | None = None, max_attempts: int = 3, not_before: str | None = None) -> str | None:
        now = iso()
        task_id = new_id("task")
        if not dedupe_key and (work := WORK.get()):  # von einer Hintergrundaufgabe bestellt: ihr nächster Anlauf bestellt nicht noch einmal
            dedupe_key = work.once("aufgabe", kind, scope)
        with self.db.tx() as c:
            if dedupe_key:
                row = c.execute("SELECT task_id FROM tasks WHERE dedupe_key=?", (dedupe_key,)).fetchone()
                if row:
                    return row["task_id"]
            c.execute("INSERT INTO tasks(task_id, kind, scope, status, payload, priority, max_attempts, not_before, "
                      "dedupe_key, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (task_id, kind, scope, status, json.dumps(payload, ensure_ascii=False), priority,
                       max_attempts, not_before, dedupe_key, now, now))
        return task_id

    def under_way(self, dedupe_key: str) -> bool:
        """Läuft oder wartet diese Aufgabe schon? Ist sie erledigt oder gescheitert, wird der Schlüssel frei: Auf Wunsch geht es noch einmal."""
        with self.db.tx() as c:
            row = c.execute("SELECT task_id, status FROM tasks WHERE dedupe_key=?", (dedupe_key,)).fetchone()
            if row and row["status"] not in ("ready", "running", "retry_wait"):
                c.execute("UPDATE tasks SET dedupe_key=? WHERE task_id=?", (f"{dedupe_key}#{row['task_id']}", row["task_id"]))
                return False
        return row is not None

    def get(self, task_id: str) -> Task | None:
        r = self.db.one("SELECT * FROM tasks WHERE task_id=?", (task_id,))
        return Task.from_row(r) if r else None

    def list(self, status: str | None = None, limit: int = 100) -> list[Task]:
        if status:
            rows = self.db.query("SELECT * FROM tasks WHERE status=? ORDER BY created_at DESC LIMIT ?", (status, limit))
        else:
            rows = self.db.query("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))
        return [Task.from_row(r) for r in rows]

    def counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self.db.query("SELECT status, COUNT(*) n FROM tasks GROUP BY status")}

    def acquire(self, owner: str, kinds: list[str] | None = None, lease_s: int = 300, after: str | None = None) -> tuple[Task, Lease] | None:
        """Nimmt die nächste fällige ready-Task, vergibt neuen Fencing-Token. after: die Aufgabe, die gerade eine Runde hatte. Vor ihrer nächsten kommt dran, was mindestens
        so wichtig ist, bestellt wurde oder schon zwei Stunden wartet. Eigene Hauswirtschaft (7 und 8) drängt sich nicht dazwischen: Sie hat Aufträge früher doppelt so lange dauern lassen."""
        now = utcnow()
        with self.db.tx() as c:
            # retry_wait mit abgelaufenem not_before wieder bereitstellen
            c.execute("UPDATE tasks SET status='ready', updated_at=? WHERE status='retry_wait' AND "
                      "(not_before IS NULL OR not_before<=?)", (iso(now), iso(now)))
            # abgelaufene Leases: Task zurück auf ready (alter Worker wird über Token gefenced)
            for lr in c.execute("SELECT task_id FROM leases WHERE expires_at<=?", (iso(now),)).fetchall():
                c.execute("UPDATE tasks SET status='ready', updated_at=? WHERE task_id=? AND status='running'",
                          (iso(now), lr["task_id"]))
                c.execute("DELETE FROM leases WHERE task_id=?", (lr["task_id"],))
            q = "SELECT * FROM tasks WHERE status='ready' AND (not_before IS NULL OR not_before<=?)"
            params: list = [iso(now)]
            if kinds:
                q += f" AND kind IN ({','.join('?' * len(kinds))})"
                params += kinds
            if after:
                q += (" ORDER BY CASE WHEN task_id=? THEN 1 WHEN priority<=MAX(6, (SELECT priority FROM tasks WHERE task_id=?)) OR created_at<? THEN 0 ELSE 2 END, updated_at LIMIT 1")
                params += [after, after, iso(now - timedelta(hours=2))]
            else:
                q += " ORDER BY priority, created_at LIMIT 1"
            r = c.execute(q, params).fetchone()
            if not r:
                return None
            c.execute("UPDATE fencing SET last=last+1 WHERE id=1")
            token = c.execute("SELECT last FROM fencing WHERE id=1").fetchone()["last"]
            c.execute("INSERT OR REPLACE INTO leases(task_id, owner, fencing_token, expires_at, heartbeat_at) "
                      "VALUES (?,?,?,?,?)", (r["task_id"], owner, token, iso(now + timedelta(seconds=lease_s)), iso(now)))
            c.execute("UPDATE tasks SET status='running', attempts=attempts+1, updated_at=? WHERE task_id=?",
                      (iso(now), r["task_id"]))
            r = c.execute("SELECT * FROM tasks WHERE task_id=?", (r["task_id"],)).fetchone()
        return Task.from_row(r), Lease(r["task_id"], owner, token)

    def check_fence(self, lease: Lease) -> None:
        r = self.db.one("SELECT fencing_token, expires_at FROM leases WHERE task_id=?", (lease.task_id,))
        if not r or r["fencing_token"] != lease.fencing_token:
            raise LeaseLost(f"Lease für {lease.task_id} verloren (Token {lease.fencing_token})")

    def heartbeat(self, lease: Lease, lease_s: int = 300) -> None:
        now = utcnow()
        with self.db.tx() as c:
            cur = c.execute("UPDATE leases SET heartbeat_at=?, expires_at=? WHERE task_id=? AND fencing_token=?",
                            (iso(now), iso(now + timedelta(seconds=lease_s)), lease.task_id, lease.fencing_token))
            if cur.rowcount != 1:
                raise LeaseLost(lease.task_id)

    def finish(self, lease: Lease, status: str, *, result: dict | None = None, error: str | None = None,
               retry_after_s: int | None = None, approval_id: str | None = None, uncounted: bool = False, progress: bool = False) -> None:
        """progress: Eine Runde ist geschafft, frühere Fehler zählen nicht mehr. Sonst legten drei über Stunden verteilte einen langen Auftrag still.
        uncounted: Der Versuch zählt nicht (z. B. Modell war nur belegt), sonst reicht danach ein einziger echter Fehler."""
        assert status in STATES
        now = utcnow()
        with self.db.tx() as c:
            lr = c.execute("SELECT fencing_token FROM leases WHERE task_id=?", (lease.task_id,)).fetchone()
            if not lr or lr["fencing_token"] != lease.fencing_token:
                raise LeaseLost(lease.task_id)
            nb = iso(now + timedelta(seconds=retry_after_s)) if retry_after_s else None
            c.execute("UPDATE tasks SET status=?, result=?, last_error=?, not_before=COALESCE(?, not_before), "
                      "approval_id=COALESCE(?, approval_id), updated_at=? WHERE task_id=?",
                      (status, json.dumps(result, ensure_ascii=False) if result is not None else None, error, nb,
                       approval_id, iso(now), lease.task_id))
            self._stand(c, lease, over=status in ("done", "cancelled"))
            if progress:
                c.execute("UPDATE tasks SET attempts=0 WHERE task_id=?", (lease.task_id,))
            elif uncounted:
                c.execute("UPDATE tasks SET attempts=MAX(0, attempts-1) WHERE task_id=?", (lease.task_id,))
            c.execute("DELETE FROM leases WHERE task_id=?", (lease.task_id,))

    @staticmethod
    def _stand(c, lease: Lease, over: bool = False) -> None:
        """Der Stand dieser Aufgabe wird gerade festgeschrieben, und mit ihm alles, was sie bis hier getan und gesagt hat (ops/work.py)."""
        if (work := WORK.get()) and work.id == lease.task_id:
            work.commit(c, over)

    def put_off(self, lease: Lease, why: str, wait_s: int) -> None:
        """Ein Ausfall, für den die Aufgabe nichts kann: Sie wartet und macht dann genau dort weiter."""
        with self.db.tx() as c:
            Work.held_up(c, lease.task_id)
            self.finish(lease, "retry_wait", error=why, retry_after_s=wait_s, uncounted=True)

    def ended_well(self) -> None:
        """STAN hört gerade mit Absicht auf."""
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('ordentlich beendet', ?)", (iso(),))

    def release_all(self) -> list[Task]:
        """Beim Start: Was beim letzten Mal mittendrin war, gehört niemandem mehr und geht gleich weiter. Hat eine Aufgabe STAN mehrmals an derselben Stelle mitgerissen, bleibt sie liegen,
        sonst käme er nie wieder hoch. Diese Aufgaben kommen zurück."""
        bad = []
        with self.db.tx() as c:
            well = c.execute("DELETE FROM meta WHERE key='ordentlich beendet'").rowcount
            c.execute("DELETE FROM leases")
            for t in [] if well else c.execute("SELECT task_id FROM tasks WHERE status='running'").fetchall():
                n = Work.crashed(c, t["task_id"])
                if n == CRASHES - 1:
                    Work.forget(c, t["task_id"])  # vielleicht lag es an dem, was das Modell gesagt hat
                if n >= CRASHES:
                    c.execute("UPDATE tasks SET status='blocked', last_error=?, updated_at=? WHERE task_id=?", (f"{PAUSED}: Dabei bin ich {CRASHES}-mal an derselben Stelle abgestürzt", iso(), t["task_id"]))
                    c.execute("UPDATE werk SET abstuerze=0 WHERE task_id=?", (t["task_id"],))
                    bad.append(t["task_id"])
            c.execute("UPDATE tasks SET status='ready', attempts=MAX(0, attempts-1), updated_at=? WHERE status='running'", (iso(),))
        return [self.get(t) for t in bad]

    def orphans(self, owner: str) -> int:
        """Aufgaben, deren Ende sich nicht festhalten ließ (Platte voll). Ihr Arbeiter fragt nach der nächsten, also ist er mit ihnen fertig."""
        with self.db.tx() as c:
            n = c.execute("UPDATE tasks SET status='ready', attempts=MAX(0, attempts-1), updated_at=? WHERE status='running' AND task_id IN (SELECT task_id FROM leases WHERE owner=?)", (iso(), owner)).rowcount
            c.execute("DELETE FROM leases WHERE owner=?", (owner,))
        return n

    def save_payload(self, lease: Lease, payload: dict) -> None:
        """Zwischenstand einer laufenden Aufgabe festhalten."""
        self.check_fence(lease)
        with self.db.tx() as c:
            c.execute("UPDATE tasks SET payload=?, updated_at=? WHERE task_id=?", (json.dumps(payload, ensure_ascii=False), iso(), lease.task_id))
            self._stand(c, lease)

    def want_stop(self, task_id: str) -> None:
        """Eine laufende Liste nach dem aktuellen Eintrag anhalten."""
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (f"anhalten:{task_id}", iso()))

    def stop_wanted(self, task_id: str) -> bool:
        return self.db.one("SELECT 1 FROM meta WHERE key=?", (f"anhalten:{task_id}",)) is not None

    def waiting(self, task_id: str) -> bool:
        """Wartet etwas Bestelltes, während diese Aufgabe läuft?"""
        return self.db.one("SELECT 1 FROM tasks WHERE status IN ('ready','retry_wait') AND task_id<>? AND (not_before IS NULL OR not_before<=?) "
                           "AND priority<=MAX(6, (SELECT priority FROM tasks WHERE task_id=?))", (task_id, iso(), task_id)) is not None

    def pause(self, lease: Lease, why: str) -> None:
        """Anhalten mit gespeichertem Stand. „Weiter“ (resolve retry) macht genau dort weiter, von allein passiert nichts."""
        self.finish(lease, "blocked", error=f"{PAUSED}: {why}", uncounted=True)
        with self.db.tx() as c:
            c.execute("DELETE FROM meta WHERE key=?", (f"anhalten:{lease.task_id}",))

    def set_status(self, task_id: str, status: str, error: str | None = None) -> None:
        assert status in STATES
        with self.db.tx() as c:
            c.execute("UPDATE tasks SET status=?, last_error=COALESCE(?, last_error), updated_at=? WHERE task_id=?",
                      (status, error, iso(), task_id))

    def revive_busy(self) -> int:
        with self.db.tx() as c:
            return c.execute("UPDATE tasks SET status='ready', attempts=0, not_before=NULL, updated_at=? "
                             "WHERE status='blocked' AND last_error LIKE '%belegt%' "
                             "OR status='blocked' AND max_attempts>1 AND last_error LIKE '%strukturierte Ausgabe%'", (iso(),)).rowcount

    HEAL_AFTER_H, HEAL_ORDERED_H, HEAL_DAYS, DROP_DAYS = 6, 1, 4, 14  # Bestelltes kommt nach einer Stunde wieder dran, alles andere nach sechs

    def healing(self, t: Task) -> bool:
        """Wird diese hängende Aufgabe noch von allein neu versucht? Was regelmäßig von selbst kommt, nicht: Der nächste Lauf ersetzt es."""
        return t.kind not in REGULAR and not (t.last_error or "").startswith(PAUSED) and t.created_at > iso(utcnow() - timedelta(days=self.HEAL_DAYS))

    def heal(self) -> int:
        """Hängendes ohne Zutun des Owners neu versuchen, sehr Altes fallen lassen."""
        now = utcnow()
        with self.db.tx() as c:
            c.execute("UPDATE tasks SET status='cancelled', updated_at=? WHERE status IN ('blocked','outcome_unknown') AND created_at<?",
                      (iso(now), iso(now - timedelta(days=self.DROP_DAYS))))
            for t in ("werk", "antworten"):
                c.execute(f"DELETE FROM {t} WHERE task_id NOT IN (SELECT task_id FROM tasks WHERE status NOT IN ('done','cancelled'))")
            return c.execute("UPDATE tasks SET status='ready', attempts=0, not_before=NULL, updated_at=? WHERE status='blocked' "
                             f"AND kind NOT IN {REGULAR} AND updated_at<CASE WHEN priority<=6 THEN ? ELSE ? END AND created_at>? AND COALESCE(last_error, '') NOT LIKE ?",
                             (iso(now), iso(now - timedelta(hours=self.HEAL_ORDERED_H)), iso(now - timedelta(hours=self.HEAL_AFTER_H)), iso(now - timedelta(days=self.HEAL_DAYS)), PAUSED + "%")).rowcount

    def unfinished(self, scope: str | None = "owner") -> dict[str, Task]:
        """Alles nicht Abgeschlossene mit kurzer Kennung (A12), Hängendes zuerst."""
        rows = self.db.query("SELECT rowid AS nr, * FROM tasks WHERE status IN ('blocked','outcome_unknown','running','ready','retry_wait') AND (? IS NULL OR scope=?) "
                             "ORDER BY status NOT IN ('blocked','outcome_unknown'), created_at DESC LIMIT 40", (scope, scope))
        return {f"A{r['nr']}": Task.from_row(r) for r in rows}

    def resolve(self, task_ids: list[str], action: str) -> int:
        """Aufgaben nachholen (retry) oder verwerfen (discard). Laufendes bleibt unberührt, Unklares wird nie wiederholt."""
        states = "'blocked','retry_wait','ready'" + ("" if action == "retry" else ",'outcome_unknown'")
        new = "status='ready', attempts=0, not_before=NULL" if action == "retry" else "status='cancelled'"
        with self.db.tx() as c:
            return sum(c.execute(f"UPDATE tasks SET {new}, updated_at=? WHERE task_id=? AND status IN ({states})", (iso(), t)).rowcount
                       for t in task_ids)

    def release_approved(self, approval_id: str) -> None:
        """Nach Owner-Freigabe wartende Task wieder bereitstellen."""
        with self.db.tx() as c:
            c.execute("UPDATE tasks SET status='ready', updated_at=? WHERE approval_id=? AND status='waiting_approval'",
                      (iso(), approval_id))
