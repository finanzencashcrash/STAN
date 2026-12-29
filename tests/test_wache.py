"""STAN darf an sich selbst schrauben, ohne dass er danach stumm ist."""

import shutil
import subprocess
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from stan import wache
from stan.agent.tools import run_tool, tools_for
from stan.connectors import pc as pc_mod
from stan.ops.approvals import ALL_AT_ONCE, approval_text
from tests.test_course import NOON, e as course_env, pm, tool  # noqa: F401
from tests.test_pc import ctx, e  # noqa: F401

SOURCE = Path(__file__).resolve().parents[1]


@pytest.fixture
def program(tmp_path, monkeypatch):
    """Ein kleines STAN zum Kaputtmachen."""
    root = tmp_path / "quelle"
    (root / "stan" / "learning").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "docs" / "BETRIEB.md").write_text("x")
    for f in ("__init__.py", "learning/__init__.py"):
        (root / "stan" / f).write_text("")
    (root / "stan" / "learning" / "course.py").write_text("def tick():\n    return 1\n")
    monkeypatch.setattr("stan.services.about.repo", lambda: root)
    return root


def test_the_whole_program_loads_and_a_broken_part_is_found(tmp_path):
    assert wache.broken(SOURCE) == ""
    copy = tmp_path / "stan"
    shutil.copytree(SOURCE / "stan", copy, ignore=shutil.ignore_patterns("__pycache__"))
    f = copy / "learning" / "course.py"  # wird erst bei der ersten Nachricht gebraucht: Ein Start allein merkt davon nichts
    f.write_text(f.read_text() + "\ndef x():\n        a = 1\n    b = 2\n")
    assert "IndentationError" in wache.broken(tmp_path) and "course.py" in wache.broken(tmp_path)


def test_change_that_breaks_the_program_does_not_stay(e, program):
    f = program / "stan" / "learning" / "course.py"
    good = f.read_text()
    c = ctx(e)
    c.role = "owner"
    out = run_tool(c, "pc_write", {"pfad": str(f), "inhalt": "def tick():\n    if 1:\n    return 2\n"})
    assert "wie vorher" in out and f.read_text() == good
    out = run_tool(c, "pc_shell", {"befehl": f"echo '   kaputt(' >> {f}; echo x > {program}/stan/neu.py", "aendern": True})
    assert "wie vorher" in out and f.read_text() == good and not (program / "stan" / "neu.py").exists()
    out = run_tool(c, "pc_write", {"pfad": str(f), "inhalt": "def tick():\n    return 2\n"})
    assert "erledigt" in out and "return 2" in f.read_text()


def test_repair_in_several_steps_is_not_taken_back(program):
    f = program / "stan" / "learning" / "course.py"
    f.write_text("def a(:\ndef b(:\n")
    g = wache.Guarded(program)
    f.write_text("def a(): pass\ndef b(:\n")
    assert g.undo_if_broken() == "" and f.read_text().startswith("def a(): pass")


def _pile(e, commands):
    codes, text = [], []
    for c in commands:
        r = e.app.executor.run("pc.shell", {"befehl": c, "aendern": True}, scope="owner", role="runtime")
        codes.append(r.approval.short_code)
        text.append(approval_text(r.approval))
    e.app.sessions.add(e.conv().conv_id, "assistant", "\n\n".join([*text, f"Ein einfaches „ja“ {ALL_AT_ONCE} {len(codes)}."]))


def test_one_yes_for_many_stops_where_something_goes_wrong(e, program):
    f = program / "stan" / "learning" / "course.py"
    good = f.read_text()
    _pile(e, [f"echo eins > {e.home}/eins", f"sed -i 's/    return/ if:/' {f}", f"touch {e.home}/eingespielt", f"touch {e.home}/neustart"])
    r = e.app.agent.handle(e.conv(), "Ja").text
    assert (e.home / "eins").exists() and f.read_text() == good
    assert not (e.home / "eingespielt").exists() and not (e.home / "neustart").exists()
    assert r.count("weil davor etwas schiefging") == 2 and not e.app.approvals.pending()


def test_failed_command_stops_the_rest_too(e, program):
    _pile(e, ["exit 3", f"touch {e.home}/danach"])
    assert "Exit 3" in e.app.agent.handle(e.conv(), "ja").text and not (e.home / "danach").exists()


def test_broken_part_does_not_silence_him(e, monkeypatch):
    def broken(self):
        raise IndentationError("unindent does not match")
    monkeypatch.setattr(type(e.app), "learning", property(broken))
    monkeypatch.setattr(type(e.app), "courses", property(broken))
    e.app.llm.steps = [{"action": "answer", "text": "Hallo"}]
    assert "Hallo" in e.app.agent.handle(e.conv(), "Antworte mir nur mit Hallo").text
    names = {t.name for t in tools_for(e.app, "owner")}
    assert "lernkurs" not in names and "pc_shell" in names
    e.app.__dict__.pop("undo", None)
    assert e.app.executor.run("pc.write", {"pfad": "Dokumente/neu.md", "inhalt": "x"}).ok and (e.home / "Dokumente" / "neu.md").exists()


