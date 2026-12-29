"""Zugriff auf den eigenen Rechner: Befehle, Dateien, Ordner.

Vier allgemeine Werkzeuge statt vieler einzelner: Wofür es nichts Eigenes gibt, geht es darüber. Was erlaubt ist, entscheidet nicht der
Wortlaut eines Befehls, sondern das Betriebssystem:

- Nachsehen läuft in einem abgeschotteten Bereich (bubblewrap): alles lesbar, nichts beschreibbar, kein Netz, keine Verbindung zu
  laufenden Programmen. Ein Befehl, der dort doch etwas ändern will, scheitert.
- Was der Owner selbst beauftragt, läuft ohne Rückfrage mit seinen vollen Rechten.
- Hat STAN in dem Lauf vorher Fremdes gelesen (Mail, Webseite) oder arbeitet er nach Zeitplan, laufen ändernde Befehle im Arbeitsbereich: ebenfalls ohne
  Rückfrage, aber nur in den sichtbaren Ordnern des Owners und ohne Netz. So kann eine präparierte Mail weder etwas hinausschicken noch das
  System verändern. Reicht das nicht, fragt STAN nach dem vollen Zugriff, gebunden an genau diesen Befehl.
  Gefragt wird je Auftrag nur einmal: Das „ja“ gilt auch für seine weiteren Schritte auf dem PC, nicht für den nächsten Auftrag.
- pc.ask: true fragt vor jedem ändernden Befehl.
- Dateien schreiben geht direkt, die alte Fassung liegt vorher in der Sicherung.
- Passwörter, Schlüssel, Browser-Profile und STANs eigene Zugänge und Freigaben bleiben in jedem Fall unsichtbar (pc.private).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time
from functools import cached_property
from pathlib import Path

from ..ops import undo
from ..ops.executor import Operation, OperationError, OpResult
from ..ops.journal import outside
from ..ops.trust import DIRECT, LEVEL, PC_FREE
from ..procs import finish
from ..util import atomic_write_bytes, changing, clip, iso, sha256_bytes
from ..wache import ROOM, Guarded

PRIVATE_DIRS = (".ssh", ".gnupg", ".local/share/keyrings", ".password-store", ".aws", ".kube", ".docker/config.json", ".netrc", ".git-credentials", ".config/gh",
                ".config/borg", ".mozilla", ".thunderbird", ".config/google-chrome", ".config/chromium", ".config/BraveSoftware",
                ".config/microsoft-edge", "snap/firefox", "snap/chromium", "snap/brave", "snap/thunderbird")
READ_ONLY = ("Read-only file system", "Das Dateisystem ist nur lesbar")
MAX_OUTPUT, MAX_FILE = 300_000, 60 * 1024 * 1024


class PCError(Exception):
    pass


class PC:
    def __init__(self, app):
        self.app, self.cfg = app, app.cfg.pc

    @property
    def home(self) -> Path:
        return Path.home()

    def private(self) -> list[Path]:
        own = [self.app.cfg.root, self.app.cfg.config_dir]
        return [p.resolve() for p in [*own, *(self.home / d for d in (*PRIVATE_DIRS, *self.cfg.private))] if p.exists()]

    def path(self, raw: str) -> Path:
        """Echter Ort (Verknüpfungen aufgelöst). Geschütztes gibt es nicht."""
        p = Path(raw.strip()).expanduser()
        p = (p if p.is_absolute() else self.home / p).resolve()
        if p == self.app.cfg.config_path.resolve():  # die eigenen Einstellungen darf er lesen und auf Wunsch ändern, Zugangsdaten stehen in secrets.env
            return p
        if any(p == x or x in p.parents for x in self.private()):
            raise PCError(f"{raw} ist geschützt (Zugangsdaten, Browser-Profil oder STANs eigener Speicher)")
        return p

    # ---------- Befehle ----------
    @cached_property
    def sandbox(self) -> str | None:
        exe = shutil.which("bwrap")
        if not exe:
            return None
        try:
            ok = subprocess.run([exe, *self._look_only(), "true"], capture_output=True, timeout=15).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        return exe if ok else None

    @staticmethod
    def _look_only() -> list[str]:
        # /run und /tmp leer: Dort liegen die Sockets, über die man laufende Programme (systemd, Docker, Desktop) fernsteuern könnte
        return ["--ro-bind", "/", "/", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run", "--unshare-pid", "--ro-bind", "/proc", "/proc",
                "--unshare-net", "--unshare-ipc", "--new-session", "--die-with-parent"]

    def work_folders(self) -> list[Path]:
        """Wo im Arbeitsbereich geschrieben werden darf: die sichtbaren Ordner des Owners, nichts, woraus Programme starten."""
        from ..services.about import repo
        own, code = self.private(), repo() or Path(__file__).resolve().parents[2]
        return [x for x in sorted(self.home.resolve().iterdir()) if x.is_dir() and not x.is_symlink() and not x.name.startswith(".") and x.name not in ("bin", "snap", "go")
                and x != code and x not in code.parents and os.access(x, os.W_OK) and not any(x == p for p in own)]

    def _hide(self) -> list[str]:
        hide = []
        for p in self.private():
            hide += ["--tmpfs", str(p), "--remount-ro", str(p)] if p.is_dir() else ["--ro-bind", "/dev/null", str(p)]
        return hide

    def veil(self, argv: list[str]) -> list[str]:
        """Ein fremdes Programm normal laufen lassen, nur ohne Blick auf Zugangsdaten, Browserprofile und STANs eigenen Speicher."""
        return [self.sandbox, "--bind", "/", "/", "--dev-bind", "/dev", "/dev", *self._hide(), "--die-with-parent", *argv] if self.sandbox else argv

    def _argv(self, command: str, change: bool, area: bool = False, swap: list[str] = ()) -> list[str]:
        if not self.sandbox:
            return ["/bin/bash", "-c", command]
        hide = self._hide()
        base = ["--bind", "/", "/", "--dev-bind", "/dev", "/dev"] if change and not area else self._look_only()
        if area:
            base += [y for x in self.work_folders() for y in ("--bind", str(x), str(x))]
        return [self.sandbox, *base, *hide, *swap, "/bin/bash", "-c", command]

    def run(self, command: str, folder: str | None, change: bool, area: bool = False, minutes: int | None = None, swap: list[str] = ()) -> dict:
        if (area or not change) and not self.sandbox:
            raise PCError("Ohne bubblewrap gibt es keinen abgeschotteten Lesemodus")
        cwd = self.path(folder or "~")
        if not cwd.is_dir():
            raise PCError(f"Ordner {folder} gibt es nicht")
        keep = ("HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL") + (("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "SSH_AUTH_SOCK") if change and not area else ())
        env = {k: os.environ[k] for k in keep if k in os.environ} | {"HOME": str(self.home), "TERM": "dumb", "PAGER": "cat"}  # nie STANs eigene Zugangsdaten
        started, limit = time.monotonic(), minutes * 60 if minutes else self.cfg.timeout_s
        p = subprocess.Popen(self._argv(command, change, area, swap), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             start_new_session=True)
        got, size = [], [0]

        def drain():
            while chunk := p.stdout.read1(65536):
                if size[0] < MAX_OUTPUT:
                    got.append(chunk)
                size[0] += len(chunk)
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        note = ""
        while p.poll() is None:
            if time.monotonic() - started > limit or self.app.stop.active():
                note = "Angehalten (STOP)." if self.app.stop.active() else f"Nach {limit} s abgebrochen. Braucht der Befehl länger: minuten angeben."
                break
            time.sleep(0.05)
        if note or not change or area:
            finish(p)
        code = p.wait()
        reader.join(1 if change else 5)  # ein im Hintergrund gestartetes Programm darf weiterlaufen und hält die Ausgabe offen
        out = b"".join(got)[:MAX_OUTPUT].decode("utf-8", "replace").strip()
        if size[0] > MAX_OUTPUT:
            note += f" Ausgabe nach {MAX_OUTPUT} Zeichen abgeschnitten."
        if not change and any(x in out for x in READ_ONLY):
            note += " Das war der Lesemodus. Zum Ändern mit aendern=true aufrufen."
        elif area and code:
            note += (" Hier galt der Arbeitsbereich: kein Netz, schreiben nur in " + ", ".join(x.name for x in self.work_folders()) + ". Lag es daran, denselben Befehl mit "
                     "voll=true aufrufen; der Owner wird dann gefragt.")
        elif change and any(x in out for x in ("no new privileges", "snap-confine", "effective uid is not 0")):
            note += " Snap-Programme und Ähnliches starten so: systemd-run --user --wait --pipe --collect <befehl>."
        return {"exit": code if not note.startswith(("Nach", "Ang")) else "abgebrochen", "ausgabe": out or "(keine Ausgabe)", **({"hinweis": note.strip()} if note else {})}

    # ---------- Dateien ----------
    def read(self, raw: str) -> str:
        p = self.path(raw)
        if p.is_dir():
            rows = []
            for x in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                try:
                    st = x.stat()
                    rows.append(f"{x.name}/" if x.is_dir() else f"{x.name} ({st.st_size:,} Byte, {time.strftime('%d.%m.%Y %H:%M', time.localtime(st.st_mtime))})".replace(",", "."))
                except OSError:
                    rows.append(f"{x.name} (nicht lesbar)")
            return f"Ordner {p}, {len(rows)} Einträge\n" + "\n".join(rows)
        data = self.bytes(p)
        from ..documents.parsers import ParseError, parse, sniff_kind
        try:
            if sniff_kind(data, p.name) == "text":
                return data.decode("utf-8", "replace")
            d = parse(data, p.name)
        except ParseError as exc:
            raise PCError(f"{p.name}: {exc}") from exc
        tables = [f"Tabelle {t.name}\n" + "\n".join(" | ".join("" if v is None else str(v) for v in r) for r in [t.columns, *t.rows]) for t in d.tables]
        return "\n\n".join([s.text for s in d.segments] + tables) or "Kein Text enthalten"

    def keep(self, name: str, data: bytes) -> Path:
        """Eine Datei, die STAN nicht selbst lesen kann (ZIP, Video, Programmdatei …), sichtbar ablegen statt sie wegzuwerfen."""
        from ..documents.pipeline import safe_filename
        folder = self.home / "Downloads" / "STAN"
        folder.mkdir(parents=True, exist_ok=True)
        base = folder / safe_filename(name)
        p, n = base, 1
        while p.exists() and p.read_bytes() != data:
            n += 1
            p = base.with_name(f"{base.stem} ({n}){base.suffix}")
        atomic_write_bytes(p, data, mode=0o600)
        return p

    def bytes(self, p: Path) -> bytes:
        if not p.exists():
            raise PCError(f"{p} gibt es nicht")
        if not p.is_file():
            raise PCError(f"{p} ist keine normale Datei")
        if p.stat().st_size > MAX_FILE:
            raise PCError(f"{p.name} ist zu groß ({p.stat().st_size // 1024 // 1024} MB)")
        return p.read_bytes()

    def sensitive(self, p: Path) -> bool:
        """Ein Schreiben hier könnte später Programme starten oder STAN selbst verändern: nur mit „ja“."""
        from ..services.about import repo
        home = self.home.resolve()
        if home not in p.parents:
            return True
        code = repo() or Path(__file__).resolve().parents[2]
        return (any(x.startswith(".") for x in p.relative_to(home).parts) or code in p.parents or p.suffix == ".desktop"
                or p.is_file() and os.access(p, os.X_OK))

    def before(self, p: Path) -> bytes | None:
        """Die zuletzt gesicherte Fassung einer Datei."""
        for log in sorted((self.app.cfg.root / "pc-sicherung").glob("*/liste.txt"), reverse=True):
            for line in reversed(log.read_text(encoding="utf-8").splitlines()):
                stamp, _, rest = line.partition(" ")
                kept, _, where = rest.partition(" <- ")
                if where == str(p) and (log.parent / kept).is_file():
                    return (log.parent / kept).read_bytes()
        return None

    def write(self, p: Path, text: str | bytes) -> str | None:
        """Schreiben mit Sicherung der alten Fassung. Gibt den Ort der Sicherung zurück."""
        undo.file(p)
        changing(p)
        saved = None
        if p.exists():
            old = self.bytes(p)
            keep = self.app.cfg.root / "pc-sicherung" / iso()[:10] / f"{sha256_bytes(old)[:12]}-{p.name}"
            keep.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_write_bytes(keep, old)
            (keep.parent / "liste.txt").open("a").write(f"{iso()} {keep.name} <- {p}\n")
            saved = str(keep)
        atomic_write_bytes(p, text if isinstance(text, bytes) else text.encode("utf-8"), mode=p.stat().st_mode & 0o7777 if p.exists() else 0o644)
        return saved


# ---------------- Operationen ----------------
def _unasked(app) -> bool:
    """Darf ohne Rückfrage geändert werden? Nur wenn der Owner das so eingestellt hat und es direkt sein Auftrag ist oder er in diesem Auftrag schon „ja“ dazu gesagt hat."""
    return not app.cfg.pc.ask and (LEVEL.get() >= DIRECT or PC_FREE.get())


BROKE_ITSELF = "Damit würde STAN nicht mehr richtig laufen, sein Programmordner ist deshalb wie vorher: {}\nGehören mehrere Dateien zusammen, ändere sie in einem Befehl."


def _call(fn, *a):
    try:
        return fn(*a)
    except (PCError, OSError) as exc:
        raise OperationError(str(exc)) from exc


def _own_program(app) -> Guarded:
    from ..services.about import repo
    return Guarded(repo(), app.cfg.root / ROOM if app.pc.sandbox else None)


def _shell(app, a, scope):
    change, area = bool(a.get("aendern")), bool(a.get("bereich"))
    own = _own_program(app) if change and not area else None  # im Arbeitsbereich ist der Programmordner ohnehin nur lesbar
    try:
        out = outside(lambda: _call(app.pc.run, a["befehl"], a.get("ordner"), change, area, a.get("minuten"), own.swap() if own else ()), harmless=not change)
        why = own.settle() if own else ""
    finally:
        if own:
            own.close()
    if why:
        raise OperationError(f"{BROKE_ITSELF.format(why)}\nAusgabe des Befehls:\n{clip(out['ausgabe'], 1500)}")
    return OpResult(out, target_ref="pc")


def _shell_describe(app, a, scope):
    return "Befehl auf dem PC ausführen", f"{a['befehl']}\n(in {a.get('ordner') or 'deinem persönlichen Ordner'})"


def _target(app, a, scope) -> Path:
    """Wohin geschrieben wird. Ein Dokument in einen Ordner gelegt behält seinen Namen."""
    p = _call(app.pc.path, a["pfad"])
    if a.get("aus") and (p.is_dir() or a["pfad"].endswith("/")):
        m = app.documents.manifest(scope, a["aus"]) or {}
        p = p / (m.get("filename") or a["aus"])
    return p


WHO = ("owner_numbers", "shared_contacts", "allow_groups", "self_chat")


def _checked(app, p: Path, data: str) -> None:
    """Einstellungen, mit denen STAN nicht mehr startet, gar nicht erst schreiben."""
    from ..config import load_config
    fd, name = tempfile.mkstemp(suffix=".yaml", dir=p.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        new = load_config(name)
        if odd := [x for x in new.odd if x not in load_config(app.cfg.config_path).odd]:
            raise OperationError(f"Das gilt so nicht, nichts geändert: {'; '.join(odd)}")
        if any(getattr(new.whatsapp, k) != getattr(app.cfg.whatsapp, k) for k in WHO) or new.web.password_hash != app.cfg.web.password_hash:
            raise OperationError("Wer Besitzer ist und wer schreiben darf, ändere ich nicht in den Einstellungen. Andere Personen mit eigenem Bereich: Werkzeug person was=anlegen")
    except OperationError:
        raise
    except Exception as exc:
        raise OperationError(f"So startet STAN nicht mehr, nichts geändert: {str(exc)[:300]}") from exc
    finally:
        os.unlink(name)


def _new_text(app, a, scope="owner") -> tuple[Path, str | bytes]:
    """Ziel und neuer Inhalt. Läuft auch vor der Freigabe: Was nicht geht, wird gar nicht erst gefragt."""
    p, text = _content(app, a, scope)
    if p == app.cfg.config_path.resolve():
        _checked(app, p, text if isinstance(text, str) else text.decode("utf-8", "replace"))
    return p, text


def _content(app, a, scope) -> tuple[Path, str | bytes]:
    from ..documents.ops import apply_edits
    p = _target(app, a, scope)
    if a.get("zurueck"):
        old = app.pc.before(p)
        if old is None:
            raise OperationError(f"Von {p} ist keine frühere Fassung gesichert")
        return p, old
    if a.get("aus"):
        m = app.documents.manifest(scope, a["aus"])
        if not m:
            raise OperationError(f"Dokument {a['aus']} gibt es nicht")
        return p, app.documents.original(scope, a["aus"])[1]
    if a.get("inhalt") is None and not p.exists():
        if not a.get("anhaengen"):
            raise OperationError(f"{p} gibt es nicht. Neue Datei: inhalt angeben")
        return p, a["anhaengen"]
    if a.get("inhalt") is not None:
        return p, a["inhalt"]
    data = _call(app.pc.bytes, p)
    try:
        old = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OperationError("Keine Textdatei. Word, Excel oder PDF: mit pc_read ablegen=true übernehmen oder mit einem Programm über pc_shell ändern") from exc
    return p, apply_edits(old, a, gap="\n")


def _write(app, a, scope):
    p, text = _new_text(app, a, scope)
    own = p == app.cfg.config_path.resolve()
    from ..services.about import repo
    if (root := repo()) and root / "stan" in p.parents:  # das eigene Programm: erst in einer Kopie probieren
        if why := Guarded(root, app.cfg.root / ROOM).rejects(str(p.relative_to(root / "stan")), text if isinstance(text, bytes) else text.encode("utf-8")):
            raise OperationError(BROKE_ITSELF.format(why))
    saved = _call(app.pc.write, p, text)
    return OpResult({"pfad": str(p), "byte" if isinstance(text, bytes) else "zeichen": len(text), **({"alte_fassung": "gesichert, zurückholen mit zurueck=true"} if saved else {}),
                     **({"hinweis": "Gilt nach dem Neustart: selbstkontrolle was=neustart dienst=stan, deine Antwort geht vorher raus."} if own else {})},
                    target_ref=f"pc:{p}")


def _write_state(app, a, scope):
    p = _target(app, a, scope)
    return f"pc:{p}", sha256_bytes(p.read_bytes()) if p.is_file() else None


def _write_describe(app, a, scope):
    p, text = _new_text(app, a, scope)
    return f"{p} {'ändern' if p.exists() else 'anlegen'}", text if isinstance(text, str) else "frühere Fassung zurückholen" if a.get("zurueck") else f"Inhalt: {a['aus']}, {len(text)} Byte"


def register(ex) -> None:
    text = {"type": "string", "maxLength": 200_000}
    ex.register(Operation("pc.shell", {
        "type": "object", "additionalProperties": False, "required": ["befehl"], "properties": {
            "befehl": {"type": "string", "minLength": 1, "maxLength": 8000}, "ordner": {"type": ["string", "null"], "maxLength": 1000}, "aendern": {"type": "boolean"},
            "bereich": {"type": "boolean"}, "minuten": {"type": "integer", "minimum": 1, "maximum": 1440}}},
        _shell, roles={"owner", "runtime"}, approval=lambda app, a, scope, role: bool(a.get("aendern")) and not a.get("bereich") and not _unasked(app), external=True,
        describe=_shell_describe, side_effects=["Befehl auf dem PC"]))
    ex.register(Operation("pc.write", {
        "type": "object", "additionalProperties": False, "required": ["pfad"], "properties": {
            "pfad": {"type": "string", "minLength": 1, "maxLength": 1000}, "inhalt": text, "anhaengen": text, "aus": {"type": "string", "pattern": r"^D\d{1,7}$"}, "zurueck": {"type": "boolean"},
            "ersetzen": {"type": "array", "maxItems": 40, "items": {"type": "object", "additionalProperties": False, "required": ["alt", "neu"],
                                                                    "properties": {"alt": {"type": "string", "minLength": 1}, "neu": {"type": "string"}}}}}},
        _write, roles={"owner", "runtime"}, approval=lambda app, a, scope, role: app.pc.sensitive(_target(app, a, scope)) and not _unasked(app),
        describe=_write_describe, target_state=_write_state, about=lambda a: f"datei:{a['pfad']}" if a.get("inhalt") is not None or a.get("aus") or a.get("zurueck") else None, side_effects=["Datei auf dem PC"]))
