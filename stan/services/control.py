"""Controlling: STAN weiß vorher, was eine Arbeit kosten wird, sieht nachher nach, und lernt aus dem Unterschied.

Ein geschlossener Kreis, in dem niemand von Hand etwas eintragen muss:
1. Erwartung (expect): aus den eigenen Messungen derselben Arbeit, mit der Menge gerechnet. Ohne Messung gibt es keine, geraten wird nicht.
2. Soll und Ist (done): Dauerte es deutlich länger, steht dabei, wohin die Zeit ging (warten, lesen, schreiben, Übriges).
3. Vorfälle (incident): Programmfehler, Mängel der Endkontrolle, geheilte Dateien, liegen gebliebene Aufgaben und Ausreißer landen an einer Stelle. Dasselbe zählt als dasselbe.
4. Gegenmaßnahme (act), sobald sich etwas wiederholt: Mängel derselben Art bekommt das Modell an genau dieser Stelle vorher gesagt; einen Programmfehler behebt STAN selbst (repair.py).
5. Nachweis (prove): Eine Maßnahme bleibt nur, wenn es danach nachweislich seltener vorkommt. Sonst kommt sie wieder weg, und der Owner bekommt den Fehlerbericht statt eines Flickens.
"""

from __future__ import annotations

import builtins
import json
import logging
import sys
import threading
import time
from collections import Counter
from math import comb
from pathlib import Path
from statistics import median

from ..flaws import kind_of
from ..util import cell, clip

log = logging.getLogger("stan.control")
SCHEMA = """CREATE TABLE IF NOT EXISTS messung (id INTEGER PRIMARY KEY, ts REAL NOT NULL, art TEXT NOT NULL, menge REAL NOT NULL, sek REAL NOT NULL, soll REAL, teile TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS messung_art ON messung(art, id);
CREATE TABLE IF NOT EXISTS laufzeit (task_id TEXT PRIMARY KEY, sek REAL NOT NULL, teile TEXT NOT NULL, gesagt INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS vorfall (id INTEGER PRIMARY KEY, schluessel TEXT NOT NULL UNIQUE, art TEXT NOT NULL, text TEXT NOT NULL, daten TEXT NOT NULL DEFAULT '{}', n INTEGER NOT NULL DEFAULT 0,
  mal TEXT NOT NULL DEFAULT '[]', stand TEXT NOT NULL DEFAULT 'offen', seit REAL, vorher REAL, nachher REAL);"""
LAST, LEAST, KEPT = 40, 3, 200      # Erwartung aus den letzten 40 Messungen, ab dreien; je Art bleiben 200
AGAIN, DAYS = 3, 7                  # so oft in so vielen Tagen: Das ist kein Zufall mehr
WINDOW, TRIAL, ENOUGH = 20, 12, 60  # Anteil über die letzten 20 Läufe. Über einen Hinweis wird nach 12 weiteren geurteilt, spätestens nach 60
RARE, BETTER, CHANCE = 0.15, 0.5, 0.05  # ab diesem Anteil lohnt ein Hinweis. Er bleibt nur, wenn es danach höchstens halb so oft vorkommt und das kaum Zufall sein kann
PROVEN_D = 14                       # so lange ohne denselben Fehler: Die Reparatur hält
PARTS = ("warten", "lesen", "schreiben", "rest")
CODE = (ArithmeticError, AssertionError, AttributeError, BufferError, ImportError, LookupError, NameError, RuntimeError, SyntaxError, TypeError, ValueError)
OUTSIDE = ("llm/client.py", "services/quality.py", "services/control.py")


def way(schema: dict | None = None) -> str:
    """Wer da gerade das Modell fragt: Datei, Funktion und bei Datensätzen die Felder. Muss niemand angeben, also vergisst es auch keiner."""
    f, root = sys._getframe(1), str(Path(__file__).resolve().parents[1])
    while f:
        name = f.f_code.co_filename
        if name.startswith(root) and not name.endswith(OUTSIDE):
            return f"{name[len(root) + 1:]}:{f.f_code.co_name}" + (f"({','.join(sorted(schema.get('properties') or {}))[:80]})" if schema else "")
        f = f.f_back
    return "außerhalb"


def by_chance(k: int, n: int, p: float) -> float:
    """Wie wahrscheinlich höchstens k von n wären, wenn sich gar nichts geändert hätte."""
    return sum(comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k + 1))