# ---------------- vor dem Start ----------------
@pytest.fixture
def installed(tmp_path):
    prefix, site = tmp_path / "prefix", tmp_path / "prefix" / "venv" / "lib" / "site"
    for p in (site, prefix / "gut"):
        (p / "stan").mkdir(parents=True)
        (p / "stan" / "__init__.py").write_text("")
        (p / "stan" / "a.py").write_text("x = 1\n")
    return prefix, site


def test_broken_installation_goes_back_to_the_last_good_one(installed):
    prefix, site = installed
    assert wache.before_start(prefix, site) == ""
    (site / "stan" / "a.py").write_text("x = (\n")
    assert "SyntaxError" in wache.before_start(prefix, site)
    assert (site / "stan" / "a.py").read_text() == "x = 1\n" and (prefix / "kaputt" / "stan" / "a.py").read_text() == "x = (\n"
    assert "SyntaxError" in (prefix / "gut" / "meldung.txt").read_text() and wache.before_start(prefix, site) == ""


def test_version_that_keeps_crashing_goes_back_but_a_good_one_stays(installed):
    prefix, site = installed
    (site / "stan" / "a.py").write_text("x = 2\n")
    said = [wache.before_start(prefix, site) for _ in range(wache.TRIES + 1)]
    assert not any(said[:-1]) and "immer wieder" in said[-1] and (site / "stan" / "a.py").read_text() == "x = 1\n"
    assert not any(wache.before_start(prefix, site) for _ in range(20))


def test_running_version_becomes_the_good_one(installed, monkeypatch):
    prefix, site = installed
    monkeypatch.setattr(wache, "_installed", lambda: (prefix, site))
    monkeypatch.setattr(wache, "HEALTHY_S", 0.01)
    (site / "stan" / "a.py").write_text("x = 3\n")
    stopped = threading.Event()
    stopped.set()
    wache.proven(stopped)
    assert (prefix / "gut" / "stan" / "a.py").read_text() == "x = 1\n"  # zu früh beendet, beweist nichts
    wache.proven(threading.Event())
    assert (prefix / "gut" / "stan" / "a.py").read_text() == "x = 3\n" and (prefix / "wache.py").exists()


# ---------------- Lerneinheiten statt Fragen ----------------
def test_lessons_come_without_questions_and_asking_still_works(course_env):  # noqa: F811
    e = course_env
    pm(e)
    assert "eine Lerneinheit, Fragen nur auf Zuruf" in tool(e, was="takt", art="einheiten")["ergebnis"]["takt"]
    seen = []
    for n in range(2):
        e.wa.texts.clear()
        assert e.app.courses.tick(NOON + timedelta(hours=3 * n))
        seen.append(e.wa.texts[-1])
        assert f"Projektmanagement, Einheit {n + 1} von" in seen[-1] and "Puffer schützt" in seen[-1] and "Frage 0" not in seen[-1] and not (e.conv().state or {}).get("quiz")
    assert seen[0] != seen[1]
    e.app.llm.steps = [{"action": "lernkurs", "args": {"was": "abfragen"}}]
    assert "Frage" in e.app.agent.handle(e.conv(), "frag mich ab").text
    assert "Frage" in tool(e, was="takt", art="fragen")["ergebnis"]["takt"]


@pytest.mark.skipif(not shutil.which("python3.11"), reason="kein Python 3.11 hier")
def test_every_file_compiles_with_the_python_on_the_pc():
    """Der PC hat Python 3.11, geprüft wird sonst mit einem neueren: Dessen Schreibweisen liefen dort nicht."""
    code = "import pathlib, sys\nfor p in pathlib.Path(sys.argv[1]).rglob('*.py'): compile(p.read_bytes(), str(p), 'exec')"
    r = subprocess.run(["python3.11", "-I", "-c", code, str(Path(wache.__file__).parent)], capture_output=True, text=True)
    assert not r.returncode, r.stderr


# ---------------- Lädt, tut aber nicht mehr, was es soll ----------------
@pytest.mark.parametrize("file, old, new", [
    ("learning/course.py", "        return self.shown(c, u)\n", "        return self.shown(c, unit)\n"),
    ("agent/turn.py", "        pending = [a for a in self.ctx.pending_approvals", "        pending = [a for a in self.ctx.pending_aprovals"),
    ("documents/make.py", "    look = rules(css)\n    for kind", "    look = ruls(css)\n    for kind")])
def test_a_change_that_loads_but_breaks_daily_work_is_undone(tmp_path, file, old, new):
    folder = tmp_path / "repo"
    shutil.copytree(Path(wache.__file__).parent, folder / "stan", ignore=shutil.ignore_patterns("__pycache__"))
    p = folder / "stan" / file
    text = p.read_text()
    assert old in text
    guard = wache.Guarded(folder)
    p.write_text(text.replace(old, new, 1))
    assert not wache.broken(folder), "das Laden allein merkt es nicht"
    assert guard.undo_if_broken() and p.read_text() == text


def test_a_good_change_stays(tmp_path):
    folder = tmp_path / "repo"
    shutil.copytree(Path(wache.__file__).parent, folder / "stan", ignore=shutil.ignore_patterns("__pycache__"))
    guard = wache.Guarded(folder)
    p = folder / "stan" / "learning" / "course.py"
    p.write_text(p.read_text().replace("Einheit {real", "Lektion {real", 1))
    assert guard.undo_if_broken() == "" and "Lektion {real" in p.read_text()
