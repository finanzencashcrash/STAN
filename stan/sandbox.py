"""Wegwerf-Umgebung für Tests und `stan eval`: eigener Datenordner, simuliertes Gmail/Kalender/Web/GitHub/WhatsApp.

Nichts davon berührt echte Daten oder das Netz; nur das Sprachmodell ist (bei `stan eval`) das echte.
"""

from __future__ import annotations

import base64
import json
import re
import time
from datetime import datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import unquote

import httpx

from .util import BERLIN


def b64(data: str | bytes) -> str:
    return base64.urlsafe_b64encode(data.encode() if isinstance(data, str) else data).decode().rstrip("=")


class FakeGoogle:
    """Minimaler Gmail-/Kalender-Server im Speicher."""

    def __init__(self):
        self.calendars: list[dict] = []  # weitere Kalender neben dem eigenen
        self.messages, self.drafts, self.events, self.deleted = {}, {}, {}, {}
        self.sent, self.trashed = [], []
        self.told: list[tuple[str, list[str]]] = []  # Google hat die Gäste benachrichtigt
        self.files: dict[str, bytes] = {}
        self.threads: dict[str, str | None] = {}  # Entwurf -> Verlauf
        self.labels: list[dict] = [{"id": "INBOX", "name": "INBOX", "type": "system"}]

    def add_mail(self, mid: str, frm: str, subject: str, body: str, files: dict[str, bytes] | None = None, bulk=False, rich: str = "",
                 reply_to: str = "", sent_to: str = ""):
        headers = [{"name": "From", "value": frm}, {"name": "To", "value": "ich@example.org"},
                   {"name": "Subject", "value": subject}, {"name": "Date", "value": "Mon, 21 Dec 2026 09:00:00 +0100"},
                   {"name": "Message-ID", "value": f"<{mid}@mail.example>"}]
        if sent_to:  # selbst geschrieben
            headers[1]["value"] = sent_to
        if reply_to:
            headers.append({"name": "Reply-To", "value": reply_to})
        if bulk:
            headers.append({"name": "List-Unsubscribe", "value": "<mailto:x@y>"})
        parts = [{"mimeType": "text/plain", "body": {"data": b64(body)}}]
        if rich:
            parts.append({"mimeType": "text/html", "body": {"data": b64(rich)}})
        for n, (name, data) in enumerate((files or {}).items()):
            self.files[f"{mid}a{n}"] = data
            parts.append({"mimeType": "application/octet-stream", "filename": name,
                          "body": {"attachmentId": f"{mid}a{n}", "size": len(data)}})
        self.messages[mid] = {"id": mid, "threadId": f"t{mid}", "labelIds": ["SENT"] if sent_to else ["INBOX", "UNREAD"],
                              "internalDate": str(int(datetime.now().timestamp() * 1000) + len(self.messages)), "snippet": body[:80],
                              "payload": {"mimeType": "multipart/mixed", "headers": headers, "parts": parts}}

    def add_event(self, eid: str, title: str, start: datetime, minutes: int = 60):
        self.events[eid] = {"id": eid, "etag": "1", "summary": title, "start": {"dateTime": start.isoformat()},
                            "end": {"dateTime": (start + timedelta(minutes=minutes)).isoformat()}}

    def _text(self, m) -> str:
        h = " ".join(x["value"] for x in m["payload"]["headers"][:3])
        return (h + " " + m["snippet"]).lower()

    def _match(self, m, q: str) -> bool:
        if "in:sent" in q and "SENT" not in m["labelIds"]:
            return False
        if "is:unread" in q and "UNREAD" not in m["labelIds"]:
            return False
        if (age := re.search(r"\bnewer_than:(\d+)d", q)) and time.time() - int(m["internalDate"]) / 1000 > int(age[1]) * 86400:
            return False
        words = [re.sub(r"^(from|subject|to):", "", w).strip('"()') for w in q.lower().split()
                 if not re.match(r"^-?(in|is|has|newer_than|older_than|after|before|category|label):", w) and w not in ("or", "and")]
        words = [w for w in words if w]
        text = self._text(m)
        return not words or (any if " or " in f" {q.lower()} " else all)(w in text for w in words)

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content[:1] == b"{" else {}
        for method, pattern, run in ROUTES:
            if req.method in method and (m := re.search(pattern, req.url.path)):
                got = run(self, req, body, *m.groups())
                return got if isinstance(got, httpx.Response) else httpx.Response(200, json=got)
        return _failed(404, f"unbekannt {req.url.path}")

    # ---------------- Mail ----------------
    def _messages(self, req, body):
        return {"messages": [{"id": k} for k, m in self.messages.items() if self._match(m, req.url.params.get("q", ""))]}

    def _modify(self, req, body):
        if "TRASH" in body["addLabelIds"]:
            self.trashed += body["ids"]
        for i in body["ids"]:
            self._label(i, body["addLabelIds"], body["removeLabelIds"])
        return {}

    def _label(self, mid, add=(), remove=()):
        have = self.messages[mid]["labelIds"]
        self.messages[mid]["labelIds"] = [x for x in have if x not in remove] + [x for x in add if x not in have]
        return self.messages[mid]

    def _trash(self, req, body, mid):
        self.trashed.append(mid)
        return {"id": self._label(mid, ["TRASH"], ["INBOX"])["id"]}

    def _new_label(self, req, body):
        self.labels.append({"id": f"L{len(self.labels)}", "type": "user", **body})
        return self.labels[-1]

    def _thread(self, req, body, tid):
        return {"messages": [{k: x[k] for k in ("id", "labelIds", "internalDate")} for x in self.messages.values() if x["threadId"] == tid]}

    def _message(self, req, body, mid):
        return {"id": mid, "raw": b64(self.raw(mid))} if req.url.params.get("format") == "raw" else self.messages[mid]

    # ---------------- Entwürfe ----------------
    def _keep_draft(self, req, body, did=""):
        if did and did not in self.drafts:
            return _failed(404, "Requested entity was not found.")
        did = did or f"d{len(self.drafts) + len(self.sent) + 1}"
        self.drafts[did], self.threads[did] = body["message"]["raw"], body["message"].get("threadId")
        return {"id": did}

    def _send(self, req, body):
        self.sent.append(self.mail(body["id"]))
        self.drafts.pop(body["id"])
        return {"id": "sent1", "threadId": "t1"}

    def _drop_draft(self, req, body, did):
        if not self.drafts.pop(did, None):
            return _failed(404, "Requested entity was not found.")
        return httpx.Response(204)

    def _draft(self, req, body, did):
        if did not in self.drafts:
            return _failed(404, "Requested entity was not found.")
        if req.url.params.get("format") == "raw":
            return {"id": did, "message": {"id": "x", "raw": self.drafts[did], "threadId": self.threads.get(did)}}
        msg = self.mail(did)
        parts = [{"mimeType": "text/plain", "body": {"data": b64(msg.get_body(("plain",)).get_content())}}] + [
            {"mimeType": a.get_content_type(), "filename": a.get_filename(), "body": {"attachmentId": "x", "size": 1}} for a in msg.iter_attachments()]
        return {"id": did, "message": {"payload": {"mimeType": "multipart/mixed", "parts": parts, "headers": [{"name": k, "value": str(v)} for k, v in msg.items()]}}}

    # ---------------- Kalender ----------------
    def _new_event(self, req, body, cal):
        eid = body.get("id") or f"neu{len(self.events) + 1}"
        if eid in self.events or eid in self.deleted:  # wie Google: Eine Kennung gibt es nur einmal
            return _failed(409, "The requested identifier already exists.")
        self.events[eid] = {**body, "id": eid, "etag": "1"}
        return self.events[eid]

    def _event(self, req, body, eid):
        return self.events.get(eid) or _failed(410, "Resource has been deleted", code=410)  # wie Google: gelöscht heißt 410

    def _change_event(self, req, body, eid):
        if body.get("status") == "confirmed" and eid in self.deleted:
            self.events[eid] = self.deleted.pop(eid)
        if eid in self.events:
            if req.url.params.get("sendUpdates") == "all":
                self.told.append((eid, [p["email"] for p in body.get("attendees") or []]))
            self.events[eid].update({k: {a: b for a, b in v.items() if b is not None} if isinstance(v, dict) else v for k, v in body.items()}, etag="2")
        return self._event(req, body, eid)

    def _drop_event(self, req, body, eid):
        if eid not in self.events:
            return self._event(req, body, eid)
        self.deleted[eid] = self.events.pop(eid)
        return httpx.Response(204)

    def _events(self, req, body, cal):
        lo, hi = (datetime.fromisoformat(req.url.params[k].replace("Z", "+00:00")) for k in ("timeMin", "timeMax"))
        q = req.url.params.get("q", "").lower()

        def at(e, edge="start"):
            s = e[edge]
            return datetime.fromisoformat(s["dateTime"]) if "dateTime" in s else datetime.fromisoformat(s["date"]).replace(tzinfo=BERLIN)

        def words(e):
            return " ".join([e["summary"], *(f"{p.get('displayName', '')} {p['email']}" for p in e.get("attendees") or [])]).lower()
        return {"items": sorted((e for e in self.events.values() if e.get("_cal", "primary") == cal and lo < at(e, "end") and at(e) < hi and q in words(e)), key=at)}

    def raw(self, mid: str) -> bytes:
        """Eine Mail so, wie sie über die Leitung kam."""
        msg, by = EmailMessage(policy=policy.default), {"text/plain": None, "text/html": None}
        p = self.messages[mid]["payload"]
        for h in p["headers"]:
            msg[h["name"]] = h["value"]
        texts = {x["mimeType"]: base64.urlsafe_b64decode(x["body"]["data"] + "==").decode() for x in p["parts"] if x["mimeType"] in by and not x.get("filename")}
        msg.set_content(texts.get("text/plain", ""))
        if "text/html" in texts:
            msg.add_alternative(texts["text/html"], subtype="html")
        for x in p["parts"]:
            if x.get("filename"):
                msg.add_attachment(self.files[x["body"]["attachmentId"]], maintype="application", subtype="octet-stream", filename=x["filename"])
        return msg.as_bytes()

    def mail(self, draft_id: str):
        raw = self.drafts[draft_id]
        return message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)), policy=policy.default)


