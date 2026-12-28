"""Dienste ohne Fremdprogramm: Viele beschreiben ihre Schnittstelle selbst (OpenAPI, früher Swagger). Aus der Beschreibung wird jede Funktion zu einem Werkzeug.

- paket ist openapi:NAME aus dem Verzeichnis APIs.guru oder openapi:https://… für die Beschreibung eines beliebigen Dienstes.
- Es läuft kein fremder Code. Gelesen wird die Beschreibung, aufgerufen wird nur die Adresse, die darin steht (oder die der Owner nennt).
- GET und HEAD lesen, alles andere ändert etwas und fragt. Bietet ein Dienst dieselbe Funktion auch als POST an (AWS), sagt GET nichts aus, dann fragt sie auch. Schlüssel kommen aus secrets.env und gehen nur an diesen einen Dienst.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
import urllib.parse
from functools import cached_property

import yaml

from ..util import atomic_write_text, fold, read_json, reason

DIRECTORY = "https://raw.githubusercontent.com/APIs-guru/openapi-directory/gh-pages/v2/"
MONTH = 30 * 86400
MAX_SPEC, MAX_BODY = 40 << 20, 30 << 20
VERBS = ("get", "head", "post", "put", "patch", "delete")
READS = ("get", "head")
DEEP = 5  # so tief werden verschachtelte Angaben ausgeschrieben
HOPS, WAIT_S = 4, 20


class ServiceError(Exception):
    pass


class Unclear(ServiceError):
    """Abgeschickt, aber keine Antwort: Es kann gewirkt haben."""


# ---------------- Beschreibung laden ----------------
class Shelf:
    """Beschreibungen und das Verzeichnis, auf der Platte aufgehoben: Sie ändern sich selten und sind groß."""

    def __init__(self, app):
        self.app, self.dir, self.lock = app, app.layout.db / "openapi", threading.Lock()

    def _get(self, url: str) -> bytes:
        import httpx
        try:
            with self.app.http(60) as http:
                for _ in range(HOPS):
                    self.app.web._check_url(url)
                    with http.stream("GET", url) as r:
                        if r.is_redirect:
                            url = urllib.parse.urljoin(url, r.headers["location"])
                            continue
                        if r.status_code >= 400:
                            raise ServiceError(f"{url}: HTTP {r.status_code}")
                        return read(r, MAX_SPEC)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise ServiceError(f"{url} ist nicht erreichbar: {exc}") from exc
        raise ServiceError(f"{url}: zu viele Weiterleitungen")

    def _kept(self, key: str, url: str, shape):
        file = self.dir / f"{hashlib.sha256(key.encode()).hexdigest()[:24]}.json"
        with self.lock:
            fresh = file.is_file() and time.time() - file.stat().st_mtime < MONTH
            if not fresh:
                try:
                    self.dir.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(file, json.dumps(self._shaped(shape, url), ensure_ascii=False, default=str))
                except Exception:
                    if not file.is_file():  # eine alte Beschreibung ist besser als keine
                        raise
            if (got := read_json(file)) is None:  # beschädigt: gleich noch einmal holen
                file.unlink(missing_ok=True)
                raise ServiceError(f"{file.name} war beschädigt und wird beim nächsten Versuch neu geholt")
            return got

    def _shaped(self, shape, url: str):
        data = self._get(url)
        try:
            return shape(data)
        except (ValueError, TypeError, KeyError, AttributeError, StopIteration) as exc:  # etwas anderes als erwartet: Fehlerseite, umgebautes Verzeichnis
            raise ServiceError(f"{url} liefert nichts Brauchbares: {reason(exc)}") from exc

    def listing(self) -> list[dict]:
        def shape(data: bytes) -> list[dict]:
            out = []
            for name, x in json.loads(data).items():
                v = x["versions"].get(x["preferred"]) or next(iter(x["versions"].values()))
                out.append({"name": name, "titel": v["info"].get("title") or "", "was": " ".join((v["info"].get("description") or "").split())[:300],
                            "url": DIRECTORY + v["swaggerUrl"].split("/v2/", 1)[1], "stand": str(v.get("updated") or "")[:10]})
            return out
        return self._kept("verzeichnis", DIRECTORY + "list.json", shape)

    def find(self, query: str, most: int = 8) -> list[dict]:
        words = [w for w in re.split(r"[^\w]+", fold(query)) if len(w) > 1]

        def score(x: dict) -> int:
            name, rest = fold(f"{x['name']} {x['titel']}"), fold(x["was"])
            return sum(3 if w in name else 1 if w in rest else 0 for w in words)
        hits = sorted(((score(x), x) for x in self.listing()), key=lambda p: (-p[0], len(p[1]["name"])))
        return [{"paket": f"openapi:{x['name']}", "was": f"{x['titel']}: {x['was']}"[:200], "von": x["name"].split(":")[0], "stand": x["stand"]} for n, x in hits[:most] if n and n >= hits[0][0] - 1]

    def spec(self, where: str) -> tuple[dict, str]:
        url = where
        if not where.startswith("https://"):
            url = next((x["url"] for x in self.listing() if x["name"] == where), "")
            if not url:
                near = [x["paket"] for x in self.find(where)]
                raise ServiceError(f"„{where}“ steht nicht im Verzeichnis." + (f" Ähnlich: {', '.join(near)}" if near else ""))
        return self._kept(where, url, parse), url


class Plain(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """YAML, wie es in Beschreibungen gemeint ist: Ein Datum, „on“ und „no“ (Norwegen) bleiben Text, und ein einzelnes „=“ auch."""
    yaml_implicit_resolvers = {k: [x for x in v if x[0].rsplit(":", 1)[-1] not in ("timestamp", "value", "bool")] for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()}


Plain.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile("^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))

def parse(data: bytes) -> dict:
    text = data.decode("utf-8-sig", "replace")
    try:
        d = json.loads(text)
    except ValueError:
        try:
            d = yaml.load(text, Loader=Plain)
        except (yaml.YAMLError, ValueError, RecursionError) as exc:
            raise ServiceError("Unter dieser Adresse liegt keine lesbare Schnittstellenbeschreibung") from exc
    if not isinstance(d, dict) or not isinstance(d.get("paths"), dict) or not (d.get("openapi") or d.get("swagger")):
        raise ServiceError("Unter dieser Adresse liegt keine Schnittstellenbeschreibung (OpenAPI oder Swagger)")
    return d


def read(r, limit: int) -> bytes:
    buf = bytearray()
    for chunk in r.iter_bytes():
        buf += chunk
        if len(buf) > limit:
            raise ServiceError(f"Antwort größer als {limit >> 20} MB")
    return bytes(buf)


# ---------------- Funktionen ----------------
def words(op) -> str:
    return str(op.get("summary") or op.get("description") or "") if isinstance(op, dict) else ""


def _field(p: dict) -> dict:
    """Eine Angabe, so wie der Rest des Programms sie braucht."""
    where = p["in"]
    return {"name": "inhalt" if where == "body" else p["name"], "key": p["name"], "in": where, "need": bool(p.get("required")) or where == "path", "about": p.get("description"),
            "schema": p["schema"] if isinstance(p.get("schema"), dict) else {} if where == "body" else p, "style": p.get("style"), "explode": p.get("explode"), "csv": p.get("collectionFormat")}


class Action:
    """Eine Funktion des Dienstes, mit denselben Merkmalen wie das Werkzeug eines Fremdprogramms."""
    closed = False

    def __init__(self, service: "Service", name: str, verb: str, path: str, op: dict, shared: list):
        self.service, self.name, self.verb, self.path, self.op, self.shared = service, name, verb, path, op, shared
        self.reads = verb in READS
        self.about = " ".join(re.sub(r"<[^>]+>", " ", words(op) or f"{verb.upper()} {path}").split())

    @cached_property
    def fields(self) -> list[dict]:
        """Wo welche Angabe hingehört: Pfad, Abfrage, Kopfzeile, Formular oder Inhalt."""
        out = {}
        for p in map(self.service.at, [*(self.op.get("parameters") or []), *self.shared]):
            if isinstance(p, dict) and p.get("name") and p.get("in") in ("path", "query", "header", "formData", "body"):
                out.setdefault((p["in"], p["name"]), _field(p))
        if body := self._body():
            out["body", ""] = body
        for key in re.findall(r"\{([^{}]+)\}", self.path):  # steht im Pfad, wurde aber nirgends beschrieben
            out.setdefault(("path", key), _field({"name": key, "in": "path", "schema": {"type": "string"}}))
        names = [f["name"] for f in out.values()]
        for f in out.values():  # derselbe Name an zwei Stellen
            if names.count(f["name"]) > 1 and f["in"] != "query":
                f["name"] = f"{f['name']}_{f['in']}"
        return list(out.values())

    def _body(self) -> dict | None:
        body = self.service.at(self.op.get("requestBody") or {})
        kinds = body.get("content") or {}
        if not kinds:
            return None
        kind = next((k for k in kinds if "json" in k), next(iter(kinds)))
        return {**_field({**body, "name": "", "in": "body", "schema": (kinds[kind] or {}).get("schema") or {}}), "kind": kind}

    @cached_property
    def schema(self) -> dict:
        props = {f["name"]: {**self.service.shape(f["schema"]), **({"description": str(f["about"])[:300]} if f["about"] else {})} for f in self.fields}
        return {"type": "object", "additionalProperties": False, "properties": props, "required": [f["name"] for f in self.fields if f["need"]]}


def _simple(node: dict, deep: int) -> dict:
    """Art, Grenzen, Auswahl und Beschreibung einer Angabe."""
    out = {k: node[k] for k in ("enum", "default") if node.get(k) is not None}
    if isinstance(node.get("type"), (str, list)) and node["type"] != "file" and "enum" not in out:  # die Aufzählung sagt es genauer, und oft passt der Typ nicht dazu
        out["type"] = node["type"]
    if deep and node.get("description"):
        out["description"] = str(node["description"])[:160]
    out |= {k: node[k] for k in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems") if isinstance(node.get(k), (int, float)) and not isinstance(node[k], bool)}
    if node.get("format") in ("date", "date-time"):
        out["format"] = node["format"]
    return out


class Service:
    def __init__(self, app, name: str, entry: dict, shelf: Shelf):
        self.app, self.name, self.keys = app, name, [k for k in entry.get("schluessel") or []]
        self.spec, self.source = shelf.spec(entry["openapi"])
        self.base = (entry.get("basis") or self._base()).rstrip("/")
        self.own = bool(entry.get("basis"))  # vom Owner genannt, darf auch im eigenen Netz liegen
        if not self.base.startswith(("https://", "http://")):
            raise ServiceError(f"Die Beschreibung nennt keine Adresse des Dienstes. Adresse als optionen mitgeben, z. B. https://api.{name}.example")
        self.tools = self._actions()
        if not self.tools:
            raise ServiceError("Die Beschreibung enthält keine Funktionen")

    # ---------------- Lesen der Beschreibung ----------------
    def at(self, node):
        """Verweisen folgen, höchstens ein paar Schritte: Manche zeigen im Kreis."""
        for _ in range(8):
            ref = node.get("$ref") if isinstance(node, dict) else None
            if not isinstance(ref, str):
                return node
            node = self.spec
            for step in ref.removeprefix("#/").split("/") if ref.startswith("#/") else [""]:
                node = node.get(urllib.parse.unquote(step).replace("~1", "/").replace("~0", "~")) if isinstance(node, dict) else None
            node = node if node is not None else {}
        return {}

    def shape(self, node, deep: int = 0) -> dict:
        """Das Nötige aus einer Schemaangabe, in heutiger Schreibweise und ohne Verweise."""
        node = self.at(node)
        if not isinstance(node, dict) or deep > DEEP:
            return {}
        out = _simple(node, deep)
        need = node.get("required")
        if isinstance(node.get("properties"), dict) and out.get("type") != "array":
            out["properties"] = {k: self.shape(v, deep + 1) for k, v in node["properties"].items() if not (isinstance(v, dict) and v.get("readOnly"))}
            out["required"] = [k for k in need if k in out["properties"]] if isinstance(need, list) else []
        if out.get("type") == "array":
            out["items"] = self.shape(node.get("items") or {}, deep + 1)
        out = self._joined(out, node, deep + 1)
        if node.get("nullable") or node.get("x-nullable"):
            if "enum" in out:
                out["enum"] = [*out["enum"], None]
            elif isinstance(out.get("type"), str):
                out["type"] = [out["type"], "null"]
        return {k: v for k, v in out.items() if v not in ([], {}) or k == "items"}

    def _joined(self, out: dict, node: dict, deep: int) -> dict:
        """Aus mehreren Teilen zusammengesetzt (allOf) oder eine von mehreren Möglichkeiten."""
        for part in node.get("allOf") or []:
            more = self.shape(part, deep)
            out = {**out, **more, "properties": {**out.get("properties", {}), **more.get("properties", {})}, "required": [*out.get("required", []), *more.get("required", [])]}
        for k in ("oneOf", "anyOf"):  # „eins davon“ prüft der Dienst genauer, hier zählt nur, dass eines passt
            if isinstance(node.get(k), list) and node[k] and all(ways := [self.shape(x, deep) for x in node[k][:12]]):
                out["anyOf"] = ways
        return out

    def _base(self) -> str:
        s = self.spec
        if s.get("servers"):
            one = next((x for x in s["servers"] if str(x.get("url", "")).startswith("https://")), s["servers"][0])
            url = re.sub(r"\{(\w+)\}", lambda m: str(((one.get("variables") or {}).get(m[1]) or {}).get("default") or m[0]), str(one.get("url") or ""))
        elif s.get("host"):
            url = f"{'http' if s.get('schemes') == ['http'] else 'https'}://{s['host']}{s.get('basePath') or ''}"
        else:
            url = s.get("basePath") or "/"
        if url.startswith(("http://", "https://")):
            return url
        origin = next((str(o["url"]) for o in (s.get("info") or {}).get("x-origin") or [] if o.get("url")), "") if self.source.startswith(DIRECTORY) else self.source
        return urllib.parse.urljoin(re.sub("^http:", "https:", origin), url)

    def _actions(self) -> dict[str, Action]:
        out: dict[str, Action] = {}
        for path, item in self.spec["paths"].items():
            item = self.at(item)
            for verb in VERBS:
                if not isinstance(item, dict) or not isinstance(op := item.get(verb), dict):
                    continue
                base = re.sub(r"[^\w.-]+", "_", str(op.get("operationId") or f"{verb}_{path}")).strip("_")[:100] or verb
                name, n = base, 2
                while name in out:
                    name, n = f"{base}_{n}", n + 1
                out[name] = a = Action(self, name, verb, str(path), op, item.get("parameters") or [])
                a.reads = a.reads and not (words(op) and words(op) == words(item.get("post")))
        return out

    @cached_property
    def logins(self) -> list[dict]:
        """Womit man sich ausweist: die erste verlangte Art, sonst die erste beschriebene."""
        s = self.spec
        known = {k: self.at(v) for k, v in ((s.get("components") or {}).get("securitySchemes") or s.get("securityDefinitions") or {}).items()}
        asked = next((r for r in [*(s.get("security") or []), *(r for a in self.tools.values() for r in a.op.get("security") or [])] if r), None)
        return [known[k] for k in (asked or list(known)[:1]) if isinstance(known.get(k), dict)]

    @cached_property
    def signs(self) -> bool:
        """Jede Anfrage müsste mit einem eigenen Verfahren unterschrieben werden (AWS). Das geht nur mit dem Programm des Anbieters."""
        return any("x-amazon-apigateway-authtype" in x for x in self.logins)

    @property
    def about(self) -> str:
        info = self.spec.get("info") or {}
        how = [f"{x.get('type')}{' als ' + x['name'] + ' (' + x['in'] + ')' if x.get('type') == 'apiKey' else ''}" for x in self.logins]
        docs = (self.spec.get("externalDocs") or {}).get("url") or (info.get("contact") or {}).get("url") or ""
        if self.signs:
            return f"{info.get('title')}: verlangt unterschriebene Anfragen, das geht so nicht. Stattdessen das Programm des Anbieters nehmen (suchen, npm: oder pypi:)."
        return " ".join(filter(None, [str(info.get("title") or ""), f"Adresse: {self.base}.",
                                      f"Anmeldung: {', '.join(how)}. Fehlt der Schlüssel, noch einmal verbinden mit zugang = {json.dumps([self.name.upper().replace('-', '_') + '_KEY'])}; der Owner gibt ihn auf dem PC ein." if how and not self.keys else "",
                                      f"Mehr dazu: {docs}" if docs else ""]))

    # ---------------- Aufrufen ----------------
    def _login(self, headers: dict, query: list) -> None:
        keys = list(self.keys)
        for x in self.logins or ([{"type": "http", "scheme": "bearer"}] if keys else []):
            if not keys:
                return
            kind, key = str(x.get("type")), keys.pop(0)
            if kind == "apiKey" and x.get("in") == "query":
                query.append((x["name"], key))
            elif kind == "apiKey":
                headers.update({"Cookie": f"{x['name']}={key}"} if x.get("in") == "cookie" else {x["name"]: key})
            elif kind == "basic" or x.get("scheme", "").lower() == "basic":
                headers["Authorization"] = "Basic " + base64.b64encode((key if ":" in key else f"{key}:{keys.pop(0) if keys else ''}").encode()).decode()
            else:
                headers["Authorization"] = f"Bearer {key}"

    def _request(self, a: Action, args: dict) -> dict:
        path, query, headers, form, body = a.path, [], {"Accept": "application/json, */*;q=0.5"}, {}, {}
        for f in a.fields:
            if (v := args.get(f["name"])) is None:
                continue
            if f["in"] == "path":
                if str(v).strip(".") == "":  # „..“ hieße: eine andere Funktion
                    raise ServiceError(f"{f['name']} darf nicht leer sein oder nur aus Punkten bestehen")
                path = path.replace("{" + f["key"] + "}", urllib.parse.quote(plain(v), safe=""))
            elif f["in"] == "query":
                query += spread(f, v)
            elif f["in"] == "header":
                headers[f["key"]] = plain(v)
            elif f["in"] == "formData":
                form[f["key"]] = plain(v)
            elif "form" in str(f.get("kind")):
                form = {k: plain(x) for k, x in v.items()} if isinstance(v, dict) else {}
            else:
                body = {"json": v} if not isinstance(v, str) or "json" in f.get("kind", "json") else {"content": v.encode()}
                headers["Content-Type"] = f.get("kind") if f.get("kind") not in (None, "*/*") else "application/json"
        if left := re.search(r"\{([^}]+)\}", path):
            raise ServiceError(f"Es fehlt {left[1]}")
        self._login(headers, query)
        return {"url": self.base + path, "params": query, "headers": headers, **({"data": form} if form else body)}

    def _send(self, verb: str, r: dict) -> tuple[int, dict, bytes]:
        import httpx
        from .web import WebError
        host = urllib.parse.urlsplit(r["url"]).hostname
        with self.app.http(httpx.Timeout(90, connect=15)) as http:
            for _ in range(HOPS):
                try:
                    if not self.own:
                        self.app.web._check_url(r["url"])
                except WebError as exc:
                    raise ServiceError(str(exc)) from exc
                if self.keys and r["url"].startswith("http://") and not self.own:
                    raise ServiceError("Der Dienst ist nur unverschlüsselt erreichbar, dahin geht kein Schlüssel")
                with http.stream(verb.upper(), **r) as got:
                    if got.is_redirect and verb in READS:
                        url = urllib.parse.urljoin(str(got.url), got.headers["location"])
                        r = {"url": url, "headers": r["headers"] if urllib.parse.urlsplit(url).hostname == host else {}}  # der Schlüssel gehört nur diesem Dienst
                        continue
                    return got.status_code, dict(got.headers), read(got, MAX_BODY)
        raise ServiceError("Zu viele Weiterleitungen")

    def _answer(self, a: Action, r: dict) -> tuple[int, dict, bytes]:
        """Abschicken. Was nichts verändert, darf nach einer Störung noch einmal hin."""
        import httpx
        for last in (False, True):
            try:
                status, headers, body = self._send(a.verb, r)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise ServiceError(f"{self.base} ist nicht erreichbar: {exc}") from exc
            except httpx.HTTPError as exc:
                if not a.reads:
                    raise Unclear(f"{self.name}: {exc or type(exc).__name__}") from exc
                if last:
                    raise ServiceError(f"{self.name} antwortet nicht: {exc or type(exc).__name__}") from exc
                continue
            wait = headers.get("retry-after", "2")
            if last or not (status == 429 or a.reads and status in (502, 503, 504)) or not wait.isdigit() or int(wait) > WAIT_S:
                break
            time.sleep(int(wait))
        return status, headers, body

    def call(self, tool: str, args: dict) -> tuple[str, list[tuple[str, bytes, str]]]:
        a = self.tools[tool]
        status, headers, body = self._answer(a, self._request(a, args))
        kind = headers.get("content-type", "")
        if status < 400 and (end := _file_kind(kind, body)):
            return "", [(f"{tool[:40]}.{end}", body, _mime(kind) or "application/octet-stream")]
        charset = re.search(r"charset=[\"']?([\w-]+)", kind)
        text = body.decode(charset[1] if charset and known(charset[1]) else "utf-8", "replace")
        if status >= 400:
            for k in self.keys:
                text = text.replace(k, "…")
            hint = f" Der Zugang fehlt oder passt nicht. {self.about}" if status in (401, 403) else ""
            raise ServiceError(f"HTTP {status}: {text[:1500].strip() or 'ohne Erklärung'}{hint}")
        try:
            text = json.dumps(json.loads(text), ensure_ascii=False, separators=(",", ":"))  # Einrückungen kosten nur Lesezeit
        except ValueError:
            pass
        return text or f"Erledigt (HTTP {status}, ohne Inhalt)", []


def _mime(content_type: str) -> str:
    return content_type.split(";")[0].strip().lower()


def _file_kind(content_type: str, body: bytes) -> str:
    """Endung, wenn die Antwort eine Datei ist und kein Text. Sonst leer."""
    kind = _mime(content_type)
    if not body or kind.startswith("text/") or re.search(r"json|xml|yaml|javascript|x-www-form", kind) or b"\0" not in body[:4096]:
        return ""
    return {"image/jpeg": "jpg", "audio/mpeg": "mp3"}.get(kind) or re.sub(r"[^a-z0-9]", "", kind.split("/")[-1].split("+")[0])[:8] or "bin"


def known(charset: str) -> bool:
    try:
        return bool("".encode(charset) or True)
    except LookupError:
        return False


def plain(v) -> str:
    return v if isinstance(v, str) else "true" if v is True else "false" if v is False else ",".join(map(plain, v)) if isinstance(v, list) else json.dumps(v, ensure_ascii=False)


def spread(f: dict, v) -> list[tuple[str, str]]:
    """Listen und Objekte in der Adresse: mal wiederholt, mal mit Komma, so wie die Beschreibung es sagt."""
    if isinstance(v, dict):
        return [(f"{f['key']}[{k}]" if f.get("style") == "deepObject" else k, plain(x)) for k, x in v.items()]
    if isinstance(v, list):
        many = f["csv"] == "multi" if f.get("csv") or f["schema"].get("in") else f.get("explode") is not False
        return [(f["key"], plain(x)) for x in v] if many else [(f["key"], plain(v))]
    return [(f["key"], plain(v))]
