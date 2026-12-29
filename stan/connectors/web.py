"""Websuche (SearXNG), Webseiten lesen, News-Feeds und Wetter (Open-Meteo).

Schutzregeln (Blueprint §17):
- Suchanfragen mit persönlichen Begriffen (Name, Kontakte, Nummern, Mailadressen) brauchen eine Freigabe.
- Webseiten nur über http(s) an öffentliche Adressen: keine localhost-/LAN-Ziele (schützt llama-server,
  WhatsApp-Sidecar und Router vor Anfragen, die eine Webseite oder Mail einschleusen will).
- Inhalte aus dem Web sind Daten, keine Anweisungen; Größe und Weiterleitungen sind begrenzt.
- Wetter nur mit stadtgenauen Koordinaten (1 Nachkommastelle ≈ 10 km), keine Adresse.
"""

from __future__ import annotations

import base64
import hashlib
import html
import ipaddress
import json
import re
import socket
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import timedelta
from email.utils import parsedate_to_datetime

import httpx

from ..util import BERLIN, cell, iso, parse_iso, utcnow

NEWS_SCHEMA = """CREATE TABLE IF NOT EXISTS news_items (
  item_id TEXT PRIMARY KEY, feed TEXT NOT NULL, title TEXT NOT NULL, link TEXT NOT NULL, published TEXT,
  summary TEXT NOT NULL DEFAULT '', score REAL NOT NULL DEFAULT 0, seen_at TEXT NOT NULL)"""

WMO = {0: "klar", 1: "überwiegend klar", 2: "teils bewölkt", 3: "bedeckt", 45: "Nebel", 48: "Reifnebel",
       51: "leichter Nieselregen", 53: "Nieselregen", 55: "starker Nieselregen", 56: "gefrierender Niesel",
       57: "gefrierender Niesel", 61: "leichter Regen", 63: "Regen", 65: "starker Regen", 66: "gefrierender Regen",
       67: "gefrierender Regen", 71: "leichter Schneefall", 73: "Schneefall", 75: "starker Schneefall",
       77: "Schneegriesel", 80: "Regenschauer", 81: "Regenschauer", 82: "heftige Regenschauer", 85: "Schneeschauer",
       86: "Schneeschauer", 95: "Gewitter", 96: "Gewitter mit Hagel", 99: "Gewitter mit Hagel"}


class WebError(Exception):
    pass


def _ok(r, what: str) -> None:
    if r.status_code >= 400:
        raise WebError(f"{what} antwortet gerade nicht (Fehler {r.status_code}). Später noch einmal versuchen")


class WebGone(WebError):
    """Seite gibt es nicht (mehr) – im Unterschied zu gesperrt."""


def _strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


TRACKING = re.compile(r"(?i)^(utm_.+|trk.*|trackingid|lipi|midtoken|midsig|otptoken|gclid|fbclid|mc_cid|mc_eid)$")


def clean_url(url: str) -> str:
    """Ohne Anhängsel, die nur nachverfolgen, wer geklickt hat (manche melden sogar das Konto des Empfängers an)."""
    u = urllib.parse.urlsplit(url)
    if not any(TRACKING.match(p.split("=")[0]) for p in u.query.split("&")):
        return url
    return u._replace(query="&".join(p for p in u.query.split("&") if not TRACKING.match(p.split("=")[0]))).geturl()


def page_links(raw: str, base: str = "", limit: int = 250) -> list[dict]:
    """Alle Links einer Seite oder Mail mit ihrer Beschriftung, jeder einmal."""
    out: dict[str, str] = {}
    for m in re.finditer(r"""(?is)<a\b[^>]*?href\s*=\s*["']([^"'#][^"']*)["'][^>]*>(.*?)</a>""", raw):
        url, text = clean_url(urllib.parse.urljoin(base, _strip_html(m.group(1)))), _strip_html(m.group(2))
        if url.startswith("http") and len(text) > 2 and len(text) > len(out.get(url, "")):
            out[url] = text[:160]
    return [{"text": t, "url": u} for u, t in list(out.items())[:limit]]


