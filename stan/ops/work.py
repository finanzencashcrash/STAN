"""Dauerhafte Arbeit: Eine Hintergrundaufgabe darf jederzeit enden und macht danach genau dort weiter, wo sie war.

Das Prinzip stammt aus Systemen wie Temporal und DBOS. Solange eine Aufgabe läuft, wird jeder Schritt festgehalten: was sie das Modell gefragt hat und was es sagte, und welche Aktion
sie ausgeführt hat. Fällt der Strom aus, ist die Platte voll oder das Modell weg, beginnt der nächste Anlauf zwar von vorn, bekommt aber jede Antwort und jede Wirkung, die es schon gibt,
sofort zurück. Nichts wird zweimal gerechnet, nichts passiert zweimal. Speichert die Aufgabe ihren Stand (Ledger.save_payload, finish), zählt ab dort neu; was der unterbrochene
Anlauf danach noch getan hatte, bleibt gemerkt.

Zwei Regeln gehören dazu. Was eine Aufgabe jemandem sagt, geht erst mit dem gespeicherten Stand hinaus, dann aber sicher und genau einmal. Und ein Ausfall, für den die Aufgabe nichts kann,
ist kein Ergebnis: Er hält sie an (Later), statt als „fehlgeschlagen“ in ihrer Arbeit zu landen. Beides gilt an der untersten Stelle, kein Dienst muss daran denken.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from ..util import iso, new_id, sha256_bytes

log = logging.getLogger("stan.work")
SCHEMA = """
CREATE TABLE IF NOT EXISTS werk (task_id TEXT PRIMARY KEY, ab INTEGER NOT NULL DEFAULT 0, abstuerze INTEGER NOT NULL DEFAULT 0, weit INTEGER NOT NULL DEFAULT 0, seit REAL);
CREATE TABLE IF NOT EXISTS antworten (task_id TEXT NOT NULL, schluessel TEXT NOT NULL, nr INTEGER NOT NULL, antwort TEXT NOT NULL, PRIMARY KEY(task_id, schluessel, nr));
CREATE INDEX IF NOT EXISTS executions_task ON executions(task_id);
"""
CLOCK = re.compile(r"(\d{1,2}\.\d{1,2}\.\d{4}|\d{4}-\d\d-\d\d)([ T,]+)\d{1,2}:\d\d(:\d\d)?")  # die Uhr läuft weiter, die Frage ist trotzdem dieselbe
WORK: ContextVar["Work | None"] = ContextVar("stan_arbeit", default=None)
PATIENT: ContextVar[bool] = ContextVar("stan_geduld", default=False)  # ein Gespräch, das bei einem Ausfall wartet und dann von selbst noch einmal anfängt
DUTY: ContextVar[str] = ContextVar("stan_pflicht", default="")


class Later(BaseException):
    """Gerade geht es nicht weiter, und die Arbeit kann nichts dafür. Kein gewöhnlicher Fehler: Er darf unterwegs von niemandem für ein Ergebnis gehalten werden."""

    def __init__(self, why: str, wait_s: int = 60):
        super().__init__(why)
        self.wait_s = wait_s


def gone(exc: Exception, wait_s: int = 60, patience_s: float | None = None) -> None:
    """Ein Ausfall. In einer Hintergrundarbeit wird daraus eine Pause, überall sonst bleibt er ein Fehler, den der Aufrufer meldet.
    patience_s: Dauert er länger, macht auch die Hintergrundarbeit ohne das weiter und sagt es."""
    work = WORK.get()
    if work and (patience_s is None or work.outage_s() < patience_s):
        raise Later(f"{type(exc).__name__}: {exc}" if isinstance(exc, (OSError, sqlite3.Error)) else str(exc), wait_s) from exc


@contextmanager
def own_net():
    """Wer mit einem fehlenden Netz selbst umgeht (Listen machen derweil mit dem Rest weiter), bekommt den Fehler statt der Pause."""
    work = WORK.get()
    before = work.net if work else None
    if work:
        work.net = False
    try:
        yield
    finally:
        if work:
            work.net = before


def same_thing(a: dict, b: dict) -> bool:
    """Dieselbe Sache, nur anders formuliert? Alle kurzen Angaben gleich, lange Texte dürfen abweichen (das Modell schreibt beim zweiten Mal anders)."""
    if not isinstance(a, dict) or not isinstance(b, dict) or a.keys() != b.keys():
        return False
    long = [k for k in a if isinstance(a[k], str) and isinstance(b[k], str) and min(len(a[k]), len(b[k])) > 80]
    return bool(long) and len(long) < len(a) and all(a[k] == b[k] for k in a if k not in long)


def step(app, name: str, do) -> Any:
    """Mehrere Einträge in der Betriebsdatenbank samt Ergebnis als ein Schritt: ganz oder gar nicht, und der nächste Anlauf bekommt das Ergebnis zurück. Nur für Datenbankarbeit,
    nichts Langes und nichts nach außen: Solange er läuft, wartet jeder andere, der schreiben will."""
    if not (work := WORK.get()):
        return do()
    with app.db.tx():
        key = work.key({"schritt": name})
        if had := work.answered(key):
            return had["wert"]
        work.answer(key, {"wert": (value := do())})
    return value


@contextmanager
def duty(app):
    """Was STAN nach der Uhr tut: Der Vermerk „ist gesagt“ und die Meldung selbst gelten zusammen oder gar nicht. Hinaus geht sie danach, auch wenn genau dazwischen der Strom ausfällt, und
    genau einmal. Darin nur Datenbankarbeit, nichts Langes: Solange wartet jeder andere, der schreiben will."""
    if WORK.get() or DUTY.get():  # gehört schon zu etwas Größerem
        yield
        return
    token = DUTY.set(key := new_id("uhr"))
    try:
        with app.db.tx():
            yield
    finally:
        DUTY.reset(token)
    app.journal.follow(key)


def first_time(app, key: str) -> bool:
    """Vermerk innerhalb einer Pflicht. Falsch, wenn er schon da steht: Dann ist das längst gesagt, nur der Vermerk an anderer Stelle (Datei, eigene Datenbank) fehlte noch."""
    return app.db.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (key, iso())).rowcount > 0


class Work:
    """Ein Anlauf einer Hintergrundaufgabe."""

    def __init__(self, app, task_id: str):
        self.app, self.db, self.id = app, app.db, task_id
        row = self.db.one("SELECT * FROM werk WHERE task_id=?", (task_id,))
        self.since, self.down = (row["ab"], row["seit"]) if row else (0, None)
        # was der unterbrochene Anlauf schon ausgeführt hat und dieser noch nicht wieder an der Reihe hatte
        self.before = [dict(r) for r in self.db.query("SELECT rowid AS nr, * FROM executions WHERE task_id=? AND rowid>? AND state!='failed' ORDER BY rowid", (task_id, self.since))]
        self.asked: Counter = Counter()
        self.out: list[tuple[str, dict]] = []
        self.net = True

    # ---------------- Aktionen ----------------
    def run(self, name: str, args: dict, digest: str, run) -> Any:
        """Eine Aktion dieser Aufgabe. Hat sie der unterbrochene Anlauf schon ausgeführt, kommt ihr Ergebnis zurück."""
        mine = [r for r in self.before if r["operation"] == name]
        row = next((r for r in mine if r["args_sha256"] == digest), None) or next((r for r in mine if same_thing(json.loads(r["args_json"] or "null"), args)), None)
        if row:
            self.before.remove(row)
            if done := self.app.executor.outcome(row["execution_id"]):
                return done
            args = json.loads(row["args_json"] or "null") or args
        return run(args)

    # ---------------- Modell ----------------
    def key(self, body: dict) -> str:
        """Kennung einer Frage ans Modell. Dieselbe Frage zum zweiten Mal ist eine neue: Wer noch einmal fragt, will eine andere Antwort."""
        text = CLOCK.sub(r"\1", json.dumps({k: v for k, v in body.items() if k not in ("id_slot", "stream")}, sort_keys=True, ensure_ascii=False, default=str))
        key = sha256_bytes(text.encode())[:24]
        self.asked[key] += 1
        return f"{key}.{self.asked[key]}"

    def answered(self, key: str) -> dict | None:
        k, nr = key.split(".")
        row = self.db.one("SELECT antwort FROM antworten WHERE task_id=? AND schluessel=? AND nr=?", (self.id, k, int(nr)))
        return json.loads(row["antwort"]) if row else None

    def answer(self, key: str, said: dict) -> None:
        k, nr = key.split(".")
        self.db.conn.execute("INSERT OR REPLACE INTO antworten VALUES (?,?,?,?)", (self.id, k, int(nr), json.dumps(said, ensure_ascii=False)))

    # ---------------- Nachrichten, Gespräch, neue Aufgaben ----------------
    def say(self, kind: str, data: dict) -> bool:
        """Geht hinaus, sobald der Stand gespeichert ist (commit). Wer (kind) es zustellt, steht in Journal.handlers."""
        self.out.append((kind, data))
        return True

    def once(self, *what: Any) -> str:
        """Kennung für etwas, das in einer eigenen Datenbank steht: im nächsten Anlauf dieselbe, dort geschieht es dann kein zweites Mal."""
        key = self.key({"einmal": what})
        if not (had := self.answered(key)):
            self.answer(key, had := {"id": new_id("einmal")})
        return had["id"]

    # ---------------- Stand ----------------
    def commit(self, c, over: bool = False) -> None:
        """Der Stand gilt. Gehört in dieselbe Transaktion wie der Stand selbst. over: Die Aufgabe ist damit zu Ende."""
        for kind, data in self.out:
            self.app.journal.report(self.id, kind, data)
        self.out = []
        if over:
            for t in ("antworten", "werk"):
                c.execute(f"DELETE FROM {t} WHERE task_id=?", (self.id,))
            return
        for key, n in self.asked.items():  # verbraucht. Was der vorige Anlauf darüber hinaus schon hatte, kommt noch
            c.execute("DELETE FROM antworten WHERE task_id=? AND schluessel=? AND nr<=?", (self.id, key, n))
            for r in c.execute("SELECT nr FROM antworten WHERE task_id=? AND schluessel=? ORDER BY nr", (self.id, key)).fetchall():
                c.execute("UPDATE antworten SET nr=? WHERE task_id=? AND schluessel=? AND nr=?", (r["nr"] - n, self.id, key, r["nr"]))
        self.asked.clear()
        self.since = min((r["nr"] for r in self.before), default=c.execute("SELECT COALESCE(MAX(rowid), 0) + 1 n FROM executions").fetchone()["n"]) - 1
        self.down = None
        c.execute("INSERT INTO werk(task_id, ab) VALUES (?,?) ON CONFLICT(task_id) DO UPDATE SET ab=excluded.ab, abstuerze=0, weit=0, seit=NULL", (self.id, self.since))

    def outage_s(self) -> float:
        """Wie lange der jetzige Ausfall schon dauert."""
        return time.time() - self.down if self.down else 0.0

    @staticmethod
    def held_up(c, task_id: str) -> None:
        c.execute("INSERT INTO werk(task_id, seit) VALUES (?,?) ON CONFLICT(task_id) DO UPDATE SET seit=COALESCE(seit, excluded.seit)", (task_id, time.time()))

    @staticmethod
    def crashed(c, task_id: str) -> int:
        """Mitten in dieser Aufgabe ist das Programm weggebrochen. Ergebnis: zum wievielten Mal an derselben Stelle. Kam sie weiter als zuvor, zählt es neu."""
        far = c.execute("SELECT (SELECT COUNT(*) FROM antworten WHERE task_id=?) + (SELECT COUNT(*) FROM executions WHERE task_id=?) n", (task_id, task_id)).fetchone()["n"]
        c.execute("INSERT INTO werk(task_id, abstuerze, weit) VALUES (?1, 1, ?2) ON CONFLICT(task_id) DO UPDATE SET abstuerze=CASE WHEN ?2>weit THEN 1 ELSE abstuerze+1 END, weit=MAX(weit, ?2)", (task_id, far))
        return c.execute("SELECT abstuerze n FROM werk WHERE task_id=?", (task_id,)).fetchone()["n"]

    @staticmethod
    def forget(c, task_id: str) -> None:
        """Der Anlauf ist an sich selbst gescheitert: Beim nächsten soll das Modell neu überlegen. Was schon geschehen ist, bleibt geschehen."""
        c.execute("DELETE FROM antworten WHERE task_id=?", (task_id,))


# ---------------- Ausfälle an der untersten Stelle ----------------
DISK = re.compile(r"disk is full|disk I/O error|unable to open database|database is locked|No space left|quota", re.I)


def disk(exc: BaseException, sure: bool = False) -> None:
    """Platte voll oder nicht ansprechbar: Das ist nie die Schuld dessen, was gerade geschrieben wird, und gehört nicht als „hat nicht geklappt“ in eine Antwort."""
    if sure or DISK.search(str(exc)):
        gone(exc, 120)
        if PATIENT.get() and not WORK.get():
            raise Later(f"{type(exc).__name__}: {exc}", 20) from exc
