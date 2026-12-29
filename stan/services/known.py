"""Was ein Lauf schon kennt: Treffer, die in seinen Listen stehen oder schon da waren, braucht das Modell nicht noch einmal zu lesen.

Bis Dezember 2026 verglich das Modell selbst: Es las die ganze Liste, suchte, vergaß sie mit der nächsten Runde und las sie wieder. Jetzt vergleicht das Programm jeden Treffer
- mit den Dokumenten, die der Auftrag nennt oder in diesem Lauf geändert wurden,
- mit dem, was in diesem Lauf schon zu sehen war,
- bei wiederkehrenden Aufgaben mit den früheren, zu Ende gebrachten Läufen.
Bekanntes steht danach in einer Zeile. Weg ist nichts: read_more zeigt das volle Ergebnis, und hat sich ein Treffer geändert, gilt er wieder als neu.
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import parse_qsl, urlsplit

from ..util import sha256_bytes

SEEN_SQL = "CREATE TABLE IF NOT EXISTS check_seen (check_id INTEGER NOT NULL, was TEXT NOT NULL, stand TEXT NOT NULL, ts INTEGER NOT NULL, PRIMARY KEY (check_id, was))"
KEEP_S = 180 * 86400
DRY = 4  # so viele Suchen ohne Neues, dann ist die Quelle erschöpft
TRACKING = re.compile(r"^(utm_.*|ref|refid|trackingid|trk|gclid|fbclid|position|pagenum|from|src|source|cid|wt_.*)$", re.I)
URL = re.compile(r"https?://[^\s\"'<>\\)\]}|]+")


def address(url: str) -> str:
    """Dieselbe Seite, auch wenn die Adresse anders geschrieben ist: ohne www, Sprachvorsatz und Zählanhängsel; steht eine lange Kennnummer darin, zählt nur die."""
    u = urlsplit(url.rstrip(".,;:!?*_"))
    host = re.sub(r"^(?:www|de|m|mobile)\.", "", (u.hostname or "").lower())
    query = sorted((k, v) for k, v in parse_qsl(u.query) if not TRACKING.match(k))
    ids = re.findall(r"(?<!\d)\d{7,}(?!\d)", u.path + " " + " ".join(v for _, v in query))
    ids = [i for i in ids if not re.fullmatch(r"20\d\d[01]\d[0-3]\d", i)]
    return f"{host}#{max(ids, key=len)}" if ids else f"{host}{u.path.rstrip('/').lower()}?{query}"


def _plain(text) -> str:
    return " ".join(re.findall(r"\w+", re.sub(r"\((?:[mwfdxi]\s*[/|,]\s*)+[mwfdxi]\)", " ", str(text or "").lower())))


def _facts(entry: dict) -> tuple[str, str, str]:
    """(Adresse, Titel, Anbieter) eines Treffers."""
    link = next((v for k in ("url", "link") if isinstance(v := entry.get(k), str) and v.startswith("http")), "")
    return address(link) if link else "", _plain(entry.get("titel") or entry.get("title")), _plain(entry.get("firma") or entry.get("anbieter"))


class Library:
    """Ein Dokument als Nachschlagewerk: Welche Adressen und welche Zeilen stehen darin?"""

    def __init__(self, text: str):
        self.addresses = {address(u) for u in URL.findall(text)}
        self.lines = [f" {x} " for line in text.splitlines() if (x := _plain(line))]

    def has(self, link: str, title: str, firm: str) -> bool:
        if link and link in self.addresses:
            return True
        # Dieselbe Sache auf einer anderen Seite: Titel und Anbieter stehen in derselben Zeile
        return bool(title and firm) and any(f" {title} " in x and f" {firm} " in x for x in self.lines)


class Known:
    def __init__(self, app, p: dict, goal: str):
        self.app, self.p, self.goal = app, p, goal
        self.books: dict[str, Library] = {}
        # auch beim Namen genannt: „steht noch nicht in der Stellenliste“
        words, self.named = f" {_plain(goal)} ", []
        for m in app.documents.list("owner"):
            name = _plain(str(m.get("title") or m.get("filename") or "").rsplit(".", 1)[0].replace("_", " "))
            if len(name) >= 6 and f" {name} " in words:
                self.named.append(m["document_id"])

    def _documents(self) -> dict[str, Library]:
        from ..documents.ops import text_of
        from .flow import latest
        now = {}
        for d in dict.fromkeys([*re.findall(r"\bD\d+\b", self.goal), *self.named[:5], *self.p["docs"]]):
            m = latest(self.app, "owner", d)
            if not m or m.get("hidden"):
                continue
            i = m["document_id"]
            if i not in self.books:
                try:
                    self.books[i] = Library(text_of(self.app, i))
                except Exception:  # nicht lesbar: Dann steht eben nichts darin, die Suche geht trotzdem weiter
                    self.books[i] = Library("")
            now[i] = self.books[i]
        return now

    def _before(self) -> dict[str, tuple[str, int]]:
        if not self.p.get("aufgabe"):
            return {}
        return {r["was"]: (r["stand"], r["ts"]) for r in self.app.db.query("SELECT was, stand, ts FROM check_seen WHERE check_id=?", (self.p["aufgabe"],))}

    def sift(self, out: str, key: str) -> str:
        """Ein Listenergebnis, in dem Bekanntes nur noch eine Zeile ist. key: unter welcher Kennung das volle liegt."""
        try:
            d = json.loads(out)
        except ValueError:
            return out
        inner = d.get("ergebnis") if isinstance(d, dict) and isinstance(d.get("ergebnis"), (dict, list)) else d
        holder, name = (d, "ergebnis") if isinstance(inner, list) else (inner, next((k for k, v in inner.items() if isinstance(v, list) and v and isinstance(v[0], dict)), "")) if isinstance(inner, dict) else ({}, "")
        rows = holder.get(name) if name else None
        if not rows or not all(isinstance(x, dict) for x in rows) or not any(_facts(x)[0] for x in rows):
            return out
        books, before, shown = self._documents(), self._before(), self.p.setdefault("gezeigt", {})
        new, old = [], []
        for n, x in enumerate(rows, 1):
            link, title, firm = _facts(x)
            what, state = link or f"{title}|{firm}", sha256_bytes(json.dumps({k: v for k, v in x.items() if k != "nr"}, sort_keys=True, ensure_ascii=False).encode())[:12]
            same = f"{title}|{firm}" if title and firm else what
            where = next((f"steht in {i}" for i, b in books.items() if b.has(link, title, firm)), "")
            if not where and (first := shown.get(what) or shown.get(same)):
                where = f"kam schon in {first}"
            if not where and what in before and before[what][0] == state:
                where = f"war am {time.strftime('%d.%m.', time.localtime(before[what][1]))} schon da"
            self.p.setdefault("gesehen", {})[what] = state
            if where:
                old.append(f"{x.get('nr', n)}. {str(x.get('titel') or x.get('title') or '')[:90]}{', ' + str(x['firma'])[:50] if x.get('firma') else ''}: {where}")
            else:
                shown[what] = shown[same] = key
                new.append({"nr": x.get("nr", n), **{k: v for k, v in x.items() if k != "nr"}})
        self.p["ohne_neues"] = 0 if new else self.p.get("ohne_neues", 0) + 1
        if not old:
            return out
        holder[name] = new
        d["schon_bekannt"] = old
        d["dazu"] = "Verglichen hat das Programm: Bekanntes nicht noch einmal prüfen oder eintragen. Die Nummern gelten für das ganze Ergebnis."
        if self.p["ohne_neues"] >= DRY:
            d["dazu"] += f" Das war die {self.p['ohne_neues']}. Suche hintereinander ohne etwas Neues: Mehr gibt es dazu gerade nicht. Arbeite jetzt mit dem weiter, was du hast, oder schließ ab."
        return json.dumps(d, ensure_ascii=False)


def remember(app, check_id: int, p: dict) -> None:
    now = int(time.time())
    with app.db.tx() as c:
        c.executemany("INSERT INTO check_seen(check_id, was, stand, ts) VALUES (?,?,?,?) ON CONFLICT(check_id, was) DO UPDATE SET stand=excluded.stand, ts=CASE WHEN stand=excluded.stand THEN ts ELSE excluded.ts END",
                      [(check_id, k, v, now) for k, v in (p.get("gesehen") or {}).items()])
        c.execute("DELETE FROM check_seen WHERE check_id=? AND ts<?", (check_id, now - KEEP_S))


def find(text: str, words: list[str]) -> str:
    """Gezielt nachsehen statt alles zu lesen: je Begriff die Stellen, an denen er steht, oder dass er nicht vorkommt."""
    out, low = [], text.lower()
    for w in dict.fromkeys(x.strip() for x in words if x.strip()):
        at = [m.start() for m in re.finditer(re.escape(w.lower()), low)]
        if not at and len(parts := _plain(w).split()) > 1:  # nicht wörtlich, aber alle Wörter in einer Zeile
            pos = 0
            for line in low.split("\n"):
                if all(re.search(rf"\b{re.escape(x)}", line) for x in parts):
                    at.append(pos)
                pos += len(line) + 1
        if not at:
            out.append(f"„{w}“: kommt nicht vor")
            continue
        out.append(f"„{w}“: {len(at)}-mal" + (", die ersten 4" if len(at) > 4 else ""))
        last = -1
        for i in at[:4]:
            if i < last:
                continue
            a, b = text.rfind("\n", 0, i) + 1, text.find("\n", i)
            b = len(text) if b < 0 else b
            a, b = max(a, i - 300), min(b, i + 500)
            last = b
            out.append(f"  [ab Zeichen {a}] {text[a:b].strip()}")
    return "\n".join(out)
