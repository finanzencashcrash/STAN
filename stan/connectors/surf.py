"""Den Browser bedienen: Seiten öffnen, klicken, ausfüllen, herunterladen. Gelesen wird die Seite als Text, wie ein Vorleseprogramm sie sieht, nicht als Bild.

- Ein eigener, unsichtbarer Chrome mit leerem Profil: keine Anmeldungen und keine Cookies des Owners. Gesteuert wird er über @playwright/mcp (Microsoft).
- Er erreicht nur öffentliche Adressen über HTTPS, derselbe Filter wie beim Lesen von Webseiten. Router, llama-server und WhatsApp-Dienst bleiben unerreichbar.
- Nichts geht ungefragt an andere: Steht in einem Formular etwas, das eine Person oder Nachricht ausmacht (Adresse, Nummer, längerer Text, Datei), fragt der
  nächste Knopfdruck. Suchen, Filtern und Blättern bleiben frei.
- Eine Seite hat oft zehntausend Token, davon sind die meisten Gerüst. Das Modell bekommt nur Text und Bedienbares, nach einem Klick nur, was sich geändert hat:
  Auf der CPU ist Lesen die Zeit, auf die der Owner wartet.
"""

from __future__ import annotations

import itertools
import logging
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .. import procs
from ..ops.executor import ExternalUncertain, Operation, OperationError, OpResult
from ..ops.journal import outside
from . import browser
from .extensions import ExtensionError, Lost, node_path, unpack

log = logging.getLogger("stan.surf")

PACKAGE = "@playwright/mcp@0.0.88"  # feste Fassung: Neues kommt nur mit einem STAN-Update
Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
KEY = re.compile(r'^([\w/-]+)(?:\s+("(?:[^"\\]|\\.)*"|/.*?/(?=\s|$)))?((?:\s*\[[^\]]*\])*)$')
ROLES = {"link": "Link", "button": "Knopf", "textbox": "Feld", "searchbox": "Suchfeld", "combobox": "Auswahl", "listbox": "Auswahl", "checkbox": "Kästchen", "radio": "Option",
         "switch": "Schalter", "tab": "Reiter", "menuitem": "Menüpunkt", "slider": "Regler", "spinbutton": "Zahlenfeld", "option": "Eintrag"}
FIELDS = {"textbox", "searchbox", "combobox", "spinbutton", "slider"}
HARMLESS = {"link", "tab", "checkbox", "radio", "switch", "option", "menuitem", "combobox", "listbox", *FIELDS}  # drückt kein Formular ab
WIDE = 220


# ---------------- Seite verdichten ----------------
def _split(key: str) -> tuple[str, str, dict]:
    m = KEY.match(key.strip())
    if not m:
        return "text", key, {}
    name = m[2] or ""
    if name.startswith('"'):
        name = re.sub(r"\\(.)", r"\1", name[1:-1])
    marks = {}
    for x in re.findall(r"\[([^\]]*)\]", m[3] or ""):
        k, _, v = x.partition("=")
        marks[k] = v or True
    return m[1], name, marks


def _join(parts: list[str]) -> str:
    parts = [p for p in parts if p]
    return (" " if all("\n" not in p for p in parts) and sum(map(len, parts)) < WIDE else "\n").join(parts)


def compact(snapshot: str) -> tuple[str, dict[str, tuple[str, str]]]:
    """Lesbarer Text mit Kennungen an allem, was sich bedienen lässt, dazu Kennung -> (Art, Name)."""
    tree, page = yaml.load(snapshot, Loader) if snapshot.strip() else [], Tree()
    lines = [line.rstrip() for x in tree or [] for line in page.text(x).split("\n")]
    return "\n".join(k for k, _ in itertools.groupby(line for line in lines if line)), page.refs  # dieselbe Zeile mehrmals hintereinander: einmal


