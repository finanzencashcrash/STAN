"""Alles, was STAN weiß, als ein verknüpftes Notizbuch, nach dem Vorbild von Obsidian.

Dokumente und Wissen standen im Suchverzeichnis, Mails, Termine, Bewerbungen, Verträge, Kontakte, Projekte und Notizen jeweils für sich. Eine Frage, die zwei davon braucht („Wann ist das
Gespräch bei der Firma, der ich den Brief vom Montag geschickt habe?“), fand so höchstens die Hälfte. Hier wird aus jedem Eintrag eine Notiz mit Namen: Titel, Person, Firma, Adresse, Kennung.
Kommt ein Name in einem anderen Text vor, sind die beiden verbunden, in beide Richtungen und ohne dass jemand einen Verweis setzt. Die Suche geht diesen Verbindungen nach (search.py).

Das Notizbuch ist nur ein Abbild. Vor jeder Suche wird verglichen, was sich an den Quellen geändert hat, und nur das wird übernommen: Kein Dienst muss daran denken, und nach einem Absturz
oder einer gelöschten Datei stellt es sich von selbst wieder her. Eine unlesbare Quelle hält die Suche nicht auf.
"""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from email.utils import getaddresses

from ..util import BERLIN, clip, fold, read_yaml, sha256_bytes, utcnow

log = logging.getLogger("stan.search")
SCHEMA = """
CREATE TABLE IF NOT EXISTS namen (name TEXT NOT NULL, ref_id TEXT NOT NULL, quelle TEXT NOT NULL, wort TEXT NOT NULL, PRIMARY KEY(name, ref_id, quelle)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS namen_ref ON namen(ref_id);
CREATE INDEX IF NOT EXISTS namen_quelle ON namen(quelle);
CREATE TABLE IF NOT EXISTS quellen (quelle TEXT PRIMARY KEY, marke TEXT NOT NULL);
"""
LONGEST = 10            # so viele Wörter hat ein Name höchstens
KEEP = 5000             # so viele Mails und Entwürfe, die neuesten zuerst
SAME_TITLE = 3          # so viele Termine mit demselben Titel: Die Vorlesung steht jede Woche im Kalender
FOREIGN = {"Mail"}      # hat jemand anders geschrieben
WORD = re.compile(r"\w+")
FIRM = re.compile(r"\b(?:gmbh|mbh|ag|se|kg|kgaa|co|ug|ohg|gbr|e\.?\s?v|inc|ltd|llc|holding|gruppe|group|deutschland)\b\.?|[&+]", re.I)


@dataclass(frozen=True)
class Note:
    ref: str                        # Kennung, unter der man den Eintrag öffnet
    kind: str                       # was es ist, steht im Beleg
    title: str
    text: str
    names: tuple[str, ...] = ()     # worunter andere Texte ihn nennen


def key(name: str) -> str:
    """Der Name, wie er verglichen wird. Leer = als Name untauglich."""
    words = [fold(w) for w in WORD.findall(name)]
    joined = " ".join(words)
    if not words or len(words) > LONGEST or joined.replace(" ", "").isdigit():
        return ""
    return joined if len(words) > 1 and len(joined) > 4 or len(joined) >= 4 or re.fullmatch(r"[a-z]{1,4}\d+", joined) else ""


def _firm(name: str) -> str:
    return " ".join(FIRM.sub(" ", name).split())


def _person(name: str) -> tuple[str, ...]:
    """„Anna Petersen“ heißt in anderen Texten auch „Frau Petersen“."""
    words = [w for w in re.split(r"[\s,]+", name) if w]
    last = words[0] if "," in name else words[-1] if words else ""
    return (name, last) if 2 <= len(words) <= 4 and len(last) > 3 else (name,)


def _people(*fields: str) -> list[str]:
    return [x for name, addr in getaddresses([f for f in fields if f]) for x in (*_person(name), addr) if x]


# ---------------- Quellen ----------------
def _applications(app, scope):
    for a in app.applications.list():
        more = [f"beworben am {a['beworben_am']}" if a["beworben_am"] else "", f"Mail {a['mail']}" if a["mail"] else "", a["link"], a["notiz"]]
        yield Note(a["nr"], "Bewerbung", f"Bewerbung {a['firma']}", f"Bewerbung bei {a['firma']}{' als ' + a['stelle'] if a['stelle'] else ''}. Stand: {a['stand']} seit {a['seit']}. " + ". ".join(x for x in more if x),
                   (a["nr"], a["firma"], _firm(a["firma"])))


