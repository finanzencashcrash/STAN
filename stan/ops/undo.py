"""Rückgängig: Während eine Aktion läuft, hält STAN fest, wie es vorher war. Damit lässt sich jede Änderung mit einem Satz zurückdrehen.

Mitgeschrieben wird dort, wo wirklich geschrieben wird (Datei, Datenbankzeile, Dokument, Mail-Label, Entwurf, Termin), nicht in jeder Aktion einzeln.
Eine neue Aktion ist damit von selbst umkehrbar. Zurückdrehen ist selbst eine Aktion und wird genauso mitgeschrieben: Auch das lässt sich zurücknehmen.
Hat sich dieselbe Stelle inzwischen noch einmal geändert, bleibt alles, wie es ist, und STAN sagt es. Spätere Änderungen an anderer Stelle bleiben erhalten.
"""

from __future__ import annotations

import base64
import difflib
import json
import logging
import sqlite3
import zlib
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from pathlib import Path

import yaml

from ..paths import safe_write_bytes
from ..util import changing, clip, iso, utcnow
from .journal import second_try
from .trust import ORDERED, OWN, below

STEPS: ContextVar[list | None] = ContextVar("stan_undo", default=None)
MAX_BYTES = 8 * 1024 * 1024
KEEP_DAYS, KEEP = 60, 2000
# Tabellen, deren Zeilen mitgeschrieben werden -> Dienst, der sie anlegt
ROWS = {"reminders": "reminders", "checks": "checks", "applications": "applications", "contracts": "contracts", "bookings": "contracts",
        "courses": "learning", "course_units": "learning", "cards": "learning", "card_reviews": "learning", "lessons": "selfcheck", "meta": "learning"}
SETTINGS = ("lernen:", "kalender:modus")  # aus meta nur echte Einstellungen, keine Zähler und Merker
MOVING = {"next_ts", "last_ts", "last_result", "last_hash", "runs", "fails", "sent_count", "erinnert", "letzte"}  # ändert STAN laufend selbst, das ist kein Widerspruch
CARD = ("title", "aliases", "doc_type", "hidden", "superseded_by", "supersedes")  # was an der Karteikarte eines Dokuments umkehrbar ist

WHAT = {
    "calendar.mode": "Kalender eingestellt", "calendar.create": "Termin eingetragen", "calendar.update": "Termin geändert", "calendar.delete": "Termin gelöscht",
    "mail.draft": "Entwurf geschrieben", "mail.draft_delete": "Entwurf gelöscht", "mail.mark": "Mails markiert", "mail.trash": "Mails in den Papierkorb",
    "mail.trash_senders": "Werbung in den Papierkorb", "mail.import_attachment": "Anhang übernommen",
    "document.create": "Datei erstellt", "document.edit": "Dokument geändert", "document.hide": "Dokument entfernt oder zurückgeholt", "document.ingest": "Dokument aufgenommen",
    "document.set_meta": "Dokument benannt", "document.chart": "Diagramm gezeichnet", "table.edit": "Tabelle geändert", "pc.write": "Datei auf dem PC geschrieben",
    "reminder.create": "Erinnerung gestellt", "reminder.change": "Erinnerung geändert", "reminder.cancel": "Erinnerung gelöscht",
    "fact.add": "Gemerkt", "fact.remove": "Vergessen", "active.add": "Aufgabe notiert", "active.change": "Aufgabe geändert oder abgehakt", "active.replace": "Aufgabenliste ersetzt",
    "project.note": "Projektnotiz", "project.write": "Projekt geschrieben", "contact.upsert": "Kontakt geändert", "event.append": "Ereignis notiert", "event.amend": "Ereignis geändert",
    "decision.create": "Entscheidung notiert", "decision.update": "Entscheidung ergänzt", "record.remove": "Eintrag gestrichen", "identity.set": "Angabe zur Person geändert",
    "ontology.add": "Begriff aufgenommen", "ontology.propose": "Begriff vorgemerkt", "application.write": "Bewerbung geändert", "contract.write": "Vertrag geändert",
    "check.create": "Prüfaufgabe angelegt", "check.update": "Prüfaufgabe geändert", "self.forget_lesson": "Lehre gelöscht",
    "skill.save": "Ablauf gespeichert", "skill.save_guide": "Anleitung gespeichert", "skill.save_program": "Programm gespeichert", "skill.edit": "Skill geändert",
    "skill.edit_step": "Skill-Schritt geändert", "skill.delete": "Skill gelöscht", "learning.course": "Lernkurs geändert", "learning.course_remove": "Lernkurs gelöscht",
    "learning.review": "Karte beantwortet", "learning.remove": "Lernkarten gelöscht", "learning.flag": "Lernkarte markiert", "change.undo": "Zurückgedreht",
}
NEVER = {  # Aktion -> warum es dafür kein Zurück gibt
    **dict.fromkeys(["person.save", "person.access"], "person was=aendern, sperren oder entsperren"), "person.assign": "document.hide im Bereich der Person, das Original ist beim Owner nur ausgeblendet",
    "person.send": "verschickt ist verschickt", "person.auftrag": "läuft sofort an, das Ergebnis ist verschickt",
    "mail.send": "verschickt ist verschickt", "calendar.invite": "die Einladung ist verschickt, ausladen geht", "calendar.answer": "noch einmal anders antworten", "message.send": "verschickt ist verschickt", "browser.send": "abgeschickt ist abgeschickt",
    "pc.shell": "was ein Befehl tut, weiß nur der Befehl", "extension.use": "liegt beim fremden Dienst",
    "extension.connect": "extension.disconnect", "extension.disconnect": "extension.connect", "extension.trust": "derselbe Schalter",
    "approval.withdraw": "noch einmal fragen", "self.restart": "schon geschehen", "self.reindex": "abgeleitet", "self.backup": "nur eine Kopie", "self.tempo": "die alte Einstellung liegt daneben",
    "stop.set": "stop.clear", "stop.clear": "stop.set", "self.update": "die alte Fassung liegt in Git", "learning.make_cards": "entstehen im Hintergrund, learning.remove",
    "web.search": "liest nur", "github.search": "liest nur", "search.rebuild": "abgeleitet", "index.rebuild": "abgeleitet", "briefing.write": "abgeleitet", "backup.run": "nur eine Kopie",
    "knowledge.publish": "abgeleitet, frühere Fassungen bleiben", "knowledge.set_status": "abgeleitet",
}


