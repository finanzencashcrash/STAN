"""Fremde Programme starten und wieder beenden, und zwar mit allem, was sie ihrerseits gestartet haben.

Wer nur das gestartete Programm beendet, trifft bei einer Abschirmung (bwrap) die Hülle: Kommt das Ende, während sie noch aufgebaut wird, läuft das Programm darin
allein weiter und belegt einen Prozessorkern, bis jemand es findet.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time


def _stat(pid: int) -> tuple[str, int] | None:
    """(Zustand, Elternprozess)"""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
            state, parent = f.read().rpartition(")")[2].split()[:2]
        return state, int(parent)
    except (OSError, ValueError):
        return None


def _held(pid: int) -> None:
    """Anhalten, damit das Programm nichts Neues mehr startet, während nach seinen Kindern gesucht wird."""
    os.kill(pid, signal.SIGSTOP)
    end = time.monotonic() + 1
    while time.monotonic() < end and (now := _stat(pid)) and now[0] not in "tTZX":
        time.sleep(0.001)


def _family(pid: int) -> list[int]:
    with contextlib.suppress(OSError):
        _held(pid)
    children = [int(x) for x in os.listdir("/proc") if x.isdigit() and (now := _stat(int(x))) and now[1] == pid]
    return [pid, *(y for x in children for y in _family(x))]


def finish(p: subprocess.Popen) -> None:
    """Sofort beenden, samt allen Nachkommen."""
    if p.poll() is None:
        for pid in _family(p.pid):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(OSError):  # was sich abgelöst hat, aber zur selben Gruppe gehört
        if p.pid != os.getpgrp():
            os.killpg(p.pid, signal.SIGKILL)
    p.wait()


def run(cmd: list[str], timeout_s: float, **how) -> tuple[int, bytes, bytes]:
    """(Rückgabewert, Ausgabe, Fehlerausgabe). TimeoutError, wenn es zu lange dauert; dann läuft davon auch nichts mehr."""
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, start_new_session=True, **{"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, **how})
    try:
        out, err = p.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"{os.path.basename(cmd[0])} antwortet nicht") from None
    finally:
        if p.returncode is None:
            finish(p)
            p.communicate()
    return p.returncode, out or b"", err or b""
