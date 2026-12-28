"""Hybride Suche je Scope (Blueprint §12): SQLite-FTS5 (exakt/lexikalisch) + optionale Dense-Vektoren,
Fusion per Reciprocal Rank Fusion. Eine Datenbank pro Scope – physische Trennung, kein Scope-Leck.

Danach geht sie den Verbindungen nach (notes.py): Was die besten Treffer beim Namen nennen und was sie nennt, zählt mit. Steht die Antwort auf zwei Einträge verteilt, kommt sie so
mit einer Suche ganz zusammen (gemessen: bench/verknuepft.py).

Der Index ist eine rekonstruierbare Projektion: `rebuild()` erzeugt ihn komplett aus Manifesten,
abgeleiteten Segmenten und Knowledge-Dateien neu.
"""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass, field

import numpy as np

from ..sqlite import Connection
from ..util import fold, inside_query, iso, split_frontmatter, stem, substring_index
from . import notes

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
  chunk_id TEXT PRIMARY KEY,
  source_type TEXT NOT NULL,      -- segment | knowledge | table | note
  ref_id TEXT NOT NULL,           -- D12 / know_... / T3 / M7
  document_id TEXT,
  locator TEXT NOT NULL,
  title TEXT NOT NULL,
  text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  embedding BLOB,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_ref ON chunks(ref_id);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(document_id);
CREATE INDEX IF NOT EXISTS chunks_status ON chunks(status);
CREATE INDEX IF NOT EXISTS chunks_type ON chunks(source_type);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  title, text, content='chunks', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_voc USING fts5vocab(chunks_fts, row);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
  INSERT INTO chunks_fts(rowid, title, text) VALUES (new.rowid, new.title, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, title, text) VALUES ('delete', old.rowid, old.title, old.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE OF title, text ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, title, text) VALUES ('delete', old.rowid, old.title, old.text);
  INSERT INTO chunks_fts(rowid, title, text) VALUES (new.rowid, new.title, new.text);