class Conflict(Exception):
    """Dieselbe Stelle hat sich inzwischen noch einmal geändert."""


# ---------------- Mitschreiben ----------------
@contextmanager
def recording():
    """Schritte sammeln. Eine Aktion innerhalb einer anderen gehört zur äußeren und bekommt hier None."""
    if STEPS.get() is not None:
        yield None
        return
    token = STEPS.set(steps := [])
    try:
        yield steps
    finally:
        STEPS.reset(token)


@contextmanager
def paused():
    """Abgeleitetes (Wissen aus Dokumenten, Verzeichnisse) nicht mitschreiben."""
    token = STEPS.set(None)
    try:
        yield
    finally:
        STEPS.reset(token)


def note(art: str, **step) -> None:
    if (steps := STEPS.get()) is not None:
        steps.append({"art": art, **step})


def file(path: Path) -> None:
    """Vor jedem Schreiben oder Löschen einer Datei aufrufen."""
    if STEPS.get() is None:
        return
    if path.is_file() and path.stat().st_size > MAX_BYTES:
        too_big()
    else:
        note("datei", pfad=str(path), vorher=_bytes(path))


def too_big() -> None:
    """Den alten Stand aufzuheben wäre zu viel: Die ganze Aktion gilt dann als nicht umkehrbar, statt halb zurückgedreht zu werden."""
    note("zu_gross")


def _bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def watch(conn) -> None:
    """Die Datenbank meldet jede geänderte Zeile selbst (Trigger), aber nur, solange gerade mitgeschrieben wird."""
    def row(table, side, key, *values):
        if table != "meta" or str(values[0]).startswith(SETTINGS):
            note("zeile", tabelle=table, seite=side, id=key, werte=values)
    conn.create_function("undo_on", 0, lambda: STEPS.get() is not None)
    conn.create_function("undo_row", -1, row)
    for t in ROWS:
        if not (cols := _columns(conn, t)):  # der Baustein dazu lädt nicht: Dann fehlt nur sein Rückgängig, nicht jede Aktion
            continue
        old, new = (", ".join(f'{side}."{c}"' for c in cols) for side in ("old", "new"))
        for event, sides in (("INSERT", ("new",)), ("UPDATE", ("old", "new")), ("DELETE", ("old",))):
            calls = " ".join(f"SELECT undo_row('{t}', '{s}', {s}.rowid, {old if s == 'old' else new});" for s in sides)
            conn.execute(f"CREATE TEMP TRIGGER IF NOT EXISTS undo_{t}_{event.lower()} AFTER {event} ON main.{t} WHEN undo_on() BEGIN {calls} END")