class Tree:
    """Der Baum einer Seite, Element für Element in Text übersetzt."""
    MARK = re.compile(r"\[\w*e\d+ [^\]]*\]")
    STATES = (("checked", "an"), ("pressed", "gedrückt"), ("expanded", "offen"), ("disabled", "gesperrt"), ("selected", "gewählt"))
    PLAIN = ("generic", "navigation", "main", "banner", "contentinfo", "region", "separator", "list", "group")  # ihr Name sagt nichts

    def __init__(self):
        self.refs: dict[str, tuple[str, str]] = {}

    def text(self, x) -> str:
        key, rest = next(iter(x.items())) if isinstance(x, dict) else (x, None)
        key, kids, value = str(key), rest if isinstance(rest, list) else [], "" if isinstance(rest, list) or rest is None else str(rest)
        if key.startswith("/"):  # Adressen und Platzhalter: Geklickt wird über die Kennung
            return ""
        if key == "text":
            return value.strip()
        role, name, marks = _split(key)
        name = " ".join(name.split())
        if role in ("combobox", "listbox") and kids:
            value, kids = self._options(value, kids)
        if marks.get("ref") and ROLES.get(role):
            return self._control(role, name, marks, value, kids)
        if marks.get("ref") and marks.get("cursor") == "pointer" and role != "img":
            return self._clickable(role, name or _join([value, *map(self.text, kids)]), marks["ref"])
        return self._block(role, name, marks, value, [self.text(k) for k in kids])

    @staticmethod
    def _options(value: str, kids: list) -> tuple[str, list]:
        shown = [n + ("*" if m.get("selected") else "") for r, n, m in (_split(str(next(iter(k)) if isinstance(k, dict) else k)) for k in kids) if r == "option"]
        return value or " | ".join(shown[:25]) + (f" | … ({len(shown)} insgesamt)" if len(shown) > 25 else ""), [] if shown else kids

    def _clickable(self, role: str, text: str, ref: str) -> str:
        """Etwas ohne Rolle, auf das der Mauszeiger reagiert: nur mit kurzem Text und ohne eigene Bedienelemente darin."""
        if not text or "\n" in text or self.MARK.search(text) or len(text) >= 120:
            return text
        self.refs[ref] = (role, text)
        return f"[{ref} {text}]"

    def _control(self, role: str, name: str, marks: dict, value: str, kids: list) -> str:
        inner = _join([self.text(k) for k in kids])
        label = name or self.MARK.sub("", inner).strip().replace("\n", " ") or (value if role not in FIELDS else "")
        self.refs[marks["ref"]] = (role, label)
        state = ", ".join(word for k, word in self.STATES if marks.get(k))
        tail = (f" = {value}" if value and role in FIELDS | {"listbox"} else "") + (f" ({state})" if state else "")
        return " ".join([f"[{marks['ref']} {ROLES[role]} {label[:140]}{tail}]".replace("  ", " "), *self.MARK.findall(inner)])

    def _block(self, role: str, name: str, marks: dict, value: str, body: list[str]) -> str:
        inner = _join([value, *body])
        match role:
            case "heading":
                return "\n" + "#" * int(marks.get("level", 2)) + " " + (name or inner).replace("\n", " ")
            case "row":
                return " | ".join(b.replace("\n", " ") for b in body if b) or name
            case "img":
                return f"(Bild: {name[:80]})" if name else ""
            case "dialog" | "alertdialog":
                return f"\n== Fenster{': ' + name if name else ''} ==\n{inner}\n== Ende Fenster =="
            case "listitem" if inner:
                return "- " + inner.strip()
        return inner or (name if role not in self.PLAIN else "")


# Gehört zum Handgriff ein Formular, in dem eine Nachricht, ein Kontakt, ein Passwort oder eine Datei steht? Suchfelder zählen nicht, auch wenn sie mehrzeilig gebaut sind.
MESSAGE = """(el) => { el = el || document.activeElement; const form = el && (el.form || el.closest('form')) || document;
  return [...form.querySelectorAll('textarea,[contenteditable=true],input[type=email],input[type=tel],input[type=password],input[type=file]')].some(x =>
    (x === el || x.value || (x.isContentEditable && x.textContent.trim())) && !['combobox', 'searchbox'].includes(x.getAttribute('role')) && !x.closest('[role=search]')) }"""


