"""Fremde Dateien in einem eigenen Prozess lesen.

PDF, Bilder und Office-Dateien lesen große C-Bibliotheken. An einer beschädigten oder präparierten Datei können sie abstürzen oder endlos kreisen, und solange sie das im
Programm selbst tun, steht ganz STAN still. Deshalb macht es ein Helfer: Gibt er zu lange kein Lebenszeichen, wird er beendet, und die Datei gilt als nicht lesbar.

Der Helfer bleibt für die nächste Datei da und geht nach ein paar Minuten ohne Arbeit von selbst. Er sieht keine Zugangsdaten und darf weniger Speicher nehmen als STAN;
wird es auf dem PC eng, beendet Linux zuerst ihn.
"""

from __future__ import annotations

import contextlib
import os
import pickle
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..procs import finish

HERE = False        # True im Helfer: Was eine Datei enthält (Mail mit PDF, Archiv), liest er gleich mit
QUIET_S = 240       # so lange darf er schweigen; LibreOffice allein hat 180 Sekunden
IDLE_S = 300
SPARE = 2
MEMORY = 8 << 30
START = "from stan.documents import apart; apart.serve()"

_idle: list[Helper] = []
_lock = threading.Lock()
_reply = None       # im Helfer: der Rückweg
_said = 0.0


class GaveUp(Exception):
    pass


class Helper:
    def __init__(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("STAN_") or k == "STAN_TESSDATA"}
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
        self.p = subprocess.Popen([sys.executable, "-c", START], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd="/", start_new_session=True)
        self.ready = select.poll()
        self.ready.register(self.p.stdout, select.POLLIN)
        self.since = time.monotonic()

    def fresh(self) -> bool:
        return self.p.poll() is None and time.monotonic() - self.since < IDLE_S

    def ask(self, fn: Callable, args: tuple) -> tuple[bool, Any]:
        body = pickle.dumps((fn, args), protocol=5)
        self.p.stdin.write(len(body).to_bytes(8, "big") + body)
        self.p.stdin.flush()
        while not (size := int.from_bytes(self._read(8), "big")):
            pass  # Lebenszeichen
        out = pickle.loads(self._read(size))
        self.since = time.monotonic()
        return out

    def _read(self, n: int) -> bytes:
        got = bytearray()
        while len(got) < n:
            if not self.ready.poll(QUIET_S * 1000):
                raise TimeoutError
            chunk = os.read(self.p.stdout.fileno(), min(1 << 20, n - len(got)))
            if not chunk:
                raise EOFError
            got += chunk
        return bytes(got)

    def end(self) -> None:
        finish(self.p)
        for pipe in (self.p.stdin, self.p.stdout):
            with contextlib.suppress(OSError):
                pipe.close()


def _free() -> Helper:
    while True:
        with _lock:
            h = _idle.pop() if _idle else None
        if h is None:
            return Helper()
        if h.fresh():
            return h
        h.end()


def run(fn: Callable, *args) -> Any:
    """fn(*args) im Helfer. fn muss eine Funktion auf oberster Ebene eines Moduls sein. Fehler kommen an wie bei einem normalen Aufruf."""
    if HERE:
        return fn(*args)
    h = _free()
    try:
        ok, value = h.ask(fn, args)
    except TimeoutError:
        h.end()
        raise GaveUp("Diese Datei lässt sich nicht lesen: Das Leseprogramm kam damit nicht zum Ende") from None
    except (EOFError, OSError):
        h.end()
        raise GaveUp("Diese Datei lässt sich nicht lesen: Das Leseprogramm ist daran abgestürzt") from None
    except BaseException:
        h.end()
        raise
    with _lock:
        if keep := len(_idle) < SPARE:
            _idle.append(h)
    if not keep:
        h.end()
    if ok:
        return value
    raise value


# ---------------- Im Helfer ----------------
def alive() -> None:
    """Lebenszeichen: Es dauert, aber es geht voran. Der Wecker beendet den Helfer auch dann, wenn STAN selbst nicht mehr da ist."""
    global _said
    if _reply and time.monotonic() - _said > 1:
        _said = time.monotonic()
        signal.alarm(QUIET_S + 30)
        _reply.write(bytes(8))
        _reply.flush()


def _answer(fn: Callable, args: tuple) -> bytes:
    try:
        out = (True, fn(*args))
    except Exception as exc:  # noqa: BLE001 – der Aufrufer bekommt ihn
        out = (False, exc)
    try:
        return pickle.dumps(out, protocol=5)
    except Exception:  # noqa: BLE001
        return pickle.dumps((False, RuntimeError(f"{type(out[1]).__name__}: {out[1]}"[:500])))


def serve() -> None:
    global HERE, _reply
    import resource
    HERE = True
    asked, _reply = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(2, 1)  # was eine Bibliothek ausgibt, darf nicht in die Antwort geraten
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("800")
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    while True:
        signal.alarm(IDLE_S + 30)
        if len(head := asked.read(8)) < 8:
            return
        fn, args = pickle.loads(asked.read(int.from_bytes(head, "big")))
        signal.alarm(QUIET_S + 30)
        body = _answer(fn, args)
        _reply.write(len(body).to_bytes(8, "big") + body)
        _reply.flush()