def _columns(conn, table: str) -> list[str]:
    return [r["name"] for r in conn.execute(f"PRAGMA main.table_info({table})")]


def _gathered(conn, steps: list[dict]) -> list[dict]:
    """Mehrere Schreibzugriffe auf dieselbe Sache zu einem Schritt: der Stand davor und der danach."""
    out: dict = {}
    for s in steps:
        art = s["art"]
        if art == "zeile":
            x = out.setdefault((art, s["tabelle"], s["id"]), {"art": art, "tabelle": s["tabelle"], "id": s["id"], "vorher": None, "nachher": None, "_erst": s["seite"]})
            row = dict(zip(_columns(conn, s["tabelle"]), s["werte"]))
            if s["seite"] == "old":
                if x["_erst"] == "old" and x["vorher"] is None:
                    x["vorher"] = row
                x["nachher"] = None  # folgt ein new, steht dort der neue Stand; sonst ist die Zeile weg
            else:
                x["nachher"] = row
        elif art in ("datei", "dokument", "termin", "entwurf"):
            key = (art, s.get("pfad") or s.get("griff") or s.get("id"))
            if key not in out:
                out[key] = dict(s)
            elif art == "dokument":
                out[key]["nachher"] = s["nachher"]
            elif art != "datei":  # Termine und Entwürfe nacheinander zurück, nicht verschmolzen
                out[*key, len(out)] = dict(s)
        else:
            out[len(out)] = dict(s)
    done = []
    for s in out.values():
        s.pop("_erst", None)
        if s["art"] == "datei":
            s["nachher"] = _bytes(Path(s["pfad"]))
        if s["art"] not in ("datei", "zeile", "dokument") or s["vorher"] != s["nachher"]:
            done.append(s)
    return done


# ---------------- Aufbewahren ----------------
def _pack(steps: list[dict]) -> bytes:
    return zlib.compress(json.dumps(steps, ensure_ascii=False, default=lambda b: {"b64": base64.b64encode(b).decode()}).encode())


def _unpack(data: bytes) -> list[dict]:
    return json.loads(zlib.decompress(data), object_hook=lambda d: base64.b64decode(d["b64"]) if set(d) == {"b64"} else d)


NAMES = ("titel", "title", "text", "betreff", "datei", "pfad", "name", "gelöscht", "entfernt", "zurückgedreht", "label", "mails", "document_id", "id")


def _about(args: dict, data) -> str:
    """Woran der Owner die Änderung wiedererkennt."""
    for src in (data if isinstance(data, dict) else {}, args):
        for k in NAMES:
            if v := src.get(k):
                return clip(", ".join(map(str, v)) if isinstance(v, list) else str(v), 90)
    return ""


