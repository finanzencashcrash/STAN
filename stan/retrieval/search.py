"""Hybride Suche je Scope (Blueprint §12): SQLite-FTS5 (exakt/lexikalisch) + optionale Dense-Vektoren,
Fusion per Reciprocal Rank Fusion. Eine Datenbank pro Scope – physische Trennung, kein Scope-Leck.

Der Index ist eine rekonstruierbare Projektion: `rebuild()` erzeugt ihn komplett aus Manifesten,
abgeleiteten Segmenten und Knowledge-Dateien neu.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from dataclasses import dataclass

import numpy as np

from ..util import fold, iso, split_frontmatter, stem

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
  chunk_id TEXT PRIMARY KEY,
  source_type TEXT NOT NULL,      -- segment | knowledge | table
  ref_id TEXT NOT NULL,           -- D12 / know_... / T3
  document_id TEXT,
  locator TEXT NOT NULL,
  title TEXT NOT NULL,
  text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  embedding BLOB,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_ref ON chunks(ref_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  title, text, content='chunks', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2'
);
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
es sie er wir ihr noch nur schon mal hat habe haben kann können soll sollen the a an of to is are what how""".split())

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

    def cite(self) -> str:
        return f"{self.document_id or self.ref_id}@{self.locator}"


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


def fts_query(q: str) -> str | None:
    parts = [f'"{stem(t)}"*' if len(t) >= 4 and not t.isdigit() else f'"{t}"' for t in words(q)]
    return " OR ".join(parts) or None


class SearchService:
    def __init__(self, app, scope: str):
        self.app = app
        self.scope = scope
        path = app.layout.search_db(scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.create_function("fold", 1, fold, deterministic=True)

    # ---------- Indexierung ----------
    def _replace(self, ref_id: str, rows: list[tuple]) -> None:
        embs = self._embed([r[6] for r in rows]) if rows else []
        with self._lock, self.conn:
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
        status = "superseded" if m.get("superseded_by") else "active"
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
        with self._lock, self.conn:
            self.conn.execute("UPDATE chunks SET status=? WHERE document_id=?", (status, document_id))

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
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM chunks")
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
        return {"documents": n_docs, "knowledge": n_know}

    def stats(self) -> dict:
        r = self.conn.execute("SELECT COUNT(*) n, SUM(embedding IS NOT NULL) e FROM chunks").fetchone()
        return {"chunks": r["n"], "embedded": r["e"] or 0}

    # ---------- Suche ----------
    def search(self, query: str, *, k: int = 8, document_ids: list[str] | None = None,
               source_types: list[str] | None = None, include_superseded: bool = False) -> list[Hit]:
        filt, params = ["1=1"], []
        if not include_superseded:
            filt.append("c.status != 'superseded'")
        if document_ids:
            ids = [d.upper() for d in document_ids]
            filt.append(f"(c.document_id IN ({','.join('?' * len(ids))}) OR c.ref_id IN ({','.join('?' * len(ids))}))")
            params += ids + ids
        if source_types:
            filt.append(f"c.source_type IN ({','.join('?' * len(source_types))})")
            params += source_types
        where = " AND ".join(filt)
        ranked: dict[str, float] = {}
        rows_by_id: dict[str, sqlite3.Row] = {}

        fq = fts_query(query)
        if fq:
            with self._lock:
                rows = self.conn.execute(
                    f"SELECT c.*, bm25(chunks_fts, 2.0, 1.0) AS r FROM chunks_fts JOIN chunks c ON c.rowid=chunks_fts.rowid "
                    f"WHERE chunks_fts MATCH ? AND {where} ORDER BY r LIMIT 40", [fq] + params).fetchall()
            for rank, r in enumerate(rows):
                ranked[r["chunk_id"]] = ranked.get(r["chunk_id"], 0) + 1.0 / (60 + rank)
                rows_by_id[r["chunk_id"]] = r
        # Deutsch setzt Wörter zusammen: „Vertrag“ soll auch den „Mietvertrag“ finden. Zählt schwächer als ein Treffer am Wortanfang.
        parts = [fold(stem(t)) for t in words(query) if len(t) >= 5 and not t.isdigit()][:6]
        if parts:
            score = " + ".join(["(instr(t, ?) > 0)"] * len(parts))
            with self._lock:
                rows = self.conn.execute(f"SELECT *, {score} AS r FROM (SELECT c.*, fold(c.title || ' ' || c.text) AS t FROM chunks c WHERE {where}) "
                                         "WHERE r > 0 ORDER BY r DESC LIMIT 40", parts + params).fetchall()
            for rank, r in enumerate(rows):
                ranked[r["chunk_id"]] = ranked.get(r["chunk_id"], 0) + 0.5 / (60 + rank)
                rows_by_id.setdefault(r["chunk_id"], r)
        # exakte Zahlen/Codes zusätzlich wörtlich suchen (z. B. „1,7“, „BWL-201“)
        for lit in re.findall(r"\b[\w-]*\d[\w.,/-]*\b", query)[:3]:
            with self._lock:
                rows = self.conn.execute(f"SELECT c.* FROM chunks c WHERE instr(c.text, ?) > 0 AND {where} LIMIT 20",
                                         [lit] + params).fetchall()
            for rank, r in enumerate(rows):
                ranked[r["chunk_id"]] = ranked.get(r["chunk_id"], 0) + 1.0 / (60 + rank)
                rows_by_id[r["chunk_id"]] = r
        if self.app.embedder:
            try:
                qv = self.app.embedder.embed_query(query)
                with self._lock:
                    rows = self.conn.execute(f"SELECT c.* FROM chunks c WHERE c.embedding IS NOT NULL AND {where}",
                                             params).fetchall()
                if rows:
                    mat = np.frombuffer(b"".join(r["embedding"] for r in rows), dtype=np.float32).reshape(len(rows), -1)
                    sims = mat @ qv
                    for rank, idx in enumerate(np.argsort(-sims)[:40]):
                        r = rows[int(idx)]
                        ranked[r["chunk_id"]] = ranked.get(r["chunk_id"], 0) + 1.0 / (60 + rank)
                        rows_by_id[r["chunk_id"]] = r
            except Exception:
                pass
        order = sorted(ranked.items(), key=lambda x: -x[1])[:k]
        return [Hit(cid, rows_by_id[cid]["source_type"], rows_by_id[cid]["ref_id"], rows_by_id[cid]["document_id"],
                    rows_by_id[cid]["locator"], rows_by_id[cid]["title"], rows_by_id[cid]["text"],
                    rows_by_id[cid]["status"], score) for cid, score in order]
