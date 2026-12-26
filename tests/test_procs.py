"""Beenden heißt beenden: Nach STOP, Zeitablauf oder Fehler darf nichts weiterlaufen."""

import os
import subprocess
import sys
import time

import pytest

from stan import procs
from stan.agent.tools import run_tool
from test_program import ctx, e  # noqa: F401

SPIN = "import subprocess, sys, time\n{more}\nwhile True: time.sleep(0.01)"


def alive(mark: str) -> list[int]:
    out = []
    for x in os.listdir("/proc"):
        try:
            if x.isdigit() and mark.encode() in open(f"/proc/{x}/cmdline", "rb").read() and procs._stat(int(x))[0] not in "ZX":
                out.append(int(x))
        except (OSError, TypeError):
            pass
    return out


@pytest.mark.parametrize("own_session", [False, True])
def test_children_and_grandchildren_end_too(own_session):
    mark = f"stan-probe-{os.getpid()}-{own_session}"
    child = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', '{mark}']); time.sleep(60)"
    p = subprocess.Popen([sys.executable, "-c", f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}, '{mark}'], start_new_session={own_session}); time.sleep(60)", mark],
                         start_new_session=True)
    end = time.monotonic() + 10
    while len(alive(mark)) < 3 and time.monotonic() < end:
        time.sleep(0.02)
    assert len(alive(mark)) == 3
    procs.finish(p)
    time.sleep(0.05)
    assert not alive(mark)


def test_too_slow_means_ended(tmp_path):
    mark = f"stan-probe-{os.getpid()}-langsam"
    with pytest.raises(TimeoutError):
        procs.run([sys.executable, "-c", "import time; time.sleep(60)", mark], 0.3)
    assert not alive(mark)
    assert procs.run([sys.executable, "-c", "print(1)"], 20) == (0, b"1\n", b"")


def test_a_program_stopped_while_it_starts_does_not_live_on(e, monkeypatch):  # noqa: F811
    from stan.agent import program
    if not e.app.pc.sandbox:
        pytest.skip("kein bubblewrap")
    mark = f"stan-probe-{os.getpid()}-start"
    monkeypatch.setattr(program, "CHILD", program.CHILD + f"\n# {mark}\n")
    for i in range(25):  # das Ende trifft jedes Mal einen anderen Moment des Starts
        monkeypatch.setattr(program, "CHAT_S", i * 0.002)
        run_tool(ctx(e), "programm", {"code": "while True: pass"})
    e.app.stop.set("Test", "test")
    for _ in range(5):
        run_tool(ctx(e), "programm", {"code": "while True: pass"})
    time.sleep(0.1)
    left = alive(mark)
    for pid in left:
        os.kill(pid, 9)
    assert not left
