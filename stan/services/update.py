"""„Update dich“: neue Fassung holen, neu starten, danach sagen, was neu ist.

deploy/update.sh startet STAN neu, läuft deshalb losgelöst von ihm (systemd-run). Ob es geklappt hat, liest danach der Uhr-Faden aus dem Protokoll,
entweder der neue STAN nach dem Neustart oder der alte, wenn die neue Fassung nicht startet und nichts übernommen wurde.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from ..ops.work import duty
from ..util import cell, clip
from .about import repo

KEY, GIVE_UP_S = "update:läuft", 30 * 60


class UpdateError(Exception):
    pass


def _git(root: Path, *args: str, timeout: int = 60) -> str:
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=timeout, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"git antwortet nicht ({type(exc).__name__})") from exc
    if r.returncode:
        raise UpdateError(clip((r.stderr or r.stdout).strip(), 300))
    return r.stdout.strip()


def stand() -> str:
    """Kennung der laufenden Fassung. Ohne git ist sie unbekannt, mehr nicht."""
    try:
        return _git(repo(), "log", "-1", "--format=%h") if repo() else "unbekannt"
    except UpdateError:
        return "unbekannt"


def _root() -> Path:
    root = repo()
    if not root or not (root / "deploy" / "update.sh").is_file() or not (root / ".git").exists():
        raise UpdateError("Ich finde den Ordner mit dem Programm (git) nicht")
    return root


def news(root: Path, since: str) -> list[str]:
    return [x for x in _git(root, "log", "--format=%s", f"{since}..@{{upstream}}").splitlines() if x]


def _state(app) -> dict | None:
    r = app.db.one("SELECT value FROM meta WHERE key=?", (KEY,))
    return cell(r["value"]) if r else None


def _save(app, key: str, value: str | None) -> None:
    with app.db.tx() as c:
        if value is None:
            c.execute("DELETE FROM meta WHERE key=?", (key,))
        else:
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))


def launch(root: Path, protocol: Path, *how: str) -> None:
    """update.sh losgelöst starten: Es beendet STAN und darf nicht mit ihm sterben."""
    if not shutil.which("systemd-run"):
        raise UpdateError("systemd-run fehlt")
    path = os.environ.get("PATH", "/usr/bin:/bin")
    node = Path.home() / ".config" / "stan" / "node.env"
    if node.is_file() and (m := re.search(r"STAN_NODE=(\S+)", node.read_text(encoding="utf-8"))):
        path = f"{Path(m[1]).parent}:{path}"
    r = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", f"--unit=stan-update-{int(time.time())}", f"--setenv=PATH={path}", "/bin/bash", "-c",
                        's="$1" p="$2"; shift 2; bash "$s" "$@" > "$p" 2>&1; echo "ENDE:$?" >> "$p"', "stan-update", str(root / "deploy" / "update.sh"), str(protocol), *how], capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise UpdateError(clip(r.stderr.strip(), 300) or "der Start wurde abgelehnt")


def take_over(app) -> None:
    """Was sich im Programmordner geändert hat, einbauen und neu starten, ohne etwas Neues zu holen. Laufende Arbeit geht danach weiter."""
    protocol = app.layout.implementation / "einbau.log"
    protocol.parent.mkdir(parents=True, exist_ok=True)
    launch(_root(), protocol, "--nur-einbauen")


def start(app) -> str:
    """Antwort an den Owner. Wirft UpdateError, wenn es nicht losgehen kann."""
    if (s := _state(app)) and time.time() - s["ts"] < GIVE_UP_S:
        return "Das Update läuft schon, ich melde mich gleich."
    root = _root()
    _git(root, "fetch", "--quiet", timeout=120)
    now, broken = _git(root, "rev-parse", "HEAD"), app.db.one("SELECT value FROM meta WHERE key='update:kaputt'")
    since = broken["value"] if broken else now  # letztes Mal nicht übernommen: Der Ordner ist weiter als das laufende Programm
    new = news(root, since)
    if not new:
        return f"Ich bin schon auf dem neuesten Stand ({now[:9]})."
    protocol = app.layout.implementation / "update.log"
    protocol.parent.mkdir(parents=True, exist_ok=True)
    protocol.write_text("", encoding="utf-8")
    _save(app, KEY, json.dumps({"ts": time.time(), "von": since, "neu": new[:12], "mehr": max(0, len(new) - 12)}))
    try:
        launch(root, protocol)
    except (UpdateError, OSError, subprocess.TimeoutExpired) as exc:
        _save(app, KEY, None)
        raise UpdateError(f"{exc}. Auf dem PC geht es mit: cd {root} && deploy/update.sh") from exc
    return f"Ich hole {len(new)} Neuerung{'en' if len(new) != 1 else ''} und starte dabei kurz neu. In ein paar Minuten melde ich mich; laufende Aufträge gehen danach weiter."


def finish(app) -> bool:
    """Ist ein angestoßenes Update durch? Dann berichten."""
    s = _state(app)
    if not s:
        return False
    protocol = app.layout.implementation / "update.log"
    text = protocol.read_text(encoding="utf-8", errors="replace") if protocol.exists() else ""
    m = re.search(r"^ENDE:(\d+)\s*$", text, re.M)
    if not m and time.time() - s["ts"] < GIVE_UP_S:
        return False
    if m and m[1] == "0":
        going = [t for t in app.ledger.unfinished(None).values() if t.kind in ("job", "work_list", "research", "skill_run") and t.status in ("ready", "running", "retry_wait")]
        out = f"Update fertig, ich laufe jetzt mit Stand {stand()}. Neu ist:\n" + "\n".join(f"• {x}" for x in s["neu"]) + (f"\n… und {s['mehr']} weitere" if s.get("mehr") else "")
        out += f"\n{len(going)} Auftr{'äge gehen' if len(going) != 1 else 'ag geht'} dort weiter, wo ich war." if going else ""
        with duty(app):
            _save(app, KEY, None)
            _save(app, "update:kaputt", None)
            app.channels.notify_owner(out, push="STAN: Update fertig")
        return True
    tail = "\n".join(x for x in text.splitlines() if x.strip() and not x.startswith("ENDE:"))[-600:]
    files = [app.selfcheck.report("Update fehlgeschlagen")]
    with duty(app):
        _save(app, KEY, None)
        _save(app, "update:kaputt", s["von"])
        app.channels.notify_owner("Das Update hat nicht geklappt, ich laufe mit der alten Fassung weiter." + (f" Die letzten Meldungen:\n{tail}" if tail else "") + "\nIm Anhang ist ein Fehlerbericht ohne private Inhalte, den du Claude schicken kannst.",
                                  push="STAN: Update fehlgeschlagen", files=files)
    return True
