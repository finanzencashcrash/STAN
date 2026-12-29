"""Gmail und Google Kalender über die offiziellen REST-APIs (ohne Google-SDK, nur httpx).

Anmeldung: OAuth 2.0 für Desktop-Apps mit PKCE und Loopback-Redirect (`stan google login`).
Das Token liegt außerhalb von ROOT in ~/.config/stan/google_token.json (0600) und gelangt nie in
Prompts, Logs oder Knowledge.

Rechte (minimal für die gewünschten Funktionen):
- gmail.readonly  – Mails lesen
- gmail.modify    – Mails in den Papierkorb verschieben (nie endgültig löschen)
- gmail.compose   – Entwürfe anlegen und (nur nach Freigabe) senden
- calendar.events – Termine lesen, anlegen, ändern, löschen
- calendar.calendarlist.readonly – welche Kalender es gibt (Familie, Uni, Feiertage). Fehlt es (ältere Anmeldung), zählt nur der Hauptkalender

Kurz-IDs: Mails M1, M2 …, Entwürfe ENT1 …, Termine K1 … Das Modell sieht nur diese Kurz-IDs und kann
deshalb keine fremden IDs erfinden (Enums im Werkzeugschema).
"""

from __future__ import annotations

import base64
import copy
import hashlib
import html
import json
import logging
import re
import secrets
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import date, datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

import httpx

from ..ops import undo
from ..ops.journal import fixed, second_try
from ..util import atomic_write_text, cell, clip, iso, payload_hash, read_json
from .net import waiting
from .web import page_links

log = logging.getLogger("stan.google")
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
FORWARDED = "---------- Weitergeleitete Nachricht ----------"  # darunter steht in einem Entwurf die fremde Mail
CAL = "https://www.googleapis.com/calendar/v3"
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly",
          "https://www.googleapis.com/auth/gmail.compose",
          "https://www.googleapis.com/auth/gmail.modify",
          "https://www.googleapis.com/auth/calendar.events",
          "https://www.googleapis.com/auth/calendar.calendarlist.readonly"]
TZ = ZoneInfo("Europe/Berlin")
WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]