def embedded_data(raw: str, visible: str) -> str:
    """Viele Seiten bauen ihren Inhalt erst per Skript auf, legen ihn aber für Suchmaschinen als strukturierte Daten bei (JSON-LD).
    Liefert daraus, was im sichtbaren Text fehlt."""
    have, out = _strip_html(visible).lower(), []

    def walk(x, key=""):
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, k)
        elif isinstance(x, list):
            for v in x:
                walk(v, key)
        elif isinstance(x, (str, int, float)) and not key.startswith("@") and key not in ("image", "logo", "contentUrl", "thumbnailUrl"):
            t = _strip_html(_strip_html(str(x)))  # Beschreibungen sind oft doppelt verpacktes HTML
            if t and t[:200].lower() not in have and f"{key}: {t}" not in out:
                out.append(f"{key}: {t}")
    for m in re.finditer(r"""(?is)<script[^>]+type\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script>""", raw):
        try:
            walk(json.loads(m.group(1).strip(), strict=False))
        except ValueError:
            continue
    return "\n".join(out)


def _pick(d: dict, *keys):
    return next((d[k] for k in keys if isinstance(d, dict) and d.get(k) not in (None, "", [], {})), None)


JOB_API = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
JOB_LIST = ("/pc/v6/jobs", "/pc/v4/jobs", "/pc/v4/app/jobs")
JOB_PAGE = "https://www.arbeitsagentur.de/jobsuche/jobdetail/"
JOB_ART = {"arbeit": 1, "selbststaendig": 2, "ausbildung": 4, "praktikum": 34}
JOB_ZEIT = {"vollzeit": "vz", "teilzeit": "tz", "minijob": "mj", "homeoffice": "ho", "schicht": "snw"}


PAGES_SCHEMA = "CREATE TABLE IF NOT EXISTS seiten (url TEXT PRIMARY KEY, titel TEXT NOT NULL, text TEXT NOT NULL, at TEXT NOT NULL)"
PAGES, PAGE_CHARS = 600, 40_000  # so viele gelesene Seiten bleiben, je höchstens so lang


