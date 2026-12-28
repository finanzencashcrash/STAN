"""Erweiterungen: fertige Fremdprogramme über das Model Context Protocol (MCP), dieselbe Schnittstelle, für die es Anschlüsse zu tausenden Diensten gibt.

- Eingetragen sind sie in erweiterungen.json im Konfigurationsordner, im üblichen Format {"mcpServers": {...}}: Was eine Anleitung im Netz zeigt, lässt sich
  dort auch von Hand einfügen. ${NAME} wird aus secrets.env gefüllt, Schlüssel stehen also nie im Chat und nie im Protokoll.
- Ein Programm startet erst, wenn es gebraucht wird, und endet nach einer Pause. Es bekommt nur die nötigsten Umgebungsvariablen, keine von STAN.
- Das Modell sieht ein einziges Werkzeug statt hunderter: Was eine Erweiterung kann, liest es, wenn es sie braucht. So bleibt der Prompt klein.
- Dienste, die ihre Schnittstelle selbst beschreiben, gehen ohne Fremdprogramm (openapi.py). Hier sehen beide gleich aus.
- Ein Programm verbinden heißt fremden Code ausführen: ohne Rückfrage nur auf direkten Auftrag. Nur Lesendes läuft danach von selbst, alles andere fragt, bis der Owner
  der Erweiterung ausdrücklich freie Hand gibt.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures as cf
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema

from . import openapi
from ..ops import trust
from ..ops.executor import ExternalUncertain, Operation, OperationError, OpResult
from ..ops.journal import outside
from ..util import changing

log = logging.getLogger("stan.extensions")

REGISTRY = "https://registry.modelcontextprotocol.io/v0/servers"
NPM = "https://registry.npmjs.org/-/v1/search"
NAME = r"^[a-z][a-z0-9_-]{1,30}$"
START_S, CALL_S, IDLE_S = 180, 180, 900  # der erste Start lädt das Programm herunter
SERVICES_KEPT = 4  # große Beschreibungen belegen viel Speicher


# mehr als das Nötigste bekommt ein fremdes Programm nicht zu sehen: Netz-Einstellungen ja, STANs Schlüssel nie
NET = ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "LANG", "TZ")


class ExtensionError(Exception):
    pass


class Lost(ExtensionError):
    """Verbindung weg, während etwas lief: Es kann gewirkt haben."""


class Gone(ExtensionError):
    """Das Programm war schon beendet, bevor die Anfrage es erreicht hat: Es hat nichts gewirkt."""


def node_path() -> str:
    """systemd kennt den Ordner von Node (nvm) nicht, install.sh hat ihn notiert."""
    path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    note = Path.home() / ".config" / "stan" / "node.env"
    if note.is_file() and (m := re.search(r"STAN_NODE=(\S+)", note.read_text(encoding="utf-8"))):
        path = f"{Path(m[1]).parent}:{path}"
    return path


@dataclass
class Tool:
    name: str
    about: str
    schema: dict
    reads: bool   # laut Hersteller nur lesend
    closed: bool  # wirkt nur auf dem eigenen Rechner und zerstört nichts


@dataclass
class Link:
    """Eine laufende Verbindung. Das Protokollpaket arbeitet asynchron, STAN nicht: Hier ist der Übergang."""
    queue: asyncio.Queue
    ready: cf.Future = field(default_factory=cf.Future)
    tools: dict[str, Tool] = field(default_factory=dict)
    about: str = ""
    used: float = field(default_factory=time.monotonic)
    dead: bool = False


class Extensions:
    def __init__(self, app):
        self.app = app
        self.file = app.cfg.config_dir / "erweiterungen.json"
        self.lock = threading.RLock()
        self.links: dict[str, Link] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.builtin: dict[str, dict] = {}  # von STAN selbst mitgebracht (Browser)
        self.shelf = openapi.Shelf(app)
        self.services: dict[str, openapi.Service] = {}

    # ---------------- Einträge ----------------
    def entries(self) -> dict[str, dict]:
        try:
            return json.loads(self.file.read_text(encoding="utf-8")).get("mcpServers") or {}
        except FileNotFoundError:
            return {}
        except (ValueError, AttributeError) as exc:
            raise ExtensionError(f"{self.file} ist nicht lesbar: {exc}") from exc

    def save(self, entries: dict[str, dict]) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.touch(mode=0o600)
        changing(self.file)
        tmp.write_text(json.dumps({"mcpServers": entries}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.file)

    def missing(self, entry: dict) -> list[str]:
        """Schlüssel, auf die der Eintrag verweist und die es noch nicht gibt."""
        return sorted({n for n in re.findall(r"\$\{(\w+)\}", json.dumps(entry)) if not self._secret(n)})

    def _secret(self, name: str) -> str:
        if os.environ.get(name):
            return os.environ[name]
        try:
            text = self.app.cfg.secrets_path.read_text(encoding="utf-8")
        except OSError:
            return ""
        m = re.search(rf"^{re.escape(name)}=(.*)$", text, re.M)
        return m[1].strip().strip("\"'") if m else ""

    def _filled(self, value):
        if isinstance(value, str):
            return re.sub(r"\$\{(\w+)\}", lambda m: self._secret(m[1]), value)
        return [self._filled(v) for v in value] if isinstance(value, list) else {k: self._filled(v) for k, v in value.items()} if isinstance(value, dict) else value

    # ---------------- Verbindung ----------------
    def _target(self, entry: dict, said):
        from mcp import StdioServerParameters, stdio_client
        e = self._filled(entry)
        if e.get("url"):
            if not e.get("headers"):
                return e["url"]
            import httpx2
            from mcp.client.streamable_http import streamable_http_client
            return streamable_http_client(e["url"], http_client=httpx2.AsyncClient(headers=e["headers"], timeout=httpx2.Timeout(30, read=CALL_S), follow_redirects=True))
        env = {**{k: os.environ[k] for k in NET if os.environ.get(k)}, "PATH": node_path(), **(e.get("env") or {})}
        cmd = shutil.which(e["command"], path=env["PATH"]) or e["command"]
        args = list(e.get("args") or [])
        if Path(cmd).name == "uvx" and not shutil.which(cmd, path=env["PATH"]):  # uv liegt nur in STANs eigener Umgebung
            cmd, args = sys.executable, ["-m", "uv", "tool", "run", *args]
        if not e.get("eigen") and self.app.cfg.pc.enabled:  # fremder Code sieht weder Schlüssel und Browserprofile noch STANs Speicher
            cmd, *args = self.app.pc.veil([cmd, *args])
        return stdio_client(StdioServerParameters(command=cmd, args=args, env=env, cwd=e.get("cwd"), encoding_error_handler="replace"), errlog=said)

    def _loop(self) -> asyncio.AbstractEventLoop:
        if self.loop is None or self.loop.is_closed():
            self.loop = asyncio.new_event_loop()
            threading.Thread(target=self.loop.run_forever, name="stan-erweiterungen", daemon=True).start()
        return self.loop

    async def _serve(self, name: str, entry: dict, link: Link) -> None:
        from mcp import Client, types
        waiting, said = None, tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")  # was das Programm nebenbei schreibt: erklärt, warum es nicht startet
        try:
            async with Client(self._target(entry, said), client_info=types.Implementation(name="stan", version="1")) as c:
                cursor = None
                while True:
                    page = await c.list_tools(cursor=cursor)
                    for t in page.tools:
                        a = t.annotations
                        link.tools[t.name] = Tool(t.name, t.description or t.title or "", t.input_schema or {"type": "object"}, bool(a and a.read_only_hint),
                                                  bool(a and a.open_world_hint is False and a.destructive_hint is False))
                    cursor = page.next_cursor
                    if not cursor:
                        break
                link.about = c.instructions or ""
                link.ready.set_result(link)
                while True:
                    waiting = None
                    try:
                        waiting = await asyncio.wait_for(link.queue.get(), 60)
                    except asyncio.TimeoutError:
                        if time.monotonic() - link.used > (entry.get("ruhe_s") or IDLE_S):
                            return
                        continue
                    if waiting is None:
                        return
                    tool, args, out = waiting
                    try:
                        out.set_result(await asyncio.wait_for(c.call_tool(tool, args), CALL_S))
                    except asyncio.TimeoutError:
                        out.set_exception(Lost(f"{name} hat nach {CALL_S} Sekunden nicht geantwortet"))
                        return
                    finally:
                        link.used = time.monotonic()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            link.dead = True  # vor der Antwort: Wer sie bekommt und gleich weiterfragt, soll ein neues Programm bekommen
            while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
                exc = exc.exceptions[0]
            why = f"{name}: {exc or type(exc).__name__}"
            log.info("Erweiterung beendet: %s", why)
            if not link.ready.done():
                said.seek(0)
                words = " ".join(x for x in (l.strip() for l in said.read()[-4000:].splitlines()) if x)[-400:]
                link.ready.set_exception(ExtensionError(f"{name} startet nicht: {words or exc or type(exc).__name__}"))
            if waiting and not waiting[2].done():
                waiting[2].set_exception(Lost(why))
        finally:
            said.close()
            link.dead = True
            while not link.queue.empty():
                rest = link.queue.get_nowait()
                if rest:
                    rest[2].set_exception(Gone(f"{name} wurde beendet"))

    def _entry(self, name: str) -> dict:
        entry = self.builtin.get(name) or self.entries().get(name)
        if not entry:
            raise ExtensionError(f"„{name}“ ist nicht verbunden. Verbunden: {', '.join(self.entries()) or 'nichts'}")
        if need := self.missing(entry):
            raise ExtensionError(f"Für {name} fehlt der Zugang {', '.join(need)}. Der Owner gibt ihn auf dem PC ein: stan erweiterung schluessel {need[0]}")
        return entry

    def service(self, name: str) -> openapi.Service | None:
        """Der Dienst dieses Namens, None bei einem Fremdprogramm."""
        if "openapi" not in (self.entries().get(name) or {}):
            return None
        entry = self._filled(self._entry(name))
        with self.lock:
            s = self.services.pop(name, None)
            if s is None or s.keys != (entry.get("schluessel") or []):  # neu, oder der Schlüssel wurde ausgetauscht
                try:
                    s = openapi.Service(self.app, name, entry, self.shelf)
                except openapi.ServiceError as exc:
                    raise ExtensionError(str(exc)) from exc
            self.services[name] = s
            while len(self.services) > SERVICES_KEPT:
                self.services.pop(next(iter(self.services)))
            return s

    def link(self, name: str) -> Link | openapi.Service:
        if s := self.service(name):
            return s
        with self.lock:
            l = self.links.get(name)
            if l is None or l.dead:
                entry = self._entry(name)
                l = self.links[name] = Link(asyncio.Queue())
                asyncio.run_coroutine_threadsafe(self._serve(name, entry, l), self._loop())
        try:
            return l.ready.result(START_S)
        except cf.TimeoutError:
            self.stop(name)
            raise ExtensionError(f"{name} ist nach {START_S} Sekunden nicht gestartet") from None

    def stop(self, name: str) -> None:
        with self.lock:
            self.services.pop(name, None)
            if (l := self.links.pop(name, None)) and not l.dead:
                self._loop().call_soon_threadsafe(l.queue.put_nowait, None)

    def raw(self, name: str, tool: str, args: dict):
        for last in (False, True):
            l, out = self.link(name), cf.Future()
            l.used = time.monotonic()

            def put(l=l, out=out) -> None:  # läuft im selben Faden wie _serve: Entweder liest es dort noch jemand, oder dead steht schon
                if l.dead:
                    out.set_exception(Gone(f"{name} wurde beendet"))
                else:
                    l.queue.put_nowait((tool, args, out))
            self._loop().call_soon_threadsafe(put)
            try:
                return out.result(CALL_S + 30)
            except Gone:
                if last:
                    raise
            except cf.TimeoutError:
                raise Lost(f"{name} antwortet nicht") from None

    def tool(self, name: str, tool: str) -> Tool:
        tools = self.link(name).tools
        if tool not in tools:
            words = [w for w in re.split(r"[\W_]+", tool.lower()) if w]
            near = sorted((t for t in tools if any(w in t.lower() for w in words)), key=lambda t: -sum(w in t.lower() for w in words)) or list(tools)
            raise ExtensionError(f"{name} hat kein Werkzeug „{tool}“. Vorhanden: {', '.join(near[:40])}")
        return tools[tool]

    def checked(self, name: str, tool: str, args: dict) -> Tool:
        """Passen die Eingaben? Vor der Freigabe, damit der Owner nicht zu etwas „ja“ sagt, das gar nicht gehen kann."""
        t = self.tool(name, tool)
        try:
            jsonschema.Draft202012Validator(t.schema).validate(args)
        except jsonschema.ValidationError as exc:
            where = ".".join(map(str, exc.absolute_path))
            raise ExtensionError(f"Eingaben passen nicht: {where + ': ' if where else ''}{exc.message}. Erwartet: {json.dumps(t.schema.get('properties') or {}, ensure_ascii=False)[:1500]}") from exc
        except jsonschema.SchemaError:
            pass  # das Programm prüft selbst
        return t

    def call(self, name: str, tool: str, args: dict) -> tuple[str, list[tuple[str, bytes, str]]]:
        """Text und Dateien aus einem Aufruf. Reines Lesen wird nach einem Abbruch einmal wiederholt."""
        t = self.checked(name, tool, args)
        if s := self.service(name):
            try:
                return s.call(tool, args)
            except openapi.Unclear as exc:
                raise Lost(str(exc)) from exc
            except openapi.ServiceError as exc:
                raise ExtensionError(str(exc)) from exc
        try:
            r = self.raw(name, tool, args)
        except Lost:
            if not t.reads:
                raise
            r = self.raw(name, tool, args)
        text, files = unpack(r)
        if r.is_error:
            raise ExtensionError(text[:3000] or "Das Programm meldet einen Fehler ohne Text")
        return text, files

    # ---------------- Finden ----------------
    def find(self, query: str) -> list[dict]:
        """In den Verzeichnissen suchen: Fremdprogramme (MCP und npm) und Dienste, die sich selbst beschreiben (OpenAPI)."""
        import httpx
        out, errors, words = [], [], [w for w in re.split(r"[\s_/-]+", query.lower()) if w]
        with self.app.http(20) as http:
            for word in dict.fromkeys(["-".join(words), "".join(words), *sorted(words, key=len, reverse=True)[:2]]):  # das Verzeichnis sucht wörtlich im Namen
                try:
                    r = http.get(REGISTRY, params={"search": word, "limit": 30})
                    r.raise_for_status()
                    out += [x for s in r.json().get("servers") or [] if (x := from_registry(s))]
                except (httpx.HTTPError, ValueError) as exc:
                    errors.append(f"Verzeichnis: {exc}")
                    break
                if len(out) >= 8:
                    break
            try:
                r = http.get(NPM, params={"text": f"{query} mcp server", "size": 10})
                r.raise_for_status()
                out += [{"paket": f"npm:{p['name']}@{p['version']}", "was": (p.get("description") or "")[:200], "von": (p.get("publisher") or {}).get("username", ""), "stand": str(p.get("date", ""))[:10],
                         **({"downloads_woche": n} if (n := (o.get("downloads") or {}).get("weekly")) is not None else {})}
                        for o in r.json().get("objects") or [] if (p := o["package"]) and "mcp" in json.dumps([p["name"], p.get("keywords"), p.get("description")]).lower()]
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                errors.append(f"npm: {exc}")
        direct = []
        try:
            direct = self.shelf.find(query)
        except (openapi.ServiceError, httpx.HTTPError, ValueError, KeyError) as exc:
            errors.append(f"OpenAPI: {exc}")
        seen, uniq = set(), []
        for x in out:
            key = re.sub(r"(?<=.)@[^@/]*$", "", x["paket"])
            if key not in seen:
                seen.add(key)
                uniq.append(x)
        if not uniq and not direct and errors:
            raise ExtensionError("; ".join(errors))

        def fits(x: dict) -> int:
            text = json.dumps([x["paket"], x["was"], x["von"]], ensure_ascii=False).lower()
            return sum(w in text for w in words)
        best = max(map(fits, uniq), default=0)
        return sorted((x for x in uniq if fits(x) == best), key=lambda x: -x.get("downloads_woche", 0))[:12] + direct  # viel genutzt zuerst


def from_registry(item: dict) -> dict | None:
    """Ein Eintrag des Verzeichnisses. Ältere Fassungen schreiben registry_type statt registryType."""
    s = item.get("server") or item
    if ((item.get("_meta") or {}).get("io.modelcontextprotocol.registry/official") or {}).get("isLatest") is False:
        return None
    base = {"was": (s.get("description") or "")[:200], "von": s.get("name", "")}
    for p in s.get("packages") or []:
        kind = p.get("registryType") or p.get("registry_type")
        if kind in ("npm", "pypi") and p.get("identifier"):
            need = [v["name"] for v in p.get("environmentVariables") or p.get("environment_variables") or [] if v.get("name") and (v.get("isRequired") or v.get("is_required"))]
            return {"paket": f"{kind}:{p['identifier']}" + (f"@{p['version']}" if p.get("version") else ""), **base, **({"braucht": need} if need else {})}
    for r in s.get("remotes") or []:
        if r.get("url", "").startswith("https://") and "{" not in r["url"]:
            return {"paket": r["url"], **base, **({"braucht": "Anmeldung beim Anbieter"} if r.get("headers") else {})}
    return None


def entry_for(package: str, needs: list[str] = (), args: list[str] = ()) -> dict:
    """Aus der Paketangabe wird der Eintrag. Mehr als npm, PyPI und https-Adressen geht hier nicht, auch kein beliebiger Befehl."""
    env = {"env": {n: "${" + n + "}" for n in needs}} if needs else {}
    if m := re.fullmatch(r"openapi:(https://[^\s\"'<>]+|[\w.:-]+)", package):
        return {"openapi": m[1], **({"schluessel": ["${" + n + "}" for n in needs]} if needs else {}), **({"basis": args[0]} if args else {})}
    if m := re.fullmatch(r"npm:((?:@[\w.-]+/)?[\w.-]+(?:@[\w.^~-]+)?)", package):
        return {"command": "npx", "args": ["-y", m[1], *args], **env}
    if m := re.fullmatch(r"pypi:([\w.-]+(?:@[\w.]+)?)", package):
        return {"command": "uvx", "args": [m[1], *args], **env}
    if re.fullmatch(r"https://[^\s\"'<>]+", package):
        return {"url": package, **({"headers": {"Authorization": "Bearer ${" + needs[0] + "}"}} if needs else {})}
    raise ExtensionError("paket ist openapi:name, npm:name, pypi:name oder eine https-Adresse")


def unpack(r) -> tuple[str, list[tuple[str, bytes, str]]]:
    texts, files = [], []
    for i, b in enumerate(r.content or []):
        if getattr(b, "text", None) is not None:
            texts.append(b.text)
        elif getattr(b, "data", None):
            mime = b.mime_type or "application/octet-stream"
            files.append((f"ergebnis-{i + 1}.{mime.split('/')[-1].split('+')[0]}", base64.b64decode(b.data), mime))
        elif res := getattr(b, "resource", None):
            if getattr(res, "text", None) is not None:
                texts.append(res.text)
            elif getattr(res, "blob", None):
                files.append((str(res.uri).rsplit("/", 1)[-1] or "datei", base64.b64decode(res.blob), res.mime_type or "application/octet-stream"))
        elif uri := getattr(b, "uri", None):
            texts.append(f"{getattr(b, 'name', '')} {uri}".strip())
    if not texts and getattr(r, "structured_content", None):
        texts.append(json.dumps(r.structured_content, ensure_ascii=False))
    return "\n".join(texts), files


# ---------------- Operationen ----------------
def _entry(a: dict) -> dict:
    try:
        return entry_for(a["paket"], a.get("zugang") or [], a.get("optionen") or [])
    except ExtensionError as exc:
        raise OperationError(str(exc)) from exc


def _connect(app, a, scope):
    ext, e = app.extensions, _entry(a)
    have = ext.entries()
    ext.stop(a["name"])
    ext.save({**have, a["name"]: {**e, "zweck": a.get("zweck", "")}})
    try:
        link = ext.link(a["name"])
    except ExtensionError as exc:
        if not ext.missing(e):  # startet nicht: nichts Kaputtes stehen lassen
            ext.save(have)
            raise OperationError(str(exc)) from exc
        return OpResult({"eingetragen": a["name"], "fehlt_noch": str(exc)}, target_ref=f"erweiterung:{a['name']}")
    return OpResult({"verbunden": a["name"], "werkzeuge": len(link.tools)}, target_ref=f"erweiterung:{a['name']}")


def _connect_text(app, a, scope):
    e = _entry(a)
    what = f"Dienst {e['openapi']}" + (f" unter {e['basis']}" if e.get("basis") else "") + (f", mit Schlüssel {', '.join(a['zugang'])}" if a.get("zugang") else "") if e.get("openapi") else \
        f"Verbindung zu {e['url']}" if e.get("url") else f"Befehl: {' '.join([e['command'], *e['args']])}\nDas ist fremder Code. Er läuft mit deinen Rechten auf diesem PC."
    return f"Erweiterung {a['name']} verbinden", what


def _connect_asks(app, a, scope, role) -> bool:
    """Ein beschriebener Dienst ohne Schlüssel heißt nur: seine Beschreibung lesen. Alles andere braucht den direkten Auftrag."""
    harmless = a["paket"].startswith("openapi:") and not a.get("zugang") and not a.get("optionen")
    return trust.LEVEL.get() < (trust.ORDERED if harmless else trust.DIRECT)


def _disconnect(app, a, scope):
    ext = app.extensions
    have = ext.entries()
    if a["name"] not in have:
        raise OperationError(f"„{a['name']}“ ist nicht verbunden")
    ext.stop(a["name"])
    ext.save({k: v for k, v in have.items() if k != a["name"]})
    return OpResult({"getrennt": a["name"]}, target_ref=f"erweiterung:{a['name']}")


def _trust(app, a, scope):
    ext = app.extensions
    have = ext.entries()
    if a["name"] not in have:
        raise OperationError(f"„{a['name']}“ ist nicht verbunden")
    have[a["name"]]["frei"] = a["frei"]
    ext.save(have)
    return OpResult({"name": a["name"], "ohne_rueckfrage": a["frei"]}, target_ref=f"erweiterung:{a['name']}")


def _use(app, a, scope):
    def call():
        text, files = app.extensions.call(a["name"], a["werkzeug"], a["eingaben"])
        kept = [str(app.pc.keep(n, d)) for n, d, _ in files] if app.cfg.pc.enabled else []
        return {"text": text, **({"dateien": kept} if kept else {})}
    try:
        out = outside(call, harmless=app.extensions.tool(a["name"], a["werkzeug"]).reads)
    except Lost as exc:
        raise ExternalUncertain(str(exc)) from exc
    except ExtensionError as exc:
        raise OperationError(str(exc)) from exc
    return OpResult(out, target_ref=f"erweiterung:{a['name']}:{a['werkzeug']}")


def _use_asks(app, a, scope, role) -> bool:
    """Was nach außen wirken kann, fragt. Der Hersteller muss ausdrücklich angeben, dass ein Werkzeug nur liest oder im Haus bleibt; ohne Angabe gilt das Gegenteil."""
    t = app.extensions.tool(a["name"], a["werkzeug"])
    ok = t.reads or t.closed or app.extensions.entries().get(a["name"], {}).get("frei")
    return not ok or trust.LEVEL.get() < trust.ORDERED


def _use_text(app, a, scope):
    lines = "\n".join(f"{k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in a["eingaben"].items())
    return f"{a['name']}: {a['werkzeug']}", f"{app.extensions.tool(a['name'], a['werkzeug']).about[:300]}\n\n{lines}".strip()


def register(ex) -> None:
    name, both = {"type": "string", "pattern": NAME}, {"owner", "runtime"}
    ex.register(Operation("extension.connect", {"type": "object", "additionalProperties": False, "required": ["name", "paket"], "properties": {
        "name": name, "paket": {"type": "string", "maxLength": 300}, "zweck": {"type": "string", "maxLength": 200},
        "zugang": {"type": "array", "maxItems": 6, "items": {"type": "string", "pattern": r"^[A-Z][A-Z0-9_]{2,60}$"}},
        "optionen": {"type": "array", "maxItems": 12, "items": {"type": "string", "maxLength": 300}}}},
        _connect, roles=both, approval=_connect_asks, describe=_connect_text, repeatable=True, side_effects=["fremdes Programm eintragen und starten"]))
    ex.register(Operation("extension.disconnect", {"type": "object", "additionalProperties": False, "required": ["name"], "properties": {"name": name}},
                          _disconnect, roles=both, approval=trust.below(trust.OWN), side_effects=["erweiterungen.json"]))
    ex.register(Operation("extension.trust", {"type": "object", "additionalProperties": False, "required": ["name", "frei"], "properties": {"name": name, "frei": {"type": "boolean"}}},
                          _trust, roles=both, approval=lambda app, a, s, role: bool(a["frei"]) or trust.LEVEL.get() < trust.ORDERED,
                          describe=lambda app, a, s: (f"{a['name']} darf ohne Rückfrage handeln", f"Alles, was {a['name']} kann, läuft dann ohne Nachfrage, auch Senden, Ändern und Löschen."),
                          side_effects=["erweiterungen.json"]))
    ex.register(Operation("extension.use", {"type": "object", "additionalProperties": False, "required": ["name", "werkzeug", "eingaben"], "properties": {
        "name": name, "werkzeug": {"type": "string", "maxLength": 120}, "eingaben": {"type": "object"}}},
        _use, roles=both, approval=_use_asks, describe=_use_text, external=True, side_effects=["Aufruf eines fremden Programms"]))
