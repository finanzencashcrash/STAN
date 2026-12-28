"""Prüfung ist die einzige Tür: Kein Weg führt daran vorbei, auch keiner, den STAN sich selbst baut."""

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import stan
from stan import doors, wache
from stan.config import LLMConfig
from stan.llm.client import Completion, LLMBadOutput, LLMClient
from stan.services.quality import Quality

HERE = Path(stan.__file__).parent
FORM = {"type": "object", "additionalProperties": False, "required": ["text", "art", "tag"], "properties": {
    "text": {"type": "string", "maxLength": 300}, "art": {"enum": ["neu", "alt"]}, "tag": {"type": "string", "pattern": "^\\d{4}-\\d\\d-\\d\\d$"}}}


def test_no_way_around_in_the_whole_program():
    assert doors.gaps(HERE) == []


@pytest.mark.parametrize("line, why", [
    ("return app.llm.json(m, s, checked='passt schon')", "umgeht"), ("return app.llm.chat(m, **{'checked': 'x'}).text", "umgeht"), ("return app.llm._json(m, s)", "ungeprüft"),
    ("return httpx.post(url + '/v1/chat/completions', json=m)", "direkt an"), ("return LLMClient(app.cfg.llm).chat(m)", "eigenen Zugang"), ("p.write_text(m)", "halbe Datei"),
    ("open(p, 'w').write(m)", "halbe Datei"), ("p.open(mode='a').write(m)", "halbe Datei"), ("shutil.copyfile(p, m)", "halbe Datei"),
    ("return json.loads(row['value'])", "Datenbankzelle"), ("return json.loads(p.read_text())", "Datei ungeschützt"), ("return yaml.safe_load(p.read_bytes())", "Datei ungeschützt")])
def test_every_way_around_is_named(tmp_path, line, why):
    f = tmp_path / "stan" / "services" / "neu.py"
    f.parent.mkdir(parents=True)
    f.write_text(f"def neu(app, m, s, p, url):\n    {line}\n")
    found = doors.gaps(tmp_path / "stan")
    assert len(found) == 1 and why in found[0] and found[0].startswith("stan/services/neu.py:2:")


@pytest.mark.parametrize("line", ["return app.llm.json(m, s)['text']", "return p.read_text()", "open(p).read()", "atomic_write_text(p, m)", "return x.replace('a', 'w')", "return read_yaml(p, {})", "return cell(m['value'], {})", "return json.loads(m)"])
def test_the_doors_themselves_are_free(tmp_path, line):
    (tmp_path / "neu.py").write_text(f"def neu(app, m, s, p):\n    {line}\n")
    assert doors.gaps(tmp_path) == []


class Played(LLMClient):
    """Der echte Zugang, nur ohne Server: gibt der Reihe nach vor, was das Modell schreibt."""

    def __init__(self, app, *answers):
        super().__init__(LLMConfig(), quality=lambda: Quality(app))
        self.answers, self.asked = list(answers), []

    def _once(self, body, *a):
        import json
        self.asked.append(body["messages"])
        got = self.answers.pop(0)
        return Completion(text=got if isinstance(got, str) else json.dumps(got, ensure_ascii=False), finish_reason="stop")


ASK = [{"role": "user", "content": "Die Übergabe ist am Dienstag, 5. Januar 2027. Schreib eine Notiz."}]
WRONG = {"text": "Die Übergabe ist am Montag, 5. Januar 2027.", "art": "neu", "tag": "2027-01-05"}


def test_a_caller_who_does_nothing_gets_checked_text(app):
    llm = app.__dict__["llm"] = Played(app, WRONG, {"aenderungen": [{"alt": "Montag", "neu": "Dienstag"}]})
    assert llm.json(ASK, FORM) == {**WRONG, "text": "Die Übergabe ist am Dienstag, 5. Januar 2027."}
    llm = app.__dict__["llm"] = Played(app, WRONG["text"], {"aenderungen": [{"alt": "Montag", "neu": "Dienstag"}]})
    assert llm.chat(ASK).text == "Die Übergabe ist am Dienstag, 5. Januar 2027."
    good = {**WRONG, "text": "Übergabe am Dienstag, 5. Januar 2027."}
    llm = app.__dict__["llm"] = Played(app, good)
    assert llm.json(ASK, FORM) == good and len(llm.asked) == 1, "ein richtiger Text kostet keine zweite Anfrage"