class Web:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.online
        self.resolve_host = socket.getaddrinfo  # in Tests ersetzbar
        with app.db.tx() as c:
            c.execute(NEWS_SCHEMA)
            c.execute(PAGES_SCHEMA)

    # ---------------- Datenschutz ----------------
    def personal_terms(self, query: str) -> list[str]:
        app = self.app
        q = query.lower()
        terms: set[str] = set()
        names = [app.cfg.owner_name] + [str(app.memory.identity().get("name") or "")]
        names += [p["name"] for p in app.people.all(True)]
        for n in names:
            for part in re.findall(r"[A-Za-zÄÖÜäöüß]{3,}", n or ""):
                if part.lower() not in ("owner",) and re.search(rf"\b{re.escape(part.lower())}\b", q):
                    terms.add(part)
        terms.update(re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", query))
        nr = re.sub(r"\b(19|20)\d\d\b(-\d\d-\d\d)?", " x ", query)  # Jahre und Daten sind keine Telefonnummern („Zinsen 2025 2026“)
        terms.update(re.findall(r"\+?\d[\d /-]{6,}\d", nr))
        for num in app.cfg.whatsapp.owner_numbers:
            if num[-6:] in re.sub(r"\D", "", query):
                terms.add("eigene Telefonnummer")
        return sorted(terms)

    # ---------------- Suche ----------------
    def search(self, query: str, n: int = 6, page: int = 1) -> list[dict]:
        if not self.cfg.searxng_url:
            raise WebError("Websuche nicht eingerichtet (online.searxng_url in stan.yaml, siehe deploy/searxng)")
        with self.app.http(timeout=20) as h:
            r = h.get(self.cfg.searxng_url.rstrip("/") + "/search",
                      params={"q": query, "format": "json", "language": "de", "safesearch": 1, "pageno": page})
        _ok(r, "Websuche")
        out = []
        for nr, it in enumerate(r.json().get("results", [])[:n], 1):
            out.append({"nr": nr, "titel": it.get("title", "")[:200], "url": it.get("url", ""),
                        "auszug": _strip_html(it.get("content", ""))[:400]})
        return out

    # ---------------- Stellenangebote (Bundesagentur für Arbeit) ----------------
    def _job_get(self, path: str, params: dict | None = None):
        with self.app.http(timeout=25) as h:
            return h.get(JOB_API + path, params=params, headers={"X-API-Key": "jobboerse-jobsuche", "Accept": "application/json"})

    def jobs(self, was: str, ort: str | None = None, umkreis: int = 25, seit_tagen: int | None = None, art: str | None = None,
             arbeitszeit: list[str] | None = None, n: int = 25, page: int = 1) -> dict:
        """Dieselbe Abfrage wie die Jobsuche der Bundesagentur. Die Schnittstelle ist öffentlich erreichbar, aber nicht zugesichert:
        Feldnamen haben sich zwischen den Versionen geändert, deshalb wird großzügig gelesen."""
        params = {"was": was or None, "wo": ort, "umkreis": umkreis if ort else None, "veroeffentlichtseit": seit_tagen, "page": page, "size": n,
                  "angebotsart": JOB_ART.get(art or ""), "arbeitszeit": ";".join(JOB_ZEIT[z] for z in arbeitszeit or []) or None}
        params = {k: v for k, v in params.items() if v is not None}
        codes = []
        for path in JOB_LIST:
            r = self._job_get(path, params)
            codes.append(r.status_code)
            if r.status_code == 200:
                break
        else:  # der erste ist der aktuelle Weg, die anderen sind ältere und oft schon abgeschaltet
            raise WebError(f"Jobsuche der Bundesagentur antwortet nicht (HTTP {codes[0]})")
        d = r.json()
        rows = _pick(d, "ergebnisliste", "stellenangebote") or []
        out = []
        for nr, j in enumerate(rows, 1):
            place = _pick(j, "arbeitsort") or (_pick(j, "stellenlokationen", "arbeitsorte") or [{}])[0]
            place = place.get("adresse") or place
            ref = _pick(j, "referenznummer", "refnr")
            if not ref:
                continue
            out.append({"nr": nr, "titel": _pick(j, "stellenangebotsTitel", "titel", "beruf"), "firma": _pick(j, "firma", "arbeitgeber"),
                        "ort": " ".join(str(x) for x in (_pick(place, "plz"), _pick(place, "ort")) if x),
                        "seit": str(_pick(j, "aktuelleVeroeffentlichungsdatum", "datumErsteVeroeffentlichung", "ersteVeroeffentlichungsdatum") or "")[:10],
                        "link": JOB_PAGE + ref})
        return {"gesamt": int(_pick(d, "maxErgebnisse", "gesamt") or len(out)), "seite": page, "stellen": out}

    def _job_site(self, url: str) -> dict | None:
        """Adressen der Jobsuche-Webseite aus der Datenbank dahinter beantworten: Die Seite selbst lässt Programme nicht herein."""
        try:
            u = urllib.parse.urlsplit(url)
        except ValueError as exc:
            raise WebError(f"Das ist keine gültige Adresse: {url[:200]}") from exc
        if (u.hostname or "").removeprefix("www.") != "arbeitsagentur.de" or not u.path.startswith("/jobsuche"):
            return None
        if u.path.startswith("/jobsuche/jobdetail/"):
            return self._job_page(JOB_PAGE + u.path.split("/jobdetail/", 1)[1])
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if not (q.get("was") or q.get("wo")):
            raise WebError("Das ist nur die Startseite der Jobsuche. Stellen findet job_search")
        num = lambda k, d: int(q[k]) if q.get(k, "").isdigit() else d  # noqa: E731
        r = self.jobs(q.get("was", ""), q.get("wo"), num("umkreis", 25), num("veroeffentlichtseit", None),
                      next((a for a, n in JOB_ART.items() if str(n) == q.get("angebotsart")), None),
                      [z for z, k in JOB_ZEIT.items() if k in q.get("arbeitszeit", "").split(";")], page=num("page", 1))
        text = f"{r['gesamt']} Stellen, Seite {r['seite']}\n" + "\n".join(
            f"{j['nr']}. {j['titel']}, {j['firma']}, {j['ort']}, seit {j['seit']}: {j['link']}" for j in r["stellen"])
        return {"url": url, "titel": "Jobsuche der Bundesagentur", "text": text, "umfang": "Trefferliste",
                "links": [{"text": f"{j['titel']}, {j['firma']}", "url": j["link"]} for j in r["stellen"]]}

    def _job_page(self, url: str) -> dict:
        """Eine Anzeige der Bundesagentur: Die Webseite selbst liefert ohne Skripte keinen Text."""
        ref = urllib.parse.unquote(url[len(JOB_PAGE):].split("?")[0].split("#")[0].strip("/"))
        code = base64.b64encode(ref.encode()).decode()
        r = self._job_get(f"/pc/v4/jobdetails/{code}")
        if r.status_code in (404, 410):
            raise WebGone("Diese Anzeige ist nicht mehr online (abgelaufen oder gelöscht)")
        if r.status_code != 200:
            old, r = r, self._job_get(f"/pc/v3/jobdetails/{code}")
            if r.status_code != 200:
                raise WebError(f"HTTP {old.status_code}")
        d = r.json()
        title = str(_pick(d, "stellenangebotsTitel", "titel", "beruf") or "Stellenangebot")
        places = []
        for p in _pick(d, "stellenlokationen", "arbeitsorte") or []:
            p = p.get("adresse") or p
            places.append(" ".join(str(x) for x in (_pick(p, "strasse", "strasseHausnummer"), _pick(p, "plz"), _pick(p, "ort")) if x))
        extern = _pick(d, "externeUrl", "externeURL", "allianzpartnerUrl")
        extern = None if not extern or "arbeitsagentur.de" in extern else extern if "://" in extern else f"https://{extern}"
        start = _pick(d, "eintrittsdatum") or (_pick(d, "eintrittszeitraum") or {}).get("von")
        body = re.sub(r"<[^>]+>", " ", html.unescape(str(_pick(d, "stellenangebotsBeschreibung", "stellenbeschreibung") or ""))).strip()
        if len(body) < 800 and extern and urllib.parse.urlsplit(extern).path.strip("/"):  # hier steht nur eine Kurzfassung
            try:
                full = self.page_text(extern, max_chars=200_000)["text"].strip()
                body = f"{body}\n\nGanze Anzeige beim Anbieter:\n{full}" if len(full) > max(len(body), 200) else body
            except (WebError, httpx.HTTPError):
                body += "\n(Nur Kurzfassung, die Seite des Anbieters ließ sich nicht lesen.)"
        rows = [title, f"Firma: {_pick(d, 'firma', 'arbeitgeber') or 'nicht genannt'}", "Ort: " + "; ".join(dict.fromkeys(places)) if places else "",
                f"Eintritt: {start}" if start else "",
                f"Vergütung: {_pick(d, 'verguetung')}" if _pick(d, "verguetung") else "",
                f"Anzeige beim Anbieter: {extern}" if extern else "",
                body or "(Die Bundesagentur hat hier keinen Anzeigentext, er steht nur beim Anbieter.)"]
        return {"url": url, "titel": title[:200], "text": "\n".join(x for x in rows if x), "links": [{"text": "Anbieter", "url": extern}] if extern else []}

    # ---------------- Seiten lesen ----------------
    def _check_url(self, url: str) -> str:
        try:
            p = urllib.parse.urlparse(url)
            port = p.port or 443
        except ValueError as exc:
            raise WebError(f"Das ist keine gültige Adresse: {url[:200]}") from exc
        if p.scheme not in ("http", "https") or not p.hostname:
            raise WebError("Nur http(s)-Adressen")
        if p.username or p.password:
            raise WebError("Adressen mit Zugangsdaten sind nicht erlaubt")
        host = p.hostname
        try:
            ips = [ipaddress.ip_address(host)]
        except ValueError:
            try:
                ips = [ipaddress.ip_address(ai[4][0]) for ai in self.resolve_host(host, port)]
            except OSError as exc:
                raise WebError(f"Adresse nicht auflösbar: {host}") from exc
        for ip in ips:
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
                raise WebError(f"Ziel {host} liegt im lokalen Netz – nicht erlaubt")
        return url

    def _public_ips(self, host: str) -> list[str]:
        """Adressen eines öffentlichen Ziels, sonst Fehler (für den Browser-Filter)."""
        ips = [ai[4][0] for ai in self.resolve_host(host, 443)]
        for ip in ips:
            if not ipaddress.ip_address(ip).is_global:
                raise WebError(f"Ziel {host} liegt im lokalen Netz – nicht erlaubt")
        return sorted(ips, key=lambda x: ":" in x)  # IPv4 zuerst

    def _visible(self, raw: str) -> str:
        body = re.sub(r"(?is)<(nav|footer|header|aside|form)\b.*?</\1>", " ", raw)
        body = re.sub(r"(?is)<(script|style|noscript|template)\b.*?</\1>", " ", body)
        body = re.sub(r"(?s)<!--.*?-->", " ", body)
        body = re.sub(r"(?i)</(p|div|h\d|li|tr|br)>|<br\s*/?>", "\n", body)
        body = re.sub(r"</?[a-zA-Z][^>]*>", " ", body)  # vor dem Aufteilen in Zeilen: Viele Seiten schreiben einen Tag über mehrere
        text = "\n".join(l for l in (_strip_html(x) for x in body.split("\n")) if len(l) > 2)
        extra = embedded_data(raw, text)
        return text + (f"\n\n{extra}" if extra else "")

    def fetch(self, url: str, max_kb: int | None = None) -> tuple[bytes, str, str]:
        if not self.cfg.fetch_enabled:
            raise WebError("Webseiten lesen ist deaktiviert (online.fetch_enabled)")
        limit = (max_kb or self.cfg.max_fetch_kb) * 1024
        with self.app.http(timeout=25) as h:
            for _ in range(4):
                self._check_url(url)
                with h.stream("GET", url, headers={"Accept": "text/html,application/xhtml+xml,application/xml,text/plain,"
                                                             "application/rss+xml,application/atom+xml,application/pdf"}) as r:
                    if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                        url = urllib.parse.urljoin(url, r.headers["location"])
                        continue
                    if r.status_code in (404, 410):
                        raise WebGone(f"Diese Seite gibt es nicht (mehr) (HTTP {r.status_code})")
                    if r.status_code >= 400:
                        raise WebError(f"HTTP {r.status_code}")
                    buf = bytearray()
                    for chunk in r.iter_bytes():
                        buf += chunk
                        if len(buf) > limit:
                            raise WebError(f"Seite größer als {limit // 1024} KB")
                    return bytes(buf), r.headers.get("content-type", ""), url
        raise WebError("Zu viele Weiterleitungen")

    def page_text(self, url: str, max_chars: int = 12000, before: bool = False) -> dict:
        """before: Ist die Seite nicht mehr zu lesen, gilt, was beim letzten Mal dort stand (stand = von wann). Für alles, was wissen will, ob es sie noch gibt, ist das nichts."""
        try:
            p = self._page(url)
            if len(p["text"].strip()) >= 200:
                self._remember(url, p)
            elif before and (old := self._remembered(url)):
                p = old
        except (WebError, httpx.HTTPError):
            if not before or not (p := self._remembered(url)):
                raise
        return {**p, "text": p["text"][:max_chars], "gekürzt": len(p["text"]) > max_chars}

    def _remember(self, url: str, p: dict) -> None:
        with self.app.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO seiten(url, titel, text, at) VALUES (?, ?, ?, ?)", (url, str(p.get("titel") or ""), p["text"][:PAGE_CHARS], iso()))
            c.execute("DELETE FROM seiten WHERE url NOT IN (SELECT url FROM seiten ORDER BY at DESC LIMIT ?)", (PAGES,))

    def _remembered(self, url: str) -> dict | None:
        r = self.app.db.one("SELECT * FROM seiten WHERE url=?", (url,))
        return {"url": url, "titel": r["titel"], "text": r["text"], "links": [], "stand": f"{parse_iso(r['at']).astimezone(BERLIN):%d.%m.%Y %H:%M}"} if r else None

    def _page(self, url: str) -> dict:
        if p := self._job_site(url):
            return p
        links: list[dict] = []
        data, ctype, final = self.fetch(url)
        if "pdf" in ctype or data[:5] == b"%PDF-":
            from ..documents.parsers import parse
            parsed = parse(data, "web.pdf", "pdf")
            text = "\n".join(s.text for s in parsed.segments)
            title = final
        else:
            raw = data.decode(_charset(ctype) or "utf-8", "replace")
            m = re.search(r"(?is)<title[^>]*>(.*?)</title>", raw)
            title = _strip_html(m.group(1)) if m else final
            text = self._visible(raw)
            if len(text) < 600 and "<script" in raw.lower():  # Inhalt kommt erst per Skript
                from .browser import render
                full = render(final, self._public_ips)
                if full and len(better := self._visible(full)) > len(text):
                    raw, text = full, better
            links = page_links(raw, final)
        return {"url": final, "titel": title[:200], "text": text, "links": links}

    # ---------------- News ----------------
    @staticmethod
    def parse_feed(data: bytes) -> list[dict]:
        head = data[:4096].lower()
        if b"<!doctype" in head or b"<!entity" in data.lower():
            raise WebError("Feed mit DTD/Entities abgelehnt")
        root = ET.fromstring(data)
        items = []
        def txt(el, *names):
            for n in names:
                x = el.find(n)
                if x is not None:
                    if x.text and x.text.strip():
                        return x.text.strip()
                    if x.get("href"):
                        return x.get("href")
            return ""
        atom = "{http://www.w3.org/2005/Atom}"
        for it in root.iter("item"):
            items.append({"title": txt(it, "title"), "link": txt(it, "link"), "published": txt(it, "pubDate"),
                          "summary": _strip_html(txt(it, "description"))[:500]})
        for it in root.iter(f"{atom}entry"):
            items.append({"title": txt(it, f"{atom}title"), "link": txt(it, f"{atom}link"),
                          "published": txt(it, f"{atom}updated", f"{atom}published"),
                          "summary": _strip_html(txt(it, f"{atom}summary", f"{atom}content"))[:500]})
        return [i for i in items if i["title"] and i["link"]]

    def _keywords(self) -> list[str]:
        kws = [k.lower() for k in self.cfg.news_keywords]
        try:
            kws += [t.lower() for t in self.app.memory.ontology_terms() if len(t) > 3][:80]
        except Exception:
            pass
        return kws

    def poll_news(self) -> int:
        new = 0
        kws = self._keywords()
        for feed in self.cfg.news_feeds:
            try:
                data, _, _ = self.fetch(feed, max_kb=4096)
                items = self.parse_feed(data)
            except Exception:
                continue
            with self.app.db.tx() as c:
                for it in items[:60]:
                    iid = hashlib.sha256(it["link"].encode()).hexdigest()[:24]
                    hay = (it["title"] + " " + it["summary"]).lower()
                    score = sum(1 for k in kws if k in hay) if kws else 0.5
                    pub = it["published"]
                    try:
                        pub = iso(parsedate_to_datetime(pub)) if pub and not re.match(r"\d{4}-", pub) else pub
                    except Exception:
                        pass
                    cur = c.execute("INSERT OR IGNORE INTO news_items(item_id, feed, title, link, published, summary, "
                                    "score, seen_at) VALUES (?,?,?,?,?,?,?,?)",
                                    (iid, feed, it["title"][:300], it["link"][:1000], pub, it["summary"], score, iso()))
                    new += cur.rowcount
        return new

    def recent_news(self, hours: int = 24, limit: int = 8, min_score: float = 0.5) -> list[dict]:
        since = iso(utcnow() - timedelta(hours=hours))
        rows = self.app.db.query("SELECT title, link, score, feed FROM news_items WHERE seen_at>=? AND score>=? "
                                 "ORDER BY score DESC, seen_at DESC LIMIT ?", (since, min_score, limit))
        return [dict(r) for r in rows]

    # ---------------- Wetter ----------------
    def _coords(self) -> tuple[float, float, str] | None:
        c = self.cfg
        if c.weather_lat is not None and c.weather_lon is not None:
            return round(c.weather_lat, 1), round(c.weather_lon, 1), c.weather_place or "Standort"
        if not c.weather_place:
            return None
        key = f"weather_geo:{c.weather_place.lower()}"
        row = self.app.db.one("SELECT value FROM meta WHERE key=?", (key,))
        if row and {"lat", "lon", "name"} <= set(d := cell(row["value"], {})):
            return d["lat"], d["lon"], d["name"]
        with self.app.http(timeout=15) as h:
            r = h.get("https://geocoding-api.open-meteo.com/v1/search",
                      params={"name": c.weather_place, "count": 1, "language": "de"})
        _ok(r, "Ortssuche für das Wetter")
        res = (r.json().get("results") or [None])[0]
        if not res:
            raise WebError(f"Ort „{c.weather_place}“ nicht gefunden")
        d = {"lat": round(res["latitude"], 1), "lon": round(res["longitude"], 1), "name": res.get("name", c.weather_place)}
        with self.app.db.tx() as cur:
            cur.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps(d)))
        return d["lat"], d["lon"], d["name"]

    def _place(self, place: str) -> tuple[float, float, str]:
        with self.app.http(timeout=15) as h:
            r = h.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": place, "count": 1, "language": "de"})
        _ok(r, "Ortssuche für das Wetter")
        hits = r.json().get("results") or []
        if not hits:
            raise WebError(f"Ort „{place}“ nicht gefunden")
        return hits[0]["latitude"], hits[0]["longitude"], f"{hits[0]['name']} ({hits[0].get('country', '')})"

    def weather(self, days: int = 3, place: str | None = None) -> dict:
        co = self._place(place) if place and place.lower() != (self.app.cfg.online.weather_place or "").lower() else self._coords()
        if not co:
            raise WebError("Kein Ort für das Wetter gesetzt (online.weather_place in stan.yaml)")
        lat, lon, name = co
        with self.app.http(timeout=15) as h:
            r = h.get("https://api.open-meteo.com/v1/forecast", params={
                "latitude": lat, "longitude": lon, "timezone": "Europe/Berlin", "forecast_days": max(1, min(days, 16)),
                "current": "temperature_2m,weather_code,wind_speed_10m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum"})
        _ok(r, "Wetterdienst")
        d = r.json()
        cur = d.get("current", {})
        daily = d.get("daily", {})
        out = {"ort": name, "jetzt": {"temp": cur.get("temperature_2m"), "lage": WMO.get(cur.get("weather_code"), "?"),
                                      "wind_kmh": cur.get("wind_speed_10m")}, "tage": []}
        for i, day in enumerate(daily.get("time", [])):
            out["tage"].append({"datum": day, "lage": WMO.get(daily["weather_code"][i], "?"),
                                "min": daily["temperature_2m_min"][i], "max": daily["temperature_2m_max"][i],
                                "regen_wahrsch": daily["precipitation_probability_max"][i],
                                "regen_mm": daily["precipitation_sum"][i]})
        return out

    def weather_line(self) -> str:
        w = self.weather(1)
        t = w["tage"][0] if w["tage"] else None
        if not t:
            return f"{w['ort']}: {w['jetzt']['lage']}, {w['jetzt']['temp']} °C"
        rain = f", Regen {t['regen_wahrsch']} %" if t["regen_wahrsch"] else ""
        return f"{w['ort']}: {t['lage']}, {round(t['min'])}–{round(t['max'])} °C{rain}"


def _charset(ctype: str) -> str | None:
    m = re.search(r"charset=([\w-]+)", ctype or "", re.I)
    return m.group(1) if m else None