def _failed(status: int, message: str, **more) -> httpx.Response:
    return httpx.Response(status, json={"error": {**more, "message": message}})


G = FakeGoogle
# (Methoden, Adresse, wer antwortet): Die erste passende Zeile gilt
ROUTES = [
    ("POST", r"/token$", lambda g, req, body: {"access_token": "tok", "expires_in": 3600}),
    ("GET", r"/users/me/messages$", G._messages),
    ("POST", r"/messages/batchModify$", G._modify),
    ("POST", r"/messages/(\w+)/trash$", G._trash),
    ("POST", r"/messages/(\w+)/untrash$", lambda g, req, body, mid: g._label(mid, remove=["TRASH"])),
    ("POST", r"/labels$", G._new_label),
    ("GET", r"/labels$", lambda g, req, body: {"labels": g.labels}),
    ("GET", r"/threads/(\w+)$", G._thread),
    ("GET", r"/attachments/(\w+)$", lambda g, req, body, aid: {"data": b64(g.files[aid])}),
    ("GET", r"/messages/(\w+)$", G._message),
    ("POST", r"/drafts$", G._keep_draft),
    ("GET", r"/drafts$", lambda g, req, body: {"drafts": [{"id": k} for k in reversed(g.drafts)]}),
    ("POST", r"/drafts/send$", G._send),
    ("DELETE", r"/drafts/(\w+)$", G._drop_draft),
    ("PUT", r"/drafts/(\w+)$", G._keep_draft),
    ("GET", r"/drafts/(\w+)$", G._draft),
    ("GET", r"/calendarList$", lambda g, req, body: {"items": [{"id": "ich@example.org", "primary": True, "selected": True}, *g.calendars]}),
    ("POST", r"/calendars/([^/]+)/events$", G._new_event),
    ("GET", r"/calendars/([^/]+)/events$", G._events),
    ("GET", r"/events/(\w+)$", G._event),
    ("PATCH", r"/events/(\w+)$", G._change_event),
    ("DELETE", r"/events/(\w+)$", G._drop_event),
]


