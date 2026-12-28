"""STAN verwaltet sich selbst: Was der Owner an ihm bedienen kann, kann er auch selbst, im Gespräch und im Hintergrund.

Ausgenommen ist nur, was seinen Sinn verlöre, wenn er es selbst täte: Freigaben erteilen, STOP aufheben, Passwörter und Anmeldungen. Ein Test
(tests/test_own.py) vergleicht alle Befehle, Programmaufrufe, Knöpfe und Operationen mit dem, was seine Werkzeuge erreichen.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import DIRECT, ORDERED, OWN, below
from ..ops.work import duty
from ..util import BERLIN, clip, parse_iso

log = logging.getLogger("stan.own")

UNITS = {"stan": "stan", "modell": "stan-llm", "bilder": "stan-vision", "whatsapp": "stan-whatsapp", "suche": "stan-embed"}
RESTART, TEMPO, GIVE_UP_S = "neustart:läuft", "tempo:läuft", 90 * 60


def _get(app, key: str) -> dict | None:
    r = app.db.one("SELECT value FROM meta WHERE key=?", (key,))
    return json.loads(r["value"]) if r else None


def _put(app, key: str, value: dict | None) -> None:
    with app.db.tx() as c:
        c.execute("DELETE FROM meta WHERE key=?", (key,)) if value is None else c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps(value)))


# ---------------- Ansehen ----------------
def approvals(app) -> list[dict]:
    """Offene Freigaben, wie sie dem Owner vorliegen."""
    out = []
    for a in app.approvals.pending():
        asked = app.db.one("SELECT created_at FROM approvals WHERE approval_id=?", (a.approval_id,))["created_at"]
        out.append({"code": a.short_code, "was": a.summary, "gefragt": f"{parse_iso(asked).astimezone(BERLIN):%d.%m. %H:%M}", "gilt_bis": a.until(),
                    "inhalt": clip(a.preview, 600, "gekürzt")})
    return out


def times(app, n: int = 10) -> list[str]:
    return [f"{when}: {z['gesamt']:.0f} s (warten {z['warten']:.0f}, lesen {z['lesen']:.0f}, schreiben {z['schreiben']:.0f}, sonst {z['rest']:.0f}), {z['aufrufe']} Schritte: "
            f"{', '.join(z['schritte']) or 'direkt geantwortet'}" for when, z in app.sessions.last_times(n)]


def state(app) -> dict:
    """Alles, was sich über ihn sagen lässt: Dienste, Daten, Einrichtung."""
    from . import tune
    from .cockpit import status_text
    from .update import stand
    g = app.cfg.google
    return {"überblick": status_text(app), "fassung": stand(), "einstellungen": f"{app.cfg.config_path} (pc_read, pc_write; gilt nach neustart)",
            "google": "aus" if not g.enabled else "verbunden" if app.google.connected() else "nicht angemeldet: Das geht nur am PC mit stan google login",
            "erweiterungen": list(app.extensions.entries()) or "keine", **({"tempo": "wird gerade gemessen, das Modell ist solange aus"} if tune.running(app.cfg) else {})}


# ---------------- Dienste ----------------
def _restart(app, a, scope):
    """Einen eigenen Dienst neu starten. Sich selbst erst, wenn die Antwort draußen ist."""
    what = a["dienst"]
    if what == "stan":
        if not os.environ.get("INVOCATION_ID"):
            raise OperationError("STAN läuft hier nicht als Dienst, neu starten muss ihn, wer ihn gestartet hat")
        _put(app, RESTART, {"ts": time.time(), "pid": os.getpid()})
        return OpResult({"hinweis": "Startet neu, sobald deine Antwort draußen ist, und meldet sich danach. Laufende Aufträge gehen weiter."}, target_ref="stan")
    unit = UNITS[what]
    try:
        if subprocess.run(["systemctl", "--user", "cat", unit], capture_output=True, timeout=20).returncode:
            raise OperationError(f"{unit} ist nicht eingerichtet")
        r = subprocess.run(["systemctl", "--user", "restart", "--no-block", unit], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OperationError(f"systemctl antwortet nicht ({type(exc).__name__})") from exc
    if r.returncode:
        raise OperationError(clip(r.stderr.strip(), 300) or "abgelehnt")
    return OpResult({"dienst": unit, **({"hinweis": "Das Modell braucht bis zu zwei Minuten zum Laden, solange kommt keine Antwort."} if what == "modell" else {})}, target_ref=unit)


def tick(app) -> None:
    """Aus dem Uhr-Faden: angestoßene Neustarts und Messungen zu Ende bringen."""
    if s := _get(app, RESTART):
        if s["pid"] != os.getpid():
            with duty(app):
                _put(app, RESTART, None)
                app.channels.notify_owner("Neu gestartet, ich bin wieder da.", push="STAN: Neustart fertig")
        elif app.channels.quiet() and time.time() - s["ts"] > 3 or time.time() - s["ts"] > 600:
            log.warning("Neustart auf Wunsch")
            os.kill(os.getpid(), signal.SIGTERM)  # systemd startet neu
    if s := _get(app, TEMPO):
        text = _log(app).read_text(encoding="utf-8", errors="replace") if _log(app).exists() else ""
        m = re.search(r"^ENDE:(\d+)\s*$", text, re.M)
        if m or time.time() - s["ts"] > GIVE_UP_S:
            end = "\n".join([x for x in text.splitlines() if x.strip() and not x.startswith("ENDE:")][-3:])
            with duty(app):
                _put(app, TEMPO, None)
                app.channels.notify_owner(f"{'Tempo gemessen.' if m and m[1] == '0' else 'Die Messung hat nicht geklappt, geändert ist nichts.'}\n{end}".strip(), push="STAN: Messung fertig")


# ---------------- Tempo ----------------
def _log(app) -> Path:
    return app.layout.implementation / "tune.log"


def _tempo(app, a, scope):
    """`stan tune` losgelöst starten: Es hält das Modell an und darf nicht mit STAN sterben."""
    from . import tune
    if _get(app, TEMPO) or tune.running(app.cfg):
        return OpResult({"hinweis": "Läuft schon"})
    if not (app.cfg.config_path.parent / "llama.env").exists():
        raise OperationError("Der Modellserver ist hier nicht eingerichtet (llama.env fehlt)")
    if not shutil.which("systemd-run"):
        raise OperationError("systemd-run fehlt")
    _log(app).parent.mkdir(parents=True, exist_ok=True)
    _log(app).write_text("", encoding="utf-8")
    r = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", "--on-active=30", f"--unit=stan-tempo-{int(time.time())}", "/bin/bash", "-c",
                        '"$1" -m stan.cli --config "$2" tune > "$3" 2>&1; echo "ENDE:$?" >> "$3"', "stan-tempo", sys.executable, str(app.cfg.config_path), str(_log(app))],
                       capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise OperationError(clip(r.stderr.strip(), 300) or "der Start wurde abgelehnt")
    _put(app, TEMPO, {"ts": time.time()})
    return OpResult({"hinweis": "Beginnt in einer halben Minute und dauert 10 bis 20 Minuten. Solange ist das Modell aus; was der Owner schreibt, wird danach beantwortet. Das Ergebnis kommt von selbst."})


# ---------------- Backup ----------------
def _care(app, a, scope):
    """Backup jetzt machen oder das letzte probehalber zurückholen."""
    from .backup import BackupError, check_target
    try:
        check_target(app)
    except BackupError as exc:
        raise OperationError(str(exc)) from exc
    key = "backup:probe" if a.get("pruefen") else "backup:jetzt"
    if app.ledger.under_way(key):
        return OpResult({"hinweis": "Läuft schon"})
    app.ledger.add("backup", {"melden": True, "pruefen": bool(a.get("pruefen"))}, priority=3, dedupe_key=key)
    return OpResult({"hinweis": "Läuft im Hintergrund, das Ergebnis kommt von selbst."})


def backup(app, payload: dict, run) -> tuple[dict, str]:
    """Für den Hintergrund: (Ergebnis, Meldung an den Owner). run: macht das Backup über den Executor."""
    from .backup import BackupError, restore_test
    if payload.get("pruefen"):
        app.layout.tmp.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=app.layout.tmp, prefix="probe-") as d:
            try:
                r = restore_test(app, str(Path(d) / "backup"))
            except (BackupError, OSError, subprocess.TimeoutExpired) as exc:
                return {"error": str(exc)}, f"Das Backup ließ sich nicht zurückholen: {str(exc)[:300]}"
        return r, (f"Backup geprüft: {r['archive']} lässt sich zurückholen, alle {r['manifests_checked']} Dokumente sind unversehrt." if r["ok"]
                   else f"Im Backup {r['archive']} sind {r['hash_mismatches']} von {r['manifests_checked']} Dokumenten beschädigt oder fehlen.")
    res = run()
    if not res.ok:
        return {"error": res.message}, f"Backup fehlgeschlagen: {res.message[:300]}"
    return {"archive": res.data.get("archive")}, f"Backup fertig: {res.data.get('archive')}." if payload.get("melden") else ""


# ---------------- Freigaben, Suche ----------------
def _withdraw(app, a, scope):
    """Offene Freigaben zurückziehen: Damit passiert nichts mehr. Erteilen kann sie nur der Owner."""
    codes = [c.upper() for c in a["codes"]]
    found = {x.short_code: x for x in app.approvals.pending()}
    gone = app.approvals.withdraw([found[c].approval_id for c in codes if c in found], "auf Wunsch")
    if not gone:
        raise OperationError("Unter diesen Codes ist nichts offen" + (f". Offen: {', '.join(found)}" if found else ". Es wartet gar keine Freigabe"))
    left = [c for c in found if c not in {x.short_code for x in gone}]
    return OpResult({"zurückgezogen": [f"{x.short_code} {x.summary}" for x in gone], "noch_offen": left or "keine",
                     **({"unbekannt": bad} if (bad := [c for c in codes if c not in found]) else {})}, target_ref="approvals")


def _index(app, a, scope):
    """Suche neu aufbauen und alles noch einmal lesen, was beim ersten Mal nicht lesbar war."""
    again = app.documents.reparse_unread(scope)
    return OpResult({**app.search(scope).rebuild(), **({"jetzt_lesbar": again} if again else {})}, target_ref=f"db/search/{scope}.sqlite")


def register(ex) -> None:
    def op(name, fn, props=None, required=(), **kw):
        ex.register(Operation(name, {"type": "object", "additionalProperties": False, "required": list(required), "properties": props or {}}, fn, roles={"owner", "runtime"}, **kw))
    op("approval.withdraw", _withdraw, {"codes": {"type": "array", "minItems": 1, "maxItems": 30, "items": {"type": "string", "pattern": r"^[A-Za-z2-9]{5}$"}}}, ["codes"],
       allowed_during_stop=True, side_effects=["offene Freigabe verfällt"])
    op("self.restart", _restart, {"dienst": {"enum": list(UNITS)}}, ["dienst"], approval=below(OWN), describe=lambda app, a, s: (f"{UNITS[a['dienst']]} neu starten", "Danach läuft alles weiter wie vorher."),
       side_effects=["Neustart"])
    op("self.tempo", _tempo, approval=below(DIRECT), describe=lambda app, a, s: ("Tempo ausmessen", "Das Modell ist dafür 10 bis 20 Minuten aus."), side_effects=["Modell steht"])
    op("self.backup", _care, {"pruefen": {"type": "boolean"}}, approval=below(ORDERED), side_effects=["Backupmedium"])
    op("self.reindex", _index, repeatable=True, side_effects=["db/search"])


# ---------------- Werkzeug ----------------
SHOW = {"briefing", "woche", "rueckblick"}  # fertige Texte: stehen unverändert unter der Antwort, statt Wort für Wort abgeschrieben zu werden


def text(app, was: str) -> tuple[str, str]:
    """(fürs Gespräch und den Verlauf, dazu nur für die Augen des Owners): Kairos-Daten bleiben aus dem Verlauf draußen."""
    if was == "briefing":
        from .briefing import build_briefing
        return build_briefing(app), app.kairos.briefing_section()
    if was == "woche":
        from .weekly import build_week
        return build_week(app), app.kairos.week_section()
    from .reflection import build_reflection
    return build_reflection(app)[1], ""

