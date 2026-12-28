"""Strom weg, an einer bestimmten Stelle: gemeinsames Werkzeug von absturz.py, uhrwerk.py und dauer.py.

Jedes Schreiben in eine Datenbank, jedes Umbenennen einer Datei und jeder Schreibzugriff auf Google ist eine Stelle, vor und nach der es den Prozess treffen kann.
"""

from __future__ import annotations

import os
import re

WRITES = re.compile(r"\s*(INSERT|UPDATE|DELETE|REPLACE)", re.I)


class Gone(BaseException):
    """Prozess weg: Kein except-Zweig bekommt das mit, und danach schreibt er auch nichts mehr."""


class Bomb:
    def __init__(self):
        self.on, self.at, self.n, self.dead, self.places = False, 0, 0, False, []

    def tick(self, where: str) -> None:
        if not self.on:
            return
        if self.dead:
            raise Gone
        self.n += 1
        self.places.append(where)
        if self.n == self.at:
            self.dead = True
            raise Gone


B = Bomb()


class Raw:
    """Die echte SQLite-Verbindung, nur dass hier etwas dazwischenkommen kann: unterhalb von allem, was STAN selbst absichert."""

    def __init__(self, conn):
        self.conn, self.seen = conn, conn.total_changes

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def _around(self, sql: str, do):
        last = sql == "COMMIT" and self.conn.total_changes != self.seen
        alone = not self.conn.in_transaction and WRITES.match(sql)
        what = "dem Festschreiben" if last else sql.split()[0] if alone else ""
        if what:
            B.tick("vor " + what)
        out = do()
        if last or alone:
            self.seen = self.conn.total_changes
        if what:
            B.tick("nach " + what)
        return out

    def execute(self, sql, params=()):
        return self._around(sql, lambda: self.conn.execute(sql, params))

    def executemany(self, sql, params):
        return self._around(sql, lambda: self.conn.executemany(sql, params))


def wire(db, sandbox) -> None:
    """Vor dem ersten Öffnen einer Datenbank aufrufen, mit den Modulen der geprüften Fassung."""
    init = db.Connection.__init__

    def __init__(self, *a, **kw):
        init(self, *a, **kw)
        self.raw = Raw(self.raw)
    db.Connection.__init__ = __init__

    for name in ("rename", "replace", "link", "unlink"):
        def step(*a, _real=getattr(os, name), _name=name, **kw):
            if str(a[0]).endswith(".tmp") and _name == "unlink":  # Aufräumen der Zwischendatei
                return _real(*a, **kw)
            B.tick(f"vor {_name}")
            out = _real(*a, **kw)
            B.tick(f"nach {_name}")
            return out
        setattr(os, name, step)

    real = sandbox.FakeGoogle.handler

    def handler(self, req):
        if req.method == "GET":
            return real(self, req)
        B.tick(f"vor Google {req.method}")
        out = real(self, req)
        B.tick(f"nach Google {req.method}")
        return out
    sandbox.FakeGoogle.handler = handler
