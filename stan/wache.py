"""Wache: Eine kaputte Fassung legt STAN nicht lahm, egal wer sie eingespielt hat.

STAN kann sein eigenes Programm ändern. Geht das schief, könnte er sich nicht mehr reparieren und nicht einmal mehr antworten. Deshalb:
- Vor jedem Start (ExecStartPre) wird die installierte Fassung geladen, jede Datei. Geht das nicht oder stürzt sie immer wieder ab, kommt die letzte gute zurück.
- Läuft eine Fassung eine Weile, gilt sie als gut und wird als Kopie behalten.
- Ändert er seinen Programmordner, wird sofort geprüft, ob alles noch lädt (connectors/pc.py), sonst gilt die Änderung nicht.
Diese Datei liegt auch einzeln neben der Programmumgebung und darf deshalb nichts aus stan benutzen.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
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


class Guarded:
    """Eine Änderung am Programmordner gilt nur, wenn danach noch alles lädt und der Probelauf klappt."""

    def __init__(self, folder: Path | None):
        self.folder = folder / "stan" if folder else None
        self.before = _files(self.folder) if self.folder else {}

    def undo_if_broken(self) -> str:
        """Leer, wenn alles in Ordnung ist. Sonst der Grund, und der Stand davor ist wieder da."""
        if not self.folder or (after := _files(self.folder)) == self.before or not (why := broken(self.folder.parent, True)):
            return ""
        self._put(self.before, after)
        if broken(self.folder.parent, True):  # war vorher schon kaputt: Wer Stück für Stück repariert, dem nichts wegnehmen
            self._put(after, self.before)
            return ""
        return why

    def _put(self, want: dict[str, bytes], have: dict[str, bytes]) -> None:
        for name in have.keys() - want.keys():
            (self.folder / name).unlink(missing_ok=True)
        for name, data in want.items():
            if have.get(name) != data:
                p = self.folder / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)


if __name__ == "__main__":
    if sys.argv[1:2] == ["pruefen"]:
        bad = broken(Path(sys.argv[2]).resolve(), True)
        print(bad or "in Ordnung")
        sys.exit(bool(bad))
    began = time.monotonic()
    home = Path(__file__).resolve().parent
    for lib in (home / "venv" / "lib").glob("python3*/site-packages"):
        print(f"Wache: {before_start(home, lib) or 'in Ordnung'} ({time.monotonic() - began:.0f} s)")