REFS_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS ext_refs (
         handle TEXT PRIMARY KEY, kind TEXT NOT NULL, ext_id TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}',
         created_at TEXT NOT NULL, UNIQUE(kind, ext_id))""",
    "CREATE INDEX IF NOT EXISTS ext_refs_kind ON ext_refs(kind, created_at)",
]
CAL_MODES, CAL_MODE = "kalender:modus", ("voll", "ansehen", "ignorieren")
PREFIX = {"mail": "M", "draft": "ENT", "event": "K"}


ANSWERS = {"needsAction": "offen", "accepted": "ja", "declined": "nein", "tentative": "vielleicht"}
EVENT_FIELDS = ("summary", "start", "end", "location", "description", "recurrence", "reminders", "attendees", "colorId", "transparency", "visibility")
MAX_RAW = 10_000_000


def _fields(e: dict, keys) -> dict:
    """Diese Felder eines Termins so, dass sie sich wieder eintragen lassen. Google verlangt, das jeweils andere Zeitfeld ausdrücklich zu leeren."""
    return {k: {"date": None, "dateTime": None, "timeZone": None, **(e.get(k) or {})} if k in ("start", "end") else e.get(k) for k in keys}


def _content(message: dict) -> dict:
    """Ein Entwurf mit allem, was drinsteht."""
    if len(message["raw"]) > MAX_RAW:
        undo.too_big()
    return {"raw": message["raw"], **({"threadId": t} if (t := message.get("threadId")) else {})}


def _taken_apart(mail) -> tuple[list, list]:
    """Text und Anhänge einer Mail, jeweils ohne die Kopfzeilen des Ganzen."""
    if mail.get_content_type() == "multipart/mixed":
        parts = list(mail.iter_parts())
        return [p for p in parts if not p.get_filename()], [p for p in parts if p.get_filename()]
    text = copy.deepcopy(mail)
    for k in {k for k in text.keys() if not k.lower().startswith("content-")}:
        del text[k]
    return [text], []


def _pieces(part):
    """Alle Teile einer Mail. Eine angehängte Mail bleibt ein Stück."""
    if part.is_multipart() and part.get_content_type() != "message/rfc822":
        for p in part.iter_parts():
            yield from _pieces(p)
    else:
        yield part


def _readable(part) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError):  # unbekannter Zeichensatz
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def _attached(name: str, data: bytes) -> EmailMessage:
    from ..documents.make import mime_of
    main, _, sub = mime_of(name).partition("/")
    p = EmailMessage(policy=policy.default)
    p.set_content(data, maintype=main, subtype=sub, filename=name, disposition="attachment")
    return p


def _joined(parts: list) -> EmailMessage:
    out = EmailMessage(policy=policy.default)
    out.make_mixed()
    for p in parts:
        out.attach(p)
    return out


class GoogleError(Exception):
    """API-Fehler mit verständlicher Meldung."""
    status = 0  # Antwort von Google, 0 = kam gar nicht an

    @property
    def gone(self) -> bool:
        return self.status in (404, 410)

    @property
    def away(self) -> bool:
        """Gerade nicht erreichbar (kein Netz oder Störung bei Google), nicht abgelehnt."""
        return self.status >= 500 or isinstance(self.__cause__, httpx.TransportError)


class GoogleUncertain(GoogleError):
    """Geschrieben, aber keine Antwort: Es kann angekommen sein."""


class GoogleNotConnected(GoogleError):
    pass


def fmt_when(dt: datetime, all_day: bool = False) -> str:
    """Zeitpunkt für Vorschauen: Wochentag, Datum, Uhrzeit, Zeitzone mit Sommerzeit-Kennung."""
    if all_day:
        return f"{WEEKDAYS[dt.weekday()]} {dt.strftime('%d.%m.%Y')} (ganztägig)"
    local = dt.astimezone(TZ)
    off = local.utcoffset() or timedelta(0)
    label = "MESZ" if off == timedelta(hours=2) else "MEZ"
    return f"{WEEKDAYS[local.weekday()]} {local.strftime('%d.%m.%Y %H:%M')} ({label}, UTC+{int(off.total_seconds() // 3600)})"


def build_times(day: str, start: str | None, end: str | None, duration_min: int | None) -> dict:
    """Termindaten deterministisch nach Europe/Berlin auflösen (inkl. Sommerzeit)."""
    d = date.fromisoformat(day)
    if not start:
        last = date.fromisoformat(end) if end and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end) else d
        if last < d:
            raise ValueError("Enddatum liegt vor dem Startdatum")
        return {"start": {"date": d.isoformat()}, "end": {"date": (last + timedelta(days=1)).isoformat()},
                "_from": datetime(d.year, d.month, d.day, tzinfo=TZ),
                "_to": datetime(last.year, last.month, last.day, tzinfo=TZ) + timedelta(days=1), "_all_day": True}
    hs, ms = (int(x) for x in start.split(":"))
    s = datetime(d.year, d.month, d.day, hs, ms, tzinfo=TZ)
    if end:
        he, me = (int(x) for x in end.split(":"))
        e = datetime(d.year, d.month, d.day, he, me, tzinfo=TZ)
        if e <= s:
            e += timedelta(days=1)  # z. B. 23:00–01:00
    else:
        e = s + timedelta(minutes=duration_min or 60)
    return {"start": {"dateTime": s.isoformat(), "timeZone": "Europe/Berlin"},
            "end": {"dateTime": e.isoformat(), "timeZone": "Europe/Berlin"}, "_from": s, "_to": e, "_all_day": False}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


QUOTE_HEAD = re.compile(r"(?m)^(Am .{5,80} schrieb .{1,80}:|On .{5,80} wrote:|-----\s*(Original Message|Ursprüngliche Nachricht)|Von: .+\n(Gesendet|Datum):)")


def _own_text(text: str) -> tuple[str, int]:
    """Neuer Text ohne die zitierten Vorgängermails und wie viele Zeichen dafür wegfallen. Antworten unter oder zwischen Zitaten
    gehören zum neuen Text; ob etwas fehlt, erfährt der Leser immer."""
    text = text.strip()
    m = QUOTE_HEAD.search(text)
    head, tail = (text[:m.start()], text[m.start():]) if m else (text, "")
    if tail and re.search(r"(?m)^>", tail):  # mit „>“ zitiert: alles ohne „>“ hat der Absender selbst geschrieben
        lines = tail.splitlines()
        first = next(i for i, l in enumerate(lines) if l.startswith(">"))
        head += "\n".join(lines[first:])
    own = re.sub(r"\n{3,}", "\n\n", "\n".join(l for l in head.splitlines() if not l.startswith(">"))).strip()
    return (own, len(text) - len(own)) if own else (text, 0)  # nur Weitergeleitetes: dann ist das der Inhalt


class Google:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.google
        self.client_file = app.cfg.config_dir / "google_client.json"
        self.token_file = app.cfg.config_dir / "google_token.json"
        self._lock = threading.Lock()
        self._client_for: tuple | None = None  # eine Verbindung für alles: Sonst kostet jede Mail einen neuen Verbindungsaufbau
        self._calendars: tuple[float, list[dict]] | None = None
        self._fetched: dict[str, tuple[float, dict]] = {}  # schon geholt, gleich gelesen (mail_ahead)
        self.expired = False  # Anmeldung abgelaufen: worker.watch sagt dem Owner Bescheid
        with app.db.tx() as c:
            for stmt in REFS_SCHEMA:
                c.execute(stmt)

    # ---------------- Kurz-IDs ----------------
    def ref(self, kind: str, ext_id: str, data: dict | None = None) -> str:
        db = self.app.db
        with db.tx() as c:
            r = c.execute("SELECT handle, data FROM ext_refs WHERE kind=? AND ext_id=?", (kind, ext_id)).fetchone()
            if r:
                # created_at = zuletzt gesehen: auch alte, gerade wiedergefundene Mails sind danach ansprechbar
                c.execute("UPDATE ext_refs SET created_at=? WHERE handle=?", (iso(), r[0]))
                if data:  # ergänzen: Was der Mailwächter dazu notiert hat (Einordnung, Antwortbedarf), überlebt eine spätere Suche
                    c.execute("UPDATE ext_refs SET data=? WHERE handle=?", (json.dumps({k: v for k, v in {**json.loads(r[1] or "{}"), **data}.items() if k != "weg"}, ensure_ascii=False), r[0]))
                return r[0]
            key = f"ref_counter:{kind}"
            row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            n = int(row[0]) + 1 if row else 1
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(n)))
            handle = f"{PREFIX[kind]}{n}"
            c.execute("INSERT INTO ext_refs(handle, kind, ext_id, data, created_at) VALUES (?,?,?,?,?)",
                      (handle, kind, ext_id, json.dumps(data or {}, ensure_ascii=False), iso()))
        return handle

    def resolve(self, handle: str, kind: str | None = None) -> tuple[str, dict]:
        r = self.app.db.one("SELECT kind, ext_id, data FROM ext_refs WHERE handle=?", (handle.upper(),))
        if not r or (kind and r["kind"] != kind):
            raise GoogleError(f"Unbekannte Kennung {handle}")
        return r["ext_id"], cell(r["data"], {})

    def there(self, handle: str) -> bool:
        return bool(self.app.db.one("SELECT 1 FROM ext_refs WHERE handle=?", (handle.upper(),)))

    def recent_handles(self, kind: str, limit: int = 5000) -> list[str]:
        rows = self.app.db.query("SELECT handle FROM ext_refs WHERE kind=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                 (kind, limit))
        return [r["handle"] for r in rows]

    # ---------------- OAuth ----------------
    def connected(self) -> bool:
        return self.cfg.enabled and self.token_file.exists()

    def _client(self) -> dict:
        if not self.client_file.exists():
            raise GoogleNotConnected(f"{self.client_file} fehlt – OAuth-Client aus der Google Cloud Console hier ablegen")
        if not (data := read_json(self.client_file, {})):
            raise GoogleNotConnected(f"{self.client_file} ist nicht lesbar – OAuth-Client aus der Google Cloud Console dort noch einmal ablegen")
        return data.get("installed") or data.get("web") or data

    def _save_token(self, tok: dict) -> None:
        atomic_write_text(self.token_file, json.dumps(tok), mode=0o600)

    def _load_token(self) -> dict:
        if not self.token_file.exists():
            raise GoogleNotConnected("Google nicht verbunden – auf dem PC `stan google login` ausführen")
        if not (tok := read_json(self.token_file, {})).get("refresh_token"):
            raise GoogleNotConnected("Google-Anmeldung ist nicht mehr lesbar – auf dem PC `stan google login` ausführen")
        return tok

    def login(self, open_browser: bool = True, port: int = 0) -> dict:
        """Interaktive Anmeldung (läuft lokal auf dem PC). Gibt die erteilten Scopes zurück."""
        client = self._client()
        verifier = _b64url(secrets.token_bytes(48))
        challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
        state = secrets.token_urlsafe(16)
        result: dict = {}

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if q.get("state", [""])[0] == state:
                    result.update({k: v[0] for k, v in q.items()})
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                ok = "code" in result
                self.wfile.write(("<h2>STAN: " + ("Google verbunden. Du kannst dieses Fenster schließen."
                                                    if ok else "Anmeldung fehlgeschlagen.") + "</h2>").encode())

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", port), H)
        redirect = f"http://127.0.0.1:{srv.server_address[1]}"
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code",
            "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256"})
        print("Im Browser anmelden und STAN die Rechte erteilen:\n" + url)
        if open_browser:
            import webbrowser
            webbrowser.open(url)
        srv.timeout = 300
        deadline = time.time() + 300
        while "code" not in result and "error" not in result and time.time() < deadline:
            srv.handle_request()
        srv.server_close()
        if "code" not in result:
            raise GoogleError(f"Anmeldung abgebrochen: {result.get('error', 'Zeitüberschreitung')}")
        with self.app.http() as h:
            r = h.post(TOKEN_URL, data={"code": result["code"], "client_id": client["client_id"],
                                         "client_secret": client.get("client_secret", ""), "redirect_uri": redirect,
                                         "grant_type": "authorization_code", "code_verifier": verifier})
        if r.status_code != 200:
            raise GoogleError(f"Token-Tausch fehlgeschlagen: {r.text[:200]}")
        tok = r.json()
        if "refresh_token" not in tok:
            raise GoogleError("Google hat kein Refresh-Token geliefert – in den Kontoeinstellungen den Zugriff "
                              "von STAN entfernen und erneut anmelden")
        tok["expires_at"] = time.time() + tok.get("expires_in", 3600)
        self._save_token(tok)
        self.expired, self._calendars = False, None
        return {"scopes": tok.get("scope", "").split()}

    def logout(self) -> None:
        if self.token_file.exists():
            try:
                tok = self._load_token()
                with self.app.http() as h:
                    h.post("https://oauth2.googleapis.com/revoke", data={"token": tok.get("refresh_token", "")})
            except Exception:
                pass
            self.token_file.unlink()

    def _access_token(self, force: bool = False) -> str:
        with self._lock:
            tok = self._load_token()
            if not force and tok.get("access_token") and tok.get("expires_at", 0) > time.time() + 60:
                return tok["access_token"]
            client = self._client()
            with self.app.http() as h:
                r = h.post(TOKEN_URL, data={"client_id": client["client_id"], "client_secret": client.get("client_secret", ""),
                                             "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
            if r.status_code != 200:
                if "invalid_grant" in r.text:
                    self.expired = True
                    raise GoogleNotConnected("Google-Anmeldung abgelaufen oder widerrufen – `stan google login` erneut "
                                             "ausführen (bei App-Status „Testen“ laufen Tokens nach 7 Tagen ab)")
                raise GoogleError(f"Token-Erneuerung fehlgeschlagen ({r.status_code})")
            new = r.json()
            self.expired = False
            tok.update(access_token=new["access_token"], expires_at=time.time() + new.get("expires_in", 3600))
            self._save_token(tok)
            return tok["access_token"]

    def _http(self):
        t = self.app.http_transport
        with self._lock:
            if not self._client_for or self._client_for[0] is not t:
                self._client_for = (t, self.app.http(timeout=30, patient=False))
            return self._client_for[1]

    RETRY_WAIT = 1.5
    _down = 0.0  # bis dahin gilt das Netz als weg

    def _req(self, method: str, url: str, **kw):
        if not self.cfg.enabled:
            raise GoogleNotConnected("Google ist in stan.yaml nicht aktiviert (google.enabled: true)")
        renewed, wait = False, self.RETRY_WAIT
        tries = 4 if time.monotonic() < self._down else 7  # eine Minute Geduld; ist das Netz länger weg, dann nicht jedes Mal von vorn
        for attempt in range(tries):
            try:
                r = self._http().request(method, url, headers={"Authorization": f"Bearer {self._access_token(force=renewed)}"}, **kw)
            except httpx.TransportError as exc:
                unsent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))  # keine Verbindung: Es kann nichts angekommen sein
                if method != "GET" and not unsent or attempt == tries - 1:  # sonst ist beim Schreiben unklar, ob es schon ankam
                    self._down = time.monotonic() + 300 if unsent else self._down
                    if unsent or method == "GET":
                        waiting(exc)
                    raise (GoogleError if unsent or method == "GET" else GoogleUncertain)(f"Google nicht erreichbar: {exc}") from exc
            else:
                if r.status_code == 401 and not renewed:
                    renewed = True
                    continue
                # zu viele Anfragen: nichts ist passiert, gleich noch einmal. Störung bei Google: nur beim Lesen wiederholen
                busy = r.status_code == 429 or r.status_code == 403 and "ateLimitExceeded" in r.text or r.status_code >= 500 and method == "GET"
                if not busy or attempt >= 3:
                    break
            time.sleep(wait)
            wait *= 2
        if r.status_code >= 400:
            try:
                msg = r.json().get("error", {}).get("message", r.text[:200])
            except Exception:
                msg = r.text[:200]
            if r.status_code == 403 and "scope" in msg.lower():
                msg += " – Berechtigung fehlt, bitte einmal `stan google login` neu ausführen"
            if r.status_code >= 500 and method == "GET" or r.status_code == 429:
                waiting(GoogleError(f"Google-API {r.status_code}: {msg}"))
            exc = (GoogleUncertain if r.status_code >= 500 and method != "GET" else GoogleError)(f"Google-API {r.status_code}: {msg}")
            exc.status = r.status_code
            raise exc
        return r.json() if r.content else {}

    # ---------------- Gmail ----------------
    @staticmethod
    def _headers(payload: dict) -> dict:
        return {h["name"].lower(): h["value"] for h in payload.get("headers", [])}

    def _summary(self, m: dict) -> dict:
        hd = self._headers(m.get("payload", {}))
        name, addr = parseaddr(hd.get("from", ""))
        info = {"id": m["id"], "thread_id": m.get("threadId"), "from": hd.get("from", ""), "from_addr": addr.lower(),
                "from_name": name or addr, "to": hd.get("to", ""), "cc": hd.get("cc", ""), "subject": hd.get("subject", "(ohne Betreff)"),
                "date": hd.get("date", ""), "snippet": html.unescape(m.get("snippet", "")), "labels": m.get("labelIds", []),
                "reply_to": hd.get("reply-to", ""), "message_id": hd.get("message-id", ""), "references": hd.get("references", ""),
                "bulk": bool(hd.get("list-unsubscribe") or hd.get("list-id") or hd.get("precedence", "").lower() in ("bulk", "list")
                             or re.search(r"no-?reply|newsletter|mailer-daemon|notifications?@", addr, re.I))}
        info["handle"] = self.ref("mail", m["id"], {"from": info["from"], "to": info["to"][:200], "subject": info["subject"], "thread_id": info["thread_id"], "labels": info["labels"], "date": info["date"], "snippet": info["snippet"],
                                                    **({"bulk": True} if info["bulk"] else {})})
        return info

    HEADERS = ("From", "To", "Cc", "Subject", "Date", "List-Unsubscribe", "List-Id", "Precedence", "Message-ID", "References", "Reply-To")

    def _each(self, fn, items: list) -> list:
        """Viele Abfragen nebeneinander, Ergebnisse in der alten Reihenfolge."""
        if len(items) < 2:
            return [fn(x) for x in items]
        with ThreadPoolExecutor(8) as pool:
            return [f.result() for f in [pool.submit(copy_context().run, fn, x) for x in items]]

    def _meta(self, ids: list[str], headers=HEADERS) -> list[dict]:
        ask = [("format", "metadata"), *[("metadataHeaders", h) for h in headers]]
        return self._each(lambda i: self._req("GET", f"{GMAIL}/messages/{i}", params=ask), ids)

    def mail_list(self, query: str | None = None, max_results: int = 10, skip: int = 0) -> list[dict]:
        return [self._summary(m) for m in self._meta(self._ids(query or "in:inbox", skip + min(max_results, 100))[skip:])]

    def mail_mark(self, handles: list[str], add: list[str], remove: list[str]) -> int:
        """Gelesen, archiviert, markiert, einsortiert: alles nur Label, jederzeit umkehrbar."""
        ids = [self.resolve(h, "mail")[0] for h in handles]
        if "INBOX" in add:  # zurück in den Posteingang heißt auch: raus aus dem Papierkorb
            def binned(i):
                return "TRASH" in self._req("GET", f"{GMAIL}/messages/{i}", params={"format": "minimal"}).get("labelIds", [])
            if out := fixed("aus dem Papierkorb", lambda: [i for i, yes in zip(ids, self._each(binned, ids)) if yes]):
                self._each(lambda i: self._req("POST", f"{GMAIL}/messages/{i}/untrash"), out)
                undo.note("mail", ids=out, dazu=[], weg=["TRASH"])
            remove = [*remove, "SPAM"]
        changes = fixed("label", lambda: self._changes(handles, add, remove))
        self._req("POST", f"{GMAIL}/messages/batchModify", json={"ids": ids, "addLabelIds": add, "removeLabelIds": remove})
        self._labelled(ids, add, remove, changes)
        return len(ids)

    def _changes(self, handles: list[str], add: list[str], remove: list[str]) -> list[list]:
        """An welchen Mails sich welches Label wirklich ändern wird: Zurückgedreht wird später nur das. Unbekannter Stand zählt als Änderung. [Label, dazu, Mails]"""
        changed: dict[tuple[str, bool], list[str]] = {}
        for h in handles:
            mid, data = self.resolve(h, "mail")
            have = data.get("labels")
            for label, on in [*((x, True) for x in add), *((x, False) for x in remove if x != "SPAM" or "SPAM" in (have or []))]:
                if have is None or (label in have) != on:
                    changed.setdefault((label, on), []).append(mid)
        return [[label, on, ids] for (label, on), ids in changed.items()]

    def _labelled(self, ids: list[str], add: list[str], remove: list[str], changes: list[list]) -> None:
        """Nach getaner Arbeit: den gemerkten Stand nachziehen und mitschreiben, was sich geändert hat."""
        for r in self.app.db.query(f"SELECT ext_id, data FROM ext_refs WHERE kind='mail' AND ext_id IN ({','.join('?' * len(ids))})", tuple(ids)):
            if (have := cell(r["data"], {}).get("labels")) is not None:
                self.ref("mail", r["ext_id"], {"labels": [*(x for x in have if x not in remove), *(x for x in add if x not in have)]})
        for label, on, mine in changes:
            if mine := [i for i in mine if i in ids]:
                undo.note("mail", ids=mine, dazu=[label] if on else [], weg=[] if on else [label])

    def relabel(self, ids: list[str], add: list[str], remove: list[str]) -> None:
        """Label an Mails nach ihrer Kennung bei Gmail setzen und nehmen, auch INBOX und TRASH."""
        for i in range(0, len(ids), 500):
            self._req("POST", f"{GMAIL}/messages/batchModify", json={"ids": ids[i:i + 500], "addLabelIds": add, "removeLabelIds": remove})
        undo.note("mail", ids=ids, dazu=add, weg=remove)
        with self.app.db.tx() as c:  # der gemerkte Stand gilt nicht mehr
            for i in ids:
                c.execute("UPDATE ext_refs SET data=json_remove(data, '$.labels') WHERE kind='mail' AND ext_id=?", (i,))

    def label_id(self, name: str, create: bool = False) -> str:
        labels = self._req("GET", f"{GMAIL}/labels").get("labels", [])
        if hit := next((x["id"] for x in labels if x["name"].lower() == name.lower()), None):
            return hit
        if not create:
            own = ", ".join(x["name"] for x in labels if x.get("type") == "user") or "keine"
            raise GoogleError(f"Label „{name}“ gibt es nicht. Vorhanden: {own}")
        return self._req("POST", f"{GMAIL}/labels", json={"name": name, "labelListVisibility": "labelShow", "messageListVisibility": "show"})["id"]

    def waiting_for_reply(self, handle: str, days: int = 21) -> bool:
        """Liegt die Mail noch unbeantwortet da? Nein, wenn der Owner danach geschrieben hat, sie gelöscht ist oder zu lange her."""
        mid, data = self.resolve(handle, "mail")
        thread = self._req("GET", f"{GMAIL}/threads/{data['thread_id']}", params={"format": "minimal"}).get("messages", [])
        mine = next((m for m in thread if m["id"] == mid), None)
        if not mine or "TRASH" in mine.get("labelIds", []):
            return False
        at = int(mine.get("internalDate", 0))
        return at > (time.time() - days * 86400) * 1000 and not any("SENT" in m.get("labelIds", []) and int(m.get("internalDate", 0)) > at for m in thread)

    def unanswered(self, query: str = "", days: int = 45, after: int = 3, limit: int = 25) -> list[dict]:
        """Selbst Geschriebenes, auf das im selben Verlauf nichts mehr zurückkam. Eine je Verlauf, die neueste zuerst; an sich selbst und an Automaten zählt nicht."""
        mine: dict[str, dict] = {}
        for m in self.mail_list(f"in:sent newer_than:{days}d older_than:{after}d {query}".strip(), 60):
            to = [x.lower() for _, x in getaddresses([m["to"], m["cc"]])]
            if any(x and x != m["from_addr"] and not re.search(r"no-?reply|newsletter|mailer-daemon", x) for x in to):
                mine.setdefault(m["thread_id"], m)

        def quiet(m: dict) -> bool:
            thread = self._req("GET", f"{GMAIL}/threads/{m['thread_id']}", params={"format": "minimal"}).get("messages", [])
            return not any(int(x.get("internalDate", 0)) > int(next((y.get("internalDate", 0) for y in thread if y["id"] == m["id"]), 0)) for x in thread if x["id"] != m["id"])
        waiting = list(mine.values())
        return [m for m, ok in zip(waiting, self._each(quiet, waiting)) if ok][:limit]

    def mail_ids(self, query: str, limit: int) -> list[str]:
        return self._ids(query, limit)

    def mail_infos(self, ids: list[str]) -> list[dict]:
        return [self._summary(m) for m in self._meta(ids)]

    ADS_QUERY = "in:inbox -is:starred -is:important (category:promotions OR category:social OR unsubscribe)"

    def _ids(self, query: str, limit: int) -> list[str]:
        ids, token = [], None
        while len(ids) < limit:
            params = {"q": query, "maxResults": min(100, limit - len(ids)), **({"includeSpamTrash": "true"} if re.search(r"\bin:(trash|spam|anywhere)\b", query) else {})}
            if token:
                params["pageToken"] = token
            data = self._req("GET", f"{GMAIL}/messages", params=params)
            ids += [m["id"] for m in data.get("messages", [])]
            token = data.get("nextPageToken")
            if not token:
                break
        return ids[:limit]

    def ads_scan(self, limit: int = 300) -> dict:
        """Werbe-Kandidaten nach Absender gruppieren (nur lesen)."""
        groups: dict[str, dict] = {}
        ids = self._ids(self.ADS_QUERY, limit)
        for m in self._meta(ids, ("From", "Subject")):
            hd = self._headers(m.get("payload", {}))
            name, addr = parseaddr(hd.get("from", ""))
            addr = addr.lower() or "unbekannt"
            g = groups.setdefault(addr, {"absender": addr, "name": name[:40], "anzahl": 0,
                                         "beispiel": hd.get("subject", "")[:70]})
            g["anzahl"] += 1
        return {"geprueft": len(ids), "absender": sorted(groups.values(), key=lambda g: -g["anzahl"])}

    def sender_ids(self, addr: str, limit: int = 500) -> list[str]:
        return self._ids(f'{self.ADS_QUERY} from:"{addr}"', limit)

    @staticmethod
    def reply_address(info: dict) -> str:
        """Wohin eine Antwort gehört: an die gewünschte Antwortadresse (Reply-To), bei einer eigenen Mail an deren Empfänger."""
        target = info["to"] if "SENT" in info["labels"] else info["reply_to"] or info["from"]
        return ", ".join(addr for _, addr in getaddresses([target]) if addr)

    def trash_ids(self, ids: list[str]) -> int:
        self.relabel(ids, ["TRASH"], ["INBOX"])
        return len(ids)

    def mail_trash(self, handle: str) -> None:
        """In den Papierkorb (30 Tage rückholbar) – kein endgültiges Löschen."""
        ext, _ = self.resolve(handle, "mail")
        self._req("POST", f"{GMAIL}/messages/{ext}/trash")

    def mails_trash(self, handles: list[str]) -> tuple[list[str], list[str]]:
        """Mehrere auf einmal. (erledigt, Fehler)"""
        def one(h):
            try:
                self.mail_trash(h)
            except GoogleError as exc:
                return f"{h}: {exc}"
        changes = fixed("label", lambda: self._changes(handles, ["TRASH"], ["INBOX"]))
        failed = [x for x in self._each(one, handles) if x]
        bad = {x.split(":")[0] for x in failed}
        done = [h for h in handles if h not in bad]
        if done:
            self._labelled([self.resolve(h, "mail")[0] for h in done], ["TRASH"], ["INBOX"], changes)
        return done, failed

    def _walk(self, part: dict, texts: dict, atts: list) -> None:
        mime = part.get("mimeType", "")
        body = part.get("body", {})
        if part.get("filename"):
            if not body.get("attachmentId") and not body.get("data"):
                return
            atts.append({"filename": part["filename"], "attachment_id": body.get("attachmentId", ""), "size": body.get("size", 0),
                         "mime": mime, **({"data": body["data"]} if body.get("data") else {})})
        elif mime in ("text/plain", "text/html") and (body.get("data") or body.get("attachmentId")):
            texts.setdefault(mime, []).append(body)  # eine Mail kann mehrere Textteile haben, z. B. vor und nach einem Bild
        for p in part.get("parts", []) or []:
            self._walk(p, texts, atts)

    def _part(self, texts: dict, mime: str, message_id: str | None) -> str:
        """Alle Textteile einer Art. Lange liefert Gmail getrennt nach."""
        out = []
        for b in texts.get(mime, []):
            if not b.get("data"):
                b["data"] = self._req("GET", f"{GMAIL}/messages/{message_id}/attachments/{b['attachmentId']}")["data"] if message_id else ""
            out.append(_unb64url(b["data"]).decode("utf-8", "replace"))
        return "\n".join(out)

    def _text(self, texts: dict, message_id: str | None) -> str:
        """Der ganze Text einer Mail."""
        plain, rich = self._part(texts, "text/plain", message_id).strip(), _html_to_text(self._part(texts, "text/html", message_id))
        # manche Programme legen als reinen Text nur einen Stummel bei („Bitte im Browser ansehen“)
        return rich if len(rich) > 400 and len(plain) < len(rich) * 0.4 else plain or rich

    def mail_ahead(self, handles: list[str]) -> None:
        """Gleich gebrauchte Mails nebeneinander holen: Einzeln nacheinander wartet man bei jeder auf die Leitung. Was nicht klappt, meldet mail_get."""
        def fetch(mid):
            try:
                return mid, (time.monotonic(), self._req("GET", f"{GMAIL}/messages/{mid}", params={"format": "full"}))
            except GoogleError:
                return mid, None
        self._fetched = {k: v for k, v in self._each(fetch, [self.resolve(h, "mail")[0] for h in handles]) if v}

    def mail_get(self, handle: str) -> dict:
        mid, _ = self.resolve(handle, "mail")
        at, m = self._fetched.pop(mid, (0, None))
        if m is None or time.monotonic() - at > 300:
            m = self._req("GET", f"{GMAIL}/messages/{mid}", params={"format": "full"})
        info = self._summary(m)
        texts: dict = {}
        atts: list = []
        self._walk(m.get("payload", {}), texts, atts)
        info["full"] = self._text(texts, mid) or info["snippet"]
        info["body"], info["quoted_chars"] = _own_text(info["full"])
        self.ref("mail", mid, {"auszug": clip(info["body"].strip(), 1200)})  # damit die Suche sie auch ohne Gmail findet (retrieval/notes.py)
        info["attachments"] = atts
        info["links"] = page_links(self._part(texts, "text/html", mid))  # im Text einer gestalteten Mail stehen nur die Beschriftungen
        return info

    def attachment_text(self, info: dict, limit: int | None = None) -> str:
        """Text aus den Anhängen (PDF, Word, Excel, Text) – nur zum Lesen, nichts wird abgelegt."""
        from ..documents.parsers import parse
        out = []
        atts = info.get("attachments") or []
        share = limit // max(1, min(3, len(atts))) if limit else 10**9
        for a in atts[:3]:
            name = a["filename"]
            try:
                if a.get("size", 0) > 10 * 1024 * 1024:
                    raise ValueError("zu groß")
                p = parse(self.attachment(info["handle"], a), name)
                text = "\n".join(s.text for s in p.segments)
                for t in p.tables:
                    text += "\n" + "\n".join(" | ".join(str(x) for x in row) for row in [t.columns, *t.rows[:200]])
                    text += f"\n…[{len(t.rows) - 200} weitere Zeilen, mail_attachment legt die Datei ganz ab]" if len(t.rows) > 200 else ""
                text = text.strip()
                out.append(f"<anhang name=\"{name}\">\n{clip(text, share) or '(kein Text lesbar, evtl. Scan)'}\n</anhang>")
            except Exception as exc:
                out.append(f"<anhang name=\"{name}\">(nicht lesbar: {exc.__class__.__name__})</anhang>")
        if len(atts) > 3:
            out.append("Noch nicht gelesen: " + ", ".join(a["filename"] for a in atts[3:]) + " (mail_attachment holt sie)")
        return "\n".join(out)

    def attachment(self, handle: str, att: dict) -> bytes:
        if att.get("data"):  # kleine Anhänge liefert Gmail gleich mit
            return _unb64url(att["data"])
        attachment_id = att["attachment_id"]
        mid, _ = self.resolve(handle, "mail")
        d = self._req("GET", f"{GMAIL}/messages/{mid}/attachments/{attachment_id}")
        return _unb64url(d["data"])

    def build_mime(self, to: str, subject: str, body: str, reply: dict | None = None, cc: str | None = None,
                   files: list[tuple[str, bytes]] | None = None) -> EmailMessage:
        msg = EmailMessage()
        to, subject, cc = (" ".join(x.split()) if x else x for x in (to, subject, cc))  # ein Zeilenumbruch in einer Kopfzeile lässt die ganze Mail scheitern
        if to:
            msg["To"] = to
        if cc:
            msg["Cc"] = cc
        if reply:
            subj = " ".join(reply.get("subject", "").split())
            msg["Subject"] = subject or (subj if re.match(r"(?i)^(re|aw):", subj) else f"Re: {subj}")
            if reply.get("message_id"):
                msg["In-Reply-To"] = reply["message_id"]
                msg["References"] = (reply.get("references", "") + " " + reply["message_id"]).strip()
        else:
            msg["Subject"] = subject
        msg.set_content(body)
        for name, data in files or []:
            from ..documents.make import mime_of
            main, _, sub = mime_of(name).partition("/")
            msg.add_attachment(data, maintype=main, subtype=sub, filename=name)
        return msg

    def _forward(self, msg: EmailMessage, handle: str) -> tuple[str, list[str]]:
        """Eine ganze Mail an diesen Entwurf hängen, wie es Mailprogramme beim Weiterleiten tun: Kopf, Text samt Gestaltung und alle Anhänge.
        Zurück kommen der Text und die Namen der Anhänge."""
        mid, _ = self.resolve(handle, "mail")
        old = message_from_bytes(_unb64url(self._req("GET", f"{GMAIL}/messages/{mid}", params={"format": "raw"})["raw"]), policy=policy.default)
        plain, rich = old.get_body(("plain",)), old.get_body(("html",))
        head = [f"{label}: {old[k]}" for label, k in (("Von", "From"), ("Datum", "Date"), ("Betreff", "Subject"), ("An", "To"), ("Cc", "Cc")) if old[k]]
        own, line = msg.get_content().strip(), FORWARDED
        said = _readable(plain) if plain else _html_to_text(_readable(rich)) if rich else ""
        text = "\n".join([*([own, ""] if own else []), line, *head, "", said])
        msg.set_content(text)
        if rich:
            top = "".join(f"{html.escape(x)}<br>" for x in [*([*own.splitlines(), ""] if own else []), line, *head, ""])
            msg.add_alternative(f"<div>{top}</div>\n{_readable(rich)}", subtype="html")
        files = [p for p in _pieces(old) if p is not plain and p is not rich and (p.get_filename() or p["Content-ID"] or p.is_multipart())]
        if files:
            msg.make_mixed()
        for p in files:
            msg.attach(p)
        return text, [n for p in files if (n := p.get_filename())]

    def draft_create(self, to: str, subject: str, body: str, reply_handle: str | None = None, cc: str | None = None,
                     files: list[tuple[str, bytes]] | None = None, file_ids: list[str] | None = None, forward: str | None = None) -> dict:
        """Entwurf anlegen. Ohne Empfänger erlaubt: den trägt der Owner nach. forward: diese Mail unter den Text setzen."""
        reply = None
        thread_id = None
        if reply_handle:
            reply = self.mail_get(reply_handle)
            thread_id = reply["thread_id"]
            to = to or self.reply_address(reply)
        if forward and not subject:
            subject = f"Fwd: {self.resolve(forward, 'mail')[1].get('subject', '')}"
        mime, more = self.build_mime(to, subject, body, reply, cc, None if forward else files), []
        if forward:
            body, more = self._forward(mime, forward)
            if files and mime.get_content_type() != "multipart/mixed":
                mime.make_mixed()
            for name, data in files or []:
                mime.attach(_attached(name, data))
        self._check_draft(to, cc, len(mime.as_bytes()) * 3 // 4 if forward else sum(len(d) for _, d in files or []))
        payload = {"message": {"raw": _b64url(mime.as_bytes())}}
        if thread_id:
            payload["message"]["threadId"] = thread_id
        d = self._req("POST", f"{GMAIL}/drafts", json=payload)
        info = {"to": to, "cc": cc or "", "subject": str(mime["Subject"]), "body": body, "reply_to": reply_handle, **({"forward": forward} if forward else {}),
                "files": file_ids or [], "anhänge": [n for n, _ in files or []]}
        info["handle"] = self.ref("draft", d["id"], info)
        info["alle_anhänge"] = [*more, *info["anhänge"]]
        undo.note("entwurf", griff=info["handle"], vorher=None, nachher=True, info={})
        return info

    def draft_restore(self, handle: str, old: dict, info: dict) -> None:
        """Einen Entwurf so zurückholen, wie er war, auch einen gelöschten. Er behält seine Kennung."""
        if self.app.db.one("SELECT 1 FROM ext_refs WHERE handle=?", (handle,)):
            did, was = self.resolve(handle, "draft")
            now = self._req("GET", f"{GMAIL}/drafts/{did}", params={"format": "raw"})["message"]
            self._req("PUT", f"{GMAIL}/drafts/{did}", json={"message": old})
            undo.note("entwurf", griff=handle, vorher=_content(now), nachher=True, info=was)
        else:
            did = second_try() and self._draft_like(old) or self._req("POST", f"{GMAIL}/drafts", json={"message": old})["id"]
            undo.note("entwurf", griff=handle, vorher=None, nachher=True, info={})
        self._bind(handle, "draft", did, info)

    def _draft_like(self, message: dict) -> str | None:
        """Liegt dieser Entwurf schon da? Nach einem Abbruch ist offen, ob er noch angekommen ist."""
        def seen(raw: str) -> tuple:
            m = message_from_bytes(_unb64url(raw), policy=policy.default)
            body = m.get_body(("plain", "html"))
            return str(m["To"] or ""), str(m["Subject"] or ""), " ".join(body.get_content().split()) if body else ""
        want = seen(message["raw"])
        return next((i for i in self._live_drafts()[:20] if seen(self._req("GET", f"{GMAIL}/drafts/{i}", params={"format": "raw"})["message"]["raw"]) == want), None)

    def _bind(self, handle: str, kind: str, ext_id: str, data: dict) -> None:
        """Eine bekannte Kennung zeigt ab jetzt hierhin."""
        with self.app.db.tx() as c:
            c.execute("DELETE FROM ext_refs WHERE handle=? OR kind=? AND ext_id=?", (handle, kind, ext_id))
            c.execute("INSERT INTO ext_refs(handle, kind, ext_id, data, created_at) VALUES (?,?,?,?,?)", (handle, kind, ext_id, json.dumps(data, ensure_ascii=False), iso()))

    @staticmethod
    def _check_draft(to: str, cc: str | None, size: int) -> None:
        for _, addr in getaddresses([x for x in (to, cc) if x]):
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", addr):
                raise GoogleError(f"Ungültige Adresse: {addr}")
        if size > 20 * 1024 * 1024:
            raise GoogleError("Anhänge zusammen größer als 20 MB")

    def draft_update(self, handle: str, *, to: str | None = None, cc: str | None = None, subject: str | None = None, body: str | None = None,
                     files: list[tuple[str, bytes]] | None = None, file_ids: list[str] | None = None, reply_handle: str | None = None) -> dict:
        """Entwurf ändern. Grundlage ist, was gerade in Gmail liegt: Gestaltung, Verlauf und Anhänge, die der Owner dort ergänzt hat, bleiben.
        files ersetzt die Anhänge von STAN; [] entfernt alle. None heißt überall: bleibt, wie es ist."""
        did, old, m = self._draft_before(handle)
        cur = message_from_bytes(_unb64url(m["raw"]), policy=policy.default)
        text, atts = _taken_apart(cur)
        before = [p.get_filename() for p in atts]
        if body is not None:
            new = EmailMessage(policy=policy.default)
            new.set_content(body)
            if old.get("forward"):  # nur die eigenen Worte ändern sich, die weitergeleitete Mail bleibt darunter
                self._forward(new, old["forward"])
            text = _taken_apart(new)[0]
        if files is not None:
            mine = {*(old.get("anhänge") or []), *(n for n, _ in files)}
            atts = [*(p for p in atts if files and p.get_filename() not in mine), *(_attached(n, d) for n, d in files)]
        head, thread_id = {k: str(cur[k]) for k in ("From", "To", "Cc", "Bcc", "Subject", "In-Reply-To", "References", "Reply-To") if cur[k]}, m.get("threadId")
        if reply_handle:
            reply = self.mail_get(reply_handle)
            thread_id = reply["thread_id"]
            head.update({"To": to or self.reply_address(reply), "In-Reply-To": reply["message_id"], "References": f"{reply.get('references', '')} {reply['message_id']}".strip()})
        head.update({k: v for k, v in (("To", to), ("Cc", cc), ("Subject", subject)) if v is not None})
        self._check_draft(head.get("To", ""), head.get("Cc"), sum(len(p.get_payload(decode=True) or b"") for p in atts))
        out = text[0] if len(text) == 1 and not atts else _joined([*text, *atts])
        for k, v in head.items():
            if v:
                out[k] = v
        self._req("PUT", f"{GMAIL}/drafts/{did}", json={"id": did, "message": {"raw": _b64url(out.as_bytes()), **({"threadId": thread_id} if thread_id else {})}})
        now = [p.get_filename() for p in atts]
        info = {"to": head.get("To", ""), "cc": head.get("Cc", ""), "subject": head.get("Subject", ""), "reply_to": reply_handle or old.get("reply_to"), **({"forward": old["forward"]} if old.get("forward") else {}),
                "files": file_ids if files is not None else old.get("files") or [], "anhänge": [n for n, _ in files] if files is not None else old.get("anhänge") or []}
        undo.note("entwurf", griff=handle.upper(), vorher=_content(m), nachher=True, info=old)
        self.ref("draft", did, info)
        return {**info, "handle": handle.upper(), "alle_anhänge": now, "entfernt": [n for n in before if n not in now]}

    def _live_drafts(self) -> list[str]:
        """Entwürfe, die es in Gmail wirklich gibt, neueste zuerst. Vom Owner gesendete oder gelöschte verlieren hier ihre Kennung."""
        ids, token = [], None
        while True:
            d = self._req("GET", f"{GMAIL}/drafts", params={"maxResults": 100, **({"pageToken": token} if token else {})})
            ids += [x["id"] for x in d.get("drafts", [])]
            token = d.get("nextPageToken")
            if not token:
                break
        with self.app.db.tx() as c:
            for r in c.execute("SELECT handle, ext_id FROM ext_refs WHERE kind='draft'").fetchall():
                if r[1] not in ids:
                    c.execute("DELETE FROM ext_refs WHERE handle=?", (r[0],))
        return ids

    def drafts(self, limit: int = 30) -> tuple[list[dict], int]:
        """Entwürfe in Gmail, auch die der Owner selbst angefangen hat, und wie viele es insgesamt sind."""
        ids = self._live_drafts()
        handles = [self.ref("draft", i) for i in reversed(ids[:limit])][::-1]
        return self._each(self.draft_get, handles), len(ids)

    def draft_get(self, handle: str) -> dict:
        did, data = self.resolve(handle, "draft")
        d = self._req("GET", f"{GMAIL}/drafts/{did}", params={"format": "full"})
        m = d.get("message", {})
        hd = self._headers(m.get("payload", {}))
        texts: dict = {}
        atts: list = []
        self._walk(m.get("payload", {}), texts, atts)
        return {"attachments": [a["filename"] for a in atts], "handle": handle.upper(), "draft_id": did, "to": hd.get("to", ""), "cc": hd.get("cc", ""),
                "subject": hd.get("subject", ""), "body": self._text(texts, m.get("id"))}

    def drafts_with(self, document_id: str) -> list[str]:
        """Entwürfe, denen dieses Dokument als Anhang beiliegt. Der Anhang ist eine Kopie und ändert sich nicht mit."""
        def known() -> list[str]:
            return [r["handle"] for r in self.app.db.query("SELECT handle, data FROM ext_refs WHERE kind='draft'")
                    if document_id in (cell(r["data"], {}).get("files") or [])]
        out = known()
        if out:
            try:
                self._live_drafts()
            except GoogleError as exc:
                log.info("Entwürfe nicht abgeglichen: %s", exc)
            out = known()
        return out

    def _draft_before(self, handle: str) -> tuple[str, dict, dict]:
        """Ein Entwurf, bevor er geändert oder gelöscht wird: (Kennung bei Gmail, was STAN dazu weiß, Inhalt)."""
        def look():
            did, info = self.resolve(handle, "draft")
            return did, info, self._req("GET", f"{GMAIL}/drafts/{did}", params={"format": "raw"})["message"]
        return tuple(fixed(f"entwurf:{handle.upper()}", look))

    def draft_gone(self, handle: str) -> bool:
        """Liegt der Entwurf nicht mehr da? Gmail nimmt ihn beim Senden weg."""
        r = self.app.db.one("SELECT ext_id FROM ext_refs WHERE handle=? AND kind='draft'", (handle.upper(),))
        if not r:
            return True
        try:
            self._req("GET", f"{GMAIL}/drafts/{r['ext_id']}", params={"format": "minimal"})
            return False
        except GoogleError as exc:
            if exc.gone:
                return True
            raise

    def _drop(self, handle: str) -> None:
        with self.app.db.tx() as c:
            c.execute("DELETE FROM ext_refs WHERE handle=?", (handle.upper(),))

    def draft_delete(self, handle: str) -> None:
        did, info, old = self._draft_before(handle)
        try:
            self._req("DELETE", f"{GMAIL}/drafts/{did}")
        except GoogleError as exc:
            if not (exc.gone and second_try()):
                raise
        undo.note("entwurf", griff=handle.upper(), vorher=_content(old), nachher=None, info=info)
        self._drop(handle)

    def draft_send(self, handle: str) -> dict:
        if not self.draft_get(handle)["to"]:
            raise GoogleError(f"In {handle} fehlt der Empfänger – erst mit mail_draft (draft={handle}, to=…) ergänzen")
        did, _ = self.resolve(handle, "draft")
        d = self._req("POST", f"{GMAIL}/drafts/send", json={"id": did})
        self._drop(handle)
        return {"message_id": d.get("id"), "thread_id": d.get("threadId")}

    # ---------------- Kalender ----------------
    def calendars(self, *modes: str) -> list[dict]:
        """Die Kalender (id, name, main, modus) mit einem dieser Modi, ohne Angabe die, die zum Leben des Owners zählen.
        voll: seine Termine, er wird daran erinnert. ansehen: nur, wenn er danach fragt. ignorieren: wird nicht gelesen.
        Was er nur lesen darf, gehört jemand anderem und ist ohne andere Ansage „ansehen“. Was er sagt, gilt dauerhaft."""
        row = self.app.db.one("SELECT value FROM meta WHERE key=?", (CAL_MODES,))
        said = cell(row["value"], {}) if row else {}
        out = [{**c, "modus": "voll" if c["main"] else said.get(c["id"]) or c["modus"]} for c in self._all_calendars()]
        return [c for c in out if c["modus"] in (modes or ("voll",))]

    def set_calendar(self, name: str, mode: str) -> dict:
        """Einen Kalender dauerhaft einstellen. Was von ihm schon gemerkt ist, verschwindet mit."""
        self._calendars, want = None, name.strip().lower()  # frisch nachsehen: Der Kalender kann gerade erst dazugekommen sein
        every = [c for c in self.calendars(*CAL_MODE) if not c["main"]]
        hits = [c for c in every if c["name"].lower() == want] or [c for c in every if want in c["name"].lower()]
        if len(hits) != 1:
            raise GoogleError(f"Einen Kalender „{name}“ gibt es {'mehrfach' if hits else 'nicht'}. Vorhanden: {', '.join(c['name'] for c in every) or 'nur der eigene Hauptkalender'}")
        cal = hits[0]
        with self.app.db.tx() as c:
            row = c.execute("SELECT value FROM meta WHERE key=?", (CAL_MODES,)).fetchone()
            c.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (CAL_MODES, json.dumps({**(cell(row["value"], {}) if row else {}), cal["id"]: mode}, ensure_ascii=False)))
            if mode != "voll":
                c.execute("DELETE FROM meta WHERE key='kalender:voraus'")
                c.execute("DELETE FROM ext_refs WHERE kind='event' AND json_valid(data) AND json_extract(data, '$.calendar.id')=?", (cal["id"],))
        return {**cal, "modus": mode}

    def _all_calendars(self) -> list[dict]:
        if self._calendars and time.time() - self._calendars[0] < 3600:
            return self._calendars[1]
        out = [{"id": self.cfg.calendar_id, "name": "", "main": True, "modus": "voll"}]
        try:
            for c in self._req("GET", f"{CAL}/users/me/calendarList").get("items", []):
                if c.get("primary") and self.cfg.calendar_id == "primary" or c["id"] == self.cfg.calendar_id:
                    continue
                if "#weather" not in c["id"]:
                    mode = "ignorieren" if not c.get("selected") else "ansehen" if c.get("accessRole") in ("reader", "freeBusyReader") else "voll"
                    out.append({"id": c["id"], "name": c.get("summaryOverride") or c.get("summary", ""), "main": False, "modus": mode})
        except GoogleNotConnected:
            raise
        except GoogleError as exc:
            log.info("Nur der Hauptkalender: %s", exc)
        self._calendars = (time.time(), out)
        return out

    def _event_url(self, handle: str) -> tuple[str, dict]:
        eid, data = self.resolve(handle, "event")
        cal = data.get("calendar") or {"id": self.cfg.calendar_id, "name": "", "main": True}
        return f"{CAL}/calendars/{urllib.parse.quote(cal['id'])}/events/{urllib.parse.quote(eid)}", cal

    def _event_info(self, e: dict, cal: dict | None = None) -> dict:
        st, en = e.get("start", {}), e.get("end", {})
        all_day = bool(st.get("date"))
        if all_day:
            s = datetime.fromisoformat(st["date"]).replace(tzinfo=TZ)
            e_dt = (datetime.fromisoformat(en["date"]) if en.get("date") else s + timedelta(days=1)).replace(tzinfo=TZ)
            last = e_dt.date() - timedelta(days=1)  # Google zählt den Endtag exklusiv
            when = fmt_when(s, True) + (f" bis {last.strftime('%d.%m.%Y')}" if last > s.date() else "")
        else:
            s = datetime.fromisoformat(st["dateTime"].replace("Z", "+00:00"))
            e_dt = datetime.fromisoformat(en["dateTime"].replace("Z", "+00:00")) if en.get("dateTime") else None
            when = fmt_when(s) + (f" – {e_dt.astimezone(TZ).strftime('%H:%M')}" if e_dt else "")
        info = {"id": e["id"], "title": e.get("summary", "(ohne Titel)"), "when": when, "start": s.isoformat(),
                "end": (e_dt or s + timedelta(hours=1)).isoformat(), "all_day": all_day, "location": e.get("location", ""), "description": (e.get("description") or "")[:500],
                "guests": [{"mail": p.get("email", ""), "name": p.get("displayName") or p.get("email", ""), "answer": ANSWERS.get(p.get("responseStatus"), "offen")}
                           for p in e.get("attendees") or [] if not p.get("self") and not p.get("resource")],
                "mine": next((ANSWERS.get(p.get("responseStatus"), "offen") for p in e.get("attendees") or [] if p.get("self") and not p.get("organizer")), ""),
                "etag": e.get("etag", ""), "series": e.get("recurringEventId"), "recurrence": e.get("recurrence") or [], "calendar": "" if not cal or cal["main"] else cal["name"]}
        info["handle"] = self.ref("event", e["id"], {"title": info["title"], "start": info["start"], "when": when, "location": info["location"], "description": info["description"][:300],
                                                     "guests": [p["name"] for p in info["guests"]][:10], **({"calendar": cal} if cal and not cal["main"] else {})})
        return info

    def events(self, start: datetime, end: datetime, query: str | None = None, max_results: int = 250, only: list[dict] | None = None) -> list[dict]:
        """Seine Termine, nach Beginn sortiert, oder die aus bestimmten Kalendern (only)."""
        cals = self.calendars() if only is None else only
        params = {"timeMin": start.astimezone(TZ).isoformat(), "timeMax": end.astimezone(TZ).isoformat(),
                  "singleEvents": "true", "orderBy": "startTime", "maxResults": max_results, "timeZone": "Europe/Berlin"}
        if query:
            params["q"] = query
        whole = [not query]  # alles gelesen, was in diesem Zeitraum steht?

        def read(cal: dict) -> list[tuple[dict, dict]]:
            got, more = [], {}
            while len(got) < max_results:
                try:
                    data = self._req("GET", f"{CAL}/calendars/{urllib.parse.quote(cal['id'])}/events", params={**params, **more})
                except GoogleNotConnected:
                    raise
                except GoogleError as exc:
                    if cal["main"]:
                        raise
                    log.warning("Kalender %s nicht lesbar: %s", cal["name"], exc)
                    whole.append(False)
                    break
                got += [(e, cal) for e in data.get("items", []) if e.get("status") != "cancelled"]
                if not data.get("nextPageToken"):
                    break
                more = {"pageToken": data["nextPageToken"]}
            else:
                whole.append(False)
            return got
        out, seen, there = [], set(), set()
        for e, cal in (x for part in self._each(read, cals) for x in part):
            info = self._event_info(e, cal)
            there.add(info["handle"])
            key = (e.get("iCalUID") or e["id"], info["start"])
            if key not in seen:  # Einladungen stehen oft in mehreren Kalendern
                seen.add(key)
                out.append(info)
        if all(whole):
            self._tidy(start.astimezone(TZ), end.astimezone(TZ), there, {c["id"] for c in cals})
        return sorted(out, key=lambda x: datetime.fromisoformat(x["start"]))[:max_results]

    def event_get(self, handle: str) -> dict:
        return self._event_info(self._event(handle), self._event_url(handle)[1])

    def _event(self, handle: str) -> dict:
        return self._req("GET", self._event_url(handle)[0])

    def series(self, info: dict) -> dict:
        """Der Grundtermin einer Serie: Änderungen daran gelten für alle Termine."""
        if not info.get("series"):
            return info
        url, cal = self._event_url(info["handle"])
        return self._event_info(self._req("GET", f"{url.rsplit('/', 1)[0]}/{urllib.parse.quote(info['series'])}"), cal)

    def event_create(self, body: dict) -> dict:
        url = f"{CAL}/calendars/{urllib.parse.quote(self.cfg.calendar_id)}/events"
        eid = fixed(f"neuer Termin:{payload_hash(body)[:12]}", lambda: uuid.uuid4().hex)  # die Kennung steht vorher fest: Kommt die Anfrage zweimal an, entsteht er trotzdem nur einmal
        try:
            new = self._req("POST", url, json={"id": eid, **body})
        except GoogleError as exc:
            if exc.status != 409:
                raise
            new = self._req("GET", f"{url}/{eid}")
        info = self._event_info(new)
        undo.note("termin", griff=info["handle"], vorher=None, nachher={})
        return info

    def event_patch(self, handle: str, body: dict) -> dict:
        url, cal = self._event_url(handle)
        old = fixed(f"vorher:{handle}", lambda: _fields(self._event(handle), body)) if undo.STEPS.get() is not None else {}
        new = self._req("PATCH", url, json=body)
        undo.note("termin", griff=handle, vorher=old, nachher=_fields(new, body))
        return self._event_info(new, cal)

    def event_guests(self, handle: str, invite: list[str] = (), drop: list[str] = (), answer: str = "") -> dict:
        """Gäste einladen oder ausladen, oder selbst auf eine Einladung antworten. Google schreibt den anderen eine Mail."""
        url, cal = self._event_url(handle)
        people = self._req("GET", url).get("attendees") or []
        if answer:
            if not any(p.get("self") for p in people):
                raise GoogleError("Zu diesem Termin gibt es keine Einladung an dich")
            people = [{**p, "responseStatus": next(k for k, v in ANSWERS.items() if v == answer)} if p.get("self") else p for p in people]
        gone, there = {x.lower() for x in drop}, {p.get("email", "").lower() for p in people}
        people = [p for p in people if p.get("email", "").lower() not in gone] + [{"email": x} for x in dict.fromkeys(invite) if x.lower() not in there]
        return self._event_info(self._req("PATCH", url, params={"sendUpdates": "all"}, json={"attendees": people}), cal)

    def event_delete(self, handle: str) -> None:
        old = fixed(f"gelöscht:{handle}", lambda: _fields(self._event(handle), EVENT_FIELDS)) if undo.STEPS.get() is not None else {}
        try:
            self._req("DELETE", self._event_url(handle)[0])
        except GoogleError as exc:
            if not (exc.gone and second_try()):
                raise
        self._vanished([handle])
        undo.note("termin", griff=handle, vorher=old, nachher=None)

    def _vanished(self, handles: list[str]) -> None:
        """Diese Termine stehen nicht mehr im Kalender. Ihre Kennung bleibt gültig, gefunden werden sie nicht mehr."""
        if handles:
            with self.app.db.tx() as c:
                c.executemany("UPDATE ext_refs SET data=json_set(data, '$.weg', 1) WHERE handle=?", [(h.upper(),) for h in handles])

    def _tidy(self, start: datetime, end: datetime, there: set[str], read: set[str]) -> None:
        """Der Zeitraum ist vollständig gelesen: Was STAN dort noch kennt, der Kalender aber nicht mehr, wurde inzwischen gelöscht oder verschoben."""
        gone = []
        for r in self.app.db.query("SELECT handle, data FROM ext_refs WHERE kind='event' AND instr(data, '\"weg\"')=0"):
            d = cell(r["data"], {})
            at = d.get("start") if (d.get("calendar") or {}).get("id", self.cfg.calendar_id) in read else None
            if at and r["handle"] not in there and start <= datetime.fromisoformat(at) < end:
                gone.append(r["handle"])
        self._vanished(gone)

    def event_differs(self, handle: str, fields: dict) -> bool:
        """Steht im Kalender etwas anderes als hier angegeben?"""
        return _fields(self._event(handle), fields) != fields

    def event_restore(self, handle: str, old: dict) -> None:
        """Einen gelöschten Termin zurückholen: Google hebt ihn eine Weile auf, danach wird er neu eingetragen. Die Kennung bleibt."""
        url, cal = self._event_url(handle)
        try:
            self._req("PATCH", url, json={"status": "confirmed"})
        except GoogleError:
            new = self._req("POST", url.rsplit("/", 1)[0], json={k: v for k, v in old.items() if v is not None})
            self._bind(handle, "event", new["id"], self.resolve(handle, "event")[1])
        undo.note("termin", griff=handle, vorher=None, nachher={})

    def today_and_tomorrow(self) -> list[dict]:
        now = datetime.now(TZ)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return self.events(start, start + timedelta(days=2), max_results=60)
