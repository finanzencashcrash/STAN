"""Wache: Eine kaputte Fassung legt STAN nicht lahm, egal wer sie eingespielt hat.

STAN kann sein eigenes Programm ändern. Geht das schief, könnte er sich nicht mehr reparieren und nicht einmal mehr antworten. Deshalb:
- Vor jedem Start (ExecStartPre) wird die installierte Fassung geladen, jede Datei. Geht das nicht oder stürzt sie immer wieder ab, kommt die letzte gute zurück.
- Läuft eine Fassung eine Weile, gilt sie als gut und wird als Kopie behalten.
- Ändert er seinen Programmordner, geschieht das in einer Kopie (connectors/pc.py). Übernommen wird nur, was dort lädt und den Probelauf besteht.
Diese Datei liegt auch einzeln neben der Programmumgebung und darf deshalb nichts aus stan benutzen.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

HEALTHY_S, TRIES = 120, 5
LOAD = """
import importlib, pathlib, pkgutil, sys
sys.path.insert(0, sys.argv[1])
root = pathlib.Path(sys.argv[1]) / "stan"
for p in sorted(root.rglob("*.py")):
    compile(p.read_bytes(), str(p.relative_to(root.parent)), "exec")
import stan
assert pathlib.Path(stan.__file__).resolve().parent == root.resolve(), "falscher Ordner geladen"
for m in pkgutil.walk_packages(stan.__path__, "stan."):
    if not m.name.endswith("__main__"):
        importlib.import_module(m.name)
"""


PROBE = LOAD + """
if (root / "probe.py").exists():
    importlib.import_module("stan.probe").main()
