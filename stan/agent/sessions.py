"""Sitzungszustand (Blueprint §3: Session ist kein Wissen und keine Freigabequelle).

Pro Konversation: fester Slot (Prompt-Cache), kompakte Zusammenfassung älterer Turns und das
"Arbeitsset" – die Dokumente, um die es in dieser Unterhaltung geht. Das Arbeitsset ist der Kern
gegen Dokumentverwechslungen: Referenzen werden aufgelöst und bleiben über Turns stabil.
"""

from __future__ import annotations

import json
import sqlite3
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from ..ops.work import WORK
from ..sqlite import Connection
from ..util import BERLIN, clip, fold, inside_query, iso, new_id, parse_iso, stem, substring_index

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
  conv_id TEXT PRIMARY KEY,
  channel TEXT NOT NULL,
  peer TEXT NOT NULL,
  scope TEXT NOT NULL,
  role TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  working_set TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(channel, peer)
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  conv_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  meta TEXT NOT NULL DEFAULT '{}',
  archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_conv ON messages(conv_id, id);
CREATE INDEX IF NOT EXISTS messages_open ON messages(conv_id, archived, id);
CREATE TABLE IF NOT EXISTS standing (conv_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kennungen (key TEXT PRIMARY KEY, ts REAL NOT NULL);
"""


STOP = {"was", "wie", "wann", "hab", "habe", "ich", "dir", "du", "mir", "mich", "der", "die", "das", "den", "dem",
        "ein", "eine", "und", "oder", "zu", "zum", "zur", "über", "von", "mit", "im", "in", "an", "am", "auf", "es",
        "gesagt", "geschrieben", "hatte", "hatten", "haben", "wir", "nochmal", "letzte", "letzten", "woche", "chat",
        "erinnerst", "dich", "besprochen", "worüber", "noch", "mal", "ist", "war"}


LOOK_AT = 80      # so viele Nachrichten je Weg werden genau angesehen
BESIDE = 0.5      # was eine Nachricht für die daneben zählt


@dataclass
class Conversation:
    conv_id: str
    channel: str
    peer: str
    scope: str
    role: str
    summary: str
    working_set: list[str] = field(default_factory=list)
    # Zustand laufender geführter Abläufe (z. B. Lernabfrage); kein Wissen
    state: dict = field(default_factory=dict)

    @property
    def by_owner(self) -> bool:
        """Der Owner schreibt, arbeitet aber im Bereich einer anderen Person."""
        return self.role == "shared" and "#" in self.peer

    def slot(self, n_slots: int) -> int:
        if self.role == "shared":  # sonst müsste das Modell nach jeder fremden Nachricht das Gespräch des Owners neu lesen
            return max(0, n_slots - 1)
        return zlib.crc32(self.conv_id.encode()) % max(1, n_slots - 1)  # letzter Slot: Hintergrundarbeit


class SessionStore:
    def __init__(self, path: Path):
        self.conn = Connection(path)
        self.conn.create_function("fold", 1, fold, deterministic=True)
        self.conn.executescript(SCHEMA)
        self.inside = substring_index(self.conn, "messages_tri", "messages", "fold({0}content)")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(conversations)")}
        if "state" not in cols:
            self.conn.execute("ALTER TABLE conversations ADD COLUMN state TEXT NOT NULL DEFAULT '{}'")
        self._init_fts()

    def _init_fts(self) -> None:
        """Volltextindex über den Chatverlauf (auch archivierte Turns) – für „was hatte ich dir zu … gesagt?“."""
        has = self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='messages_fts'").fetchone()
        try:
            with self.conn:
                self.conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(content, content='messages', "
                                  "content_rowid='id', tokenize='unicode61 remove_diacritics 2')")
                self.conn.execute("CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN "
                                  "INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content); END")
                if not has:
                    self.conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
            self.fts = True
        except sqlite3.OperationalError:  # SQLite ohne FTS5
            self.fts = False

    def search(self, scope: str, query: str, *, peer: str | None = None, days: int | None = None,
               limit: int = 8) -> list[dict]:
        """Chatverlauf durchsuchen. Nur Konversationen desselben Scopes (Fremde sehen nie Owner-Chats). Gewichtet wird wie bei den Dokumenten: seltene Wörter und was beieinander steht zählen mehr.
        Eine Nachricht zählt auch für die beiden daneben, denn die Antwort nennt oft nicht noch einmal, worum es ging."""
        from ..retrieval.search import Term, ranking, words
        asked = [w for w in words(query) if w not in STOP][:16]
        if not asked:
            return []
        where, params = ["c.scope=?"], [scope]
        if peer:
            where.append("c.peer=?")
            params.append(peer)
        if days:
            from datetime import timedelta
            from ..util import utcnow
            where.append("m.created_at>=?")
            params.append(iso(utcnow() - timedelta(days=days)))
        sel, only = "SELECT m.id, m.conv_id, m.role, m.content, m.created_at, c.channel FROM ", " AND ".join(where)
        join = "JOIN conversations c ON c.conv_id=m.conv_id"
        terms = [Term(fold(stem(w)), flexible := len(w) >= 4 and not w.isdigit(), fts=f'"{stem(w)}"*' if flexible else f'"{w}"', inside=flexible) for w in asked]
        rows: dict[int, sqlite3.Row] = {}
        with self.conn.lock:
            total = self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            if self.fts:
                for t in terms:
                    t.seen = self.conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH ?", (t.fts,)).fetchone()[0]
                found = self.conn.execute(sel + f"messages_fts f JOIN messages m ON m.id=f.rowid {join} WHERE messages_fts MATCH ? AND {only} ORDER BY bm25(messages_fts) LIMIT {LOOK_AT}",
                                          [" OR ".join(t.fts for t in terms), *params])
                rows |= {r["id"]: r for r in found}
            parts = [t.stem for t in terms if len(t.stem) >= 3 and (not self.fts or t.seen <= max(LOOK_AT, total / 20))]  # auch mitten im Wort: „Vertrag“ findet „Mietvertrag“
            for p in parts:
                like, arg = ("m.id IN (SELECT rowid FROM messages_tri WHERE messages_tri MATCH ?)", inside_query(p)) if self.inside else ("instr(fold(m.content), ?) > 0", p)
                rows |= {r["id"]: r for r in self.conn.execute(sel + f"messages m {join} WHERE {like} AND {only} ORDER BY m.id DESC LIMIT {LOOK_AT // 2}", [arg, *params])}
            beside = {i + d for i in rows for d in (-1, 1)} - rows.keys()
            around = {r["id"]: r for r in self.conn.execute(sel + f"messages m {join} WHERE m.id IN ({','.join('?' * len(beside))}) AND {only}", [*beside, *params])} if beside else {}
        points = {i: p for i, (p, _, _) in ranking(terms, {i: ("", r["content"]) for i, r in rows.items()}, total).items()}
        rows |= around
        rated = {i: points.get(i, 0) + BESIDE * max((points.get(j, 0) for j in (i - 1, i + 1) if j in rows and rows[j]["conv_id"] == r["conv_id"]), default=0) for i, r in rows.items()}
        best = [i for i in sorted(rated, key=lambda i: (-rated[i], -i)) if rated[i] > 0][:limit]
        return [{"wann": (r := rows[i])["created_at"][:16].replace("T", " "), "von": "du" if r["role"] == "user" else "STAN",
                 "kanal": r["channel"], "text": clip(r["content"], 500)} for i in best]

    def get_or_create(self, channel: str, peer: str, scope: str, role: str) -> Conversation:
        with self.conn:
            r = self.conn.execute("SELECT * FROM conversations WHERE channel=? AND peer=?", (channel, peer)).fetchone()
            if not r:
                cid = new_id("conv")
                self.conn.execute("INSERT INTO conversations(conv_id, channel, peer, scope, role, created_at, updated_at) "
                                  "VALUES (?,?,?,?,?,?,?)", (cid, channel, peer, scope, role, iso(), iso()))
                r = self.conn.execute("SELECT * FROM conversations WHERE conv_id=?", (cid,)).fetchone()
            elif r["scope"] != scope or r["role"] != role:
                # Scopewechsel eines Absenders: neue, leere Konversation statt Kontextübernahme
                self.conn.execute("DELETE FROM conversations WHERE conv_id=?", (r["conv_id"],))
                self.conn.execute("UPDATE messages SET archived=1 WHERE conv_id=?", (r["conv_id"],))
                return self.get_or_create(channel, peer, scope, role)
        return self._conv(r)

    @staticmethod
    def _conv(r) -> Conversation:
        return Conversation(r["conv_id"], r["channel"], r["peer"], r["scope"], r["role"], r["summary"],
                            json.loads(r["working_set"]), json.loads(r["state"] or "{}"))

    def get(self, conv_id: str) -> Conversation | None:
        r = self.conn.execute("SELECT * FROM conversations WHERE conv_id=?", (conv_id,)).fetchone()
        return self._conv(r) if r else None

    def list(self) -> list[Conversation]:
        return [self._conv(r) for r in self.conn.execute("SELECT * FROM conversations ORDER BY updated_at DESC")]

    def add(self, conv_id: str, role: str, content: str, meta: dict | None = None, key: str | None = None) -> None:
        """key: Mit derselben Kennung kommt nichts zweimal in den Verlauf. In einer Hintergrundaufgabe von selbst: Ihr nächster Anlauf schreibt es nicht noch einmal."""
        if key is None and (work := WORK.get()):
            key = work.once("verlauf", conv_id, role, content)
        with self.conn:
            if key:
                self.conn.execute("DELETE FROM kennungen WHERE ts<?", (time.time() - 60 * 86400,))
                if not self.conn.execute("INSERT OR IGNORE INTO kennungen VALUES (?,?)", (key, time.time())).rowcount:
                    return
            self.conn.execute("INSERT INTO messages(conv_id, role, content, meta, created_at) VALUES (?,?,?,?,?)",
                              (conv_id, role, content, json.dumps(meta or {}, ensure_ascii=False), iso()))
            self.conn.execute("UPDATE conversations SET updated_at=? WHERE conv_id=?", (iso(), conv_id))

    def history(self, conv_id: str, limit: int = 40) -> list[dict]:
        rows = self.conn.execute("SELECT id, role, content, meta, created_at FROM messages WHERE conv_id=? AND archived=0 "
                                 "ORDER BY id DESC LIMIT ?", (conv_id, limit)).fetchall()
        return [{"id": r["id"], "role": r["role"], "content": r["content"], "meta": json.loads(r["meta"]), "ts": r["created_at"]}
                for r in reversed(rows)]

    def span(self, conv_id: str) -> tuple[int, int]:
        """Nummern der ersten und letzten Nachricht im aktiven Verlauf (0, 0 = leer)."""
        r = self.conn.execute("SELECT COALESCE(MIN(id), 0) a, COALESCE(MAX(id), 0) b FROM messages WHERE conv_id=? AND archived=0", (conv_id,)).fetchone()
        return r["a"], r["b"]

    def standing(self, conv_id: str) -> dict | None:
        """Der Stand, wie er im Gespräch steht (agent/standing.py)."""
        r = self.conn.execute("SELECT data FROM standing WHERE conv_id=?", (conv_id,)).fetchone()
        return json.loads(r["data"]) if r else None

    def set_standing(self, conv_id: str, st: dict | None) -> None:
        with self.conn:
            if st is None:
                self.conn.execute("DELETE FROM standing WHERE conv_id=?", (conv_id,))
            else:
                self.conn.execute("INSERT OR REPLACE INTO standing(conv_id, data) VALUES (?, ?)", (conv_id, json.dumps(st, ensure_ascii=False)))

    def since(self, after: int, *, scope: str, role: str, limit: int, days: int) -> list[dict]:
        """Nachrichten nach Nummer `after` aus Gesprächen dieser Rolle (auch bereits zusammengefasste), älteste zuerst."""
        from datetime import timedelta
        from ..util import utcnow
        rows = self.conn.execute(
            "SELECT m.id, m.role, m.content, m.meta FROM messages m JOIN conversations c ON c.conv_id=m.conv_id "
            "WHERE m.id>? AND c.scope=? AND c.role=? AND m.created_at>=? ORDER BY m.id LIMIT ?",
            (after, scope, role, iso(utcnow() - timedelta(days=days)), limit)).fetchall()
        return [{"id": r["id"], "role": r["role"], "content": r["content"], "meta": json.loads(r["meta"] or "{}")} for r in rows]

    def tail(self, scope: str, role: str, limit: int) -> list[dict]:
        """Die letzten Nachrichten über alle Kanäle dieser Rolle, älteste zuerst."""
        rows = self.conn.execute("SELECT m.role, m.content FROM messages m JOIN conversations c ON c.conv_id=m.conv_id "
                                 "WHERE c.scope=? AND c.role=? ORDER BY m.id DESC LIMIT ?", (scope, role, limit)).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def last_times(self, n: int = 15) -> list[tuple[str, dict]]:
        """Gemessene Zeiten der letzten Antworten, älteste zuerst (ohne Inhalte)."""
        rows = self.conn.execute("SELECT created_at, meta FROM messages WHERE role='assistant' AND meta LIKE '%\"zeit\"%' "
                                 "ORDER BY id DESC LIMIT ?", (n,)).fetchall()
        return [(f"{parse_iso(r['created_at']).astimezone(BERLIN):%d.%m. %H:%M}", json.loads(r["meta"])["zeit"]) for r in reversed(rows)]

    def latest(self, scope: str, role: str) -> Conversation | None:
        """Das Gespräch, in dem zuletzt geschrieben wurde."""
        r = self.conn.execute("SELECT m.conv_id FROM messages m JOIN conversations c ON c.conv_id=m.conv_id "
                              "WHERE c.scope=? AND c.role=? AND m.role='user' ORDER BY m.id DESC LIMIT 1", (scope, role)).fetchone()
        return self.get(r["conv_id"]) if r else None

    def newest(self, scope: str, role: str) -> str | None:
        """Zeitpunkt der letzten Nachricht."""
        r = self.conn.execute("SELECT MAX(m.created_at) t FROM messages m JOIN conversations c ON c.conv_id=m.conv_id "
                              "WHERE c.scope=? AND c.role=?", (scope, role)).fetchone()
        return r["t"]

    def archive_oldest(self, conv_id: str, keep: int) -> list[dict]:
        """Ältere Turns aus dem aktiven Verlauf nehmen (bleiben gespeichert). Gibt die archivierten zurück."""
        with self.conn:
            rows = self.conn.execute("SELECT id, role, content, meta FROM messages WHERE conv_id=? AND archived=0 ORDER BY id",
                                     (conv_id,)).fetchall()
            drop = rows[:-keep] if keep else rows
            if drop:
                self.conn.execute(f"UPDATE messages SET archived=1 WHERE id IN ({','.join('?' * len(drop))})",
                                  [r["id"] for r in drop])
        return [{"role": r["role"], "content": r["content"], "meta": json.loads(r["meta"] or "{}")} for r in drop]

    def set_summary(self, conv_id: str, summary: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE conversations SET summary=? WHERE conv_id=?", (summary, conv_id))

    def set_working_set(self, conv_id: str, ids: list[str]) -> None:
        with self.conn:
            self.conn.execute("UPDATE conversations SET working_set=? WHERE conv_id=?", (json.dumps(ids[-8:]), conv_id))

    def set_state(self, conv_id: str, state: dict) -> None:
        with self.conn:
            self.conn.execute("UPDATE conversations SET state=? WHERE conv_id=?",
                              (json.dumps(state, ensure_ascii=False), conv_id))

    def reset(self, conv_id: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE messages SET archived=1 WHERE conv_id=?", (conv_id,))
            self.conn.execute("UPDATE conversations SET summary='', working_set='[]', state='{}' WHERE conv_id=?",
                              (conv_id,))
            self.conn.execute("DELETE FROM standing WHERE conv_id=?", (conv_id,))