def _contracts(app, scope):
    for c in app.contracts.list():
        until = [f"läuft bis {c['laeuft_bis']}" if c["laeuft_bis"] else "", f"kündigen bis {c['kuendigen_bis']}" if c["kuendigen_bis"] else "", c["notiz"], f"aus {c['quelle']}" if c["quelle"] else ""]
        yield Note(c["nr"], "Vertrag", c["name"], f"Vertrag {c['name']} ({c['kategorie']}, {c['status']}): {app.contracts.price(c)}. " + ". ".join(x for x in until if x), (c["nr"], c["name"], _firm(c["name"])))


def _reminders(app, scope):
    for r in app.reminders.list(scope):
        yield Note(r["id"], "Erinnerung", clip(r["text"], 80), f"Erinnerung {r['wann']}{', ' + r['wiederholung'] if r['wiederholung'] != 'einmalig' else ''}: {r['text']}", (r["id"],))


def _facts(app, scope):
    for f in app.memory.facts(scope):
        yield Note(f["id"], "Merkliste", "Merkliste", f["text"], (f["id"],))


def _open_items(app, scope):
    for section, text in app.memory.open_items():
        yield Note(f"A-{sha256_bytes(text.encode())[:8]}", section or "Notiz", section or "Notiz", text)


def _projects(app, scope):
    for pid, text in app.memory.projects().items():
        title = (re.search(r"(?m)^#\s+(.+)$", text) or [None, pid.replace("_", " ")])[1]
        yield Note(pid, "Projekt", title, text, (title, pid.replace("_", " ")))


