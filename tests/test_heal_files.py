"""Ein kaputtes Stück nimmt nur sich selbst weg, und was sich zurückholen lässt, kommt zurück."""

import json
import os
import sqlite3
import time

import pytest

from conftest import FakeLLM
from stan import util
from stan.app import App
from stan.config import ConfigError, complaints, load_config
from stan.evaluate import Env
from stan.ops import keep


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, llm=FakeLLM())
    yield e
    if e.app.keep:
        e.app.keep.close()


# ---------------- Lesen ----------------
def test_one_broken_entry_only_takes_itself_away():
    form = {"events": [{"event_id": "", "date": "", "extra?": {}}]}
    got, bad = util.shaped({"events": [{"event_id": "E1", "date": "2026-01-01"}, "Unsinn", {"event_id": "E2"}, {"event_id": "E3", "date": "x", "extra": 3}], "mehr": 1}, form)
    assert [e["event_id"] for e in got["events"]] == ["E1"] and got["mehr"] == 1 and len(bad) == 3


def test_reading_never_raises(tmp_path):
    for name, data in (("a.yaml", b"a: [1"), ("b.yaml", b"\x00\xff\xfe"), ("c.yaml", b"- 1\n- 2"), ("d.yaml", b"")):
        (tmp_path / name).write_bytes(data)
        assert util.read_yaml(tmp_path / name, {}, {"a": ""}) == {}
    (tmp_path / "e.json").write_bytes(b'{"a": ')
    assert util.read_json(tmp_path / "e.json", {"x": 1}) == {"x": 1}
    assert util.read_text(tmp_path / "gibt es nicht", "nichts") == "nichts"


def test_a_cell_from_the_database():
    assert util.cell('{"a": 1}', {}) == {"a": 1} and util.cell("{kaputt", {}) == {} and util.cell("7", {}) == {} and util.cell(None, []) == [] and util.cell("null", {}) == {}


def test_a_broken_topic_does_not_stop_the_answer(app, monkeypatch):
    from stan.agent import standing
    conv = app.sessions.get_or_create("web", "x", "owner", "owner")
    monkeypatch.setattr(app.memory, "open_items", lambda: 1 / 0)
    now = standing.parts(app, conv, [], 1000)
    assert "vermerkt" not in now and "datum" in now and "merkliste" in now


