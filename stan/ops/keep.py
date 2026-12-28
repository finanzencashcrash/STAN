"""Das Netz darunter: Beschädigte Dateien heilen sich selbst.

STAN selbst macht keine Datei kaputt: Er schreibt ganz oder gar nicht (doors.py), und was er liest, liest er so, dass ein kaputtes Stück nur sich selbst wegnimmt (util._own). Trotzdem kann eine
Datei leiden, durch eine alternde Platte, ein fremdes Programm oder einen Tippfehler von Hand. Deshalb liegt von allem, was sich nicht neu erzeugen lässt, die letzte gute Fassung daneben: bei
Dateien der Stand jedes Schreibens, bei Datenbanken eine geprüfte Kopie, die höchstens eine Viertelstunde alt ist, und was in der beschädigten noch lesbar ist, kommt dazu.
Geheilt wird, sobald jemand die Datei lesen will, vor jedem Start und alle paar Minuten. Die beschädigte Fassung bleibt liegen.

Jede Heilung ist ein Vorfall (services/control.py): Hat STAN die Datei selbst so geschrieben, ist das ein Fehler im Programm und kein Fall fürs Netz.
"""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import signal
import sqlite3
import threading
import time
import zlib
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

import yaml

from ..sqlite import Connection
from ..util import BERLIN, KEEPERS, file_mark, load_yaml, sha256_bytes

log = logging.getLogger("stan.keep")
MAX = 8 * 1024 * 1024  # größere Dateien sind Originale (Filme, Bücher), die liegen in der Datensicherung
TEXT = (".yaml", ".yml", ".json", ".md", ".env", ".css", ".txt", ".pass")
EVERY_S, SNAP_S, SNAP_BYTES = 300, 900, 20 * 1024 * 1024  # Dateien alle 5 Minuten; Datenbanken alle 15 Minuten, sehr große entsprechend seltener
AWAY, AWAY_BYTES = 200, 1_000_000_000  # so viele beschädigte Fassungen bleiben zum Nachsehen liegen, höchstens
FIRST = 200_000  # größere Dateien nimmt er beim ersten Mal nebenbei auf, nicht vor dem Start
FRESH_S = 5  # so junge Änderungen von fremder Hand sind vielleicht noch nicht fertig geschrieben
# Lässt sich neu erzeugen, ist nur Durchgang oder wird nur fortgeschrieben
NOT = ("db", "tmp", "backup", "audit", "staging", "gateway", "documents/incoming", "documents/quarantine", "documents/snapshots")
SETTINGS = ("secrets.env", "google_client.json", "google_token.json", "llama.env", "borg.pass", "erweiterungen.json")
SCHEMA = """CREATE TABLE IF NOT EXISTS gut (ort TEXT PRIMARY KEY, sha TEXT NOT NULL, daten BLOB, stand TEXT, offen INTEGER NOT NULL DEFAULT 0, rechte INTEGER, at REAL NOT NULL, geholt INTEGER NOT NULL DEFAULT 0, selbst INTEGER NOT NULL DEFAULT 0, davor BLOB);
CREATE TABLE IF NOT EXISTS gelitten (id INTEGER PRIMARY KEY AUTOINCREMENT, ort TEXT NOT NULL, sha TEXT NOT NULL, text TEXT NOT NULL, gesagt INTEGER NOT NULL DEFAULT 0, UNIQUE(ort, sha));"""


def when(ts: float) -> str:
    return f"{datetime.fromtimestamp(ts, BERLIN):%d.%m. um %H:%M}"


# ---------------- Ist eine Datei in Ordnung? ----------------
def tree(name: str, data: bytes) -> Any:
    """Der Inhalt einer YAML- oder JSON-Datei, bei Markdown die Angaben im Kopf. Wirft, wenn sie nicht lesbar ist."""
    text = data.decode("utf-8")
    if "\x00" in text:
        raise ValueError("Nullzeichen")
    if name.endswith(".json"):
        return json.loads(text)
    if name.endswith((".yaml", ".yml")):
        return load_yaml(text)
    if name.endswith(".md") and text.startswith("---\n") and (end := text.find("\n---\n", 4)) != -1:
        return load_yaml(text[4:end])
    return None