def _contacts(app, scope):
    for p in sorted(app.layout.contacts.glob("*.yaml")):
        d = {k: v for k, v in (read_yaml(p, {}) or {}).items() if v and k not in ("updated_at", "contact_id")}
        name = str(d.get("name") or p.stem.replace("_", " "))
        mails = re.findall(r"[^\s,;<>\"']+@[^\s,;<>\"']+", json.dumps(d, ensure_ascii=False))
        firm = [str(d[k]) for k in ("firma", "company", "organisation") if d.get(k)]
        yield Note(p.stem, "Kontakt", name, "Kontakt: " + ", ".join(f"{k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in d.items()), (*_person(name), *mails, *firm, *map(_firm, firm)))


def _events(app, scope):
    for e in app.memory.events(scope):
        yield Note(e["event_id"], "Ereignis", clip(str(e.get("description") or ""), 80), f"{e.get('date')}: {e.get('description') or ''} {e.get('outcome') or ''}".strip(), (e["event_id"],))


def _decisions(app, scope):
    for d in app.memory.decisions(scope):
        if d and d.get("decision_id"):
            yield Note(d["decision_id"], "Entscheidung", str(d.get("title") or ""), f"Entscheidung vom {d.get('date')}: " + ". ".join(str(d[k]) for k in ("title", "context", "choice", "reasoning", "result_status") if d.get(k)), (str(d.get("title") or ""),))


def _documents(app, scope):
    """Nur die Namen: Der Text steht schon im Verzeichnis."""
    for m in app.documents.list(scope):
        stem = re.sub(r"\.\w{2,5}$", "", m.get("filename") or "")
        yield Note(m["document_id"], "", "", "", (m["document_id"], m.get("title") or "", *(m.get("aliases") or []), re.sub(r"[_\-]+", " ", stem)))


def _knowledge(app, scope):
    for m in app.memory.knowledge_list(scope):
        if m.get("knowledge_id"):
            yield Note(m["knowledge_id"], "", "", "", (str(m.get("title") or ""),))


def _mail(handle: str, d: dict) -> Note | None:
    labels = d.get("labels") or []
    if d.get("kategorie") == "newsletter" or d.get("bulk") or {"TRASH", "SPAM"} & set(labels):
        return None
    sent = "SENT" in labels
    who = _people(d.get("to", "") if sent else d.get("from", ""))
    text = "\n".join(x for x in (f"Mail {'an' if sent else 'von'} {d.get('to') if sent else d.get('from')}{', ' + d['date'] if d.get('date') else ''}", d.get("zusammenfassung"), d.get("auszug") or d.get("snippet")) if x)
    return Note(handle, "Mail", d.get("subject") or "(ohne Betreff)", text, (handle, *who[:6]))


def _draft(handle: str, d: dict) -> Note:
    return Note(handle, "Mail-Entwurf", d.get("subject") or "(ohne Betreff)", f"Entwurf an {d.get('to') or '(noch niemand)'}\n{clip(d.get('body') or '', 1200)}", (handle, *_people(d.get("to") or "")[:6]))


def _refs(app, scope):
    """Mails, Entwürfe und Termine, die STAN schon gesehen hat."""
    for r in app.db.query("SELECT handle, kind, data FROM ext_refs WHERE kind IN ('mail', 'draft') ORDER BY created_at DESC LIMIT ?", (KEEP,)):
        d = json.loads(r["data"] or "{}")
        if not d.get("weg") and (note := _mail(r["handle"], d) if r["kind"] == "mail" else _draft(r["handle"], d)):
            yield note


def _calendar(app, scope):
    now, by_title = utcnow(), defaultdict(list)
    for r in app.db.query("SELECT handle, data FROM ext_refs WHERE kind='event'"):
        d = json.loads(r["data"] or "{}")
        if d.get("weg") or not d.get("start"):
            continue
        away = (datetime.fromisoformat(d["start"]).astimezone(BERLIN) - now).total_seconds()
        if -400 * 86400 < away:
            by_title[fold(d.get("title"))].append(((away < -86400, abs(away)), r["handle"], d))
    for same in by_title.values():
        for _, handle, d in sorted(same, key=lambda x: x[0])[:SAME_TITLE]:
            with_ = ", ".join(d.get("guests") or [])
            yield Note(handle, "Termin", d.get("title") or "", ". ".join(x for x in (f"Termin {d.get('title')}: {d.get('when') or d['start'][:16]}", f"Ort: {d['location']}" if d.get("location") else "",
                                                                                    f"mit {with_}" if with_ else "", d.get("description") or "") if x), (handle, d.get("title") or "", *(d.get("guests") or [])))


# ---------------- Hat sich etwas geändert? ----------------
def _files(*paths) -> str:
    found = [p for x in paths for p in (sorted(x.iterdir()) if x.is_dir() else [x] if x.exists() else [])]
    return "|".join(f"{p.name}:{(s := p.stat()).st_mtime_ns}:{s.st_size}" for p in found)


def _rows(app, service: str, sql: str, *args) -> str:
    getattr(app, service)  # legt seine Tabelle an, falls es sie noch nicht gibt
    return json.dumps([tuple(r) for r in app.db.query(sql, args)], default=str)


def _seen(kinds: str):
    def mark(app, scope):
        today = datetime.now(BERLIN).date().isoformat() if "event" in kinds else ""
        return today + _rows(app, "google", f"SELECT COUNT(*), MAX(created_at), MAX(rowid), SUM(LENGTH(data)), SUM(instr(data, '\"weg\"') > 0) FROM ext_refs WHERE kind IN ({kinds})")
    return mark


L = {  # Quelle: (nur beim Owner?, Zeichen für eine Änderung, Einträge)
    "dokumente": (False, lambda app, s: _files(app.layout.manifests_dir(s)), _documents),
    "wissen": (False, lambda app, s: _files(app.layout.knowledge_dir(s)), _knowledge),
    "merkliste": (False, lambda app, s: _files(app.memory.facts_path(s)), _facts),
    "ereignisse": (False, lambda app, s: _files(app.layout.events_dir(s)), _events),
    "entscheidungen": (False, lambda app, s: _files(app.layout.decisions_dir(s)), _decisions),
    "erinnerungen": (False, lambda app, s: _rows(app, "reminders", "SELECT * FROM reminders WHERE scope=? AND status='active'", s), _reminders),
    "vermerkt": (True, lambda app, s: _files(app.layout.active_context), _open_items),
    "projekte": (True, lambda app, s: _files(app.layout.projects), _projects),
    "kontakte": (True, lambda app, s: _files(app.layout.contacts), _contacts),
    "bewerbungen": (True, lambda app, s: _rows(app, "applications", "SELECT * FROM applications"), _applications),
    "vertraege": (True, lambda app, s: _rows(app, "contracts", "SELECT * FROM contracts"), _contracts),
    "mails": (True, _seen("'mail', 'draft'"), _refs),
    "termine": (True, _seen("'event'"), _calendar),
}


def follow(svc) -> None:
    """Das Notizbuch auf den Stand der Quellen bringen."""
    app, scope = svc.app, svc.scope
    have = {r["quelle"]: r["marke"] for r in svc.conn.execute("SELECT * FROM quellen")}
    for source, (owner_only, mark, load) in L.items():
        if owner_only and scope != "owner":
            continue
        try:
            now = sha256_bytes(mark(app, scope).encode())[:20]
            if have.get(source) != now:
                _take(svc, source, list(load(app, scope)), now)
        except Exception as exc:
            log.warning("Quelle %s gerade nicht lesbar: %s: %s", source, type(exc).__name__, exc)


def _take(svc, source: str, notes: list[Note], mark: str) -> None:
    from .search import split_text
    with svc.conn:
        old: dict[str, tuple] = defaultdict(tuple)
        for r in svc.conn.execute("SELECT ref_id, title, text FROM chunks WHERE chunk_id>=? AND chunk_id<? ORDER BY rowid", (f"{source}:", f"{source};")):
            old[r["ref_id"]] += ((r["title"], r["text"]),)
        new = {n.ref: n for n in notes if n.text.strip()}
        for ref in old.keys() - new.keys():
            svc.put(ref, [])
        for ref, n in new.items():
            parts = tuple((n.title, x) for x in split_text(n.text.strip()))
            if old.get(ref) != parts:
                svc.put(ref, [(f"{source}:{ref}:{j}", "note", ref, None, n.kind, n.title, text, "active") for j, (_, text) in enumerate(parts)])
        want = {(k, n.ref, " ".join(WORD.findall(x))) for n in notes for x in dict.fromkeys(n.names) if x and (k := key(x))}
        want = {(k, ref): word for k, ref, word in sorted(want)}
        had = {(r["name"], r["ref_id"]): r["wort"] for r in svc.conn.execute("SELECT name, ref_id, wort FROM namen WHERE quelle=?", (source,))}
        for k, ref in had.keys() - want.keys():
            svc.conn.execute("DELETE FROM namen WHERE name=? AND ref_id=? AND quelle=?", (k, ref, source))
        for (k, ref), word in want.items():
            if had.get((k, ref)) != word:
                svc.conn.execute("INSERT OR REPLACE INTO namen VALUES (?,?,?,?)", (k, ref, source, word))
        svc.conn.execute("INSERT OR REPLACE INTO quellen VALUES (?,?)", (source, mark))


# ---------------- Verbindungen ----------------
def named(svc, text: str, loose: bool = False, own: str = "") -> dict[str, list[str]]:
    """Welche Namen in diesem Text vorkommen: Name -> Einträge, in der Reihenfolge des Texts. Der längste gewinnt: „Anna Petersen“, nicht „Anna“.
    loose: auch klein geschrieben, so tippt man im Chat. own: wessen Text das ist; die eigenen Namen zählen nicht, sonst verdeckte „Gespräch Balmira“ die Firma Balmira."""
    words = [(m.group(), m.start(), m.end()) for m in WORD.finditer(text)]
    low = [fold(w) for w, _, _ in words]
    tries: dict[tuple[int, int], tuple[str, ...]] = {}
    for i, (w, at, _) in enumerate(words):
        inside = at and text[at - 1] in "@./-"  # Teil einer Adresse
        if not (loose or w[:1].isupper() or w[:1].isdigit() or inside or "@" in text[at:at + 40].split(" ")[0]):
            continue
        for n in range(1, min(LONGEST, len(words) - i) + 1):
            whole = " ".join(low[i:i + n])
            tries[i, n] = (whole, whole[:-1]) if whole.endswith("s") and len(whole) > 5 else (whole,)  # „Petersens“
    known: dict[str, list[str]] = defaultdict(list)
    asked = list({x for xs in tries.values() for x in xs})
    for a in range(0, len(asked), 900):
        part = asked[a:a + 900]
        for r in svc.conn.execute(f"SELECT DISTINCT name, ref_id FROM namen WHERE name IN ({','.join('?' * len(part))}) AND ref_id!=?", [*part, own]):
            known[r["name"]].append(r["ref_id"])
    out: dict[str, list[str]] = {}
    i = 0
    while i < len(words):
        hit = next(((x, n) for n in range(min(LONGEST, len(words) - i), 0, -1) for x in tries.get((i, n), ()) if x in known), None)
        if hit:
            out.setdefault(hit[0], known[hit[0]])
        i += hit[1] if hit else 1
    return out


def naming(svc, ref: str) -> list[str]:
    """Worunter andere Texte diesen Eintrag nennen, als Ausdruck für die Volltextsuche."""
    return list(dict.fromkeys('"' + r["wort"] + '"' for r in svc.conn.execute("SELECT wort FROM namen WHERE ref_id=?", (ref,))))[:12]

