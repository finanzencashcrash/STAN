"""Selbstheilung: STAN startet seine eigenen Dienste neu, wenn sie hängen, und sich selbst, wenn er feststeckt.

systemd fängt nur ab, was abstürzt. Ein Programm, das noch läuft, aber nicht mehr antwortet, bliebe sonst stehen, bis es jemand merkt.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import subprocess
import sys
import threading

log = logging.getLogger(__name__)

STUCK_S = 300  # so lange darf kein Zugriff auf die eigenen Datenbanken dauern


def restart(unit: str) -> bool:
    """Nur einen Dienst, der eingerichtet und gestartet ist: Was der Owner selbst angehalten hat, bleibt aus."""
    try:
        if subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit], timeout=20).returncode:
            return False
        subprocess.run(["systemctl", "--user", "restart", "--no-block", unit], timeout=20, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("%s nicht neu gestartet: %s", unit, exc)
        return False
    log.warning("%s hat nicht mehr geantwortet und wurde neu gestartet", unit)
    return True


def beat(app) -> None:
    """Kommt STAN noch an seine Daten? Eine Verklemmung zeigt sich genau hier: Der Aufruf kehrt nicht zurück."""
    for db in (app.db, app.sessions, app.channels.post):
        db.conn.execute("SELECT 1").fetchall()


def guard(app, stop: threading.Event, every: float = 30, stuck: float = STUCK_S, leave=os._exit) -> None:
    """Läuft in einem eigenen Faden. Bleibt ein Herzschlag aus, wird der Prozess beendet, systemd startet ihn neu, und die offene Nachricht
    wird aus dem Briefkasten wieder aufgenommen."""
    while not stop.wait(every):
        done = threading.Event()

        def one() -> None:
            try:
                beat(app)
            except Exception as exc:  # Platte voll oder Ähnliches: lebt noch
                log.debug("Herzschlag: %s", exc)
            finally:
                done.set()
        threading.Thread(target=one, name="stan-herzschlag", daemon=True).start()
        if not done.wait(stuck) and not stop.is_set():
            print("STAN steckt fest und startet sich neu. Wo er stand:", file=sys.stderr, flush=True)
            try:
                faulthandler.dump_traceback(all_threads=True)
            except Exception:
                pass
            return leave(70)