class Undo:
    def __init__(self, app):
        self.app, self.db = app, app.db
        for service in dict.fromkeys(ROWS.values()):
            try:
                getattr(app, service)  # legt seine Tabellen an
            except Exception:  # ein kaputter Baustein darf nicht jede Aktion verhindern
                logging.getLogger("stan.undo").exception("%s lädt nicht", service)
        with self.db.tx() as c:
            c.execute("CREATE TABLE IF NOT EXISTS undo (nr INTEGER PRIMARY KEY AUTOINCREMENT, execution_id TEXT NOT NULL, operation TEXT NOT NULL, scope TEXT NOT NULL, "
                      "was TEXT NOT NULL, at TEXT NOT NULL, data BLOB NOT NULL, weg INTEGER NOT NULL DEFAULT 0, zu TEXT NOT NULL DEFAULT '[]')")
            c.execute("DELETE FROM undo WHERE at<? OR nr<=(SELECT MAX(nr) FROM undo)-?", (iso(utcnow() - timedelta(days=KEEP_DAYS)), KEEP))
        watch(self.db.conn)

    def keep(self, execution_id: str, op: str, args: dict, scope: str, data, steps: list[dict]) -> int | None:
        """Nach getaner Arbeit: Lässt sie sich zurückdrehen, bekommt sie eine Nummer."""
        if op in NEVER or any(s["art"] == "zu_gross" for s in steps) or not (steps := _gathered(self.db.conn, steps)):
            return None
        what = f"{WHAT.get(op, op)}: {_about(args, data)}".rstrip(": ")
        with self.db.tx() as c:
            return c.execute("INSERT INTO undo(execution_id, operation, scope, was, at, data, zu) VALUES (?,?,?,?,?,?,?)",
                             (execution_id, op, scope, what, iso(), _pack(steps), json.dumps(args["nr"] if op == "change.undo" else []))).lastrowid

    def last(self, scope: str, n: int = 10) -> list[dict]:
        return [dict(r) for r in self.db.query("SELECT nr, was, at, operation FROM undo WHERE scope=? AND NOT weg ORDER BY nr DESC LIMIT ?", (scope, n))]

    def back(self, scope: str, nrs: list[int]) -> tuple[list[str], str]:
        """Die neueste zuerst: Was darunter liegt, sieht erst danach wieder so aus wie damals. (zurückgedreht, was dann im Weg stand)"""
        from .executor import OperationError
        rows = []
        for nr in sorted(set(nrs), reverse=True):
            r = self.db.one("SELECT * FROM undo WHERE nr=? AND scope=?", (nr, scope))
            if not r or r["weg"]:
                raise OperationError(f"Nummer {nr} ist schon zurückgedreht" if r else f"Eine Änderung mit der Nummer {nr} gibt es nicht. Ohne nr kommt die Liste")
            rows.append((r, _unpack(r["data"])))
        done = []
        for r, steps in rows:
            try:
                for dry in (True, False):  # erst alles prüfen: Eine Änderung geht ganz zurück oder gar nicht
                    seen = set()
                    for s in reversed(steps):
                        if not (dry and (s["art"], s.get("griff")) in seen):  # derselbe Termin zweimal geändert: Vorher zählt nur der letzte Stand
                            BACK[s["art"]](self.app, scope, s, dry)
                        if s.get("griff"):
                            seen.add((s["art"], s["griff"]))
            except Conflict as exc:
                if not done:
                    raise OperationError(f"Nicht zurückgedreht: {exc}") from exc
                return done, f"{r['was']}: {exc}"
            self._settled(r)
            done.append(r["was"])
        return done, ""

    def _settled(self, r) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE undo SET weg=1 WHERE nr=?", (r["nr"],))
            c.executemany("UPDATE undo SET weg=0 WHERE nr=?", [(n,) for n in json.loads(r["zu"])])  # Zurückdrehen zurückgenommen: das Alte gilt wieder


# ---------------- Zurückdrehen, je Art ----------------
def merged(after: str, before: str, now: str) -> str | None:
    """after -> before auf now übertragen, das sich seitdem an anderer Stelle geändert haben darf. None: dieselbe Stelle."""
    base = after.splitlines(True)

    def changes(to: str) -> list[tuple[int, int, list[str]]]:
        lines = to.splitlines(True)
        return [(i1, i2, lines[j1:j2]) for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, base, lines, autojunk=False).get_opcodes() if tag != "equal"]
    ours, theirs = changes(before), changes(now)
    if any(a != b and a[0] < b[1] and b[0] < a[1] for a in ours for b in theirs):
        return None
    out, at = [], 0
    for i1, i2, lines in sorted([*ours, *(b for b in theirs if b not in ours)], key=lambda x: x[:2]):
        out += [*base[at:i1], *lines]
        at = max(at, i2)
    return "".join(out + base[at:])


def _file(app, scope, s, dry):
    p, before, after = Path(s["pfad"]), s["vorher"], s["nachher"]
    now = p.read_bytes() if p.is_file() else None
    want = before
    if now != after:
        want = None
        if None not in (before, after, now):
            try:
                text = merged(after.decode(), before.decode(), now.decode())
                if text is not None and p.suffix in (".yaml", ".yml", ".json"):
                    yaml.safe_load(text)
                want = None if text is None else text.encode()
            except (UnicodeDecodeError, yaml.YAMLError):
                pass
        if want is None:
            raise Conflict(f"{p.name} wurde seitdem {'gelöscht' if now is None else 'an derselben Stelle geändert'}")
    if dry:
        return
    file(p)
    changing(p)
    if want is None:
        p.unlink()
    elif p.is_relative_to(app.layout.root):
        safe_write_bytes(app.layout.root, p.relative_to(app.layout.root), want)
    else:
        app.pc.write(p, want)


