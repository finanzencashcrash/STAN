"""Ganz oder gar nicht: Jede Aktion übersteht einen Absturz an jeder Stelle. Alle Stellen aller Aktionen prüft bench/absturz.py, hier läuft davon eine Auswahl mit."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import FakeLLM
from stan.evaluate import Env
from stan.ops.executor import Operation, OperationError, OpResult
from stan.ops.journal import after, fixed, outside

ROOT = Path(__file__).resolve().parent.parent
FEW = ["document.edit,document.hide,mail.import_attachment", "calendar.update,calendar.delete,mail.trash,mail.send,message.send", "person.assign,contact.upsert,skill.save,active.add,reminder.create,change.undo"]


@pytest.mark.parametrize("names", FEW)
def test_a_crash_anywhere_leaves_nothing_half_done(names, tmp_path):
    out = tmp_path / "x.json"
    subprocess.run([sys.executable, str(ROOT / "bench/absturz.py"), "--nur", names, "--jede", "5", "--json", str(out)], check=True, capture_output=True, timeout=110)
    got = json.loads(out.read_text())
    assert not [x for x in got.values() if x.get("prüfstand") or x["gründe"]], got
    assert sum(x["stellen"] for x in got.values()) > 10


@pytest.fixture
def e(tmp_path):
    e = Env(tmp_path, llm=FakeLLM())
    e.app.db.conn.execute("CREATE TABLE neu (name TEXT, bild BLOB)")  # legt ein Dienst irgendwann an, niemand meldet sie beim Journal an
    return e


def act(e, run, name="probe.probe", **kw):
    e.app.executor.ops.pop(name, None)
    e.app.executor.register(Operation(name, {"type": "object"}, run, **kw))
    return e.app.executor.run(name, {})


def rows(e):
    return [tuple(r) for r in e.app.db.query("SELECT rowid, name, bild FROM neu ORDER BY rowid")]


def test_a_failing_action_takes_back_everything_it_touched(e):
    from stan.util import atomic_write_text, changing
    root = e.app.layout.root / "memory"
    old, gone, new, big = (root / n for n in ("alt.md", "weg.md", "neu.md", "gross.bin"))
    old.write_text("vorher"), gone.write_text("bleibt"), big.write_bytes(b"x" * 1_500_000)
    e.app.db.conn.execute("INSERT INTO neu VALUES ('a', x'00ff'), ('b', NULL)")
    before = rows(e)

    def run(app, a, scope):
        atomic_write_text(old, "nachher"), atomic_write_text(new, "da"), atomic_write_text(big, "klein")
        changing(gone), gone.unlink()
        app.db.conn.execute("UPDATE neu SET name='c', bild=NULL WHERE name='a'")
        app.db.conn.execute("DELETE FROM neu WHERE name='b'")
        app.db.conn.execute("INSERT INTO neu VALUES ('d', NULL)")
        raise OperationError("ging schief")
    assert act(e, run).status == "failed"
    assert rows(e) == before and old.read_text() == "vorher" and gone.read_text() == "bleibt" and not new.exists() and big.stat().st_size == 1_500_000
    assert not e.app.db.query("SELECT 1 FROM journal") and not list(e.app.journal.big.glob("*"))


def test_an_inner_failure_takes_back_only_the_inner_part_and_an_outer_one_all(e):
    def inner(app, a, scope):
        app.db.conn.execute("INSERT INTO neu VALUES ('innen', NULL)")
        if e.bad == "innen":
            raise OperationError("innen")
        return OpResult({})

    def outer(app, a, scope):
        app.db.conn.execute("INSERT INTO neu VALUES ('außen', NULL)")
        app.executor.run("probe.innen", {})
        if e.bad == "außen":
            raise OperationError("außen")
        return OpResult({})
    e.app.executor.register(Operation("probe.innen", {"type": "object"}, inner))
    for e.bad, left in (("innen", ["außen"]), ("außen", ["außen"]), ("", ["außen", "außen", "innen"])):
        act(e, outer)
        assert [n for _, n, _ in rows(e)] == left
    assert [r["state"] for r in e.app.db.query("SELECT state FROM executions WHERE operation='probe.innen' ORDER BY rowid")] == ["failed", "failed", "committed"]


def test_what_goes_out_waits_until_the_action_counts(e):
    sent = []
    e.app.journal.handlers["probe"] = lambda d, key: sent.append((d["n"], key))

    def run(app, a, scope):
        after(app, "probe", {"n": 1})
        assert not sent
        if e.bad:
            raise OperationError("nein")
        return OpResult({})
    e.bad = True
    act(e, run)
    assert not sent
    e.bad = False
    act(e, run)
    assert [n for n, _ in sent] == [1] and not e.app.journal.follow() and len(sent) == 1


def test_what_was_found_out_once_holds_for_the_second_attempt(e):
    seen, did = [], []

    def run(app, a, scope):
        fixed("wert", lambda: seen.append(1) or len(seen))
        outside(lambda: did.append(1) or {"ok": 1})
        if len(did) and not e.twice:
            raise KeyboardInterrupt  # Prozess weg, kurz bevor es festgeschrieben war
        return OpResult({"wert": fixed("wert", lambda: 99)})
    e.twice = False
    with pytest.raises(KeyboardInterrupt):
        act(e, run, external=True)
    from stan.ops.stop import reconcile
    assert reconcile(e.app) == {"zurückgerollt": 0, "offen": 1}
    e.twice = True
    e.app.db.conn.execute("UPDATE executions SET task_id='t'")
    r = e.app.executor.once("probe.probe", {}, task_id="t")
    assert r.ok and r.data == {"wert": 1} and len(seen) == len(did) == 1


def test_every_action_that_reaches_outside_can_tell_whether_it_happened(e):
    """Extern heißt: Ein Zurückrollen erreicht es nicht. Also entweder zweimal ist wie einmal, oder es lässt sich nachsehen, oder outside() führt Buch."""
    import inspect
    for name, op in e.app.executor.ops.items():
        if op.external and not op.repeatable and not op.applied:
            assert "outside(" in inspect.getsource(op.run), name
