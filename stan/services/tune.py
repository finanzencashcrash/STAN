"""`stan tune`: misst auf diesem PC, mit welchen Einstellungen das Sprachmodell am schnellsten ist, und übernimmt die besten.

Verändert wird nur, wie gerechnet wird (Kerne, Portionsgröße, Vorausraten aus schon Geschriebenem), nie das Modell oder seine Genauigkeit.
Was am schnellsten ist, hängt an Prozessor, Speicher und llama.cpp-Version. Deshalb wird gemessen statt geraten.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import statistics
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

import httpx

UNIT = "stan-llm"
GAIN = 1.03  # darunter ist es Messrauschen
# Eine übliche Nachricht an STAN: so viel ist neu zu lesen und zu schreiben, und so viel vom Geschriebenen stand vorher schon da (Kennungen, Zitate, Felder)
READ, WRITE, REPEATED = 255, 63, 0.3
TOPICS = ("Terminplan", "Budget", "Risiko", "Lieferant", "Prüfung", "Vertrag", "Mietwohnung", "Fahrrad")


@dataclass(frozen=True)
class Setup:
    threads: int
    batch_threads: int
    extra: tuple[str, ...]

    def opt(self, *names: str) -> str | None:
        for i, x in enumerate(self.extra):
            if x in names and i + 1 < len(self.extra):
                return self.extra[i + 1]
        return None

    def with_opt(self, names: tuple[str, ...], *new: str) -> Setup:
        """Eine Einstellung ersetzen (oder mit leerem new entfernen)."""
        out, skip = [], False
        for x in self.extra:
            if skip:
                skip = False
            elif x in names:
                skip = True
            else:
                out.append(x)
        return replace(self, extra=(*out, *new))


@dataclass
class Speed:
    read: float
    write: float
    repeat: float

    @property
    def message(self) -> float:
        """Sekunden für eine übliche Nachricht."""
        return READ / self.read + WRITE * ((1 - REPEATED) / self.write + REPEATED / self.repeat)


def read_env(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if m := re.match(r"\s*([A-Z_]+)=(.*)$", line):
            out[m[1]] = " ".join(shlex.split(m[2], comments=True))
    return out


def write_env(path: Path, values: dict[str, str]) -> Path:
    """Nur die genannten Zeilen ändern; die alte Fassung bleibt daneben liegen."""
    old = path.with_name(path.name + ".vorher")
    shutil.copy2(path, old)
    lines, left = [], dict(values)
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*([A-Z_]+)=", line)
        if m and m[1] in values:
            if m[1] in left:
                lines.append(f'{m[1]}="{left.pop(m[1])}"')
        else:
            lines.append(line)
    lines += [f'{k}="{v}"' for k, v in left.items()]
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    shutil.copymode(path, tmp)
    os.replace(tmp, path)
    return old


def cores() -> int:
    """Echte Kerne, ohne die doppelt gezählten."""
    try:
        seen = {Path(p).read_text().strip() for p in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/topology/thread_siblings_list")}
    except OSError:
        seen = set()
    return len(seen) or max(1, (os.cpu_count() or 2) // 2)


def steps(knows: str) -> list[tuple[str, list]]:
    """Was der Reihe nach probiert wird; jede Stufe geht von der bis dahin besten Einstellung aus. knows = Hilfetext des Servers."""
    n, every = cores(), os.cpu_count() or 1
    ub, spec = ("-ub", "--ubatch-size"), ("--spec-type",)
    out = [("Kerne beim Schreiben", [lambda s, t=t: replace(s, threads=t) for t in sorted({max(1, n - 2), max(1, n - 1), n})]),
           ("Kerne beim Lesen", [lambda s, t=t: replace(s, batch_threads=t) for t in sorted({n, every})])]
    if "--ubatch-size" in knows:
        out.append(("Portionsgröße", [lambda s, u=u: s.with_opt(ub, "-ub", str(u)) for u in (128, 256)]))  # über 512 bliebe STAN bei Zwischenfragen zu lange blockiert
    if "--spec-type" in knows:
        kinds = [k for k in ("ngram-mod", "ngram-map-k", "ngram-simple", "draft-mtp") if k in knows]
        out.append(("Vorausraten", [lambda s, k=k: s.with_opt(spec, "--spec-type", k) for k in kinds]))
    return out


def _text(seed: int, n: int) -> str:
    return "\n".join(f"{i}. {TOPICS[(i * 5 + seed) % 8]} {seed}-{i * 37 % 1000}: Bis zum {i % 28 + 1}.{(i + seed) % 12 + 1}. klären, Aufwand {i * 13 % 90 + 5} Euro, "
                     f"danach {TOPICS[(i * 3 + seed + 1) % 8]} prüfen." for i in range(1, n + 1))


class Server:
    """Ein eigener Modellserver mit einer Einstellung, auf einem freien Anschluss."""

    def __init__(self, env: dict[str, str], setup: Setup, patience: float = 240):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.argv = [env["LLAMA_BIN"], "-m", env["LLAMA_MODEL"], "--host", "127.0.0.1", "--port", str(self.port), "-c", env.get("LLAMA_CTX", "32768"),
                     "--parallel", env.get("LLAMA_PARALLEL", "2"), "-t", str(setup.threads), "-tb", str(setup.batch_threads), "-b", "512", "--jinja",
                     "-fa", "auto", "-ngl", "0", *setup.extra]
        self.patience = patience
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", timeout=600, trust_env=False)

    def __enter__(self) -> Server | None:
        self.p = subprocess.Popen(self.argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        end = time.monotonic() + self.patience
        while time.monotonic() < end and self.p.poll() is None:
            try:
                if self.http.get("/health").status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        self.close()
        return None  # kennt die Einstellung nicht oder startet nicht

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self.http.close()
        if self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(20)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()

    def ask(self, prompt: str, n: int) -> dict:
        r = self.http.post("/completion", json={"prompt": prompt, "n_predict": n, "temperature": 0, "ignore_eos": True, "cache_prompt": False})
        r.raise_for_status()
        return r.json()["timings"]

    def measure(self, rounds: int = 2) -> Speed:
        read, write, repeat = [], [], []
        self.ask("Hallo", 4)  # erste Anfrage lädt noch nach
        for i in range(rounds):
            a = self.ask(_text(i, 28) + "\n\nErkläre in eigenen Worten, wie man so eine Liste sinnvoll abarbeitet:\n", 90)
            rows = _text(i + 50, 12)
            b = self.ask(f"Liste:\n{rows}\n\nDieselbe Liste noch einmal, Wort für Wort:\n{rows.splitlines()[0]}\n", 160)
            read += [a["prompt_per_second"]]
            write += [a["predicted_per_second"]]
            repeat += [b["predicted_per_second"]]
        return Speed(*(statistics.median(x) for x in (read, write, repeat)))


def search(start: Setup, knows: str, measure, say=print) -> tuple[Setup, Speed, Speed]:
    """Stufe für Stufe das Beste behalten. measure(setup) -> Speed | None."""
    first = measure(start)
    if not first:
        raise RuntimeError("Mit der jetzigen Einstellung startet das Modell nicht: journalctl --user -u stan-llm -n 30")
    say(f"  {'jetzt':<34}{_line(first)}")
    best, speed, seen = start, first, {start}
    for title, changes in steps(knows):
        base = best
        for change in changes:
            s = change(base)
            if s in seen:
                continue
            seen.add(s)
            label = title + ": " + (s.opt("--spec-type") or "" if title == "Vorausraten" else s.opt("-ub") or "" if title == "Portionsgröße" else str(s.threads if "Schreiben" in title else s.batch_threads))
            got = measure(s)
            better = bool(got) and got.message * GAIN < speed.message
            say(f"  {label:<34}{_line(got) if got else 'geht mit dieser Version nicht'}{'  besser' if better else ''}")
            if better:
                best, speed = s, got
    if best != start and (again := measure(best)):  # ein Ausreißer darf nichts verstellen
        speed = again
        if speed.message * GAIN >= first.message:
            return start, first, first
    return best, first, speed


def _line(s: Speed) -> str:
    return f"liest {s.read:>5.0f}/s  schreibt {s.write:>5.1f}/s  Bekanntes {s.repeat:>5.1f}/s  übliche Nachricht {s.message:>5.1f} s"


def _systemctl(*args: str) -> int:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, timeout=120).returncode
    except (OSError, subprocess.SubprocessError):
        return 1


def mark(cfg) -> Path:
    return cfg.config_path.parent / "tune.pid"


def running(cfg) -> bool:
    """Misst gerade jemand? Dann ist das Modell mit Absicht aus."""
    try:
        os.kill(int(mark(cfg).read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


def tidy(cfg) -> None:
    """Wurde eine Messung hart beendet (Strom weg, abgeschossen), bleibt das Modell sonst aus."""
    if mark(cfg).exists() and not running(cfg):
        mark(cfg).unlink(missing_ok=True)
        _systemctl("start", UNIT)


def tune(cfg, *, keep: bool = True, say=print, server=Server) -> dict:
    path = cfg.config_path.parent / "llama.env"
    if not path.exists():
        raise RuntimeError(f"{path} fehlt. Der Modellserver ist hier nicht eingerichtet.")
    if running(cfg):
        raise RuntimeError("Es wird schon gemessen.")
    env = read_env(path)
    if missing := [k for k in ("LLAMA_BIN", "LLAMA_MODEL") if not Path(env.get(k) or "/fehlt").is_file()]:
        raise RuntimeError(f"In {path} stimmt nicht: {', '.join(missing)}")
    helped = subprocess.run([env["LLAMA_BIN"], "--help"], capture_output=True, text=True, timeout=60)
    n = cores()
    start = Setup(int(env.get("LLAMA_THREADS") or n), int(env.get("LLAMA_THREADS_BATCH") or n), tuple(env.get("LLAMA_EXTRA", "").split()))

    def measure(s: Setup) -> Speed | None:
        try:
            with server(env, s) as srv:
                return srv.measure() if srv else None
        except (httpx.HTTPError, KeyError, ZeroDivisionError):
            return None
    was_on = _systemctl("is-active", "--quiet", UNIT) == 0
    mark(cfg).write_text(str(os.getpid()))
    try:
        if was_on:
            say("Das Modell wird angehalten. Nachrichten an STAN gehen nicht verloren, er antwortet danach.")
            _systemctl("stop", UNIT)
        best, before, after = search(start, helped.stdout + helped.stderr, measure, say)
        changed = best != start
        if changed and keep:
            write_env(path, {"LLAMA_THREADS": str(best.threads), "LLAMA_THREADS_BATCH": str(best.batch_threads), "LLAMA_EXTRA": " ".join(best.extra)})
    finally:
        mark(cfg).unlink(missing_ok=True)
        if was_on:
            _systemctl("start", UNIT)
    return {"vorher": before, "nachher": after, "geändert": changed and keep, "einstellung": best}


def report(r: dict) -> str:
    a, b, s = r["vorher"], r["nachher"], r["einstellung"]
    if not r["geändert"]:
        return f"Die jetzige Einstellung ist schon die schnellste: rund {a.message:.1f} s für eine übliche Nachricht."
    return (f"Übernommen: {s.threads} Kerne beim Schreiben, {s.batch_threads} beim Lesen, Zusätze: {' '.join(s.extra) or 'keine'}\n"
            f"Übliche Nachricht: {a.message:.1f} s → {b.message:.1f} s ({a.message / b.message:.2f}-mal so schnell). Die alte Einstellung liegt in llama.env.vorher.")


def save(cfg, r: dict) -> None:
    out = Path(cfg.root) / "implementation" / "reports" / f"tune-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"vorher": vars(r["vorher"]), "nachher": vars(r["nachher"]), "einstellung": vars(r["einstellung"]), "geändert": r["geändert"]}, ensure_ascii=False, indent=2))
