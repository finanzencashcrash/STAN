"""Das Netz ist manchmal weg oder stockt. Lesen darf man wiederholen, also fällt ein kurzer Aussetzer niemandem auf. Ist der eigene Anschluss ganz weg, wartet eine
Hintergrundarbeit (ops/work.py), statt mit halben Ergebnissen fertig zu werden."""

from __future__ import annotations

import socket
import time

import httpx

from ..ops.work import WORK, gone

WAITS = (1, 4)  # Sekunden vor dem zweiten und dritten Versuch
PATIENCE_S = 4 * 3600  # so lange wartet eine Hintergrundarbeit auf das Netz, danach macht sie ohne weiter und sagt es
KNOWN = ("www.googleapis.com", "de.wikipedia.org")
UNSENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)  # keine Verbindung: Es kann nichts angekommen sein


def offline() -> bool:
    """Ist der eigene Anschluss weg, nicht nur eine einzelne Seite?"""
    for host in KNOWN:
        try:
            socket.create_connection((host, 443), 3).close()
            return False
        except OSError:
            continue
    return True


def waiting(exc: Exception) -> None:
    """Ohne Netz (oder ohne Google) geht es nicht weiter: Eine Hintergrundarbeit versucht es in fünf Minuten wieder. Wer selbst damit umgeht (own_net), bekommt den Fehler."""
    if (work := WORK.get()) and work.net:
        gone(exc, 300, PATIENCE_S)


class Client(httpx.Client):
    """Wiederholt von selbst, was sich gefahrlos wiederholen lässt."""

    def __init__(self, app, **kw):
        super().__init__(**kw)
        self.app = app

    def send(self, request: httpx.Request, **kw) -> httpx.Response:
        reading = request.method in ("GET", "HEAD")
        for wait in (*WAITS, None):
            try:
                r = super().send(request, **kw)
                if wait is None or not reading or r.status_code not in (429, 502, 503, 504):
                    return r
                r.close()
            except httpx.TransportError as exc:
                unsent = isinstance(exc, UNSENT)
                if wait is None or not unsent and (not reading or isinstance(exc, httpx.TimeoutException)):
                    if unsent and self.app.offline():
                        waiting(exc)
                    raise
            time.sleep(wait)
        raise AssertionError("unerreichbar")
