"""Die geteilte Datenbankverbindung: kein Stillstand, keine halben Einträge, nach einem Fehler geht es weiter."""

import sqlite3
import threading
import time

import pytest

from stan.agent.sessions import SessionStore
from stan.sqlite import Connection


def test_reading_and_writing_at_once_never_blocks_forever(tmp_path):
    """Regression: Der Eintrag ins Suchverzeichnis ruft Python auf. Las ein anderer Faden gleichzeitig, standen beide für immer."""
    s = SessionStore(tmp_path / "s.sqlite")
    c = s.get_or_create("web", "x", "owner", "owner")
    end, errors, n = time.monotonic() + 2, [], [0, 0]

    def write():
        while time.monotonic() < end:
            s.add(c.conv_id, "user", "Größe und Übung " * 40)
            n[0] += 1

    def read():
        while time.monotonic() < end:
            try:
                s.since(0, scope="owner", role="owner", limit=50, days=3)
                s.history(c.conv_id)
                s.latest("owner", "owner")
                s.search("owner", "übung")
            except Exception as exc:
                errors.append(exc)
            n[1] += 1
    ts = [threading.Thread(target=f, daemon=True) for f in (write, read, read, write)]
    [t.start() for t in ts]
    [t.join(12) for t in ts]
    assert not any(t.is_alive() for t in ts), "Stillstand"
    assert not errors and min(n) > 5


def test_all_or_nothing_even_when_nested(tmp_path):
    c = Connection(tmp_path / "a.sqlite")
    c.execute("CREATE TABLE t(x)")
    with pytest.raises(ValueError):
        with c:
            c.execute("INSERT INTO t VALUES (1)")
            with c:
                c.execute("INSERT INTO t VALUES (2)")
            raise ValueError
    assert c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    with c, c:
        c.execute("INSERT INTO t VALUES (3)")
    assert [r["x"] for r in c.execute("SELECT x FROM t")] == [3]


def test_a_full_disk_does_not_break_the_connection_for_good(tmp_path):
    c = Connection(tmp_path / "a.sqlite")
    c.execute("CREATE TABLE t(x)")
    c.execute(f"PRAGMA max_page_count={c.execute('PRAGMA page_count').fetchone()[0]}")
    with pytest.raises(sqlite3.OperationalError):
        with c:
            for _ in range(50):
                c.execute("INSERT INTO t VALUES (?)", ("x" * 4000,))
    c.execute("PRAGMA max_page_count=1000000")
    with c:
        c.execute("INSERT INTO t VALUES (1)")
    assert c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1 and c.lock.acquire(blocking=False)