def _row(app, scope, s, dry):
    t, before, after = s["tabelle"], s["vorher"], s["nachher"]
    now = app.db.one(f"SELECT * FROM {t} WHERE rowid=?", (s["id"],))
    if before is not None and after is not None:
        diff = {k: v for k, v in before.items() if v != after.get(k)}
        if now is None or any(now[k] != after[k] for k in diff if k not in MOVING):
            raise Conflict("der Eintrag wurde seitdem " + ("gelöscht" if now is None else "noch einmal geändert"))
        sql, vals = f"UPDATE {t} SET " + ", ".join(f'"{k}"=?' for k in diff) + " WHERE rowid=?", (*diff.values(), s["id"])
    elif after is None:
        if now is not None:
            raise Conflict("den Eintrag gibt es inzwischen wieder")
        cols = {"rowid": s["id"], **{k: v for k, v in before.items() if k != "id"}}  # id ist hier überall die Zeilennummer selbst
        sql, vals = f"INSERT INTO {t}(" + ", ".join(f'"{k}"' for k in cols) + f") VALUES ({', '.join('?' * len(cols))})", tuple(cols.values())
    else:
        sql, vals = f"DELETE FROM {t} WHERE rowid=?", (s["id"],)
    if not dry:
        try:
            with app.db.tx() as c:
                c.execute(sql, vals)
        except sqlite3.IntegrityError as exc:
            raise Conflict("so einen Eintrag gibt es inzwischen schon") from exc


def _document(app, scope, s, dry):
    m = app.documents.manifest(scope, s["id"])
    if not m:
        raise Conflict(f"{s['id']} gibt es nicht mehr")
    before, after = s["vorher"], s["nachher"]
    diff = {"hidden": True} if before is None else {k: before[k] for k in CARD if before[k] != after[k]}
    if m.get("superseded_by") != after["superseded_by"]:
        raise Conflict(f"von „{m['title']}“ gibt es inzwischen eine neuere Fassung ({m.get('superseded_by')}), erst die zurückdrehen")
    if before is not None and any((m.get(k) or None) != (after[k] or None) for k in diff):
        raise Conflict(f"„{m['title']}“ wurde seitdem noch einmal geändert")
    if not dry:
        app.documents.adjust(scope, m, diff)


def _mail(app, scope, s, dry):
    if not dry:
        app.google.relabel(s["ids"], s["weg"], s["dazu"])


def _event(app, scope, s, dry):
    if dry:
        if s["vorher"] is not None and s["nachher"] is not None and not second_try() and app.google.event_differs(s["griff"], s["nachher"]):
            raise Conflict("der Termin wurde seitdem noch einmal geändert")
        return
    if s["vorher"] is None:
        app.google.event_delete(s["griff"])
    elif s["nachher"] is None:
        app.google.event_restore(s["griff"], s["vorher"])
    else:
        app.google.event_patch(s["griff"], s["vorher"])


def _draft(app, scope, s, dry):
    if dry:
        return
    if s["vorher"] is None:
        app.google.draft_delete(s["griff"])
    else:
        app.google.draft_restore(s["griff"], s["vorher"], s["info"])


BACK = {"datei": _file, "zeile": _row, "dokument": _document, "mail": _mail, "termin": _event, "entwurf": _draft}


# ---------------- Operation ----------------
def _undo(app, a, scope):
    from ..connectors.google import GoogleError
    from .executor import OperationError, OpResult
    try:
        done, stuck = app.undo.back(scope, a["nr"])
    except (GoogleError, OSError) as exc:
        raise OperationError(f"Nicht zurückgedreht: {exc}") from exc
    return OpResult({"zurückgedreht": done, **({"nicht_zurückgedreht": stuck} if stuck else {})})


def _needs(app, a, scope, role) -> bool:
    """Merkliste, Anleitungen und Angaben zur Person steuern STAN dauerhaft: Dafür gilt dasselbe wie beim Ändern selbst."""
    marks = ",".join("?" * len(a["nr"]))
    lasting = any(r["operation"].split(".")[0] in ("fact", "skill", "identity", "change") for r in app.db.query(f"SELECT operation FROM undo WHERE nr IN ({marks})", tuple(a["nr"])))
    return below(OWN if lasting else ORDERED)(app, a, scope, role)


def _describe(app, a, scope):
    names = {r["nr"]: r["was"] for r in app.undo.last(scope, KEEP)}
    lines = [names.get(n, f"Nummer {n}") for n in a["nr"]]
    return f"Rückgängig machen: {clip('; '.join(lines), 120)}", "\n".join(lines)


def register(ex) -> None:
    from .executor import Operation
    ex.register(Operation("change.undo", {"type": "object", "additionalProperties": False, "required": ["nr"], "properties": {
        "nr": {"type": "array", "minItems": 1, "maxItems": 50, "items": {"type": "integer", "minimum": 1}}}},
        _undo, roles={"owner", "runtime"}, approval=_needs, describe=_describe, external=True, repeatable=True, side_effects=["frühere Änderung zurückdrehen"]))