def wrong(name: str, data: bytes, old: bytes | None, own: bool = False) -> str:
    """Was mit einer Datei nicht stimmt, leer = in Ordnung. old: die letzte gute Fassung. own: STAN hat sie gerade selbst geändert. Ob der Inhalt die richtige Form hat, weiß nur, wer ihn liest (broke)."""
    if not data.strip():
        return "leer" if old and old.strip() and not own else ""
    if name.endswith(TEXT):
        try:
            tree(name, data)
        except (ValueError, yaml.YAMLError, RecursionError):
            return "nicht mehr lesbar"
        cut = old and not own and len(data) < len(old) and old.startswith(data) and not data.endswith(b"\n") and old.endswith(b"\n")
        return "abgeschnitten" if cut else ""
    if old and not own and not data.startswith(old):  # Originale und Bilder ändert niemand nachträglich
        return "verändert"
    return ""


# ---------------- Dateien ----------------
class Keeper:
    """Hält von jeder Datei eines Ordners die letzte gute Fassung bereit."""

    def __init__(self, base: Path, store: Path, files: Callable[[], Iterator[Path]], mode: int = 0o640, needed: tuple[str, ...] | None = None):
        """needed: Nur diese kommen zurück, wenn sie verschwinden (None = alle)."""
        self.base, self.store, self.files, self.mode, self.needed = Path(base), Path(store), files, mode, needed
        self.lock, self.fresh = threading.RLock(), False
        self.check: Callable[[str, bytes], str] = lambda rel, data: ""
        self.store.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.conn = self._open()
        KEEPERS[f"{self.base}{os.sep}"] = self

    def _open(self) -> Connection:
        path = self.store / "dateien.sqlite"
        for fresh in (False, True):
            conn = None
            try:
                self.fresh |= not path.exists()
                conn = Connection(path, sync="NORMAL")
                conn.executescript(SCHEMA)
                if not fresh and conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("beschädigt")
                os.chmod(path, 0o600)
                return conn
            except sqlite3.OperationalError:
                raise
            except sqlite3.DatabaseError:  # das Sicherheitsnetz selbst: neu knüpfen, die Dateien sind ja da
                if conn:
                    conn.close()
                for end in ("", "-wal", "-shm"):
                    Path(f"{path}{end}").unlink(missing_ok=True)
        raise sqlite3.DatabaseError(f"{path} lässt sich nicht anlegen")

    def close(self) -> None:
        if KEEPERS.get(key := f"{self.base}{os.sep}") is self:
            del KEEPERS[key]
        self.conn.close()

    # ---------- Mitschreiben ----------
    def _rel(self, path: Path) -> str | None:
        try:
            return Path(path).relative_to(self.base).as_posix()
        except ValueError:
            return None

    def touch(self, path: Path) -> None:
        """STAN ändert oder löscht diese Datei gleich selbst: Fehlt sie danach, ist das richtig so."""
        if (rel := self._rel(path)) and self._row(rel):
            self._quiet(lambda: self.conn.execute("UPDATE gut SET offen=1 WHERE ort=? AND offen=0", (rel,)))

    def good(self, path: Path, data: bytes) -> None:
        """STAN hat diese Datei gerade geschrieben: Das ist jetzt die gute Fassung."""
        if (rel := self._rel(path)) and self._mine(rel):
            if not self.check(rel, data):
                self._quiet(lambda: self._put(rel, path, data, own=True))

    def _mine(self, rel: str) -> bool:
        return True

    @staticmethod
    def _quiet(do: Callable[[], Any]) -> None:
        """Die Sicherheitskopie darf nie verhindern, dass STAN arbeitet."""
        try:
            do()
        except (sqlite3.Error, OSError) as exc:
            log.warning("Sicherheitskopie: %s", exc)

    def _row(self, rel: str) -> sqlite3.Row | None:
        try:
            return self.conn.execute("SELECT * FROM gut WHERE ort=?", (rel,)).fetchone()
        except sqlite3.Error as exc:
            log.warning("Sicherheitskopie: %s", exc)
            return None

    def _put(self, rel: str, path: Path, data: bytes, back: bool = False, own: bool = False) -> None:
        st = os.stat(path)
        self.conn.execute("INSERT INTO gut(ort, sha, daten, stand, offen, rechte, at, geholt, selbst) VALUES (?,?,?,?,0,?,?,?,?) ON CONFLICT(ort) DO UPDATE SET davor=CASE WHEN sha=excluded.sha OR excluded.geholt THEN davor ELSE daten END, sha=excluded.sha, daten=excluded.daten, "
                          "stand=excluded.stand, offen=0, rechte=excluded.rechte, at=excluded.at, geholt=excluded.geholt, selbst=excluded.selbst",
                          (rel, sha256_bytes(data), zlib.compress(data, 1) if len(data) <= MAX else None, str(file_mark(st)), st.st_mode & 0o777, time.time(), int(back), int(own)))

    def last(self, path: Path) -> bytes | None:
        """Die letzte gute Fassung."""
        r = self._row(rel) if (rel := self._rel(path)) else None
        return zlib.decompress(r["daten"]) if r and r["daten"] is not None else None

    # ---------- Nachsehen ----------
    def sweep(self, start: bool = False) -> list[str]:
        """Alle Dateien durchgehen. Unveränderte kosten nur einen Blick auf Größe und Uhrzeit. Zurück kommt, was geheilt wurde. start: gleich geht es los, große neue Dateien später aufnehmen."""
        healed, seen = [], set()
        with self.lock:
            rows = {r["ort"]: r for r in self.conn.execute("SELECT ort, sha, stand, offen, geholt FROM gut")}
            for p in self.files():
                seen.add(rel := self._rel(p))
                try:
                    st = os.stat(p)
                    if (r := rows.get(rel)) and r["stand"] == str(file_mark(st)) and not r["offen"]:
                        continue
                    if start and not r and st.st_size > FIRST or not start and time.time() - st.st_mtime < FRESH_S and not (r and r["offen"]):
                        continue
                    if self.look(p):
                        healed.append(rel)
                except FileNotFoundError:
                    seen.discard(rel)
                except OSError as exc:
                    log.warning("%s: %s", rel, exc)
                    if self.broke(p, "nicht lesbar"):
                        healed.append(rel)
            for rel, r in rows.items():
                if rel in seen or (self.base / rel).exists():
                    continue
                if r["offen"] or r["geholt"] or not self._mine(rel) or self.needed is not None and rel not in self.needed:  # selbst gelöscht, oder jemand will sie wirklich nicht: dann ist es gut
                    self.conn.execute("DELETE FROM gut WHERE ort=?", (rel,))
                elif self._back(rel, "verschwunden", None):
                    healed.append(rel)
        return healed

    def look(self, path: Path) -> bool:
        """Eine Datei prüfen. True, wenn sie beschädigt war und geheilt wurde."""
        if not (rel := self._rel(path)) or not self._mine(rel):
            return False
        with self.lock:
            r = self._row(rel)
            if os.stat(path).st_size > MAX and not (r and r["daten"] is not None):
                return False
            data = Path(path).read_bytes()
            if r and r["sha"] == sha256_bytes(data):
                self.conn.execute("UPDATE gut SET stand=?, offen=0 WHERE ort=?", (str(file_mark(os.stat(path))), rel))
                return False
            old = self.last(path)
            if why := wrong(rel, data, old, own=bool(r and r["offen"])):
                return self._back(rel, why, data)
            if why := self.check(rel, data):  # lesbar, aber so kann es nicht gelten: bleibt liegen, wie es ist, wird nur nicht zur guten Fassung
                self.note(rel, sha256_bytes(data), f"{rel}: {why}. Dafür gilt weiter, was vorher dort stand, alles andere darin gilt.")
                return False
            self._put(rel, path, data)
            return False

    def broke(self, path: Path, why: str) -> bool:
        """Wer die Datei lesen wollte, kommt damit nicht zurecht. True: Es lohnt sich, sie noch einmal zu lesen."""
        if not (rel := self._rel(path)) or not self._mine(rel):
            return False
        try:
            with self.lock:
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    if exc.errno not in (errno.EIO, errno.EACCES):
                        raise
                    return self._back(rel, "die Platte gibt sie nicht mehr her" if exc.errno == errno.EIO else "nicht mehr zugänglich", None)
                if time.time() - os.stat(path).st_mtime < FRESH_S:  # schreibt gerade jemand von Hand daran?
                    time.sleep(0.3)
                    if path.read_bytes() != data:
                        return True
                r = self._row(rel)
                if r and r["daten"] is not None and r["sha"] != sha256_bytes(data):
                    return self._back(rel, why, data)
                if r and r["davor"] is not None and not r["geholt"]:  # lesbar war sie, nur nicht brauchbar: Das merkt erst, wer damit arbeitet. Dann gilt die Fassung davor
                    self.conn.execute("UPDATE gut SET daten=davor, sha='', davor=NULL WHERE ort=?", (rel,))
                    return self._back(rel, why + (" (so habe ich sie selbst geschrieben, das ist ein Fehler in mir)" if r["selbst"] else ""), data)
                kept = self._aside(rel, data) if not self._noted(rel, sha256_bytes(data)) else None
                if kept:
                    self.note(rel, sha256_bytes(data), f"{rel}: {why}. " + ("So habe ich sie selbst geschrieben, das ist ein Fehler in mir." if r and not r["geholt"] and r["selbst"] else "Eine frühere gute Fassung gab es noch nicht.")
                              + f" Ich arbeite ohne den unlesbaren Teil weiter, die Datei liegt in {kept}.")
                return False
        except (OSError, sqlite3.Error) as exc:
            log.warning("%s nicht geheilt: %s", rel, exc)
            return False

    def _noted(self, rel: str, sha: str) -> bool:
        return bool(self.conn.execute("SELECT 1 FROM gelitten WHERE ort=? AND sha=?", (rel, sha)).fetchone())

    def _aside(self, rel: str, data: bytes) -> Path:
        """Die beschädigte Fassung bleibt zum Nachsehen liegen."""
        away = self.store / "beschädigt"
        away.mkdir(exist_ok=True, mode=0o700)
        to = away / f"{datetime.now(BERLIN):%Y-%m-%d_%H-%M-%S}_{rel.replace('/', '_')}"
        fd = os.open(to, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        there, total = sorted(away.iterdir(), reverse=True), 0
        for n, p in enumerate(there):
            total += p.stat().st_size
            if n >= AWAY or n >= 6 and total > AWAY_BYTES:
                p.unlink()
        return to

    def _back(self, rel: str, why: str, data: bytes | None) -> bool:
        path, r = self.base / rel, self._row(rel)
        old = self.last(path)
        if old is None and data is not None and rel.endswith((".yaml", ".yml", ".json")):  # nichts zum Zurückholen: liegen lassen, der Leser kommt ohne sie aus
            if not self._noted(rel, sha := sha256_bytes(data)):
                self.note(rel, sha, f"{rel}: {why}. Eine frühere gute Fassung gab es noch nicht. Ich arbeite ohne sie weiter, sie liegt auch in {self._aside(rel, data)}.")
            return False
        if data is None and old is None:
            self.conn.execute("DELETE FROM gut WHERE ort=?", (rel,))
            return False
        kept = self._aside(rel, data) if data else None
        rest = old if old is not None else self._readable(rel, data or b"")
        if rest is None:
            path.unlink()
            self.conn.execute("DELETE FROM gut WHERE ort=?", (rel,))
        else:
            self._write(path, rest, r["rechte"] if r and r["rechte"] else self.mode)
            self._put(rel, path, rest, back=True)
        got = f"Die letzte gute Fassung ({when(r['at'])}) ist wieder da." if old is not None else "Eine frühere Fassung gab es noch nicht." + (" Der lesbare Teil ist noch da." if rest else " Ich arbeite ohne sie weiter.")
        self.note(rel, sha256_bytes(data or b"weg"), f"{rel}: {why}. {got}" + (f" Die beschädigte liegt in {kept}." if kept else ""))
        log.warning("%s war %s, geheilt: %s", rel, why, old is not None)
        return True

    @staticmethod
    def _readable(rel: str, data: bytes) -> bytes | None:
        """Ohne gute Fassung: Von einem Text bleibt, was noch lesbar ist."""
        if not rel.endswith((".md", ".txt", ".env")):
            return None
        lines = [x for x in data.decode("utf-8", errors="replace").splitlines() if x.isprintable() and "\ufffd" not in x]
        return ("\n".join(lines) + "\n").encode() if any(x.strip(" -") for x in lines) else None

    @staticmethod
    def _write(path: Path, data: bytes, mode: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.heil.tmp")
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)

    # ---------- Sagen ----------
    def note(self, rel: str, sha: str, text: str) -> None:
        self._quiet(lambda: self.conn.execute("INSERT OR IGNORE INTO gelitten(ort, sha, text) VALUES (?,?,?)", (rel, sha, text)))

    def notes(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT id, ort, sha, text FROM gelitten WHERE gesagt=0 ORDER BY id").fetchall()

    def told(self, ids: list[int]) -> None:
        self.conn.executemany("UPDATE gelitten SET gesagt=1 WHERE id=?", [(i,) for i in ids])
        self.conn.execute("DELETE FROM gelitten WHERE id<=(SELECT MAX(id) FROM gelitten)-500")


# ---------------- Datenbanken ----------------
def sound(path: Path) -> bool:
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as c:
            return c.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
    except sqlite3.DatabaseError as exc:
        return "locked" in str(exc)


def _rows(conn: sqlite3.Connection, table: str) -> tuple[list[str], list[tuple], bool]:
    """Alle noch lesbaren Zeilen einer beschädigten Tabelle: vorwärts bis zur kaputten Stelle, dahinter weiter."""
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
    names = ", ".join(f'"{c}"' for c in cols)
    out, at, whole = {}, -(2 ** 62), True
    top = None
    try:
        top = conn.execute(f'SELECT max(rowid) FROM "{table}"').fetchone()[0]
    except sqlite3.DatabaseError:
        whole = False
    step = 1
    while True:
        n = len(out)
        try:
            for r in conn.execute(f'SELECT rowid, {names} FROM "{table}" WHERE rowid>? ORDER BY rowid', (at,)):
                out[r[0]], at, step = tuple(r[1:]), r[0], 1
            break
        except (sqlite3.DatabaseError, OverflowError):
            whole = False
            at = at + step if at > -(2 ** 61) else 0
            step = step * 2 if len(out) == n else 1
            if step > 2 ** 40 or top is not None and at >= top:
                break
    return cols, [(k, *v) for k, v in out.items()], whole


def salvage(bad: Path, copy: Path | None, out: Path) -> int:
    """Aus der letzten guten Kopie und allem, was in der beschädigten noch lesbar ist, wieder eine ganze Datenbank machen. Zurück kommt, wie viele Zeilen neuer sind als die Kopie."""
    out.unlink(missing_ok=True)
    if copy:
        with closing(sqlite3.connect(copy)) as a, closing(sqlite3.connect(out)) as b:
            a.backup(b)
    more = 0
    with closing(sqlite3.connect(out, isolation_level=None)) as new, closing(sqlite3.connect(f"file:{bad}?mode=ro", uri=True)) as old:
        old.text_factory = lambda b: b.decode("utf-8", errors="replace")
        for name, _ in (("fold", 1), ("journal_an", 0), ("journal_zeile", -1)):
            new.create_function(name, -1, lambda *a: a[0] if a else None)
        try:
            shape = old.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall()
        except sqlite3.DatabaseError:
            return 0
        virtual = [n for t, n, s in shape if s.upper().startswith("CREATE VIRTUAL")]
        have = {r[0] for r in new.execute("SELECT name FROM sqlite_master")}
        plain = [(n, s) for t, n, s in shape if t == "table" and n not in virtual and not n.startswith("sqlite_") and not any(n.startswith(f"{v}_") for v in virtual)]
        new.execute("BEGIN")
        for name, sql in plain:
            try:
                if name not in have:
                    new.execute(sql)
                cols, rows, whole = _rows(old, name)
                now = {r[1] for r in new.execute(f'PRAGMA table_info("{name}")')}
                if not cols or not set(cols) <= now:
                    continue
                names = ", ".join(["rowid", *(f'"{c}"' for c in cols)])
                before = {tuple(r) for r in new.execute(f'SELECT {names} FROM "{name}"')}
                fresh = [r for r in rows if r not in before]
                if whole:  # vollständig gelesen: Dann gilt genau dieser Stand, auch was gelöscht wurde
                    gone = {r[0] for r in before} - {r[0] for r in rows}
                    new.executemany(f'DELETE FROM "{name}" WHERE rowid=?', [(i,) for i in gone])
                new.executemany(f'INSERT OR REPLACE INTO "{name}"({names}) VALUES ({", ".join("?" * (len(cols) + 1))})', fresh)
                more += len(fresh)
            except (sqlite3.DatabaseError, OverflowError) as exc:
                log.warning("Tabelle %s nur aus der Kopie: %s", name, exc)
        new.execute("COMMIT")
    return more


class RootKeeper(Keeper):
    """Der Datenordner: Dateien und Datenbanken."""

    def __init__(self, layout):
        self.L = layout
        super().__init__(layout.root, layout.db / "gut", self._all)
        self._hand = open(self.store / "besitz", "a")  # noqa: SIM115 – solange offen, heilt nur dieser eine STAN
        self._swept = self._full = time.monotonic()
        self._snapped: dict[str, tuple[float, str]] = {}
        self.sick: set[str] = set()

    def _mine(self, rel: str) -> bool:
        name = rel.rsplit("/", 1)[-1]
        return not (rel.startswith(tuple(f"{d}/" for d in NOT)) or name.startswith(".") or name.endswith((".tmp", ".zurueck", ".sqlite", "-wal", "-shm", ".jsonl", ".bin", ".log"))
                    or name == "text.md" or name in ("STOP", "status.md"))

    def _all(self) -> Iterator[Path]:
        for folder, dirs, names in os.walk(self.base):
            here = Path(folder).relative_to(self.base).as_posix()
            dirs[:] = sorted(d for d in dirs if (d if here == "." else f"{here}/{d}") not in NOT and not d.startswith("."))
            yield from (p for n in sorted(names) if self._mine((p := Path(folder, n)).relative_to(self.base).as_posix()) and not p.is_symlink())

    def owns(self) -> bool:
        try:
            fcntl.flock(self._hand, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (OSError, ValueError):
            return False

    def close(self) -> None:
        super().close()
        self._hand.close()

    def begin(self) -> None:
        """Vor dem Öffnen der Datenbanken und bevor irgendetwas gelesen wird."""
        if not self.owns():  # der Dienst läuft schon, das hier ist nur ein Befehl daneben
            return
        try:
            for name in self.names():
                self.mend(name)
            self.sweep(start=True)
        except (OSError, sqlite3.Error) as exc:  # etwa Platte voll: starten geht vor
            log.warning("Selbstheilung beim Start: %s", exc)

    # ---------- Datenbanken ----------
    def _copy(self, name: str, old: bool = False) -> Path:
        return self.store / (name.replace("/", "_").removesuffix(".sqlite") + (".gestern" if old else "") + ".sqlite")

    def names(self) -> list[str]:
        """Alle Datenbanken, auch die, von der nur noch die Kopie da ist."""
        there = {p.relative_to(self.base).as_posix() for p in self.base.rglob("*.sqlite") if self.store not in p.parents and p.relative_to(self.base).parts[0] not in ("tmp", "staging", "backup")}
        try:
            known = json.loads((self.store / "datenbanken.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            known = []
        return sorted(there | {n for n in known if isinstance(n, str) and self._copy(n).exists()})

    def mend(self, name: str) -> bool:
        """Eine Datenbank prüfen und, wenn nötig, wiederherstellen. Nur, solange sie niemand offen hat."""
        path = self.base / name
        rebuilt = path.parent == self.L.db / "search"
        there = path.exists() and path.stat().st_size > 0
        if there and sound(path):
            return False
        copies = [c for c in (self._copy(name), self._copy(name, True)) if not rebuilt and c.exists() and sound(c)]
        if not there and not copies:
            return False
        ends, kept, more, at = ("", "-wal", "-shm"), None, 0, copies[0].stat().st_mtime if copies else 0
        if not rebuilt:
            new = self.store / "neu.sqlite"
            if there or path.exists():
                kept = self._aside(name, path.read_bytes())
                for end in ends[1:]:
                    if (p := Path(f"{path}{end}")).exists():
                        Path(f"{kept}{end}").write_bytes(p.read_bytes())
            try:
                more = salvage(kept if kept and there else Path(os.devnull), copies[0] if copies else None, new)
                if not sound(new):
                    raise sqlite3.DatabaseError("Bergung misslungen")
            except (sqlite3.Error, OSError) as exc:
                log.warning("%s: %s", name, exc)
                new.unlink(missing_ok=True)
                if copies:
                    new.write_bytes(copies[0].read_bytes())
        for end in ends:
            Path(f"{path}{end}").unlink(missing_ok=True)
        if not rebuilt and new.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(new, path)
        what = "beschädigt" if there else "verschwunden"
        if rebuilt:
            text = f"{name}: beschädigt. Das Suchverzeichnis baue ich gerade neu auf, es fehlt nichts."
            self.rebuild = {*getattr(self, "rebuild", ()), path.stem}
        else:
            text = f"{name}: {what}. " + (f"Der Stand vom {when(at)} ist wieder da" if copies else "Gerettet ist, was noch lesbar war") + (f", dazu {more} neuere Einträge." if more and copies else ". Was danach dazukam, kann fehlen." if copies else ".")
        self.note(name, f"{time.time():.0f}", text + (f" Die beschädigte liegt in {kept}." if kept else ""))
        log.warning("Datenbank %s war %s, wiederhergestellt aus %s, %d neuere Einträge", name, what, copies[:1], more)
        return True

    def snapshots(self, force: bool = False) -> list[str]:
        """Von jeder geänderten Datenbank eine geprüfte Kopie ziehen. Zurück kommen die, die beschädigt sind."""
        bad, names = [], []
        for name in self.names():
            path = self.base / name
            if path.parent == self.L.db / "search" or not path.exists():
                continue
            names.append(name)
            size = path.stat().st_size
            mark = str([(p.stat().st_size, p.stat().st_mtime_ns) for p in (path, Path(f"{path}-wal")) if p.exists()])
            at, seen = self._snapped.get(name, (0.0, ""))
            copy = self._copy(name)
            if not at and copy.exists():
                at = time.monotonic() - max(0, time.time() - copy.stat().st_mtime)
            if copy.exists() and (seen == mark or not force and time.monotonic() - at < SNAP_S * max(1, size / SNAP_BYTES)):
                continue
            new = copy.with_suffix(".neu")
            try:
                new.unlink(missing_ok=True)
                with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as a, closing(sqlite3.connect(new)) as b:
                    a.backup(b)
                    b.execute("PRAGMA journal_mode=DELETE")
                if not sound(new):
                    raise sqlite3.DatabaseError("malformed")
            except sqlite3.DatabaseError as exc:
                new.unlink(missing_ok=True)
                if "malformed" in str(exc) or "not a database" in str(exc):
                    bad.append(name)
                else:
                    log.warning("Kopie von %s: %s", name, exc)
                continue
            os.chmod(new, 0o600)
            with open(new, "rb") as f:
                os.fsync(f.fileno())
            old = self._copy(name, True)
            if copy.exists() and (not old.exists() or time.time() - old.stat().st_mtime > 86400):
                os.replace(copy, old)
            os.replace(new, copy)
            self._snapped[name] = (time.monotonic(), mark)
        self._write(self.store / "datenbanken.json", json.dumps(names).encode(), 0o600)
        return bad

    # ---------- im Betrieb ----------
    def tick(self, app) -> None:
        """Aus dem Uhr-Faden."""
        self.tell(app)
        if time.monotonic() - self._swept < EVERY_S and self._snapped and not self.sick:
            return
        self._swept = time.monotonic()
        if not self.owns():
            return
        for rel in self.sweep():
            app.outbox.enqueue("index_document", *_document(rel), time.time_ns() // 1000) if _document(rel) else None
        bad = self.sick | set(self.snapshots())
        if time.monotonic() - self._full > 86400:  # einmal am Tag auch die, an denen sich nichts geändert hat
            self._full = time.monotonic()
            bad |= {n for n in self.names() if (self.base / n).exists() and not sound(self.base / n)}
        if bad:
            self.restart(app, bad)
        self.tell(app)

    def restart(self, app, bad: set[str]) -> None:
        """Eine offene Datenbank lässt sich nicht austauschen. Beim Neustart heilt sie, und angefangene Arbeit geht weiter."""
        self.sick = set()
        last = self.store / "neustart"
        if last.exists() and time.time() - last.stat().st_mtime < 3600:
            return
        last.write_text(", ".join(sorted(bad)), encoding="utf-8")
        log.error("Beschädigt im laufenden Betrieb: %s. Neustart zum Heilen", bad)
        if os.environ.get("INVOCATION_ID"):
            threading.Timer(1, os.kill, (os.getpid(), signal.SIGTERM)).start()
        else:
            self.note(sorted(bad)[0], f"{time.time():.0f}", f"{', '.join(sorted(bad))}: beschädigt. Starte mich bitte einmal neu, dabei stelle ich sie wieder her.")

    def tell(self, app) -> None:
        from .work import duty, first_time
        for scope in getattr(self, "rebuild", ()):
            app.search(scope).rebuild()
        self.rebuild = set()
        for k in (self, KEEPERS.get(f"{app.cfg.config_path.parent}{os.sep}")):
            if not k or not (rows := k.notes()):
                continue
            with duty(app):
                fresh = [r["text"] for r in rows if first_time(app, f"geheilt:{r['id']}:{r['sha'][:12]}")]
                for r in rows:
                    app.control.incident(f"datei:{r['ort']}", "datei", r["text"])
                if fresh:
                    app.channels.notify_owner("Bei meinen Dateien war etwas nicht in Ordnung:\n" + "\n".join(f"- {t}" for t in fresh[:8]) + (f"\n- und {len(fresh) - 8} weitere" if len(fresh) > 8 else ""))
            k.told([r["id"] for r in rows])


def _document(rel: str) -> tuple[str, str] | None:
    """Gehört eine Datei zu einem Dokument, muss dessen Eintrag im Suchverzeichnis neu."""
    parts = rel.split("/")
    scope, parts = (parts[1], parts[2:]) if parts[0] == "shared" and len(parts) > 2 else ("owner", parts)
    if parts[:2] == ["documents", "manifests"]:
        return scope, parts[2].removesuffix(".yaml")
    return (scope, parts[2]) if parts[:2] == ["documents", "derived"] and len(parts) > 3 else None


def root(layout) -> RootKeeper | None:
    try:
        k = RootKeeper(layout)
    except (OSError, sqlite3.Error) as exc:  # etwa Platte voll: ohne Netz geht es auch
        log.warning("Datenordner ohne Sicherheitskopie: %s", exc)
        return None
    k.begin()
    return k


# ---------------- Einstellungen ----------------
def settings(cfg_path: Path) -> Keeper | None:
    """Die Einstellungen und Zugänge liegen in einem eigenen Ordner, ihre guten Fassungen auch."""
    from ..config import complaints
    folder = cfg_path.parent
    if not folder.is_dir() or not cfg_path.is_file() and not (folder / ".gut").is_dir():
        return None
    names = (cfg_path.name, *SETTINGS)
    try:
        k = Keeper(folder, folder / ".gut", lambda: (p for n in names if (p := folder / n).is_file() and not p.is_symlink()), mode=0o600, needed=(cfg_path.name, "secrets.env"))
        k._mine = lambda rel: rel in names
        k.check = lambda rel, data: complaints(data, k.last(cfg_path)) if rel == cfg_path.name else ""
        k.sweep(start=True)
        return k
    except (OSError, sqlite3.Error) as exc:  # etwa ein Ordner, in den STAN nicht schreiben darf
        log.warning("Einstellungen ohne Sicherheitskopie: %s", exc)
        return None