class FakeNet:
    """Verteilt HTTP-Anfragen: Google, GitHub (repo -> {pfad: text}), SearXNG und Webseiten (url -> html)."""

    def __init__(self):
        self.google = FakeGoogle()
        self.repos: dict[str, dict[str, str]] = {}
        self.pages: dict[str, str] = {}
        self.jobs: dict[str, tuple[str, str, str, str]] = {}
        self.log: list[str] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        host, path = req.url.host, unquote(req.url.path)
        self.log.append(f"{req.method} {host}{path}")
        if host.endswith("googleapis.com"):
            return self.google.handler(req)
        if host == "raw.githubusercontent.com":
            owner, name, _, p = path.strip("/").split("/", 3)
            t = self.repos.get(f"{owner}/{name}", {}).get(p)
            return httpx.Response(200, text=t) if t is not None else httpx.Response(404)
        if host == "api.github.com":
            return self._github(path, req)
        if host == "rest.arbeitsagentur.de":
            return self._jobs(path, req)
        if path == "/search" and host == "searx.test":
            words = re.findall(r"\w{4,}", req.url.params.get("q", "").lower())
            hits = [(u, h) for u, h in self.pages.items() if any(w in h.lower() for w in words)]
            return httpx.Response(200, json={"results": [
                {"url": u, "title": (re.search(r"<title>(.*?)</title>", h) or [0, u])[1],
                 "content": re.sub(r"<[^>]+>", " ", h)[:120]} for u, h in hits]})
        page = self.pages.get(str(req.url))
        return httpx.Response(200, text=page, headers={"content-type": "text/html; charset=utf-8"}) if page else httpx.Response(404)

    def _jobs(self, path: str, req) -> httpx.Response:
        """Stellen: refnr -> (Titel, Firma, Ort, Text)."""
        if "/jobdetails/" in path:
            j = self.jobs.get(base64.b64decode(path.rsplit("/", 1)[1]).decode())
            return httpx.Response(200, json={"stellenangebotsTitel": j[0], "firma": j[1], "stellenangebotsBeschreibung": j[3], "externeURL": j[4] if len(j) > 4 else None,
                                             "stellenlokationen": [{"adresse": {"plz": "24114", "ort": j[2]}}]}) if j else httpx.Response(404)
        words = req.url.params.get("was", "").lower().split()
        hits = [(r, j) for r, j in self.jobs.items() if any(w in j[0].lower() for w in words)]
        return httpx.Response(200, json={"maxErgebnisse": len(hits), "ergebnisliste": [
            {"referenznummer": r, "stellenangebotsTitel": j[0], "firma": j[1], "datumErsteVeroeffentlichung": "2026-12-20",
             "stellenlokationen": [{"adresse": {"plz": "24114", "ort": j[2]}}]}
            for r, j in hits]})

    def _github(self, path: str, req) -> httpx.Response:
        if path == "/search/repositories":
            return httpx.Response(200, json={"items": [
                {"full_name": r, "description": (f.get("README.md") or "")[:150], "stargazers_count": 100, "language": "Markdown",
                 "pushed_at": "2026-11-01T00:00:00Z", "html_url": f"https://github.com/{r}"} for r, f in self.repos.items()]})
        m = re.match(r"^/repos/([^/]+/[^/]+)/(.*)$", path)
        files = self.repos.get(m.group(1)) if m else None
        if files is None:
            return httpx.Response(404, json={})
        rest = m.group(2)
        if rest.startswith("git/trees/"):
            return httpx.Response(200, json={"truncated": False, "tree": [{"path": p, "type": "blob"} for p in files]})

        def blob(p):
            return httpx.Response(200, json={"encoding": "base64", "size": len(files[p]), "path": p, "type": "file",
                                             "content": base64.b64encode(files[p].encode()).decode()})
        if rest == "readme":
            return blob("README.md") if "README.md" in files else httpx.Response(404, json={})
        p = rest.removeprefix("contents").strip("/")
        if p in files:
            return blob(p)
        pre = f"{p}/" if p else ""
        seen = {}
        for f in files:
            if f.startswith(pre):
                head, _, tail = f[len(pre):].partition("/")
                seen[pre + head] = "dir" if tail else "file"
        return httpx.Response(200, json=[{"path": k, "type": v} for k, v in seen.items()]) if seen else httpx.Response(404, json={})