def about(sek: float) -> str:
    """Eine Dauer, wie man sie sagt."""
    m = sek / 60
    if m < 1.5:
        return "etwa eine Minute"
    if m < 90:
        return f"etwa {round(m) if m < 10 else round(m / 5) * 5} Minuten"
    return f"etwa {f'{m / 60:.1f}'.rstrip('0').rstrip('.').replace('.', ',')} Stunden"


def shares(llm, since: float, total: float) -> dict[str, float]:
    """Wohin die Zeit seit since ging."""
    runs = [h for h in getattr(llm, "history", []) if h.get("start", 0) >= since]
    got = {k: sum(h[x] for h in runs) / 1000 for k, x in (("warten", "wait_ms"), ("lesen", "read_ms"), ("schreiben", "write_ms"))}
    return {k: round(v, 1) for k, v in (got | {"rest": max(0.0, total - sum(got.values()))}).items()}


class Control:
    def __init__(self, app):
        self.app, self.db = app, app.db
        self._lock, self._new = threading.Lock(), []
        self._hints: dict[str, list[str]] | None = None
        with self.db.tx() as c:
            for x in SCHEMA.split(";"):
                c.execute(x)

    # ---------------- 1. Erwartung ----------------
    def expect(self, art: str, menge: float = 1) -> tuple[float, float] | None:
        """(erwartete Sekunden, ab wann es auffällig lange ist), None ohne eigene Messungen."""
        rows = self.db.query("SELECT menge, sek FROM messung WHERE art=? ORDER BY id DESC LIMIT ?", (art, LAST))
        if len(rows) < LEAST:
            return None
        each = sorted(r["sek"] / max(r["menge"], 1e-9) for r in rows)
        usual = median(each)
        return usual * menge, max(1.5 * usual, each[min(len(each) - 1, int(0.9 * len(each)))] * 1.1) * menge

    def eta(self, art: str, menge: float = 1) -> str:
        """Für die Auskunft an den Owner. Leer, solange es keine Messung gibt: Dann wird auch nichts versprochen."""
        return about(got[0]) if (got := self.expect(art, menge)) else ""

    # ---------------- 2. Soll und Ist ----------------
    def done(self, art: str, sek: float, menge: float = 1, teile: dict | None = None) -> None:
        teile, plan = teile or {}, self.expect(art, menge)
        if plan and sek > plan[1] and sek - plan[0] > 30:
            usual = {k: median([cell(r["teile"], {}).get(k, 0) / max(r["menge"], 1e-9) for r in self.db.query("SELECT menge, teile FROM messung WHERE art=? ORDER BY id DESC LIMIT ?", (art, LAST))]) * menge for k in PARTS}
            more = max(PARTS, key=lambda k: teile.get(k, 0) - usual[k]) if teile else "rest"
            self.incident(f"dauer:{art}:{more}", "dauer", f"{art} dauerte {about(sek)[5:]} statt {about(plan[0])[5:]}, am meisten mehr beim {more.capitalize()}")
        with self.db.tx() as c:
            c.execute("INSERT INTO messung(ts, art, menge, sek, soll, teile) VALUES (?,?,?,?,?,?)", (time.time(), art, menge, round(sek, 2), plan and round(plan[0], 2), json.dumps(teile)))
            c.execute("DELETE FROM messung WHERE art=? AND id<=(SELECT id FROM messung WHERE art=? ORDER BY id DESC LIMIT 1 OFFSET ?)", (art, art, KEPT))

    def worked(self, task, sek: float, teile: dict) -> None:
        """Ein Anlauf einer Hintergrundaufgabe. Verglichen wird, wenn sie fertig ist."""
        row = self.db.one("SELECT sek, teile FROM laufzeit WHERE task_id=?", (task.task_id,))
        if row:
            sek, teile = sek + row["sek"], {k: round(teile.get(k, 0) + cell(row["teile"], {}).get(k, 0), 1) for k in PARTS}
        now = self.db.one("SELECT status, last_error FROM tasks WHERE task_id=?", (task.task_id,))
        if now and now["status"] not in ("done", "blocked", "cancelled"):
            with self.db.tx() as c:
                c.execute("INSERT INTO laufzeit(task_id, sek, teile) VALUES (?,?,?) ON CONFLICT(task_id) DO UPDATE SET sek=excluded.sek, teile=excluded.teile", (task.task_id, sek, json.dumps(teile)))
            return
        with self.db.tx() as c:
            c.execute("DELETE FROM laufzeit WHERE task_id=?", (task.task_id,))
        if now and now["status"] == "done":
            art, menge = self.sort(task.kind, task.payload, task.scope)
            self.done(art, sek, menge, teile)
        elif now and now["status"] == "blocked":
            self.incident(f"liegen:{task.kind}:{(now['last_error'] or '').split(':')[0][:60]}", "liegen", f"{task.kind} blieb liegen: {clip(now['last_error'] or 'ohne Grund', 200)}")

    def sort(self, kind: str, p: dict, scope: str = "owner") -> tuple[str, float]:
        """(Art, Menge) einer Aufgabe: Eine Liste rechnet sich nach Einträgen, ein Dokument nach Abschnitten, jeder Ablauf ist eine eigene Art."""
        if kind == "work_list":
            return f"Liste mit {p['skill']}" if p.get("skill") else "Liste", len(p.get("items") or [1])
        if kind == "skill_run":
            return f"Ablauf {p.get('name')}", 1
        if did := p.get("document_id"):
            return kind, max(1, len(quiet(lambda: self.app.documents.segments(scope, did)) or []))
        return f"{kind}:{p['was'] if p.get('was') else 'einheit'}" if kind == "course" else kind, 1

    def when(self, kind: str, p: dict, scope: str = "owner") -> dict:
        """Für die Auskunft beim Start: {"dauert": …}, mit dem, was davor noch an der Reihe ist. Leer ohne eigene Messungen: Dann wird auch nichts versprochen."""
        def look() -> dict:
            if not (plan := self.expect(*self.sort(kind, p, scope))):
                return {}
            before = sum(self.left(t) or 0 for t in self.app.ledger.unfinished(None).values() if t.status in ("ready", "running") and t.payload != p)
            return {"dauert": about(plan[0]) + " (aus eigenen Messungen)" + (f", davor läuft noch anderes, fertig in {about(plan[0] + before)}" if before > 60 else "")}
        return quiet(look) or {}

    def left(self, t) -> float | None:
        """Sekunden, die eine laufende Aufgabe noch braucht: eine Liste nach dem eigenen Tempo bisher, alles andere nach der Erwartung."""
        row = self.db.one("SELECT sek FROM laufzeit WHERE task_id=?", (t.task_id,))
        did = sum(e.get("state") in ("erledigt", "zurück") for e in t.payload.get("stand") or []) if t.kind == "work_list" else 0
        if row and did >= 2:
            return row["sek"] / did * (len(t.payload["items"]) - did)
        plan = self.expect(*self.sort(t.kind, t.payload, t.scope))
        return max(0.0, plan[0] - (row["sek"] if row else 0)) if plan else None

    def still(self, t) -> str:
        """Für die Auskunft, wie lange es noch dauert. Leer, wenn es dafür keine Messung gibt."""
        s = quiet(lambda: self.left(t)) if t.status in ("ready", "running", "retry_wait") else None
        return f", noch {about(s)}" if s else ""

    def overdue(self) -> None:
        """Ein Auftrag braucht deutlich länger als sonst: einmal sagen, bevor der Owner nachfragen muss."""
        from .briefing import ORDERED, task_title
        for r in self.db.query("SELECT l.task_id, l.sek, l.teile FROM laufzeit l JOIN tasks t ON t.task_id=l.task_id WHERE l.gesagt=0 AND t.status IN ('ready','running','retry_wait')"):
            task = self.app.ledger.get(r["task_id"])
            if not task or task.kind not in ORDERED or task.scope != "owner" or not (plan := self.expect(*self.sort(task.kind, task.payload))) or r["sek"] <= plan[1] or r["sek"] - plan[0] < 300:
                continue
            from ..ops.work import duty
            with duty(self.app):
                self.db.conn.execute("UPDATE laufzeit SET gesagt=1 WHERE task_id=?", (r["task_id"],))
                self.app.channels.notify_owner(f"{task_title(self.app, task)} dauert länger als sonst: bisher {about(r['sek'])[5:]}, üblich sind {about(plan[0])[5:]}. Ich bin dran, es geht nichts verloren.", remember=False)

    # ---------------- 3. Vorfälle ----------------
    def incident(self, key: str, art: str, text: str, daten: dict | None = None, ts: float | None = None) -> None:
        with self.db.tx() as c:
            row = c.execute("SELECT mal FROM vorfall WHERE schluessel=?", (key,)).fetchone()
            mal = [*(cell(row["mal"], []) if row else []), round(ts or time.time(), 1)][-60:]
            c.execute("INSERT INTO vorfall(schluessel, art, text, daten, n, mal) VALUES (?,?,?,?,1,?) ON CONFLICT(schluessel) DO UPDATE SET text=excluded.text, daten=CASE WHEN stand='offen' THEN excluded.daten ELSE daten END, "
                      "n=n+1, mal=excluded.mal", (key, art, clip(text, 600), json.dumps(daten or {}, ensure_ascii=False), json.dumps(mal)))

    def incidents(self, art: str = "", stand: str = "") -> list[dict]:
        rows = self.db.query("SELECT * FROM vorfall WHERE (?='' OR art=?) AND (?='' OR stand=?) ORDER BY id", (art, art, stand, stand))
        return [{**dict(r), "daten": cell(r["daten"], {}), "mal": cell(r["mal"], [])} for r in rows]

    def mark(self, vid: int, stand: str, daten: dict | None = None, **more) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE vorfall SET stand=?, seit=? WHERE id=?", (stand, time.time(), vid))
            if daten is not None:
                c.execute("UPDATE vorfall SET daten=? WHERE id=?", (json.dumps(daten, ensure_ascii=False), vid))
            for k, v in more.items():
                c.execute(f"UPDATE vorfall SET {k}=? WHERE id=?", (v, vid))
        self._hints = None

    # ---------- aus der Endkontrolle ----------
    def saw(self, where: str, bad: list[str]) -> list[str]:
        """Ein Ergebnis des Modells, wie es ankam. Geschrieben wird gesammelt, das hier läuft bei jedem Aufruf. Zurück kommt bad."""
        with self._lock:
            self._new.append((time.time(), where, sorted({kind_of(x) for x in bad})))
            full = len(self._new) >= 50
        if full:
            quiet(self.flush)
        return bad

    def flush(self) -> None:
        with self._lock:
            new, self._new = self._new, []
        if not new:
            return
        with self.db.tx() as c:
            c.executemany("INSERT INTO messung(ts, art, menge, sek, teile) VALUES (?,?,1,?,?)", [(ts, f"weg:{where}", len(kinds), json.dumps(kinds, ensure_ascii=False)) for ts, where, kinds in new])
            for where in {x[1] for x in new}:
                c.execute("DELETE FROM messung WHERE art=? AND id<=(SELECT id FROM messung WHERE art=? ORDER BY id DESC LIMIT 1 OFFSET ?)", (f"weg:{where}", f"weg:{where}", KEPT))
        for ts, where, kinds in new:
            for k in kinds:
                self.incident(f"mangel:{where}:{k}", "mangel", f"{k} ({where})", {"weg": where, "mangel": k}, ts)

    def rate(self, where: str, kind: str, since: float = 0) -> tuple[float, int]:
        """(Anteil der Läufe mit diesem Mangel, Zahl der Läufe)"""
        rows = self.db.query("SELECT teile FROM messung WHERE art=? AND ts>? ORDER BY id DESC LIMIT ?", (f"weg:{where}", since, KEPT if since else WINDOW))
        return sum(kind in cell(r["teile"], []) for r in rows) / max(1, len(rows)), len(rows)

    def hint(self, *where: str) -> str:
        """Was an dieser Stelle zuletzt wiederholt schiefging. Leer, wenn da nichts ist, und das ist der Normalfall."""
        if self._hints is None:
            hints: dict[str, list[str]] = {}
            for v in self.incidents("mangel"):
                if v["stand"] in ("hinweis", "wirkt"):
                    hints.setdefault(v["daten"].get("weg", ""), []).append(v["daten"].get("mangel", ""))
            self._hints = hints
        bad = list(dict.fromkeys(x for w in where for x in self._hints.get(w, [])))
        return f"[Interner Hinweis] Das ging hier zuletzt mehrmals schief: {'; '.join(bad)}. Diesmal von vornherein vermeiden." if bad else ""

    def told(self, messages: list[dict], where: str) -> list[dict]:
        """Der Hinweis steht beim nächsten Mal gleich dabei. Am Ende, damit der Zwischenspeicher gültig bleibt."""
        if not messages or not isinstance(messages[-1].get("content"), str) or messages[-1].get("role") != "user" or not (more := self.hint(where)):
            return messages
        return [*messages[:-1], {**messages[-1], "content": f"{messages[-1]['content']}\n\n{more}"}]

    # ---------- aus dem Protokoll ----------
    def read_log(self) -> None:
        """Programmfehler, die irgendwo abgefangen wurden. Abgefangen heißt nicht behoben."""
        from .update import stand
        now, row = str(quiet(stand)), self.db.one("SELECT value FROM meta WHERE key='controlling:fassung'")
        if not row or row["value"] != now:  # neues Programm: Was am alten nicht zu beheben war, fängt von vorn an
            with self.db.tx() as c:
                c.execute("DELETE FROM vorfall WHERE art='programm' AND stand IN ('offen', 'ratlos') AND ?", (bool(row),))
                c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('controlling:fassung', ?)", (now,))
        row = self.db.one("SELECT value FROM meta WHERE key='controlling:gelesen'")
        seen = top = int(row["value"]) if row else 0
        for x in self.app.selfcheck.history():
            nr = x.get("nr", 0)
            if nr <= seen or not x.get("stelle") or not x["wo"].startswith("stan"):
                continue
            top = max(top, nr)
            name = x["fehler"].split(":")[0]
            if not (isinstance(kind := getattr(builtins, name, None), type) and issubclass(kind, CODE)):  # Netz, Platte, Modell: kein Fehler im Programm
                continue
            own = [s for s in x["stelle"] if s.startswith("stan/")] or x["stelle"]
            where = f"{own[-1].split(':')[0]}:{own[-1].split(' ')[-1]}"
            self.incident(f"programm:{name}:{where}", "programm", f"{x['fehler']} in {where}", {"fehler": x["fehler"], "stelle": own[-6:]}, nr / 1e9)
        if top > seen:
            with self.db.tx() as c:
                c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('controlling:gelesen', ?)", (str(top),))

    def on_it(self, what: str) -> bool:
        """Kümmert sich STAN schon selbst um diesen Programmfehler (TypeError in stan/x.py:12 name)? Dann braucht der Owner davon nichts zu hören."""
        from . import repair
        name, _, spot = what.partition(" in ")
        v = self.db.one("SELECT stand FROM vorfall WHERE schluessel=?", (f"programm:{name}:{spot.split(':')[0]}:{spot.split(' ')[-1]}",))
        return bool(v and repair.possible(self.app))  # ratlos meldet helpless

    def helpless(self) -> list[tuple[str, str]]:
        """(Kennung, Satz für den Owner): Fehler, die wiederkommen und an denen die eigene Reparatur gescheitert ist."""
        return [(f"ratlos:{v['id']}", f"Derselbe Programmfehler kommt immer wieder ({v['text']}, {v['n']}-mal). Selbst beheben konnte ich ihn nicht: {v['daten'].get('versuch', '')}.")
                for v in self.incidents("programm", "ratlos") if v["mal"] and v["mal"][-1] > time.time() - DAYS * 86400]

    # ---------------- 4. Gegenmaßnahme ----------------
    def act(self) -> None:
        from . import repair
        for v in self.incidents(stand="offen"):
            if sum(t > time.time() - DAYS * 86400 for t in v["mal"]) < AGAIN:
                continue
            if v["art"] == "mangel":
                share, n = self.rate(v["daten"]["weg"], v["daten"]["mangel"])
                if share >= RARE and n >= AGAIN:
                    self.mark(v["id"], "hinweis", vorher=share)
                    log.info("Wiederholt sich: %s, ab jetzt vorher gesagt", v["schluessel"])
            elif v["art"] == "programm" and repair.possible(self.app):
                self.app.ledger.add("repair", {"vorfall": v["id"]}, priority=7, max_attempts=2, dedupe_key=f"repair:{v['id']}:{len(v['mal'])}")
                self.mark(v["id"], "in arbeit")

    # ---------------- 5. Nachweis ----------------
    def prove(self) -> None:
        from . import repair
        for v in self.incidents(stand="hinweis"):
            share, n = self.rate(v["daten"]["weg"], v["daten"]["mangel"], v["seit"])
            helps = share <= BETTER * v["vorher"] and by_chance(round(share * n), n, v["vorher"]) <= CHANCE
            if n >= TRIAL and (helps or share >= v["vorher"] or n >= ENOUGH):
                self.mark(v["id"], "wirkt" if helps else "wirkungslos", nachher=share)
                log.info("Hinweis %s: vorher %.0f %%, nachher %.0f %%, %s", v["schluessel"], 100 * v["vorher"], 100 * share, "bleibt" if helps else "kommt wieder weg")
        for v in self.incidents(stand="wirkt"):  # gilt nicht für immer
            share, n = self.rate(v["daten"]["weg"], v["daten"]["mangel"])
            if n >= WINDOW and share > BETTER * v["vorher"] and share >= RARE:
                self.mark(v["id"], "wirkungslos", nachher=share)
        for v in self.incidents("programm"):
            d = v["daten"]
            if v["stand"] in ("repariert", "hält") and not d.get("einbauen"):
                if not repair.running(d):
                    if time.time() - v["seit"] > 86400:  # das Einbauen hat nicht geklappt
                        self.mark(v["id"], v["stand"], {**d, "einbauen": True})
                    continue
                if any(t > v["seit"] + 900 for t in v["mal"]):  # seit einer Viertelstunde eingebaut, und der Fehler ist wieder da
                    repair.undo(self.app, v)
                    continue
            if v["stand"] == "in arbeit" and not any(t.kind == "repair" and t.payload.get("vorfall") == v["id"] for t in self.app.ledger.unfinished().values()):
                self.mark(v["id"], "ratlos", {**d, "versuch": "Die Reparatur selbst ist gescheitert"})
            elif v["stand"] == "repariert" and time.time() - v["seit"] > PROVEN_D * 86400:
                self.mark(v["id"], "hält", nachher=0)
        repair.install(self.app)
        with self.db.tx() as c:  # was sich seit einem Vierteljahr nicht wiederholt hat, ist erledigt
            c.execute("DELETE FROM vorfall WHERE stand IN ('offen', 'wirkungslos', 'ratlos') AND CAST(json_extract(mal, '$[#-1]') AS REAL) < ?", (time.time() - 90 * 86400,))

    def tick(self) -> None:
        """Alle paar Minuten aus dem Uhr-Faden, ohne Modell."""
        from .mailwatch import due
        if due(self.app, "controlling", 5):
            for part in (self.flush, self.read_log, self.act, self.prove, self.overdue):
                quiet(part)

    # ---------------- Auskunft ----------------
    def overview(self) -> dict:
        out = {}
        for r in self.db.query("SELECT art, COUNT(*) n FROM messung WHERE art NOT LIKE 'weg:%' GROUP BY art ORDER BY n DESC LIMIT 12"):
            last = self.db.one("SELECT sek, soll FROM messung WHERE art=? ORDER BY id DESC LIMIT 1", (r["art"],))
            out[r["art"]] = f"{r['n']}-mal gemessen, üblich {self.eta(r['art']) or 'noch offen'}, zuletzt {last['sek']:.0f} s" + (f" (erwartet {last['soll']:.0f} s)" if last["soll"] else "")
        seen = Counter()
        found = []
        for v in sorted(self.incidents(), key=lambda v: -(v["mal"] or [0])[-1]):
            if (seen.update([v["art"]]) or seen[v["art"]]) <= 6:
                found.append({"was": v["text"], "wie_oft": v["n"], "stand": v["stand"], **({"vorher": f"{100 * v['vorher']:.0f} %", "nachher": f"{100 * v['nachher']:.0f} %"} if v["vorher"] and v["nachher"] is not None else {}),
                              **({"ursache": v["daten"]["ursache"]} if v["daten"].get("ursache") else {})})
        return {"dauer": out or "noch keine Messungen", "vorfälle": found or "keine"}


def quiet(fn):
    """Buch führen darf nie die Arbeit aufhalten, über die Buch geführt wird."""
    try:
        return fn()
    except Exception as exc:
        log.warning("Controlling: %s", exc, exc_info=exc)
        return None
