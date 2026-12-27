"""Wie unmittelbar steht der Owner hinter dem, was gerade geschieht? Davon hängt ab, was ohne Rückfrage läuft.

- DIRECT   er hat es gerade beauftragt, und seitdem wurde nichts gelesen, was von anderen stammt
- OWN      sein Auftrag, dazu nur eigene Dokumente gelesen
- ORDERED  sein Auftrag, aber fremder Text (Mail, Webseite) ist dabei
- NONE     niemand hat das beauftragt (Mailwächter, Mitdenken)

Was sich zurücknehmen lässt und im eigenen Bereich bleibt (Termine, Kontakte, Projekte, Tabellen, Dokumente), läuft ab ORDERED: Danach zu fragen, bloß weil
er vorher eine Mail gelesen hat, nützt niemandem. Was dauerhaft steuert oder nicht zurückzuholen ist, braucht OWN. Volle Rechte auf dem PC brauchen DIRECT.
Senden fragt immer, ebenso ganze Absender auf einmal wegräumen; das regelt die Operation selbst (approval="always").
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

NONE, ORDERED, OWN, DIRECT = range(4)
LEVEL: ContextVar[int] = ContextVar("stan_trust", default=NONE)
# Der Owner hat den vollen Zugriff auf den PC für diesen einen Auftrag freigegeben. Senden und Nachrichten an andere fragen trotzdem
PC_FREE: ContextVar[bool] = ContextVar("stan_pc_free", default=False)


@contextmanager
def level(n: int, pc: bool = False):
    token, free = LEVEL.set(n), PC_FREE.set(pc)
    try:
        yield
    finally:
        LEVEL.reset(token)
        PC_FREE.reset(free)


def below(n: int):
    """Freigabe-Regel für eine Operation: fragt, wenn der Auftrag weniger unmittelbar ist als verlangt."""
    return lambda app, args, scope, role: role != "owner" and LEVEL.get() < n