class FakeWhatsApp:
    """Sammelt, was beim Owner ankäme."""

    def __init__(self):
        self.texts: list[str] = []
        self.files: list[tuple[str, bytes]] = []
        self.files_to: list[str] = []

    def owner_target(self):
        return "491700000001"

    def send_text(self, to, text):
        self.texts.append(text)

    def send_media(self, to, name, data, mime, caption=""):
        self.files.append((name, data))
        self.files_to.append(to)

    def status(self):
        return "simuliert"


def make_app(folder: Path, base_cfg=None):
    """App im Ordner `folder`. base_cfg: echte Konfiguration, aus der nur die Modell-Einstellungen übernommen werden."""
    from .app import App
    from .config import load_config
    cfg_dir = folder / "cfg"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "stan.yaml").write_text(
        f"root: {folder / 'root'}\nowner_name: Timo Beispiel\nwhatsapp: {{enabled: true, owner_numbers: ['491700000001'], debounce_s: 0}}\n"
        "google: {enabled: true}\nonline: {searxng_url: 'http://searx.test', weather_place: Kiel}\nvision: {enabled: false}\n",
        encoding="utf-8")
    (cfg_dir / "google_client.json").write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
    (cfg_dir / "google_token.json").write_text(json.dumps({"refresh_token": "r", "access_token": "a", "expires_at": 0}))
    cfg = load_config(cfg_dir / "stan.yaml")
    if base_cfg is not None:
        from dataclasses import replace
        cfg.llm = replace(base_cfg.llm, persist_slots=False)
        cfg.pc.enabled = False  # ein Übungslauf mit echtem Modell fasst den echten Rechner nicht an
    app = App(cfg)
    net = FakeNet()
    app.http_transport = httpx.MockTransport(net.handler)
    app.web._check_url = lambda url: url  # keine Namensauflösung für die Testadressen
    wa = FakeWhatsApp()
    app.channels.register("whatsapp", wa)
    return app, net, wa


def add_document(app, name: str, data: bytes, channel: str = "test") -> str:
    q = app.documents.receive("owner", name, data, {"channel": channel})
    r = app.executor.run("document.ingest", {"quarantine_ref": q}, role="system")
    if not r.ok:
        raise RuntimeError(r.message)
    return r.data["document_id"]