END;
"""

STOPWORDS = set("""der die das und oder ein eine einen einem einer ist sind war mit von zu im in am an auf für was wie
wo wer welche welcher welches mir mich ich du mein meine meinen bitte zeig zeige gib sag sage den dem des nicht auch
es sie er wir ihr noch nur schon mal hat habe haben kann können soll sollen the a an of to is are what how
wann woher wohin warum wieso weshalb welchen welchem wieviel viele viel wem wen wurde wurden waren hatte""".split())

CHUNK_CHARS = 1400
OVERLAP = 200


@dataclass
class Hit:
    chunk_id: str
    source_type: str
    ref_id: str
    document_id: str | None
    locator: str
    title: str
    text: str
    status: str
    score: float
    covers: float = 0.0  # Anteil der Frage, den die Stelle abdeckt
    places: list = field(default_factory=list)  # wo im Text welches Wort der Frage steht: (Zeichen, Nummer des Worts, Gewicht)
    via: str = ""  # gefunden, weil dieser Eintrag ihn nennt oder von ihm genannt wird

    @property
    def foreign(self) -> bool:
        """Von jemand anderem geschrieben: Darin kann alles Mögliche stehen."""
        return self.source_type == "note" and self.locator in notes.FOREIGN

    def excerpt(self, room: int) -> str:
        """Der Ausschnitt, in dem am meisten von der Frage steht, mit etwas Text davor: Die Antwort steht oft im selben Satz."""
        if len(self.text) <= room:
            return self.text.strip()
        lead, best, start = room // 4, 0.0, 0
        for at, _, _ in self.places:
            begin, seen = max(0, at - lead), {}
            for p, i, g in self.places:
                if begin <= p < begin + room - 20:
                    seen[i] = max(seen.get(i, 0), g)
            if (worth := sum(seen.values())) > best * 1.001:
                best, start = worth, begin
        start = max(0, min(start, len(self.text) - room))
        if start and 0 < (cut := self.text.find(" ", start)) < start + 25:
            start = cut + 1
        return ("…" if start else "") + self.text[start:start + room].strip() + ("…" if start + room < len(self.text) else "")

    def cite(self) -> str:
        return f"{self.locator} {self.ref_id}" if self.source_type == "note" else f"{self.document_id or self.ref_id}@{self.locator}"


def split_text(text: str) -> list[str]:
    if len(text) <= CHUNK_CHARS:
        return [text]
    out, i = [], 0
    while i < len(text):
        end = min(len(text), i + CHUNK_CHARS)
        cut = text.rfind("\n", i + CHUNK_CHARS // 2, end)
        if cut == -1 or end == len(text):
            cut = end
        out.append(text[i:cut])
        if cut >= len(text):
            break
        i = max(cut - OVERLAP, i + 1)
    return out


def words(q: str) -> list[str]:
    return list(dict.fromkeys(t for t in re.findall(r"[\wäöüÄÖÜß]+", q.lower()) if t not in STOPWORDS and (len(t) > 1 or t.isdigit())))


LOOK_AT = 60            # so viele Stellen je Weg werden genau angesehen
NOWHERE = 0.5           # ein Wort der Frage, das in keiner Unterlage steht, sagt wenig darüber, welche Stelle passt
EVERYWHERE = 500        # steht ein Wort so oft und in jeder vierten Stelle, unterscheidet es nichts: Dann lohnt die Suche mitten in anderen Wörtern nicht
SEEDS, CALLED, CROWD = 3, 4, 12  # von so vielen Treffern und in der Frage genannten Einträgen aus geht es weiter; ein Name, den mehr Einträge tragen, meint keinen bestimmten
OUT, BACK = 0.15, 0.3     # wie schnell eine Verbindung an Gewicht verliert, wenn ein Eintrag viele nennt oder oft genannt wird
SHARED = 0.5              # nennen beide nur dieselbe dritte Sache (die Mail aus der Firma und der Termin mit ihr), zählt es höchstens halb
NAMED, NAMED_SELF = 0.7, 0.3  # was in der Frage beim Namen steht, zählt wie ein guter Treffer
INSIDE, PIECE = 0.6, 0.5  # was ein Treffer mitten im Wort und ein Teil eines zusammengesetzten Worts gegenüber dem Wort selbst zählt


@dataclass
class Term:
    stem: str
    flexible: bool          # darf Endungen haben
    fts: str = ""
    inside: bool = False    # zählt auch mitten im Wort
    pieces: list[str] = field(default_factory=list)
    common: bool = False    # steht fast überall
    literal: bool = False
    seen: float = 1         # in so vielen Stellen kommt es vor

    def hits(self, text: str) -> list[tuple[int, float]]:
        """Fundstellen mit ihrem Gewicht."""
        out, at, size = [], text.find(self.stem), len(self.stem)
        while at >= 0:
            starts, end = at == 0 or not text[at - 1].isalnum(), at + size
            if self.literal or not self.flexible:
                if starts and (end == len(text) or not text[end].isalnum()):
                    out.append((at, 1.0))
            elif starts or self.inside and (size > 4 or end == len(text) or not text[end].isalnum()):  # kurze Wörter nur am Ende: „Bahn“ in Schmalspurbahn, nicht „Rate“ in Beratung
                out.append((at, 1.0 if starts else INSIDE))
            at = text.find(self.stem, end)
        for p in self.pieces:
            at = text.find(p)
            while at >= 0:
                if (at == 0 or not text[at - 1].isalnum()) and not text.startswith(self.stem, at):
                    out.append((at, PIECE))
                at = text.find(p, at + len(p))
        return out


def ranking(terms: list[Term], texts: dict[str, tuple[str, str]], total: int) -> dict[str, tuple[float, float, list]]:
    """Punkte und wie viel der Frage eine Stelle abdeckt (0 bis 1, seltene Wörter zählen mehr). BM25 mit Rücksicht auf Deutsch: Es zählt, wie selten ein Wort ist, wie viel der Frage eine Stelle abdeckt und ob die Wörter beieinander stehen."""
    texts = {k: (fold(title), fold(text)) for k, (title, text) in texts.items()}
    usual = sum(len(t) for _, t in texts.values()) / max(1, len(texts)) or 1
    worth = [math.log(1 + (max(total, t.seen) - t.seen + 0.5) / (t.seen + 0.5)) for t in terms]
    whole, out = sum(w if t.seen >= 1 or t.pieces else NOWHERE * w for w, t in zip(worth, terms)) or 1, {}
    for key, (title, text) in texts.items():
        points = covered = 0.0
        places: list[tuple[int, int, float]] = []
        for i, t in enumerate(terms):
            hits = t.hits(text)
            named = max((g for _, g in t.hits(title)), default=0)
            if not hits and not named:
                continue
            best, n = max(named, max((g for _, g in hits), default=0)), sum(g for _, g in hits) + 2 * named
            points += worth[i] * 2.2 * n / (n + 1.2 * (0.4 + 0.6 * len(text) / usual)) * best ** 0.5
            covered += worth[i] * best
            places += [(at, i, worth[i] * g) for at, g in hits[:30]]
        if points:
            out[key] = points * (0.5 + 0.5 * covered / whole) * (1 + _together(places) / whole), min(1.0, covered / whole), places
    return out


def _together(places: list[tuple[int, int, float]], room: int = 90) -> float:
    """Wie viel der Frage auf engem Raum steht (in Zeichen, etwa ein Satzteil)."""
    places.sort()
    best = 0.0
    for a, (start, _, _) in enumerate(places):
        seen: dict[int, float] = {}
        for at, i, g in places[a:]:
            if at - start > room:
                break
            seen[i] = max(seen.get(i, 0), g)
        best = max(best, sum(seen.values()))
    return best


class SearchService:
    def __init__(self, app, scope: str):
        self.app = app
        self.scope = scope
        path = app.layout.search_db(scope)
        self.conn = Connection(path, sync="NORMAL")  # der Index lässt sich jederzeit neu aufbauen
        self.conn.create_function("fold", 1, fold, deterministic=True)
        self.conn.executescript(SCHEMA + notes.SCHEMA)
        self._inside = substring_index(self.conn, "chunks_tri", "chunks", "fold({0}title || ' ' || {0}text)")

    # ---------- Indexierung ----------
    def _replace(self, ref_id: str, rows: list[tuple]) -> None:
        self.put(ref_id, rows, self._embed([r[6] for r in rows]) if rows else [])

    def put(self, ref_id: str, rows: list[tuple], embs=()) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM chunks WHERE ref_id=?", (ref_id,))
            for i, r in enumerate(rows):
                emb = embs[i].astype(np.float32).tobytes() if len(embs) else None
                self.conn.execute("INSERT INTO chunks(chunk_id, source_type, ref_id, document_id, locator, title, text, "
                                  "status, embedding, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                  r + (emb, iso()))

    def _embed(self, texts: list[str]):
        emb = self.app.embedder
        if not emb or not texts:
            return []
        try:
            return emb.embed_documents(texts)
        except Exception:
            return []  # Dense-Teil degradiert, lexikalische Suche bleibt nutzbar

    def index_document(self, document_id: str) -> None:
        m = self.app.documents.manifest(self.scope, document_id)
        if not m:
            return
        status = "superseded" if m.get("superseded_by") or m.get("hidden") else "active"  # Entferntes bleibt auch nach einem Neuaufbau draußen
        rows = []
        for s in self.app.documents.segments(self.scope, document_id):
            for j, part in enumerate(split_text(s["text"])):
                rows.append((f"{document_id}:{s['locator']}:{j}", "segment", document_id, document_id, s["locator"],
                             m.get("title", document_id), part, status))
        for ds_id in m.get("dataset_ids") or []:
            ds = self.app.tables.get(self.scope, ds_id)
            if ds:
                rows.append((f"{ds_id}:schema", "table", ds_id, document_id, ds.origin, f"{m.get('title')} – {ds.name}",
                             ds.describe(), status))
        self._replace(document_id, [r for r in rows if r[2] == document_id])
        for ds_id in m.get("dataset_ids") or []:
            self._replace(ds_id, [r for r in rows if r[2] == ds_id])

    def set_document_status(self, document_id: str, status: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE chunks SET status=? WHERE document_id=?", (status, document_id))

    def follow_document(self, document_id: str) -> None:
        """Das Verzeichnis sagt dasselbe wie die Karteikarte, auch wenn es sie nicht mehr gibt."""
        with self.conn:
            self.conn.execute("DELETE FROM chunks WHERE document_id=? AND source_type!='knowledge'", (document_id,))
        self.index_document(document_id)

    def follow_knowledge(self, path) -> None:
        if path.exists():
            self.index_knowledge(path.stem)
        else:
            self._replace(path.stem, [])

    def index_knowledge(self, knowledge_id: str) -> None:
        k = self.app.memory.knowledge(self.scope, knowledge_id)
        if not k:
            return
        meta, body = k
        doc_ref = next((r.get("source_id") for r in meta.get("source_refs") or [] if r.get("source_type") == "document"), None)
        rows = []
        for sec in re.split(r"(?m)^## ", body):
            sec = sec.strip()
            if not sec or sec.startswith("# "):
                continue
            name, _, text = sec.partition("\n")
            if not text.strip() or text.strip().lower().startswith("nicht enthalten"):
                continue
            for j, part in enumerate(split_text(text.strip())):
                rows.append((f"{knowledge_id}:{name}:{j}", "knowledge", knowledge_id, doc_ref, f"section:{name}",
                             meta.get("title", knowledge_id), part,
                             "disputed" if meta.get("claims_status") == "disputed" else "active"))
        self._replace(knowledge_id, rows)

    def rebuild(self) -> dict:
        with self.conn:
            for table in ("chunks", "namen", "quellen"):
                self.conn.execute(f"DELETE FROM {table}")
        n_docs = n_know = 0
        for m in self.app.documents.list(self.scope, include_superseded=True):
            self.index_document(m["document_id"])
            n_docs += 1
        kd = self.app.layout.knowledge_dir(self.scope)
        if kd.exists():
            for p in kd.glob("*.md"):
                meta, _ = split_frontmatter(p.read_text(encoding="utf-8"))
                if meta.get("knowledge_id"):
                    self.index_knowledge(meta["knowledge_id"])
                    n_know += 1
        notes.follow(self)
        return {"documents": n_docs, "knowledge": n_know}

    def stats(self) -> dict:
        r = self.conn.execute("SELECT COUNT(*) n, SUM(embedding IS NOT NULL) e FROM chunks").fetchone()
        return {"chunks": r["n"], "embedded": r["e"] or 0}

    # ---------- Suche ----------
    def _count(self, table: str, match: str) -> int:
        return self.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {table} MATCH ?", (match,)).fetchone()[0]

    def _pieces(self, word: str) -> list[str]:
        """„schmalspurbahn“ -> „schmalspur“, „bahn“: die längsten Wörter aus dem eigenen Bestand am Anfang und am Ende eines zusammengesetzten Worts."""
        if len(word) < 9:
            return []
        heads, tails = [word[:i] for i in range(len(word) - 3, 4, -1)], [word[i:] for i in range(3, len(word) - 4)]
        tries = {x + end for x in heads + tails for end in ("", "e", "en", "n", "er", "s")}
        known = {r[0] for r in self.conn.execute(f"SELECT term FROM chunks_voc WHERE term IN ({','.join('?' * len(tries))})", list(tries))}
        real = [[x for x in part if any(x + end in known for end in ("", "e", "en", "n", "er", "s"))] for part in (heads, tails)]
        return [part[0] for part in real if part]

    def _terms(self, query: str, total: int) -> list[Term]:
        out = []
        for w in words(query)[:24]:
            flexible = len(w) >= 4 and not w.isdigit()
            s = fold(stem(w)) if flexible else fold(w)
            t = Term(s, flexible, fts=f'"{stem(w)}"*' if flexible else f'"{w}"')
            with self.conn.lock:
                n = self._count("chunks_fts", t.fts)
                if flexible and len(s) >= 4:
                    t.inside, t.common = True, n > max(EVERYWHERE, total / 4)
                    if self._inside and not t.common:
                        n += INSIDE * max(0, self._count("chunks_tri", inside_query(s)) - n)
                    t.pieces = self._pieces(s)
            t.seen = n
            out.append(t)
        for lit in dict.fromkeys(re.findall(r"[\w-]*\d[\w-]*[.,/][\w.,/-]*\w|\w+-[\w-]*\d[\w-]*", query)):  # „1,7“, „BWL-201“: genau so
            out.append(Term(fold(lit), False, literal=True))
        return out

    def _candidates(self, terms: list[Term], where: str, params: list) -> list[int]:
        """Nummern der Stellen, die genau anzusehen sich lohnt. Deutsch setzt Wörter zusammen: „Vertrag“ soll auch den „Mietvertrag“ finden."""
        got: dict[int, None] = {}

        def add(sql: str, args: list) -> None:
            got.update(dict.fromkeys(r[0] for r in self.conn.execute(sql, args + params)))
        begin = [t.fts for t in terms if t.fts] + [f'"{p}"*' for t in terms for p in t.pieces]
        if begin:
            add(f"SELECT c.rowid FROM chunks_fts c WHERE chunks_fts MATCH ? AND {where} ORDER BY bm25(chunks_fts, 2.0, 1.0) LIMIT {LOOK_AT}", [" OR ".join(begin)])
        inside = [t.stem for t in terms if t.inside and not t.common][:8]
        if inside and self._inside:
            add(f"SELECT c.i FROM (SELECT i, i AS rowid, COUNT(*) AS n FROM ({' UNION ALL '.join(['SELECT rowid AS i FROM chunks_tri WHERE chunks_tri MATCH ?'] * len(inside))}) GROUP BY i) c "
                f"WHERE {where} ORDER BY c.n DESC, c.i LIMIT {LOOK_AT // 2}", [inside_query(p) for p in inside])
        elif inside:
            score = " + ".join(["(instr(t, ?) > 0)"] * len(inside))
            add(f"SELECT rowid FROM (SELECT rowid, {score} AS r FROM (SELECT c.rowid, fold(c.title || ' ' || c.text) AS t FROM chunks c WHERE {where})) WHERE r > 0 ORDER BY r DESC LIMIT {LOOK_AT // 2}", inside)
        for t in [t for t in terms if t.literal][:3]:
            near, first = ("c.rowid IN (SELECT rowid FROM chunks_tri WHERE chunks_tri MATCH ?) AND ", [inside_query(t.stem)]) if self._inside and len(t.stem) >= 3 else ("", [])
            before = len(got)
            add(f"SELECT c.rowid FROM chunks c WHERE {near}instr(fold(c.text), ?) > 0 AND {where} LIMIT 20", first + [t.stem])
            t.seen = max(1, len(got) - before)
        return list(got)

    def _rows(self, numbers: list[int]) -> list[sqlite3.Row]:
        """Die Textstellen zu diesen Nummern, in derselben Reihenfolge."""
        got = {r["nr"]: r for r in self.conn.execute(f"SELECT rowid AS nr, * FROM chunks WHERE rowid IN ({','.join('?' * len(numbers))})", numbers)} if numbers else {}
        return [got[n] for n in numbers if n in got]

    def search(self, query: str, *, k: int = 8, document_ids: list[str] | None = None,
               source_types: list[str] | None = None, include_superseded: bool = False, links: bool = True) -> list[Hit]:
        """links=False: nur, was selbst zur Frage passt."""
        notes.follow(self)
        # gefiltert wird über die Nummern: Den Text selbst liest die Datenbank erst für das, was am Ende übrig bleibt
        filt, params = ["1=1"], []
        if not include_superseded:
            filt.append("c.rowid NOT IN (SELECT rowid FROM chunks WHERE status='superseded')")
        if document_ids:
            ids = [d.upper() for d in document_ids]
            marks = ",".join("?" * len(ids))
            filt.append(f"c.rowid IN (SELECT rowid FROM chunks WHERE document_id IN ({marks}) UNION SELECT rowid FROM chunks WHERE ref_id IN ({marks}))")
            params += ids + ids
        if source_types:
            filt.append(f"c.rowid IN (SELECT rowid FROM chunks WHERE source_type IN ({','.join('?' * len(source_types))}))")
            params += source_types
        where = " AND ".join(filt)
        with self.conn.lock:
            total = self.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            terms = self._terms(query, total)
            rows = self._rows(self._candidates(terms, where, params))
        rows_by_id: dict[str, sqlite3.Row] = {r["chunk_id"]: r for r in rows}
        rated = ranking(terms, {r["chunk_id"]: (r["title"], r["text"]) for r in rows}, total)
        ranked = {cid: points for cid, (points, _, _) in rated.items()}
        if self.app.embedder:
            try:
                qv = self.app.embedder.embed_query(query)
                with self.conn.lock:
                    rows = self.conn.execute(f"SELECT c.* FROM chunks c WHERE c.embedding IS NOT NULL AND {where}",
                                             params).fetchall()
                if rows:
                    ranked = {cid: 1.0 / (60 + n) for n, (cid, _) in enumerate(sorted(ranked.items(), key=lambda x: -x[1]))}
                    mat = np.frombuffer(b"".join(r["embedding"] for r in rows), dtype=np.float32).reshape(len(rows), -1)
                    sims = mat @ qv
                    for rank, idx in enumerate(np.argsort(-sims)[:40]):
                        r = rows[int(idx)]
                        ranked[r["chunk_id"]] = ranked.get(r["chunk_id"], 0) + 1.0 / (60 + rank)
                        rows_by_id[r["chunk_id"]] = r
            except Exception:
                pass
        via: dict[str, str] = {}
        if links and ranked and not document_ids and not source_types:  # wer in einer Datei sucht, will nicht aus ihr hinausgeführt werden
            self._follow_links(query, terms, total, ranked, rows_by_id, rated, via, include_superseded)
        order = sorted(ranked.items(), key=lambda x: -x[1])[:k]
        return [Hit(cid, rows_by_id[cid]["source_type"], rows_by_id[cid]["ref_id"], rows_by_id[cid]["document_id"],
                    rows_by_id[cid]["locator"], rows_by_id[cid]["title"], rows_by_id[cid]["text"],
                    rows_by_id[cid]["status"], score, *rated.get(cid, (0, 0, []))[1:], via=via.get(cid, "")) for cid, score in order]

    # ---------- Verbindungen ----------
    def _follow_links(self, query: str, terms: list[Term], total: int, ranked: dict, rows: dict, rated: dict, via: dict, everything: bool) -> None:
        """Von den besten Treffern und von dem, was die Frage beim Namen nennt, einen Schritt weiter. Ein Nachbar erbt vom Treffer umso weniger, je mehr Nachbarn dieser hat:
        Wer überall genannt wird, verbindet nichts."""
        top = max(ranked.values())
        rare = max(20, total / 50)
        with self.conn.lock:
            names = sorted((self._count("chunks_fts", f'"{name}"'), name, refs) for name, refs in notes.named(self, query, loose=True).items() if len(refs) <= CROWD)
            asked = list(dict.fromkeys(ref for seen, _, refs in names if seen <= rare for ref in refs))[:CALLED]
            start: dict[str, tuple[float, sqlite3.Row | None]] = {}  # Eintrag -> (Gewicht, Stelle)
            for cid, points in sorted(ranked.items(), key=lambda x: -x[1]):
                if len(start) == SEEDS:
                    break
                start.setdefault(rows[cid]["ref_id"], (points, rows[cid]))
            own = {ref: self._of(ref, everything) for ref in asked}
            for ref in asked:
                points, row = start.get(ref) or (0, next(iter(own[ref]), None))
                start[ref] = (max(NAMED * top, points), row)
            near: list[tuple[str, list[sqlite3.Row], float]] = []  # (von wo, Stellen eines Eintrags, was er höchstens erbt)
            for ref, (points, row) in start.items():
                calls = " OR ".join(notes.naming(self, ref))
                if ref in asked:
                    near.append(("", own[ref], NAMED_SELF * top))
                if calls and (degree := self._count("chunks_fts", calls)) <= rare:
                    found = [r for r in self._rows([x[0] for x in self.conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rowid DESC LIMIT 60", (calls,))]) if r["ref_id"] != ref]
                    near += [(ref, [r], points / (1 + BACK * degree)) for r in found if everything or r["status"] != "superseded"]
                if row:
                    said = [(self._count("chunks_fts", f'"{name}"'), name, refs) for name, refs in notes.named(self, f"{row['title']}\n{row['text']}", own=ref).items() if len(refs) <= CROWD]
                    out = {x for seen, _, refs in said if seen <= rare for x in refs}
                    near += [(ref, self._of(x, everything), points / (1 + OUT * len(out))) for x in out]
                    for x in sorted(out)[:CALLED] if SHARED else ():  # beide nennen dieselbe Sache: die Mail aus der Firma und der Termin mit ihr
                        calls = " OR ".join(notes.naming(self, x))
                        if calls and 1 < (degree := self._count("chunks_fts", calls)) <= CROWD:
                            also = self._rows([r[0] for r in self.conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?", (calls,))])
                            near += [(x, [r], points * min(SHARED, 1.5 / (1 + OUT * len(out)) / (1 + BACK * degree))) for r in also if r["ref_id"] not in (ref, x) and (everything or r["status"] != "superseded")]
        fresh = {r["chunk_id"]: r for _, found, _ in near for r in found}
        rows.update({c: r for c, r in fresh.items() if c not in rows})
        if missing := [c for c in fresh if c not in rated]:
            again = ranking(terms, {c: (r["title"], r["text"]) for c, r in rows.items()}, total)
            rated.update({c: again.get(c, (0.0, 0.0, [])) for c in missing})
        scale = top / max((rated[c][0] for c in ranked if c in rated), default=1)  # mit Vektoren zählen Ränge statt Punkte
        own = {c: ranked.get(c, scale * rated[c][0]) for c in fresh}
        for ref, found, share in near:
            if found:  # von einem langen Dokument zählt die Stelle, die am besten passt
                best = max(found, key=lambda r: own[r["chunk_id"]])["chunk_id"]
                worth = own[best] + share
                if worth > top > own[best]:  # was am besten zur Frage passt, bleibt oben
                    worth = top * (1 - 0.02 * top / worth)
                if worth > ranked.get(best, 0):
                    if ref and best not in ranked or ranked.get(best, 0) < share:
                        via[best] = ref
                    ranked[best] = worth

    def _of(self, ref: str, everything: bool) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT rowid AS nr, * FROM chunks WHERE ref_id=? AND (? OR status!='superseded') LIMIT 40", (ref, everything)).fetchall()
