"""Ganz oder gar nicht: Solange eine Aktion läuft, steht hier, wie es vorher war. Fällt der Strom aus oder geht etwas schief, ist danach alles wie zuvor.

Das Prinzip stammt von Datenbanken (Rückrolljournal), hier gilt es für alles, was STAN auf der Platte anfasst: Zeilen in der Betriebsdatenbank und Dateien. Aufgeschrieben wird,
bevor etwas geändert wird, und zwar dort, wo geschrieben wird. Eine neue Aktion ist damit von selbst sicher, niemand muss an sie denken.

Was außer Haus geschieht (Google), lässt sich nicht zurückrollen. Dafür gibt es fixed(): Was eine Aktion einmal herausgefunden oder festgelegt hat (der alte Stand, die Kennung des neuen
Termins), gilt auch für den zweiten Anlauf. So ist zweimal ausgeführt dasselbe wie einmal.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

from ..util import RUN, iso, keeper, new_id, utcnow

log = logging.getLogger("stan.journal")
BIG = 1024 * 1024  # größere Dateien liegen als Kopie daneben statt in der Datenbank
# Buchführung über die Aktionen selbst, Kennungen fremder Dinge (M…, K…): Das bleibt stehen, auch wenn die Aktion zurückgerollt wird
OUTSIDE = {"executions", "audit_events", "leases", "fencing", "journal", "approvals", "notifications", "ext_refs", "sqlite_sequence", "werk", "antworten"}


BROKEN_OFF, NOTHING = "unterbrochen und zurückgerollt", "hatte nicht gewirkt"  # beides hat nichts hinterlassen und darf noch einmal laufen


class Run:
    """Eine laufende Aktion."""

    def __init__(self, journal: "Journal", exe: str):
        self.journal, self.exe, self.files, self.again = journal, exe, set(), False

    def keep(self, path: Path) -> None:
        self.journal._file(self, path)


def fixed(name: str, find: Callable[[], Any]) -> Any:
    """Einmal herausgefunden, gilt es für diese Aktion auch beim nächsten Anlauf. Vor der Wirkung nach außen aufrufen."""
    run = RUN.get()
    return run.journal._fixed(run.exe, name, find) if run else find()


def outside(do: Callable[[], Any], harmless: bool = False) -> Any:
    """Eine Wirkung, die sich weder zurücknehmen noch nachprüfen lässt (Befehl auf dem PC, Formular, fremdes Programm). Festgehalten wird, dass sie losgeht und was herauskam:
    Unklar bleibt sie nach einem Absturz nur, wenn er mittendrin kam. harmless: Es wird nur gelesen, noch einmal schadet nicht."""
    if RUN.get() is None:
        return do()

    def first():
        if not harmless:
            fixed("unterwegs", lambda: True)
        return do()
    return fixed("erledigt", first)


def after(app, kind: str, data: dict) -> dict:
    """Was nach außen geht und nicht zurückzuholen ist (eine Nachricht), erst wenn die Aktion festgeschrieben ist, und dann genau einmal. Außerhalb einer Aktion sofort."""
    if run := RUN.get():
        run.journal._note(run.exe, "danach", kind, data)
        return {}
    return app.journal.handlers[kind](data, new_id("s")) or {}


def second_try() -> bool:
    """Läuft gerade der zweite Anlauf einer unterbrochenen Aktion? Dann ist „gibt es schon“ oder „ist schon weg“ kein Fehler."""
    run = RUN.get()
    return bool(run and run.again)


class Journal:
    def __init__(self, app):
        self.app, self.db = app, app.db
        self.big = app.layout.db / "journal"
        with self.db.tx() as c:
            c.execute("CREATE TABLE IF NOT EXISTS journal (id INTEGER PRIMARY KEY AUTOINCREMENT, exe TEXT NOT NULL, art TEXT NOT NULL, ort TEXT NOT NULL, nr INTEGER, vorher BLOB, nachher BLOB, at TEXT)")
            c.execute("CREATE INDEX IF NOT EXISTS journal_exe ON journal(exe)")
            c.execute("DELETE FROM journal WHERE art='fest' AND at<?", (iso(utcnow() - timedelta(days=7)),))
        self.db.conn.create_function("journal_an", 0, lambda: run.exe if (run := RUN.get()) else None)
        self.db.conn.create_function("journal_zeile", -1, _pack)
        self.watched: dict[str, str] = {}
        self.handlers: dict[str, Callable[[dict, str], dict | None]] = {}  # after(): Art -> Handlung (Angaben, Kennung). Zweimal mit derselben Kennung ist wie einmal

    def _watch(self) -> None:
        """Jede Tabelle meldet ihre Änderungen selbst, auch eine, die ein Dienst eben erst angelegt oder umgebaut hat."""
        there = {r["name"] for r in self.db.query("SELECT name FROM temp.sqlite_master WHERE type='trigger'")}
        for r in self.db.query("SELECT name, sql FROM main.sqlite_master WHERE type='table'"):
            t, sql = r["name"], r["sql"] or ""
            if t in OUTSIDE or self.watched.get(t) == sql and f"journal_{t}_insert" in there or "VIRTUAL" in sql or "WITHOUT ROWID" in sql:
                continue
            cols = [c["name"] for c in self.db.query(f'PRAGMA main.table_info("{t}")')]
            old, new = (f"journal_zeile('{json.dumps(cols)}', " + ", ".join(f'{side}."{c}"' for c in cols) + ")" for side in ("old", "new"))
            for event, nr, was, now in (("INSERT", "new.rowid", "NULL", new), ("UPDATE", "new.rowid", old, new), ("DELETE", "old.rowid", old, "NULL")):
                # vergebene Kennungen (M…, K…, ENT…) werden nie ein zweites Mal vergeben, also zählt auch ihr Zähler nicht zurück
                but = f" AND {nr.split('.')[0]}.key NOT LIKE 'ref_counter:%'" if t == "meta" else ""
                name = f"journal_{t}_{event.lower()}"
                self.db.conn.execute(f"DROP TRIGGER IF EXISTS temp.{name}")
                self.db.conn.execute(f"CREATE TEMP TRIGGER {name} AFTER {event} ON main.{t} WHEN journal_an() IS NOT NULL{but} BEGIN "
                                     f"INSERT INTO journal(exe, art, ort, nr, vorher, nachher) VALUES (journal_an(), 'zeile', '{t}', {nr}, {was}, {now}); END")
            self.watched[t] = sql

    # ---------------- Mitschreiben ----------------
    @contextmanager
    def running(self, exe: str, after: str | None = None):
        """Ab hier gilt: ganz oder gar nicht. Eine Aktion innerhalb einer anderen gehört zur äußeren: Scheitert sie, geht nur ihr Teil zurück, scheitert die äußere, alles.
        after: Dies ist der zweite Anlauf jener Ausführung."""
        outer = RUN.get()
        run = outer or Run(self, exe)
        if not outer:
            self._watch()
            if after:
                run.again = True
                self.db.conn.execute("UPDATE journal SET exe=? WHERE exe=? AND art='fest'", (exe, after))
        mark = self.db.one("SELECT COALESCE(MAX(id), 0) n FROM journal")["n"]
        seen = set(run.files)
        if outer:
            self._note(run.exe, "darin", exe, None)
        if outer:  # der innere Teil braucht seinen eigenen Ausgangsstand
            run.files = set()
        token = RUN.set(run)
        try:
            yield run
        except Exception:
            RUN.reset(token)
            token = None
            self.back(run.exe, since=mark)
            raise
        finally:
            if token is not None:
                RUN.reset(token)
            run.files |= seen

    def _file(self, run: Run, path: Path) -> None:
        key = str(path)
        if key in run.files:
            return
        run.files.add(key)
        art, kept = "datei", None
        try:
            size = path.stat().st_size if path.is_file() else None
        except OSError:
            size = None
        if size is not None:
            if size > BIG:
                art, kept = "kopie", f"{run.exe}-{new_id('k')}".encode()
                self.big.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, self.big / kept.decode())
                with open(self.big / kept.decode(), "rb") as f:
                    os.fsync(f.fileno())
            else:
                kept = path.read_bytes()
        self.db.conn.execute("INSERT INTO journal(exe, art, ort, nr, vorher) VALUES (?,?,?,?,?)", (run.exe, art, key, None if size is None else path.stat().st_mode & 0o7777, kept))

    def _fixed(self, exe: str, name: str, find) -> Any:
        if row := self.db.one("SELECT vorher FROM journal WHERE exe=? AND art='fest' AND ort=?", (exe, name)):
            return json.loads(row["vorher"])
        value = find()
        self._note(exe, "fest", name, value)
        return value

    def untouched(self, exe: str) -> bool:
        """War die Wirkung nach außen (outside) noch nicht unterwegs oder schon ganz erledigt? Dann darf der nächste Anlauf weitermachen."""
        got = {r["ort"] for r in self.db.query("SELECT ort FROM journal WHERE exe=? AND art='fest'", (exe,))}
        return "unterwegs" not in got or "erledigt" in got

    def _note(self, exe: str, art: str, ort: str, value: Any) -> None:
        self.db.conn.execute("INSERT INTO journal(exe, art, ort, vorher, at) VALUES (?,?,?,?,?)", (exe, art, ort, json.dumps(value, ensure_ascii=False, default=str), iso()))

    def report(self, task_id: str, kind: str, data: dict) -> None:
        """Was eine Hintergrundaufgabe zu sagen hat, zusammen mit ihrem Stand (ops/work.py). Hinaus geht es mit follow."""
        self._note(task_id, "bericht", kind, data)

    def done(self, exe: str) -> None:
        """Die Aktion gilt. Gehört in dieselbe Transaktion wie der Vermerk darüber. Was danach nach außen geht (after), steht noch aus."""
        self.db.conn.execute("DELETE FROM journal WHERE exe=? AND art!='danach'", (exe,))
        self._sweep(exe)

    def follow(self, exe: str | None = None) -> dict:
        """Nach dem Festschreiben: hinaus damit. Ohne exe alles, was nach einem Absturz noch aussteht."""
        out: dict = {}
        for r in self.db.query("SELECT j.* FROM journal j LEFT JOIN executions e ON e.execution_id=j.exe WHERE (j.art='danach' AND e.state='committed' OR j.art='bericht') AND (? IS NULL OR j.exe=?) ORDER BY j.id", (exe, exe)):
            try:
                out.update(self.handlers[r["ort"]](json.loads(r["vorher"]), f"{r['exe']}-{r['id']}") or {})
            except Exception as exc:  # bleibt stehen und wird nachgeholt
                log.warning("%s nach %s steht noch aus: %s", r["ort"], r["exe"], exc)
                continue
            self.db.conn.execute("DELETE FROM journal WHERE id=?", (r["id"],))
        return out

    def _sweep(self, exe: str) -> None:
        for p in self.big.glob(f"{exe}-*") if self.big.exists() else ():
            p.unlink(missing_ok=True)

    # ---------------- Zurückrollen ----------------
    def back(self, exe: str, since: int = 0) -> int:
        """Alles wie vor der Aktion. Bricht auch das ab, geht es beim nächsten Start von vorn: Zweimal zurück ist wie einmal."""
        rows = self.db.query("SELECT * FROM journal WHERE exe=? AND id>? AND art!='fest' ORDER BY id DESC", (exe, since))
        files = [r for r in rows if r["art"] in ("datei", "kopie")]
        for r in files:
            self._restore(r)
        with self.db.tx() as c:
            for r in rows:
                if r["art"] == "zeile":
                    self._row(c, r)
                elif r["art"] == "darin":  # eine Aktion innerhalb dieser galt schon: jetzt nicht mehr
                    c.execute("UPDATE executions SET state='failed', error=? WHERE execution_id=?", (BROKEN_OFF, r["ort"]))
            c.execute("DELETE FROM journal WHERE exe=? AND id>? AND art!='fest'", (exe, since))
        if not since:
            self._sweep(exe)
        if files:
            self._reindex([Path(r["ort"]) for r in files])
        return len(rows)

    def _restore(self, r) -> None:
        p = Path(r["ort"])
        if k := keeper(p):
            k.touch(p)
        try:
            if r["art"] == "kopie":
                shutil.copyfile(self.big / bytes(r["vorher"]).decode(), p.with_name(p.name + ".zurueck"))
            elif r["vorher"] is not None:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.with_name(p.name + ".zurueck").write_bytes(r["vorher"])
            else:
                p.unlink(missing_ok=True)
                return
            os.chmod(p.with_name(p.name + ".zurueck"), r["nr"] or 0o640)
            os.replace(p.with_name(p.name + ".zurueck"), p)
            if k and r["vorher"] is not None and r["art"] != "kopie":
                k.good(p, bytes(r["vorher"]))
        except OSError as exc:
            log.warning("%s nicht zurückgeholt: %s", p, exc)

    def _row(self, c, r) -> None:
        t = r["ort"]
        was, now = (_unpack(r[k]) if r[k] is not None else None for k in ("vorher", "nachher"))
        if was is None:
            c.execute(f'DELETE FROM "{t}" WHERE rowid=?', (r["nr"],))
            c.execute("UPDATE sqlite_sequence SET seq=seq-1 WHERE name=? AND seq=?", (t, r["nr"]))  # die Nummer hat niemand gesehen, sie ist wieder frei
        elif now is None:
            c.execute(f'INSERT OR IGNORE INTO "{t}"(rowid, {", ".join(chr(34) + k + chr(34) for k in was)}) VALUES (?{", ?" * len(was)})', (r["nr"], *was.values()))
        elif diff := [k for k in was if was[k] != now.get(k)]:  # nur, was seither niemand sonst geändert hat
            c.execute(f'UPDATE "{t}" SET ' + ", ".join(f'"{k}"=CASE WHEN "{k}" IS ? THEN ? ELSE "{k}" END' for k in diff) + " WHERE rowid=?", (*(x for k in diff for x in (now[k], was[k])), r["nr"]))

    def _reindex(self, paths: list[Path]) -> None:
        """Suchverzeichnis und Karteikasten richten sich nach den zurückgeholten Dateien."""
        app, root = self.app, self.app.layout.root
        for p in paths:
            try:
                parts = p.relative_to(root).parts
            except ValueError:
                continue
            scope = parts[1] if parts[0] == "shared" and len(parts) > 2 else "owner"
            try:
                if p.parent.name == "manifests" and p.suffix == ".yaml":
                    app.documents.changed(scope)
                    app.search(scope).follow_document(p.stem)
                    app.tables.follow_document(scope, p.stem, app.documents.manifest(scope, p.stem))
                elif p.parent.name == "knowledge" and p.suffix == ".md":
                    app.search(scope).follow_knowledge(p)
            except Exception as exc:  # der Index lässt sich jederzeit neu aufbauen
                log.warning("Index nach dem Zurückrollen nicht angepasst (%s): %s", p.name, exc)


def _pack(cols: str, *values) -> str:
    return json.dumps(dict(zip(json.loads(cols), ({"b64": base64.b64encode(v).decode()} if isinstance(v, bytes) else v for v in values))), ensure_ascii=False)


def _unpack(text: str) -> dict:
    return {k: base64.b64decode(v["b64"]) if isinstance(v, dict) else v for k, v in json.loads(text).items()}
