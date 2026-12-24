"""Zeitgesteuerte Erinnerungen („erinnere mich morgen um 9 an …“).

- Fälligkeit als Unix-Zeit, Wiederholung in Europe/Berlin-Ortszeit (Sommerzeit-fest).
- Zustellung höchstens einmal: erst Status/Termin fortschreiben, dann senden.
- Wiederholung: daily | weekdays | weekly | monthly.
"""

from __future__ import annotations

import calendar
from datetime import datetime, timedelta

from ..util import BERLIN, iso, utcnow

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS reminders (
         id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, text TEXT NOT NULL, due_ts INTEGER NOT NULL,
         recur TEXT, status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL, sent_count INTEGER NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS reminders_due ON reminders(status, due_ts)",
]
RECUR = ["daily", "weekdays", "weekly", "monthly"]
RECUR_DE = {"daily": "täglich", "weekdays": "werktags", "weekly": "wöchentlich", "monthly": "monatlich"}
WD = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def next_due(local: datetime, recur: str) -> datetime:
    if recur == "daily":
        return local + timedelta(days=1)
    if recur == "weekdays":
        n = local + timedelta(days=1)
        while n.weekday() >= 5:
            n += timedelta(days=1)
        return n
    if recur == "weekly":
        return local + timedelta(days=7)
    if recur == "monthly":
        y, m = (local.year + (local.month == 12), local.month % 12 + 1)
        return local.replace(year=y, month=m, day=min(local.day, calendar.monthrange(y, m)[1]))
    raise ValueError(recur)


def fmt_due(ts: int) -> str:
    d = datetime.fromtimestamp(ts, BERLIN)
    return f"{WD[d.weekday()]} {d.strftime('%d.%m. %H:%M')}"


class Reminders:
    def __init__(self, app):
        self.app = app
        with app.db.tx() as c:
            for stmt in SCHEMA:
                c.execute(stmt)

    def create(self, scope: str, text: str, when: datetime, recur: str | None = None) -> dict:
        if when.tzinfo is None:
            when = when.replace(tzinfo=BERLIN)
        with self.app.db.tx() as c:
            cur = c.execute("INSERT INTO reminders(scope, text, due_ts, recur, created_at) VALUES (?,?,?,?,?)",
                            (scope, text, int(when.timestamp()), recur, iso()))
            rid = cur.lastrowid
        return {"id": f"R{rid}", "text": text, "wann": fmt_due(int(when.timestamp())),
                "wiederholung": RECUR_DE.get(recur or "", "einmalig")}

    def list(self, scope: str, limit: int = 30) -> list[dict]:
        rows = self.app.db.query("SELECT * FROM reminders WHERE scope=? AND status='active' ORDER BY due_ts LIMIT ?",
                                 (scope, limit))
        return [{"id": f"R{r['id']}", "text": r["text"], "wann": fmt_due(r["due_ts"]), "due_ts": r["due_ts"],
                 "wiederholung": RECUR_DE.get(r["recur"] or "", "einmalig")} for r in rows]

    def change(self, scope: str, rid: str, *, text: str | None = None, when: datetime | None = None, recur: str | None = None) -> dict | None:
        """Nur ändern, was genannt ist. recur „once“ = nicht mehr wiederholen."""
        n = int(rid.upper().lstrip("R"))
        with self.app.db.tx() as c:
            r = c.execute("SELECT * FROM reminders WHERE id=? AND scope=? AND status='active'", (n, scope)).fetchone()
            if not r:
                return None
            due = int(when.timestamp()) if when else r["due_ts"]
            rec = r["recur"] if recur is None else None if recur == "once" else recur
            c.execute("UPDATE reminders SET text=?, due_ts=?, recur=? WHERE id=?", (text or r["text"], due, rec, n))
        return {"id": f"R{n}", "text": text or r["text"], "wann": fmt_due(due), "wiederholung": RECUR_DE.get(rec or "", "einmalig")}

    def cancel(self, scope: str, rid: str) -> bool:
        n = int(rid.upper().lstrip("R"))
        with self.app.db.tx() as c:
            cur = c.execute("UPDATE reminders SET status='cancelled' WHERE id=? AND scope=? AND status='active'", (n, scope))
            return cur.rowcount > 0

    def due(self, now: datetime | None = None) -> list[dict]:
        """Fällige Erinnerungen ausliefern: Termin fortschreiben/abschließen und Liste zurückgeben."""
        now_ts = int((now or utcnow()).timestamp())
        out = []
        with self.app.db.tx() as c:
            rows = c.execute("SELECT * FROM reminders WHERE status='active' AND due_ts<=? ORDER BY due_ts LIMIT 20",
                             (now_ts,)).fetchall()
            for r in rows:
                if r["recur"] in RECUR:
                    local = datetime.fromtimestamp(r["due_ts"], BERLIN)
                    nxt = next_due(local, r["recur"])
                    while nxt.timestamp() <= now_ts:  # nach Ausfallzeit nicht mehrfach nachholen
                        nxt = next_due(nxt, r["recur"])
                    c.execute("UPDATE reminders SET due_ts=?, sent_count=sent_count+1 WHERE id=?",
                              (int(nxt.timestamp()), r["id"]))
                else:
                    c.execute("UPDATE reminders SET status='done', sent_count=sent_count+1 WHERE id=?", (r["id"],))
                out.append({"id": f"R{r['id']}", "scope": r["scope"], "text": r["text"],
                            "late_min": (now_ts - r["due_ts"]) // 60})
        return out

    def deliver(self) -> int:
        n = 0
        for r in self.due():
            if r["scope"] != "owner":
                continue
            late = f" (verspätet um {r['late_min']} Min.)" if r["late_min"] >= 10 else ""
            self.app.channels.notify_owner(f"Erinnerung: {r['text']}{late}", push="STAN: Erinnerung",
                                           push_kind="reminders")
            n += 1
        return n


def parse_when(a: dict) -> datetime:
    """Argumente des Werkzeugs -> Zeitpunkt (Europe/Berlin). in_minutes ODER date [+ time]."""
    now = utcnow().astimezone(BERLIN)
    if a.get("in_minutes"):
        return now + timedelta(minutes=int(a["in_minutes"]))
    if not a.get("date"):
        raise ValueError("Zeitpunkt fehlt (date+time oder in_minutes)")
    hh, mm = (a.get("time") or "09:00").split(":")
    return datetime.fromisoformat(a["date"]).replace(hour=int(hh), minute=int(mm), tzinfo=BERLIN)
