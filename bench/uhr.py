"""Eine Uhr zum Vorstellen: Für die Prüfstände vergehen Tage in Sekunden. Vor allem anderen importieren, dann gilt sie überall (datetime.now, time.time, time.monotonic, time.sleep)."""

from __future__ import annotations

import datetime as _dt
import time

real_time, real_mono, real_sleep = time.time, time.monotonic, time.sleep
_Real = _dt.datetime
_off = [0.0]


class _Any(type(_Real)):
    def __instancecheck__(cls, x):  # auch was C-Code erzeugt, ist ein datetime
        return isinstance(x, _Real)


class _Shifted(_Real, metaclass=_Any):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(time.time(), tz)

    @classmethod
    def utcnow(cls):
        return cls.fromtimestamp(time.time(), _dt.timezone.utc).replace(tzinfo=None)

    @classmethod
    def today(cls):
        return cls.now()


_dt.datetime = _Shifted
time.time = lambda: real_time() + _off[0]
time.monotonic = lambda: real_mono() + _off[0]
time.sleep = lambda s: advance(s)  # Warten kostet hier keine Zeit


def advance(seconds: float) -> None:
    _off[0] += seconds


def set_to(when: _dt.datetime) -> None:
    """Auf diesen Zeitpunkt stellen (mit Zeitzone)."""
    _off[0] = when.timestamp() - real_time()