def telling(value: str) -> bool:
    """Macht dieser Wert eine Person oder Nachricht aus? Dann ist Absenden mehr als eine Suche."""
    date = re.fullmatch(r"\d{1,4}[-./]\d{1,2}[-./]\d{1,4}([T ]\d{1,2}:\d{2})?", value.strip())
    return "@" in value or len(re.sub(r"\D", "", value)) >= 7 and not date or len(value) > 120


# ---------------- Sitzung ----------------
@dataclass
class Page:
    url: str = ""
    lines: list[str] = field(default_factory=list)
    refs: dict = field(default_factory=dict)
    filled: dict[str, str] = field(default_factory=dict)  # was in dieses Formular geschrieben wurde: Feld -> Wert
    files: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)  # Meldungsfenster seit dem letzten Blick
    choosing: bool = False
    coming: set[str] = field(default_factory=set)  # angekündigte Downloads
    n: int = 0


class Surf:
    """Je Gespräch und je Hintergrundauftrag ein eigenes Fenster, damit sie sich nicht in die Quere kommen."""
    IDLE_S = 900
    extra: tuple = ()

    def __init__(self, app):
        self.app = app
        self.lock = threading.RLock()
        self.pages: dict[str, Page] = {}
        self.filter = None
        self.base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "stan" / "browser"

    # ---------- Einrichten ----------
    def _npm(self, *args: str, timeout: int) -> None:
        path = node_path()
        if not (npm := shutil.which("npm", path=path)):
            raise ExtensionError("Zum Bedienen von Webseiten fehlt Node.js (Version 20 oder neuer). Lesen geht mit web_open.")
        try:
            code, out, err = procs.run([npm, *args], timeout, cwd=self.base, env={**{k: v for k, v in os.environ.items() if not k.startswith("STAN_")}, "PATH": path})
        except TimeoutError as exc:
            raise ExtensionError(f"Browser-Steuerung ließ sich nicht einrichten: {exc}") from exc
        if code:
            raise ExtensionError(f"Browser-Steuerung ließ sich nicht einrichten: {(err or out).decode('utf-8', 'replace').strip()[-300:]}")

    def program(self) -> tuple[str, str]:
        """(Steuerprogramm, Browser). Beim ersten Mal wird beides eingerichtet, ohne Rechte am System."""
        self.base.mkdir(parents=True, exist_ok=True)
        cli, mark = self.base / "node_modules/@playwright/mcp/cli.js", self.base / "fassung"
        if not cli.exists() or not mark.exists() or mark.read_text() != PACKAGE:
            self._npm("install", "--no-audit", "--no-fund", "--ignore-scripts", "--prefix", str(self.base), PACKAGE, timeout=300)
            mark.write_text(PACKAGE)
        binary = browser.find()
        if binary and ("/snap/" in binary or "/snap/" in str(Path(binary).resolve())):  # Snap-Programme lassen sich nicht fernsteuern
            binary = None
        if not binary:
            have = sorted((Path.home() / ".cache/ms-playwright").glob("chromium-*/chrome-linux*/chrome"))
            if not have:
                log.info("Kein Chrome gefunden, lade Chromium für STAN")
                self._npm("exec", "--prefix", str(self.base), "--", "playwright", "install", "chromium", timeout=900)
                have = sorted((Path.home() / ".cache/ms-playwright").glob("chromium-*/chrome-linux*/chrome"))
            binary = str(have[-1]) if have else None
        if not binary:
            raise ExtensionError("Auf dem PC ist kein Chrome oder Chromium, und das Herunterladen ging nicht.")
        return str(cli), binary

    def _out(self, key: str) -> Path:
        return self.base / "ausgabe" / re.sub(r"\W", "_", key)

    def _name(self, key: str) -> str:
        """Verbindung zum Fenster dieses Gesprächs, angemeldet als eingebaute Erweiterung."""
        ext, name = self.app.extensions, f"browser-{key}"
        if name not in ext.builtin or (l := ext.links.get(name)) is None or l.dead:
            cli, binary = self.program()
            if self.filter is None:
                self.filter = browser._Server(("127.0.0.1", 0), browser._filter(self.app.web._public_ips))
                threading.Thread(target=self.filter.serve_forever, name="stan-browser-filter", daemon=True).start()
            shutil.rmtree(self._out(key), ignore_errors=True)
            self._out(key).mkdir(parents=True)
            ext.builtin[name] = {"command": shutil.which("node", path=node_path()) or "node", "eigen": True, "ruhe_s": self.IDLE_S, "cwd": str(self._out(key)), "args": [
                cli, "--headless", "--isolated", "--executable-path", binary, "--codegen", "none", "--snapshot-mode", "none", "--output-dir", str(self._out(key)), "--image-responses", "omit",
                "--proxy-server", f"http://127.0.0.1:{self.filter.server_address[1]}", "--proxy-bypass", "<-loopback>", "--block-service-workers", *self.extra]}
            self.pages[key] = Page()
        return name

    # ---------- Bedienen ----------
    def _call(self, key: str, tool: str, /, **args) -> str:
        for _ in range(4):
            r = self.app.extensions.raw(self._name(key), tool, args)
            text = unpack(r)[0]
            if not self._window(key, tool, text) or tool != "browser_snapshot":
                break
        self.pages[key].coming |= set(re.findall(r"^- Downloading file (.+?) \.\.\.$", text, re.M))
        if r.is_error and "### Modal state" not in text:
            why = re.sub(r"\x1b\[[\d;]*m", "", text).removeprefix("### Error\n").split("\nCall log:")[0].strip()
            raise ExtensionError(why[:400])
        return text

    def _window(self, key: str, tool: str, text: str) -> bool:
        """Ein Meldungsfenster oder eine Dateiauswahl blockiert die ganze Seite: wegklicken und dem Modell sagen, was da stand."""
        if "### Modal state" not in text or tool in ("browser_handle_dialog", "browser_file_upload"):
            return False
        ext, name, notes = self.app.extensions, self._name(key), self.pages[key].notes
        if m := re.search(r'"(\w+)" dialog with message "(.*?)"\]', text, re.S):
            notes.append(f"Meldung der Seite: {m[2][:300]}")
            ext.raw(name, "browser_handle_dialog", {"accept": m[1] == "alert"})
        elif "File chooser" in text and self.pages[key].choosing:
            return False
        elif "File chooser" in text:
            notes.append("Hier will die Seite eine Datei: tun=hochladen mit diesem element und dateien (D…)")
            ext.raw(name, "browser_file_upload", {})
        return True

    def _seen(self, key: str) -> tuple[str, str, str, dict]:
        raw = self._call(key, "browser_snapshot")
        url = (re.search(r"^- Page URL: (.*)$", raw, re.M) or [None, ""])[1]
        title = (re.search(r"^- Page Title: (.*)$", raw, re.M) or [None, ""])[1]
        body = (re.search(r"```yaml\n(.*?)\n?```", raw, re.S) or [None, ""])[1]
        return url, title, *compact(body)

    def _look(self, key: str, *, whole: bool = False, fresh: bool = False) -> dict:
        """Wie die Seite jetzt aussieht: ganz, oder nur das Neue, wenn der größte Teil gleich geblieben ist.
        Viele Seiten bauen sich erst nach dem Laden auf (fresh) oder antworten auf einen Klick verspätet: dann kurz abwarten, bis etwas da ist."""
        p, start = self.pages[key], time.monotonic()
        seen, moved = None, start
        while True:
            now = self._seen(key)
            if not seen or now[2] != seen[2]:
                moved = time.monotonic()
            seen = now
            if fresh:
                there = len(seen[2]) >= 400 or time.monotonic() - moved > 2.5 or time.monotonic() - start > 9
            else:
                there = whole or p.notes or p.coming or seen[0] != p.url or seen[2].split("\n") != p.lines or time.monotonic() - start > 2.5
            if there:
                break
            time.sleep(0.3)
        notes, p.notes = p.notes, []
        url, title, text, refs = seen
        lines = text.split("\n")
        if urlsplit(url).hostname != urlsplit(p.url).hostname:
            p.filled.clear()
        old, same = set(p.lines), url.split("#")[0] == p.url.split("#")[0]
        new = [l for l in lines if l not in old]
        part = same and not whole and p.lines and sum(map(len, new)) < 0.5 * len(text)
        gone = len(old - set(lines))
        p.url, p.lines, p.refs, p.n = url, lines, refs, p.n + 1
        out = {"seite": title, "url": url}
        if part:
            out["geändert"] = "\n".join(new) or "nichts Sichtbares"
            out["rest"] = "wie zuvor" + (f", {gone} Zeilen sind weg" if gone else "") + ". Alles noch einmal: lesen"
        else:
            out["inhalt"] = text
        if got := self._downloads(key):
            out["heruntergeladen"] = got
        if p.coming:
            notes.append(f"Wird noch heruntergeladen: {', '.join(p.coming)}. Gleich noch einmal mit tun=lesen nachsehen")
        if notes:
            out["meldungen"] = notes
        return out

    def _downloads(self, key: str) -> list[str]:
        """Neue Dateien aus dem Browser sichtbar ablegen."""
        p, out, end = self.pages[key], [], time.monotonic() + 20
        while p.coming and time.monotonic() < end:
            p.coming -= {f.name for f in self._out(key).rglob("*")}
            time.sleep(0.1)
        for f in sorted(self._out(key).rglob("*")):
            if f.is_file() and not re.match(r"(page|console|network|traces?)-?.*\.(ya?ml|log|json)$", f.name) and str(f) not in p.files and not f.name.endswith(".crdownload"):
                p.files.add(str(f))
                if self.app.cfg.pc.enabled:
                    out.append(str(self.app.pc.keep(f.name, f.read_bytes())))
        return out

    def _ref(self, key: str, ref: str | None) -> tuple[str, str]:
        p = self.pages.get(key)
        if not p or not p.url:
            raise ExtensionError("Es ist keine Seite offen: erst mit tun=oeffnen eine Adresse aufrufen")
        if not ref or ref not in p.refs:
            raise ExtensionError(f"{ref or 'element'} gibt es auf der Seite nicht (mehr). Kennungen stehen in eckigen Klammern, mit tun=lesen neu ansehen")
        return p.refs[ref]

    def sends(self, key: str, a: dict) -> bool:
        """Würde dieser Handgriff ein Formular mit Persönlichem abschicken?"""
        p = self.pages.get(key)
        if not p:
            return False
        value, tun = a.get("text") or "", a["tun"]
        if not (tun == "klicken" and self._ref(key, a.get("element"))[0] not in HARMLESS or tun == "taste" and value.lower() in ("", "enter", "space", " ")
                or tun == "schreiben" and a.get("absenden")):
            return False
        filled = [*p.filled.values(), *([value] if tun == "schreiben" else [])]
        if any(telling(v) or v.startswith("Datei: ") for v in filled):
            return True
        if not filled:
            return False
        ref = {} if tun == "taste" else {"target": a["element"], "element": "Formular"}
        with self.lock:
            return "true" in self._call(key, "browser_evaluate", function=MESSAGE, **ref).split("### Ran")[0].lower()

    def state(self, key: str) -> str:
        p = self.pages.get(key)
        return f"{p.n}:{p.url}:{sorted(p.filled.items())}" if p else ""

    def do(self, key: str, a: dict, files: list[Path] = ()) -> dict:
        with self.lock:
            tun, ref, text = a["tun"], a.get("element"), a.get("text") or ""
            if tun == "schliessen":
                self.app.extensions.stop(f"browser-{key}")
                self.app.extensions.builtin.pop(f"browser-{key}", None)
                self.pages.pop(key, None)
                return {"status": "geschlossen"}
            if tun == "oeffnen":
                url = a.get("url") or ""
                url = url if "://" in url else f"https://{url}"
                if not url.startswith("https://"):
                    raise ExtensionError("Nur https-Adressen")
                self.app.web._public_ips(urlsplit(url).hostname or "")
                self._name(key)
                self.pages[key].filled.clear()
                self._call(key, "browser_navigate", url=url)
                return self._look(key, whole=True, fresh=True)
            if tun == "lesen":
                self._need(key)
                return self._look(key, whole=True)
            if tun == "zurueck":
                self._need(key)
                self._call(key, "browser_navigate_back")
                return self._look(key)
            if tun == "bild":
                self._need(key)
                name = f"seite-{self.pages[key].n}.png"
                self._call(key, "browser_take_screenshot", type="png", filename=name)
                f = next(iter(self._out(key).rglob(name)), None)
                if not f:
                    raise ExtensionError("Das Bildschirmfoto ist nicht angekommen")
                self.pages[key].files.add(str(f))
                return {"bild": f.read_bytes(), "name": name}
            if tun == "taste":
                self._need(key)
                self._call(key, "browser_press_key", key=text or "Enter")
                return self._look(key)
            role, label = self._ref(key, ref)
            if tun == "klicken":
                self._call(key, "browser_click", target=ref, element=label or role)
            elif tun == "schreiben":
                if role == "combobox" and not a.get("absenden") and self._pick(key, ref, label, text):
                    self.pages[key].filled[label or ref] = text
                    return self._look(key)
                self.pages[key].filled[label or ref] = text
                self._call(key, "browser_type", target=ref, element=label or role, text=text, **({"submit": True} if a.get("absenden") else {}))
            elif tun == "hochladen":
                if not files:
                    raise ExtensionError("dateien fehlt (D…)")
                self.pages[key].choosing = True
                try:
                    self._call(key, "browser_click", target=ref, element=label or role)
                finally:
                    self.pages[key].choosing = False
                local = []
                for f in files:
                    (dst := self._out(key) / f.name).write_bytes(f.read_bytes())
                    self.pages[key].files.add(str(dst))
                    local.append(str(dst))
                self._call(key, "browser_file_upload", paths=local)
                self.pages[key].filled[label or ref] = "Datei: " + ", ".join(f.name for f in files)
            return self._look(key)

    def _pick(self, key: str, ref: str, label: str, text: str) -> bool:
        """Auswahlliste: den Eintrag nehmen. Ist es in Wahrheit ein Textfeld mit Vorschlägen, wird getippt."""
        try:
            self._call(key, "browser_select_option", target=ref, element=label or "Auswahl", values=[text])
            return True
        except ExtensionError as exc:
            if "not a <select>" in str(exc) or "not a select" in str(exc).lower():
                return False
            raise ExtensionError(f"„{text}“ steht in dieser Auswahl nicht: {exc}") from exc

    def _need(self, key: str) -> None:
        p = self.pages.get(key)
        l = self.app.extensions.links.get(f"browser-{key}")
        if not p or not p.url or not l or l.dead:
            raise ExtensionError("Es ist keine Seite offen: erst mit tun=oeffnen eine Adresse aufrufen")