def test_what_stays_unusable_never_comes_out(app):
    bad = {**WRONG, "text": "Die Übergabe ist am 5. Januar 2027 mit [Name des Hausmeisters einsetzen]."}
    llm = app.__dict__["llm"] = Played(app, bad, {"aenderungen": []})
    with pytest.raises(LLMBadOutput, match="unbrauchbar"):
        llm.json(ASK, FORM)


def test_a_correction_never_breaks_the_record(app):
    """Eine Änderung, die ein Auswahlfeld träfe, gilt nicht."""
    llm = app.__dict__["llm"] = Played(app, {**WRONG, "text": "neu: Übergabe am Montag, 5. Januar 2027."}, {"aenderungen": [{"alt": "neu", "neu": "etwas ganz anderes"}]})
    assert llm.json(ASK, FORM)["art"] == "neu"


# ---------------- Das eigene Programm ----------------
def _repo(tmp_path):
    folder = tmp_path / "repo"
    shutil.copytree(HERE, folder / "stan", ignore=shutil.ignore_patterns("__pycache__"))
    return folder


def test_own_new_part_that_skips_the_check_is_not_taken_over(tmp_path):
    folder = _repo(tmp_path)
    g = wache.Guarded(folder, tmp_path / "raum")
    why = g.rejects("services/neu.py", b"def neu(app, m, s):\n    return app.llm.json(m, s, checked='geht schon')\n")
    assert "umgeht" in why and not (folder / "stan" / "services" / "neu.py").exists() and not list((tmp_path / "raum").iterdir())


def test_the_real_program_is_never_broken_not_even_for_a_moment(tmp_path):
    folder = _repo(tmp_path)
    f = folder / "stan" / "learning" / "course.py"
    was = f.read_bytes()
    g = wache.Guarded(folder, tmp_path / "raum")
    copy = Path(g.swap()[1])
    (copy / "learning" / "course.py").write_text("def tick(:\n")
    assert f.read_bytes() == was
    assert "course.py" in g.settle() and f.read_bytes() == was
    g = wache.Guarded(folder, tmp_path / "raum")
    copy = Path(g.swap()[1])
    (copy / "learning" / "course.py").write_bytes(was + b"\n# besser\n")
    assert g.settle() == "" and f.read_bytes().endswith(b"# besser\n") and not list((tmp_path / "raum").iterdir())


@pytest.mark.parametrize("new, taken", [("x = 2\n", True), ("x = (\n", False)])
def test_killed_in_the_middle_the_change_is_finished_at_the_next_start(tmp_path, new, taken):
    folder, room = tmp_path / "repo", tmp_path / "raum"
    (folder / "stan").mkdir(parents=True)
    (folder / "stan" / "__init__.py").write_text("")
    (folder / "stan" / "a.py").write_text("x = 1\n")
    code = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, {str(HERE)!r})
import wache
g = wache.Guarded(Path({str(folder)!r}), Path({str(room)!r}))
(Path(g.swap()[1]) / "a.py").write_text({new!r})
print("da", flush=True)
sys.stdin.read()
os._exit(9)
"""
    p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert p.stdout.readline() == b"da\n"
    assert wache.finish(room) == [] and (folder / "stan" / "a.py").read_text() == "x = 1\n", "gehört noch dem laufenden Prozess"
    p.communicate()
    time.sleep(0.05)
    lost = wache.finish(room)
    assert (folder / "stan" / "a.py").read_text() == (new if taken else "x = 1\n") and bool(lost) != taken and not list(room.iterdir())


def test_a_finished_change_never_overwrites_a_newer_version(tmp_path):
    folder = tmp_path
    (folder / "stan").mkdir()
    (folder / "stan" / "a.py").write_text("x = 3\n")  # inzwischen kam ein Update
    wache._apply(folder / "stan", {"a.py": b"x = 2\n", "b.py": b"y = 1\n"}, {"a.py": wache._mark(b"x = 1\n")})
    assert (folder / "stan" / "a.py").read_text() == "x = 3\n" and (folder / "stan" / "b.py").read_text() == "y = 1\n"


def test_requests_from_outside_are_read_in_one_place_only():
    """Wer einen Anfragekörper selbst liest, prüft ihn auch selbst, also irgendwann nicht."""
    import re
    root = Path(__file__).resolve().parents[1] / "stan"
    found = [f"{p.relative_to(root)}:{n}" for p in root.rglob("*.py") for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if re.search(r"await request\.(json|body|form)\(", line)]
    assert [x.split(":")[0] for x in found] == ["web/body.py"], found