def test_a_broken_timer_does_not_stop_the_reminders(app, monkeypatch):
    from stan.services.worker import Worker
    said = []
    monkeypatch.setattr(app.reminders, "deliver", lambda: said.append("ja"))
    monkeypatch.setattr(app.channels, "flush", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(app.journal, "follow", lambda *a: 1 / 0)
    monkeypatch.setattr(app.checks, "enqueue_due", lambda: 1 / 0)
    Worker(app).timers()
    assert said == ["ja"]


# ---------------- Einstellungen ----------------
BASE = "root: {root}\nowner_name: Max\nwhatsapp:\n  enabled: true\n  owner_numbers: ['491700000001']\nagent:\n  max_steps: 12\n"


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "cfg" / "stan.yaml"
    p.parent.mkdir()
    p.write_text(BASE.format(root=tmp_path / "daten"))
    k = keep.settings(p)
    yield p
    (util.keeper(p) or k).close()


@pytest.mark.parametrize("was, now", [("['491700000001']", "Unsinn"), ("['491700000001']", ""), ("max_steps: 12", "max_steps: viele"), ("root: ", "root: [3, "), ("root: ", "ruut: ")])
def test_a_wrong_setting_keeps_its_last_good_value(cfg, tmp_path, was, now):
    cfg.write_text(BASE.format(root=tmp_path / "daten").replace(was, now))
    keep.settings(cfg)
    c = load_config(cfg)
    assert c.whatsapp.owner_numbers == ["491700000001"] and c.agent.max_steps == 12 and c.root == tmp_path / "daten"
    assert util.keeper(cfg).notes()  # und der Owner erfährt es


def test_a_right_change_by_hand_counts(cfg, tmp_path):
    cfg.write_text(BASE.format(root=tmp_path / "daten").replace("max_steps: 12", "max_steps: 20"))
    k = keep.settings(cfg)
    assert load_config(cfg).agent.max_steps == 20 and not k.notes()


def test_unreadable_settings_without_any_good_version_say_so(tmp_path):
    (tmp_path / "stan.yaml").write_text("root: [1, \n  x: }")
    with pytest.raises(ConfigError, match="nicht lesbar"):
        load_config(tmp_path / "stan.yaml")
    assert "max_steps" in complaints(b"agent:\n  max_steps: x\n") and complaints(b"") == ""


# ---------------- Dateien ----------------
@pytest.fixture
def folder(tmp_path):
    base = tmp_path / "d"
    base.mkdir()
    k = keep.Keeper(base, tmp_path / "gut", lambda: (p for p in sorted(base.rglob("*")) if p.is_file() and not p.name.startswith(".")))
    yield base, k
    k.close()


def _old(p):
    os.utime(p, (time.time() - 60,) * 2)


@pytest.mark.parametrize("damage", [b"", b"a: [1", b"\x00\x00\x00\x00"])
def test_a_damaged_file_comes_back(folder, damage):
    base, k = folder
    util.atomic_write_text(base / "a.yaml", "a: 1\nb: [2, 3]\n")
    (base / "a.yaml").write_bytes(damage)
    _old(base / "a.yaml")
    assert k.sweep() == ["a.yaml"] and (base / "a.yaml").read_text() == "a: 1\nb: [2, 3]\n"
    assert "ist wieder da" in k.notes()[0]["text"]


def test_a_reader_heals_at_once(folder):
    base, k = folder
    util.atomic_write_text(base / "a.yaml", "a: 1\n")
    (base / "a.yaml").write_bytes(b"a: [1")
    _old(base / "a.yaml")
    assert util.read_yaml(base / "a.yaml", {}) == {"a": 1}


def test_a_lost_file_comes_back_but_a_deleted_one_stays_away(folder):
    base, k = folder
    for n in ("a.yaml", "b.yaml"):
        util.atomic_write_text(base / n, "a: 1\n")
    (base / "a.yaml").unlink()
    util.changing(base / "b.yaml")
    (base / "b.yaml").unlink()
    assert k.sweep() == ["a.yaml"] and not (base / "b.yaml").exists()
    (base / "a.yaml").unlink()  # zweimal weg: Dann will sie jemand wirklich nicht
    assert k.sweep() == [] and not (base / "a.yaml").exists()


def test_a_change_by_hand_is_the_new_good_version(folder):
    base, k = folder
    util.atomic_write_text(base / "a.yaml", "a: 1\n")
    (base / "a.yaml").write_text("a: 2\n")
    _old(base / "a.yaml")
    assert k.sweep() == [] and k.last(base / "a.yaml") == b"a: 2\n" and not k.notes()


def test_readable_but_useless_goes_back_to_the_version_before(folder):
    base, k = folder
    util.atomic_write_text(base / "a.yaml", "name: gut\n")
    util.atomic_write_text(base / "a.yaml", "name: [1, 2]\n")
    _old(base / "a.yaml")
    assert util.read_yaml(base / "a.yaml", {}, {"name": ""}) == {"name": "gut"}
    assert "Fehler in mir" in k.notes()[0]["text"]  # selbst so geschrieben: ein Fall für die Ursache, nicht nur fürs Netz


def test_nothing_good_to_go_back_to_keeps_the_file(folder):
    base, k = folder
    (base / "a.yaml").write_text("a: [1")
    _old(base / "a.yaml")
    assert util.read_yaml(base / "a.yaml", {"leer": 1}) == {"leer": 1} and (base / "a.yaml").read_text() == "a: [1"
    assert len(k.notes()) == 1 and util.read_yaml(base / "a.yaml", {}) == {} and len(k.notes()) == 1


def test_a_worn_out_disk_spot_is_replaced(folder, monkeypatch):
    base, k = folder
    util.atomic_write_text(base / "a.yaml", "a: 1\n")
    real = type(base).read_bytes
    ino = os.stat(base / "a.yaml").st_ino

    def read(self):
        if self.name == "a.yaml" and os.stat(self).st_ino == ino:
            raise OSError(5, "Eingabe-/Ausgabefehler")
        return real(self)
    monkeypatch.setattr(type(base), "read_bytes", read)
    assert util.read_yaml(base / "a.yaml", {}) == {"a": 1}


def test_two_readers_with_different_forms_do_not_get_in_each_others_way(folder):
    base, k = folder
    (base / "a.yaml").write_text("x: [1, 2]\ny: gut\n")
    assert util.read_yaml(base / "a.yaml", {}, {"x": ""}) == {"y": "gut"} and util.read_yaml(base / "a.yaml", {}) == {"x": [1, 2], "y": "gut"}


# ---------------- Datenbanken ----------------
def test_a_damaged_database_is_whole_again_with_what_came_later(env):
    cfg, app = env.app.cfg.config_path, env.app
    app.executor.run("fact.add", {"text": "Nussallergie"}, role="owner")
    app.reminders.create("owner", "Tabletten", util.utcnow(), "daily")
    app.keep.snapshots(force=True)
    app.reminders.create("owner", "Blumen", util.utcnow(), "daily")
    app.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    path = app.layout.ops_db
    app.db.conn.close()
    app.keep.close()
    data = bytearray(path.read_bytes())
    data[4096 * 3:4096 * 4] = os.urandom(4096)
    path.write_bytes(data)
    for end in ("-wal", "-shm"):
        path.with_name(path.name + end).unlink(missing_ok=True)
    again = App.from_config(str(cfg))
    assert keep.sound(path) and [r["text"] for r in again.db.query("SELECT text FROM reminders ORDER BY id")][:1] == ["Tabletten"]
    assert any("operations.sqlite" in n["text"] for n in again.keep.notes()) or keep.sound(path)
    again.keep.close()


def test_rows_after_the_broken_spot_are_saved(tmp_path):
    bad = tmp_path / "bad.sqlite"
    with sqlite3.connect(bad) as c:
        c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)")
        c.executemany("INSERT INTO t(x) VALUES (?)", [("x" * 500,) for _ in range(400)])
    data = bytearray(bad.read_bytes())
    data[4096 * 20:4096 * 21] = b"\xff" * 4096
    bad.write_bytes(data)
    more = keep.salvage(bad, None, tmp_path / "neu.sqlite")
    assert 300 < more < 400 and keep.sound(tmp_path / "neu.sqlite")


def test_the_owner_hears_about_it_once(env):
    app = env.app
    p = app.layout.contacts / "max.yaml"
    util.atomic_write_text(p, "name: Max\ntelefon: '49170'\n")
    p.write_bytes(b"\x00\x00")
    _old(p)
    app.keep._swept = -10_000
    app.keep.tick(app)
    app.keep.tick(app)
    assert app.memory.contacts()["max"]["name"] == "Max"
    assert sum("contacts/max.yaml" in t for t in env.wa.texts) == 1
    assert json.dumps(app.memory.contacts())