# ---------------- Absenden mit Freigabe ----------------
def _send(app, a, scope):
    try:
        out = outside(lambda: app.surf.do(a["fenster"], a["griff"]))
    except Lost as exc:
        raise ExternalUncertain(str(exc)) from exc
    except ExtensionError as exc:
        raise OperationError(str(exc)) from exc
    app.surf.pages[a["fenster"]].filled.clear()
    return OpResult({"seite": out.get("seite", ""), "danach": (out.get("geändert") or out.get("inhalt") or "")[:3000]}, target_ref=f"web:{urlsplit(out.get('url', '')).hostname}")


def _send_text(app, a, scope):
    p = app.surf.pages[a["fenster"]]
    label = p.refs.get(a["griff"].get("element"), ("", "Eingabetaste"))[1]
    fields = dict(p.filled)
    if a["griff"]["tun"] == "schreiben":
        fields[label] = a["griff"].get("text", "")
    return f"Formular abschicken auf {urlsplit(p.url).hostname} („{label}“)", f"Seite: {p.url}\n\n" + "\n".join(f"{k}: {v}" for k, v in fields.items())


def _send_state(app, a, scope):
    from ..util import payload_hash
    return f"web:{a['fenster']}", payload_hash({"s": app.surf.state(a["fenster"])})  # hat sich die Seite seither geändert, gilt das „ja“ nicht mehr


def register(ex) -> None:
    ex.register(Operation("browser.send", {"type": "object", "additionalProperties": False, "required": ["fenster", "griff"], "properties": {
        "fenster": {"type": "string"}, "griff": {"type": "object"}}}, _send, roles={"owner", "runtime"}, approval="always", external=True, describe=_send_text,
        target_state=_send_state, side_effects=["Formular auf einer fremden Webseite absenden"]))