"""


def broken(folder: Path, probe: bool = False) -> str:
    """Lässt sich das Programm in diesem Ordner ganz laden? probe: Und tut es im Probelauf noch das Übliche (probe.py)? Leer oder der Grund, warum nicht."""
    try:
        r = subprocess.run([sys.executable, "-B", "-c", PROBE if probe else LOAD, str(folder)], capture_output=True, text=True, timeout=120, cwd="/", env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"Prüfung nicht möglich: {type(exc).__name__}"
    if not r.returncode:
        return ""
    lines = [x.strip() for x in r.stderr.strip().splitlines()]
    where = next((x for x in reversed(lines) if x.startswith('File "') and "stan" in x), "")
    return f"{lines[-1] if lines else 'lädt nicht'}" + (f" ({where})" if where else "")


def _files(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}


def _copy(src: Path, dst: Path) -> None:
    """Austauschen in einem Zug, damit nie eine halbe Fassung dasteht."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    new, old = Path(tempfile.mkdtemp(prefix=".neu-", dir=dst.parent)), dst.with_name(f".alt-{dst.name}")
    shutil.copytree(src, new, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    new.chmod(0o755)
    shutil.rmtree(old, ignore_errors=True)
    if dst.exists():
        dst.rename(old)
    new.rename(dst)
    shutil.rmtree(old, ignore_errors=True)


def before_start(prefix: Path, site: Path) -> str:
    """Vor dem Start des Dienstes. Gibt zurück, was getan wurde."""
    now, good, tries = site / "stan", prefix / "gut" / "stan", prefix / "gut" / "versuche"
    if not good.is_dir():
        return ""
    n = int(tries.read_text() or 0) + 1 if tries.exists() else 1
    why = broken(site)
    if not why and n > TRIES and _files(now) != _files(good):
        why = f"stürzt nach dem Start immer wieder ab ({TRIES} Versuche)"
    if not why:
        tries.write_text(str(n))
        return ""
    if broken(good.parent):  # dann liegt es nicht am Programm, sondern an der Umgebung
        return f"defekt, die gute Fassung aber auch: {why}"
    if now.is_dir():
        _copy(now, prefix / "kaputt" / "stan")
    _copy(good, now)
    tries.write_text("0")
    (prefix / "gut" / "meldung.txt").write_text(why, encoding="utf-8")
    return f"zurück zur letzten guten Fassung: {why}"


def _installed() -> tuple[Path, Path] | None:
    """(Ordner neben der Umgebung, Ordner mit dem Programm), wenn STAN als Installation läuft und nicht aus dem Quellordner."""
    site, venv = Path(__file__).resolve().parents[1], Path(sys.prefix).resolve()
    return (venv.parent, site) if venv in site.parents else None


def load_all() -> None:
    """Alles gleich laden: Sonst mischt ein laufender STAN alte und neue Teile, sobald jemand darunter das Programm austauscht."""
    import importlib
    import pkgutil
    import stan
    for m in pkgutil.walk_packages(stan.__path__, "stan."):
        if not m.name.endswith("__main__"):
            importlib.import_module(m.name)


def proven(ending) -> None:
    """Im Dienst: Läuft er eine Weile, ist diese Fassung gut."""
    if not (where := _installed()):
        return
    prefix, site = where
    running = _files(site / "stan")
    shutil.copyfile(__file__, prefix / "wache.py")
    if ending.wait(HEALTHY_S) or _files(site / "stan") != running:  # inzwischen ausgetauscht: Was jetzt dort liegt, lief noch nie
        return
    good = prefix / "gut" / "stan"
    if not good.is_dir() or _files(good) != running:
        _copy(site / "stan", good)
    (prefix / "gut" / "versuche").write_text("0")


def report(tell) -> None:
    """Einmal nach einer Rettung: sagen, was los war. Der Zettel verschwindet erst danach."""
    where = _installed()
    note = where[0] / "gut" / "meldung.txt" if where else None
    if note and note.exists():
        tell(note.read_text(encoding="utf-8"), f"{note.stat().st_mtime:.0f}")
        note.unlink()


ROOM = "programmprobe"


class Guarded:
    """Eine Änderung am eigenen Programm entsteht in einer Kopie. Erst wenn die ganz lädt, der Probelauf klappt und kein neuer Weg an den Prüfungen vorbeiführt (probe.py, doors.py), wird sie übernommen.
    So gibt es keinen Augenblick, in dem das echte Programm kaputt ist. Stirbt STAN mittendrin, bringt finish() es beim nächsten Start zu Ende."""

    def __init__(self, folder: Path | None, room: Path | None = None):
        self.folder = folder / "stan" if folder else None
        self.before = _files(self.folder) if self.folder else {}
        self.trial = self.lock = None
        if self.folder and room:
            room.mkdir(parents=True, exist_ok=True)
            self.trial = Path(tempfile.mkdtemp(prefix="p-", dir=room))
            self.lock = _locked(self.trial)
            shutil.copytree(self.folder, self.trial / "stan", ignore=shutil.ignore_patterns("__pycache__"))
            (self.trial / "ziel.json").write_text(json.dumps({"ordner": str(self.folder), "vorher": {k: _mark(v) for k, v in self.before.items()}}), encoding="utf-8")

    def swap(self) -> list[str]:
        """Für bubblewrap: Der Befehl sieht an der Stelle des Programms die Kopie."""
        return ["--bind", str(self.trial / "stan"), str(self.folder)] if self.trial else []

    def rejects(self, name: str, data: bytes) -> str:
        """Leer, wenn das Programm mit dieser Fassung der Datei noch läuft, sonst der Grund. Am echten Programm ist noch nichts geschehen."""
        try:
            _put(self.trial / "stan" / name, data)
            return self._verdict(self.trial)
        finally:
            self.close()

    def settle(self) -> str:
        """Nach einem Befehl: Was er in der Kopie geändert hat, übernehmen oder verwerfen. Leer, wenn alles in Ordnung ist."""
        why = ""
        if self.trial:
            try:
                after = _files(self.trial / "stan")
                if after != self.before and not (why := self._verdict(self.trial)):
                    _apply(self.folder, after, {k: _mark(v) for k, v in self.before.items()})
                    self.before = _files(self.folder)
            finally:
                self.close()
        return why or self.undo_if_broken()  # ein Programm außerhalb des Käfigs (systemd-run, Editor) kann das echte getroffen haben

    def _verdict(self, trial: Path) -> str:
        if not (why := broken(trial, True)):
            return self._around(trial)
        shutil.rmtree(trial / "stan")
        for name, data in self.before.items():
            _put(trial / "stan" / name, data)
        return "" if broken(trial, True) else why  # war vorher schon kaputt: Wer Stück für Stück repariert, dem nichts wegnehmen

    def _around(self, trial: Path) -> str:
        """Neue Wege an den Prüfungen vorbei. Was vorher schon so war, hält keine andere Änderung auf."""
        def found(folder: Path) -> list[str]:
            try:
                r = subprocess.run([sys.executable, "-I", "-B", str(trial / "stan" / "doors.py"), str(folder)], capture_output=True, text=True, timeout=60, cwd="/")
            except (OSError, subprocess.TimeoutExpired):
                return []
            return r.stdout.splitlines()
        old = Counter(_unnumbered(x) for x in found(self.folder)) if (trial / "stan" / "doors.py").is_file() else None
        new = [] if old is None else [x for x in found(trial / "stan") if old.subtract([_unnumbered(x)]) or old[_unnumbered(x)] < 0]
        return "; ".join(new[:3])

    def close(self) -> None:
        if self.trial:
            shutil.rmtree(self.trial, ignore_errors=True)
            self.lock.close()
            self.trial = None

    def undo_if_broken(self) -> str:
        """Ohne Käfig gibt es keine Kopie: Dann wird danach geprüft, und bei einem Fehler ist der Stand davor wieder da."""
        if not self.folder or (after := _files(self.folder)) == self.before or not (why := broken(self.folder.parent, True)):
            return ""
        self._put(self.before, after)
        if broken(self.folder.parent, True):
            self._put(after, self.before)
            return ""
        return why

    def _put(self, want: dict[str, bytes], have: dict[str, bytes]) -> None:
        for name in have.keys() - want.keys():
            (self.folder / name).unlink(missing_ok=True)
        for name, data in want.items():
            if have.get(name) != data:
                _put(self.folder / name, data)


def _unnumbered(gap: str) -> str:
    return re.sub(r":\d+:", ":", gap, count=1)


def _mark(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _put(path: Path, data: bytes) -> None:
    """Ganz oder gar nicht."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".neu-", dir=path.parent)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, path.stat().st_mode & 0o7777 if path.exists() else 0o644)
    os.replace(tmp, path)


def _apply(folder: Path, after: dict[str, bytes], before: dict[str, str]) -> None:
    """Nur was sich geändert hat, und nur, wenn dort noch steht, wovon die Änderung ausging (oder schon das Neue, nach einem Absturz mittendrin)."""
    def now(name: str) -> str | None:
        return _mark((folder / name).read_bytes()) if (folder / name).is_file() else None
    for name in sorted({*after, *before}):
        new = after.get(name)
        if (want := _mark(new) if new is not None else None) == before.get(name) or now(name) not in (before.get(name), want):
            continue
        if new is None:
            (folder / name).unlink(missing_ok=True)
        elif now(name) != want:
            _put(folder / name, new)


def _locked(trial: Path):
    """Solange der Prozess lebt, gehört die Kopie ihm."""
    f = open(trial / "sperre", "w")  # noqa: SIM115 – offen, bis die Probe vorbei ist
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return f


def finish(room: Path) -> list[str]:
    """Beim Start: Änderungen, mitten in denen STAN beendet wurde, zu Ende prüfen und übernehmen. Zurück kommt, was verworfen wurde und warum."""
    out = []
    for trial in sorted(room.glob("p-*")) if room.is_dir() else []:
        try:
            lock = _locked(trial)
        except OSError:  # gehört einem, der gerade noch arbeitet
            continue
        with lock:
            try:
                note = json.loads((trial / "ziel.json").read_text(encoding="utf-8"))
                after = _files(trial / "stan")
                if {k: _mark(v) for k, v in after.items()} != note["vorher"]:
                    if why := broken(trial, True):
                        out.append(why)
                    else:
                        _apply(Path(note["ordner"]), after, note["vorher"])
            except (OSError, ValueError, KeyError):  # die Kopie war noch nicht fertig, dann lief auch noch kein Befehl
                pass
            shutil.rmtree(trial, ignore_errors=True)
    return out


if __name__ == "__main__":
    if sys.argv[1:2] == ["pruefen"]:
        bad = broken(Path(sys.argv[2]).resolve(), True)
        print(bad or "in Ordnung")
        sys.exit(bool(bad))
    began = time.monotonic()
    home = Path(__file__).resolve().parent
    for lib in (home / "venv" / "lib").glob("python3*/site-packages"):
        print(f"Wache: {before_start(home, lib) or 'in Ordnung'} ({time.monotonic() - began:.0f} s)")
