"""Dokumentenpipeline (Blueprint §11).

received -> quarantined -> validated -> archived -> parsed -> indexed -> (compile) -> ready

Jedes Dokument bekommt eine kurze, stabile ID je Scope (D1, D2, …), einen Titel und optionale Aliase
("Notenübersicht"). Tabellen werden zu Datensätzen (T1, T2, …). Neue Versionen derselben Datei
(gleicher Dateiname) ersetzen die alte im Katalog; die alte bleibt archiviert und als "ersetzt" markiert.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .. import PIPELINE_VERSION, schemas
from ..ops import undo
from ..paths import check_scope, safe_read_bytes, safe_write_bytes
from ..util import CALL, changing, compact_ids, dump_yaml, iso, new_id, read_json, sha256_bytes
from . import more, parsers
from .catalog import Catalog, record
from .parsers import ParseError, parse, sniff_kind

DOC_ID = re.compile(r"D\d{1,7}")
log = logging.getLogger("stan.documents")
MAX_BYTES = 200 * 1024 * 1024
# von STAN selbst erzeugte Dateien (Protokolle, erstellte Dokumente): nicht noch einmal vom Modell aufbereiten
PERSONAL = r"lebenslauf|\bcv\b|curriculum|anschreiben|bewerbung|zeugnis|ausweis|vertrag|bescheid"  # Unterlagen, bei denen ein fremder Name zählt
OWN_CHANNELS = {"skill", "erstellt", "bearbeitet"}
OWNER_CHANNELS = {"whatsapp", "web", "cli", "inbox", "pc"}  # vom Owner selbst geschickt oder abgelegt
UNREADABLE = ("needs_review", "failed")
PICTURE = "image:beschreibung"  # was auf einem Bild zu sehen ist, steht als Abschnitt beim Bild
ALLOWED_KINDS = {"office", *parsers.PARSERS, *more.MORE}


def safe_filename(name: str) -> str:
    name = unicodedata.normalize("NFC", str(name))
    if re.match(r"\.{0,2}[/\\]|[A-Za-z]:[/\\]", name):  # ein Pfad: nur der Name zählt
        name = re.split(r"[/\\]", name)[-1]
    name = re.sub(r"\.{2,}", ".", re.sub(r"[/\\]+", "-", name))  # „Bericht 11/2026“ bleibt lesbar
    name = re.sub(r"[\"'„“”‚‘’«»:*?<>|]+", "", name)
    name = re.sub(r"[^\w.\- ()äöüÄÖÜß]+", "_", name)
    return re.sub(r"\s*_\s+|\s+_\s*|\s{2,}", " ", name).strip(" .-_")[:120].strip() or "datei"


def decode(data: bytes) -> tuple[str, str]:
    """Text und seine Kodierung, damit eine geänderte Datei in derselben zurückgeschrieben wird."""
    for enc in ("utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8", "cp1252"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace"), "utf-8"


def norm_name(name: str) -> str:
    stem = Path(name).stem.lower()
    stem = re.sub(r"[\s_\-]*(\(\d+\)|v\d+|final|neu|kopie|copy|\d{4}[-_.]\d{2}[-_.]\d{2})$", "", stem)
    return re.sub(r"[^a-z0-9äöüß]+", "", stem)


def title_from(filename: str, hint: str | None) -> str:
    base = re.sub(r"(?i)[\s_\-]*(\(\d+\)|kopie|copy)$", "", Path(filename).stem)
    base = base.replace("_", " ").replace("-", " ").strip()
    if hint and 3 <= len(hint) <= 120 and hint.lower() != base.lower():
        return f"{base} – {hint}" if len(base) < 40 else hint
    return base or "Dokument"


DOC_TYPE_RULES = [
    (r"note|zeugnis|transcript|leistungs(übersicht|nachweis)|grade|ects", "notenübersicht"),
    (r"rechnung|invoice", "rechnung"),
    (r"vertrag|contract|agb", "vertrag"),
    (r"lebenslauf|cv\b|resume", "lebenslauf"),
    (r"skript|vorlesung|lecture|folien|kapitel", "skript"),
    (r"kontoauszug|depot|trade|journal|mt5|orders?", "trading/finanzen"),
    (r"budget|haushalt|kalorien", "budget/tracking"),
]


def guess_doc_type(filename: str, title: str, table_columns: list[str]) -> str | None:
    hay = " ".join([filename, title] + table_columns).lower()
    for pat, t in DOC_TYPE_RULES:
        if re.search(pat, hay):
            return t
    return None


@dataclass
class IngestResult:
    document_id: str
    status: str
    duplicate: bool
    title: str
    kind: str
    dataset_ids: list[str]
    warnings: list[str]
    supersedes: str | None = None


def _origin(meta: dict) -> dict:
    return {"filename": meta["filename"], "source": meta.get("source"), "received_at": meta["received_at"]}


SEGMENTS = [{"locator": "", "text": "", "heading?": ""}]


class DocumentService:
    def __init__(self, app):
        self.app = app
        self.L = app.layout
        self._catalogs: dict[str, Catalog] = {}
        parsers.WHISPER_MODEL = app.cfg.voice.whisper_model

    # ---------- Empfang ----------
    def receive(self, scope: str, filename: str, data: bytes, source: dict) -> str:
        """Upload vollständig in Quarantäne ablegen. Gibt eine Quarantäne-Referenz zurück."""
        check_scope(scope)
        if len(data) > MAX_BYTES:
            raise ParseError(f"Datei zu groß ({len(data) // 1_048_576} MB)")
        qref = new_id("q")
        source = {**source, **({"aufruf": CALL.get()} if CALL.get() else {})}
        base = self.L.quarantine_dir(scope)
        base.mkdir(parents=True, exist_ok=True)
        safe_write_bytes(base, f"{qref}.bin", data, exclusive=True, mode=0o600)
        safe_write_bytes(base, f"{qref}.json", json.dumps({"filename": safe_filename(filename), "source": source,
                                                           "received_at": iso(), "size": len(data)}).encode(),
                         exclusive=True, mode=0o600)
        return qref

    # ---------- Katalog ----------
    @staticmethod
    def is_log(m: dict) -> bool:
        """Protokoll eines Ablaufs, das STAN selbst abgelegt hat: bleibt auffindbar, drängt sich aber nirgends auf."""
        return all((p.get("source") or {}).get("channel") == "skill" for p in m.get("provenance") or [{}])

    def manifest_path(self, scope: str, document_id: str) -> Path:
        if not DOC_ID.fullmatch(document_id):
            raise ValueError("ungültige document_id")
        return self.L.manifests_dir(scope) / f"{document_id}.yaml"

    def manifest(self, scope: str, document_id: str) -> dict | None:
        return record(self.manifest_path(scope, document_id.upper())) or None if DOC_ID.fullmatch(document_id.upper()) else None

    def list(self, scope: str = "owner", include_superseded: bool = False) -> list[dict]:
        return self._catalog(scope).copies(include_superseded)

    def _catalog(self, scope: str) -> Catalog:
        if scope not in self._catalogs:
            self._catalogs[scope] = Catalog(self.L.manifests_dir(scope))
        return self._catalogs[scope]

    def changed(self, scope: str) -> None:
        """Jemand anders hat an den Karteikarten geschrieben."""
        self._catalog(scope).changed()

    def look(self, scope: str) -> Catalog:
        """Nur zum Nachsehen, ohne Kopien: Einträge hieraus nie verändern."""
        return self._catalog(scope).fresh()

    def find(self, scope: str, reference: str) -> list[dict]:
        """Löst eine Nutzerreferenz (ID, Alias, Titel, Dateiname, Dokumenttyp) auf."""
        ref = reference.strip().lower()
        if re.fullmatch(r"d\d+", ref):
            m = self.manifest(scope, ref.upper())
            return [m] if m else []
        hits = []
        for m in self.list(scope):
            names = [m.get("title", ""), m.get("filename", ""), m.get("doc_type") or ""] + (m.get("aliases") or [])
            score = 0
            for n in names:
                n = n.lower()
                if not n:
                    continue
                if ref == n or norm_name(ref) == norm_name(n):
                    score = max(score, 3)
                elif ref in n or n in ref:
                    score = max(score, 2)
                elif set(re.findall(r"\w{4,}", ref)) & set(re.findall(r"\w{4,}", n)):
                    score = max(score, 1)
            if score:
                hits.append((score, int(m["document_id"][1:]), m))
        hits.sort(key=lambda x: (-x[0], -x[1]))
        return [h[2] for h in hits]

    def _next_doc_id(self, scope: str) -> str:
        key = f"doc_counter:{scope}"
        with self.app.db.tx() as c:
            c.execute("INSERT INTO meta(key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET "
                      "value=CAST(value AS INTEGER)+1", (key,))
            n = int(c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()["value"])
        return f"D{n}"

    def _find_by_hash(self, scope: str, sha: str) -> dict | None:
        hit = self.look(scope).by_hash.get(sha)
        return copy.deepcopy(hit) if hit else None

    def _write_manifest(self, scope: str, m: dict) -> None:
        core = {k: m[k] for k in schemas.bundle()["$defs"]["manifest"]["properties"] if k in m}
        schemas.validate("manifest", core)
        p = self.manifest_path(scope, m["document_id"])
        if undo.STEPS.get() is not None:
            old = self.manifest(scope, m["document_id"])
            undo.note("dokument", id=m["document_id"], vorher=old and {k: old.get(k) for k in undo.CARD}, nachher={k: m.get(k) for k in undo.CARD})
        safe_write_bytes(self.L.root, p.relative_to(self.L.root), dump_yaml(m).encode())
        self._catalog(scope).changed()

    # ---------- Verarbeitung (wird von der Operation document.ingest aufgerufen) ----------
    def process(self, scope: str, qref: str, *, title: str | None = None, aliases: list[str] | None = None, replaces: str | None = None) -> IngestResult:
        """replaces: ältere Fassung, die dieses Dokument ablöst. None = am gleichen Dateinamen erkennen, "" = eigenständig, auch bei gleichem Namen."""
        check_scope(scope)
        qdir = self.L.quarantine_dir(scope)
        meta = json.loads(safe_read_bytes(qdir, f"{qref}.json"))
        data = safe_read_bytes(qdir, f"{qref}.bin", max_bytes=MAX_BYTES)
        source = meta.get("source") or {}
        own = source.get("channel") in OWN_CHANNELS or source.get("kind") == "table_edit"
        res = self._known(scope, data, meta, own, aliases) or self._new(scope, data, meta, own, title, aliases, replaces)
        self._cleanup_quarantine(qdir, qref)
        return res

    def adjust(self, scope: str, m: dict, fields: dict) -> None:
        """Angaben auf der Karteikarte ändern (None = weg), Suche und Tabellen richten sich danach."""
        for k, v in fields.items():
            m[k] = v
            if v is None and k == "hidden":
                m.pop(k)
        self._write_manifest(scope, m)
        gone = bool(m.get("superseded_by"))
        self.app.search(scope).set_document_status(m["document_id"], "superseded" if gone or m.get("hidden") else "active")
        self.app.tables.set_document_status(scope, m["document_id"], "superseded" if gone else "active")

    def _known(self, scope: str, data: bytes, meta: dict, own: bool, aliases: list[str] | None) -> IngestResult | None:
        """Derselbe Inhalt ist schon da: Herkunft dazuschreiben statt noch einmal anlegen."""
        m, note = self._find_by_hash(scope, sha256_bytes(data)), []
        channel = (meta.get("source") or {}).get("channel")
        if not m or own and safe_filename(m["filename"]) != meta["filename"] or m.get("superseded_by") and (own or channel in OWNER_CHANNELS):
            return None  # zurück zum alten Stand (oder derselbe Inhalt unter anderem Namen) ist eine neue Fassung, sonst bliebe die überholte gültig
        if m.get("superseded_by"):
            now = m
            while now.get("superseded_by") and (nxt := self.manifest(scope, now["superseded_by"])):
                now = nxt
            note = [f"Das ist eine ältere Fassung, aktuell ist {now['document_id']}"]
        if self.unread(m):  # damals nicht lesbar (z. B. ohne OCR): jetzt noch einmal versuchen
            m = self.reparse(scope, m["document_id"])
        if m.pop("hidden", None) and not m.get("superseded_by"):  # entfernt und neu geschickt: auch in der Suche wieder da
            self.app.search(scope).set_document_status(m["document_id"], "active")
        m.setdefault("provenance", []).append(_origin(meta))
        if aliases:
            m["aliases"] = sorted({*(m.get("aliases") or []), *aliases})
        self._write_manifest(scope, m)
        return IngestResult(m["document_id"], m["status"], True, m["title"], m["source_kind"], m.get("dataset_ids", []), note, m.get("supersedes"))

    def _new(self, scope: str, data: bytes, meta: dict, own: bool, title: str | None, aliases: list[str] | None, replaces: str | None) -> IngestResult:
        filename = meta["filename"]
        kind = sniff_kind(data, filename)
        if kind not in ALLOWED_KINDS:
            raise ParseError(f"Dateityp {kind} nicht unterstützt")
        m = self._archive(scope, data, meta, kind, title, aliases)
        doc_id = m["document_id"]
        try:
            parsed = parse(data, filename, kind)
        except ParseError as exc:
            m["status"] = "needs_review"
            m["warnings"].append(str(exc))
            self._write_manifest(scope, m)
            return IngestResult(doc_id, "needs_review", False, m["title"], kind, [], m["warnings"])
        self._contents(scope, m, parsed, None if title else title_from(filename, parsed.title_hint))
        self._replace(scope, m, replaces, own)
        m = self._index(scope, m)
        if parsed.segments and kind != "csv" and not own:  # Wissen daraus gewinnt das Modell im Hintergrund
            self.app.ledger.add("compile_document", {"document_id": doc_id}, scope=scope, priority=7, dedupe_key=f"compile:{scope}:{doc_id}:{PIPELINE_VERSION}")
        return IngestResult(doc_id, m["status"], False, m["title"], kind, m["dataset_ids"], m["warnings"], m.get("supersedes"))

    def _archive(self, scope: str, data: bytes, meta: dict, kind: str, title: str | None, aliases: list[str] | None) -> dict:
        """Das Original kommt Byte für Byte ins Archiv, mit einer Karteikarte (Manifest) dazu."""
        sha, filename, base = sha256_bytes(data), meta["filename"], self.L.scope_root(scope)
        rel = Path("documents") / "originals" / scope / sha / filename
        if not (base / rel).exists():
            safe_write_bytes(base, rel, data, exclusive=True, mode=0o440)
        m = {
            "schema_version": 1, "document_id": self._next_doc_id(scope), "scope": scope, "original_sha256": sha,
            "original_path": str(rel), "source_kind": kind, "received_at": meta["received_at"],
            "parser_name": None, "parser_version": None, "pipeline_version": PIPELINE_VERSION,
            "status": "archived", "knowledge_ids": [], "filename": filename, "size_bytes": len(data),
            "title": title or Path(filename).stem, "aliases": aliases or [], "doc_type": None, "provenance": [_origin(meta)],
            "dataset_ids": [], "segment_count": 0, "warnings": [], "supersedes": None, "superseded_by": None,
        }
        self._write_manifest(scope, m)
        return m

    def _contents(self, scope: str, m: dict, parsed, title: str | None) -> None:
        """Gelesenen Text ablegen (noch kein kuratiertes Gedächtnis) und Tabellen als Datensätze übernehmen."""
        base, rel = self.L.scope_root(scope), Path("documents") / "derived" / m["document_id"]
        safe_write_bytes(base, rel / "segments.json", json.dumps([{"locator": s.locator, "heading": s.heading, "text": s.text} for s in parsed.segments], ensure_ascii=False).encode())
        safe_write_bytes(base, rel / "text.md", "\n\n".join(f"<!-- {s.locator} -->\n{s.text}" for s in parsed.segments).encode())
        tables = [t for t in parsed.tables if t.rows]
        m["dataset_ids"] += [self.app.tables.import_table(scope, m["document_id"], t).dataset_id for t in tables]
        m.update(parser_name=parsed.parser_name, parser_version=str(parsed.parser_version), title=title or m["title"], segment_count=len(parsed.segments), warnings=m["warnings"] + parsed.warnings,
                 status="needs_review" if parsed.needs_review and not parsed.segments and not m["dataset_ids"] else "parsed")
        m["doc_type"] = guess_doc_type(m["filename"], m["title"], [str(c) for t in tables for c in t.columns])

    def _replace(self, scope: str, m: dict, replaces: str | None, own: bool) -> None:
        """Gleiche Datei (normalisierter Name): Die neue Fassung löst die alte im Katalog ab."""
        doc_id = m["document_id"]
        prev = self._previous_version(scope, m["filename"], doc_id, m["source_kind"], m["dataset_ids"]) if replaces is None else self.manifest(scope, replaces) if replaces else None
        if replaces is None and not own and (why := self._someone_else(scope, m, prev)):  # „Lebenslauf.pdf“ von jemand anderem ist keine neue Fassung des eigenen
            prev = None
            m["warnings"].append(why)
        if prev:
            m["supersedes"], prev["superseded_by"] = prev["document_id"], doc_id
            self._write_manifest(scope, prev)
            self.app.tables.set_document_status(scope, prev["document_id"], "superseded")
            m["aliases"] = sorted({*m["aliases"], *(prev.get("aliases") or [])})
        self._write_manifest(scope, m)
        if prev:
            from ..services.radar import record_document_change
            record_document_change(self.app, scope, prev, m, ordered=own)
            self.app.learning.mark_stale(scope, prev["document_id"], doc_id)

    def _someone_else(self, scope: str, m: dict, prev: dict | None) -> str:
        """Gehört das nach dem Namen oben im Text jemand anderem? Dann steht hier, was zu tun ist."""
        people = self.app.people
        try:
            head = "\n".join(s["text"] for s in self.segments(scope, m["document_id"])[:4])
            if other := people.belongs_to(head, scope) if re.search(PERSONAL, m["filename"], re.I) else None:
                who = "dir" if other == "owner" else people.name(other)
                return f"Oben steht der Name von {who}. Gehört es {who}, sag es mir, dann ordne ich es dort zu" if scope == "owner" else "Oben steht der Name einer anderen Person"
            if prev and head.strip() and people.is_in(scope, "\n".join(s["text"] for s in self.segments(scope, prev["document_id"])[:4])) and not people.is_in(scope, head):
                return f"Gleicher Dateiname wie {prev['document_id']}, aber ein anderer Name im Text. Ich behandle es als eigenes Dokument, {prev['document_id']} gilt weiter"
        except Exception as exc:
            log.info("Namen nicht verglichen: %s", exc)
        return ""

    def _index(self, scope: str, m: dict) -> dict:
        """In die Suche aufnehmen (über die Outbox: Ein Fehler dort zerstört nichts). Zu jeder Tabelle kommt ein Wissenseintrag, ohne Modell."""
        doc_id = m["document_id"]
        self.app.outbox.enqueue("index_document", scope, doc_id, 1)
        self.app.outbox.process()
        m = self.manifest(scope, doc_id) or m
        m["search_indexed"] = True
        if m["dataset_ids"] and m["status"] == "parsed":
            m["knowledge_ids"] = list(dict.fromkeys([*m["knowledge_ids"], *(k for d in m["dataset_ids"] if (k := self._table_knowledge(scope, m, d)))]))
            if m["knowledge_ids"]:
                m["status"] = "ready"
            self.app.outbox.process()
        self._write_manifest(scope, m)
        return m

    @staticmethod
    def unread(m: dict) -> bool:
        return not m.get("segment_count") and not m.get("dataset_ids") and m.get("source_kind") in ("pdf", "image", "audio", "docx")

    def original(self, scope: str, document_id: str) -> tuple[str, bytes]:
        """Dateiname und Originalbytes (zum Verschicken oder Anhängen)."""
        m = self.manifest(scope, document_id)
        if not m:
            raise ParseError(f"Dokument {document_id} gibt es nicht")
        return m["filename"], safe_read_bytes(self.L.scope_root(scope), Path(m["original_path"]), max_bytes=MAX_BYTES)

    def reparse(self, scope: str, document_id: str) -> dict:
        """Text neu gewinnen, wenn beim ersten Mal nichts lesbar war. Original und Kennung bleiben."""
        m = self.manifest(scope, document_id)
        name, data = self.original(scope, document_id)
        try:
            parsed = parse(data, name, m["source_kind"])
        except ParseError:
            return m
        if not parsed.segments:
            if m.get("status") in UNREADABLE and not parsed.needs_review:
                m.update(status="parsed", warnings=parsed.warnings)
                self._write_manifest(scope, m)
            return m
        seen = [s for s in self.segments(scope, document_id) if s["locator"] == PICTURE]
        self._store_text(scope, m, [{"locator": s.locator, "heading": s.heading, "text": s.text} for s in parsed.segments] + seen,
                         warnings=parsed.warnings, parser_name=parsed.parser_name, parser_version=str(parsed.parser_version))
        self.app.ledger.add("compile_document", {"document_id": document_id}, scope=scope, priority=7,
                            dedupe_key=f"compile:{scope}:{document_id}:{PIPELINE_VERSION}:neu")
        return m

    def _store_text(self, scope: str, m: dict, segments: list[dict], **more) -> None:
        did, base = m["document_id"], self.L.scope_root(scope)
        rel = Path("documents") / "derived" / did
        safe_write_bytes(base, rel / "segments.json", json.dumps(segments, ensure_ascii=False).encode())
        safe_write_bytes(base, rel / "text.md", "\n\n".join(f"<!-- {s['locator']} -->\n{s['text']}" for s in segments).encode())
        m.update(segment_count=len(segments), **({"status": "parsed"} if m.get("status") != "ready" else {}), **more)
        self._write_manifest(scope, m)
        self.app.outbox.enqueue("index_document", scope, did, time.time_ns() // 1000)  # je Stand einmal
        self.app.outbox.process()

    def describe(self, scope: str, document_id: str, text: str, question: str = "") -> None:
        """Was auf dem Bild zu sehen ist, gehört zum Bild: Dort wird es gelesen und gefunden, und das Bild gilt als verarbeitet.
        question: Die Antwort auf eine Frage kommt zur allgemeinen Beschreibung dazu."""
        m = self.manifest(scope, document_id)
        if m and text.strip():
            old = self.segments(scope, document_id)
            before = "\n\n".join(s["text"] for s in old if s["locator"] == PICTURE) if question else ""
            text = f"{before}\n\nAuf die Frage „{question[:300]}“: {text.strip()}"[-6000:].strip() if before else text.strip()
            self._store_text(scope, m, [{"locator": PICTURE, "heading": "Bildbeschreibung", "text": text}, *(s for s in old if s["locator"] != PICTURE)])

    def adopt_descriptions(self, scope: str = "owner") -> list[str]:
        """Früher lag die Beschreibung als eigenes Dokument neben dem Bild. Sie kommt zum Bild, das alte Dokument gilt als dadurch ersetzt."""
        out = []
        for m in self.list(scope):
            of = next((x for p in m.get("provenance") or [] if (x := (p.get("source") or {}).get("derived_from"))), None)
            pic = self.manifest(scope, of) if of and m.get("filename", "").endswith("-beschreibung.md") else None
            if not pic or pic.get("source_kind") != "image" or pic.get("hidden"):
                continue
            text = "\n\n".join(s["text"] for s in self.segments(scope, m["document_id"]))
            self.describe(scope, of, re.sub(r"^# ?Bildbeschreibung zu [^\n]*\n+", "", text) or text)
            m["superseded_by"] = of
            self._write_manifest(scope, m)
            self.app.search(scope).set_document_status(m["document_id"], "superseded")
            out.append(m["document_id"])
        return out

    def reparse_unread(self, scope: str = "owner") -> list[str]:
        out = []
        for m in self.list(scope):
            if self.unread(m) and m.get("status") in UNREADABLE:
                try:
                    if self.reparse(scope, m["document_id"]).get("segment_count"):
                        out.append(m["document_id"])
                except Exception:
                    continue
        return out

    def _table_knowledge(self, scope: str, m: dict, ds_id: str) -> str | None:
        ds = self.app.tables.get(scope, ds_id)
        if not ds:
            return None
        try:
            sample = self.app.tables.sample(scope, ds, 5)
        except Exception:
            sample = []
        numeric = [c for c in ds.columns if c["type"] in ("INTEGER", "REAL")]
        stats = []
        for c in numeric[:12]:
            try:
                r = self.app.tables.query(scope, [ds_id], f'SELECT MIN("{c["sql"]}") mn, MAX("{c["sql"]}") mx, '
                                                          f'COUNT("{c["sql"]}") n FROM "{ds.sql_table}"')["rows"][0]
                stats.append(f"- {c['label']}: {r['n']} Werte, min {r['mn']}, max {r['mx']}")
            except Exception:
                continue
        kid = f"know_{scope}_{m['document_id'].lower()}_{ds_id.lower()}"
        meta = {
            "knowledge_id": kid, "title": f"{m['title']} – Tabelle {ds.name} ({ds_id})",
            "domain": m.get("doc_type") or "tabelle", "pipeline_version": PIPELINE_VERSION,
            "extraction_model_digest": "non_llm", "claims_status": "extracted", "relations": [],
            "source_refs": [{"source_type": "document", "source_id": m["document_id"], "locator": ds.origin}],
            "source_anchors": [{"document_id": m["document_id"], "locator": ds.origin}],
            "dataset_id": ds_id,
        }
        sections = {
            "Definitionen": "\n".join(f"- `{c['sql']}` = „{c['label']}“ ({c['type']})" for c in ds.columns),
            "Rechenlogik, Parameter und Einheiten":
                f"Werte liegen als SQL-Tabelle `{ds.sql_table}` vor (Datensatz {ds_id}, {ds.row_count} Zeilen). "
                f"Berechnungen per SQL/Python, nicht per Sprachmodell. Spalte `_row` = Excel-Zeilennummer.\n"
                + "\n".join(stats),
            "Unsicherheiten, Widersprüche und konkrete Belege":
                (f"{ds.formulas} Formelzellen: Werte stammen aus dem Excel-Cache. " if ds.formulas else "")
                + "Beispielzeilen: " + json.dumps(sample, ensure_ascii=False, default=str)[:1500],
        }
        r = self.app.executor.run("knowledge.publish", {"meta": meta, "sections": sections}, scope=scope, role="system")
        return kid if r.ok else None

    def _previous_version(self, scope: str, filename: str, doc_id: str, kind: str, datasets: list[str] = ()) -> dict | None:
        nn = norm_name(filename)
        if len(nn) < 4:
            return None
        cands = [x for x in self.list(scope) if x["document_id"] != doc_id and x.get("source_kind") == kind
                 and norm_name(x.get("filename", "")) == nn and self._same_thing(scope, x, doc_id, filename, datasets)]
        return max(cands, key=lambda x: int(x["document_id"][1:])) if cands else None

    def _same_thing(self, scope: str, old: dict, doc_id: str, filename: str, datasets: list[str]) -> bool:
        """Neue Fassung oder etwas anderes mit gleichem Namen? „Rechnung.pdf“ von zwei Firmen und Kontoauszüge zweier Monate heißen fast gleich,
        eine verdeckte die andere. Im Zweifel nebeneinander stehen lassen: Doppelt ist harmlos, verschwunden nicht."""
        dated = Path(old.get("filename", "")).stem.lower() != Path(filename).stem.lower()

        def words(d: str) -> tuple[set, set]:
            t = {w.strip(".,:/-") for w in re.findall(r"[\w.,:/-]+", "\n".join(s["text"] for s in self.segments(scope, d)).lower())}
            return {w for w in t if len(w) > 2 and not re.search(r"\d", w)}, {w for w in t if re.search(r"\d", w)}  # „120,50“ und „01.02.2026“ am Stück

        def share(a: set, b: set) -> float:  # wie viel vom Alten im Neuen wieder vorkommt
            return len(a & b) / len(a) if a else 1.0
        (w1, n1), (w2, n2) = words(old["document_id"]), words(doc_id)
        if old.get("dataset_ids") and datasets:
            t1, t2 = ([self.app.tables.get(scope, d) for d in ids] for ids in (old["dataset_ids"], datasets))
            cols = [{str(c["label"]).lower() for t in ts if t for c in t.columns} for ts in (t1, t2)]
            if share(*cols) < 0.6:
                return False
            if not dated:
                return True
            rows = []
            for ts in (t1, t2):
                got = set()
                for t in ts:
                    if t:
                        got |= {tuple(str(v) for k, v in r.items() if k != "_row") for r in
                                self.app.tables.query(scope, [t.dataset_id], f'SELECT * FROM "{t.sql_table}" LIMIT 500')["rows"]}
                rows.append(got)
            return share(*rows) >= 0.5  # fortgeschriebene Liste, kein neuer Monat
        if not w1 or not w2:
            return False
        return share(w1, w2) >= (0.8 if dated else 0.5) and (len(n1) < 5 or share(n1, n2) >= (0.8 if dated else 0.5))

    @staticmethod
    def _cleanup_quarantine(qdir: Path, qref: str) -> None:
        # Quarantänekopie ist nach byteidentischer Archivierung redundant (keine Nutzerquelle)
        for ext in (".bin", ".json"):
            try:
                changing(qdir / f"{qref}{ext}")
                (qdir / f"{qref}{ext}").unlink()
            except FileNotFoundError:
                pass

    # ---------- Lesen ----------
    def source_look(self, scope: str, document_id: str) -> str:
        try:
            return safe_read_bytes(self.L.scope_root(scope), Path("documents") / "derived" / document_id / "look.css").decode()
        except FileNotFoundError:
            return ""

    def keep_source(self, scope: str, document_id: str, text: str, look: str = "") -> None:
        """Ursprungstext eines selbst erstellten Dokuments: Aus PDF oder Word ließe er sich nicht verlustfrei zurückholen."""
        safe_write_bytes(self.L.scope_root(scope), Path("documents") / "derived" / document_id / "source.md", text.encode())
        if look.strip():
            safe_write_bytes(self.L.scope_root(scope), Path("documents") / "derived" / document_id / "look.css", look.encode())

    def source(self, scope: str, document_id: str) -> str:
        try:
            return safe_read_bytes(self.L.scope_root(scope), Path("documents") / "derived" / document_id / "source.md").decode()
        except FileNotFoundError:
            name, data = self.original(scope, document_id)
            if name.lower().endswith((".md", ".txt", ".csv")):
                return data.decode("utf-8", "replace")
            return "\n\n".join(s["text"] for s in self.segments(scope, document_id))

    def has_source(self, scope: str, document_id: str) -> bool:
        """Liegt der Text vor, aus dem STAN diese Datei gebaut hat?"""
        return (self.L.scope_root(scope) / "documents" / "derived" / document_id / "source.md").exists()

    def table_text(self, scope: str, m: dict) -> str:
        """Tabellen zum Lesen: CSV wie in der Datei, Excel als Zeilen mit | … |. Bei sehr langen steht dabei, wie viel fehlt."""
        if str(m.get("filename", "")).lower().endswith((".csv", ".tsv")):
            return decode(self.original(scope, m["document_id"])[1])[0]
        out = []
        for ds_id in m.get("dataset_ids") or []:
            if not (ds := self.app.tables.get(scope, ds_id)):
                continue
            rows = self.app.tables.sample(scope, ds, 200)
            cells = [[c["label"] for c in ds.columns], ["---"] * len(ds.columns), *([("" if v is None else str(v)).replace("\n", " ") for v in r.values()] for r in rows)]
            out.append(ds.describe() + "\n" + "\n".join("| " + " | ".join(r) + " |" for r in cells)
                       + (f"\n… und {ds.row_count - len(rows)} weitere Zeilen (table_query)" if ds.row_count > len(rows) else ""))
        return "\n\n".join(out)

    def segments(self, scope: str, document_id: str) -> list[dict]:
        base, rel = self.L.scope_root(scope), Path("documents") / "derived" / document_id.upper() / "segments.json"
        try:
            safe_read_bytes(base, rel)  # keine Verknüpfungen
        except FileNotFoundError:
            return []
        return read_json(base / rel, [], SEGMENTS)

    def read_locator(self, scope: str, document_id: str, locator: str | None = None, max_chars: int = 6000,
                     offset: int = 0) -> dict:
        """Quelleninspektor: Originalstelle (Seite/Abschnitt/Zeit) aus dem abgeleiteten Text."""
        segs = self.segments(scope, document_id)
        if locator:
            hits = [s for s in segs if s["locator"] == locator] or \
                   [s for s in segs if s["locator"].startswith(locator) or locator in s["locator"]]
        else:
            hits = segs
        text, used, cut = "", [], False
        if offset:  # Fortsetzung eines langen Dokuments
            whole = "".join(f"[{s['locator']}]\n{s['text']}\n\n" for s in hits)
            text, hits = whole[offset:offset + max_chars], []
            cut = offset + max_chars < len(whole)
        for s in hits:
            chunk = f"[{s['locator']}]\n{s['text']}\n\n"
            if len(text) + len(chunk) > max_chars:
                rest = max_chars - len(text)
                if rest > 400 or not text:  # langer Abschnitt: Anfang zeigen statt gar nichts
                    text += chunk[:max(rest, 200)] + "…"
                    used.append(s["locator"])
                    cut = True
                break
            text += chunk
            used.append(s["locator"])
        m = self.manifest(scope, document_id) or {}
        return {"document_id": document_id.upper(), "title": m.get("title"), "locators": used, "text": text,
                "available_locators": [s["locator"] for s in segs],
                "original_path": m.get("original_path"), "truncated": cut or len(used) < len(hits)}

    def catalog_line(self, m: dict) -> str:
        bits = [f"[{m['document_id']}] {m.get('title')}", f"({m.get('source_kind')}"]
        if m.get("doc_type"):
            bits[-1] += f", {m['doc_type']}"
        bits[-1] += f", {m.get('received_at', '')[:10]})"
        if m.get("aliases"):
            bits.append("alias: " + ", ".join(m["aliases"]))
        if m.get("dataset_ids"):
            bits.append("Tabellen: " + compact_ids(m["dataset_ids"]))
        if m.get("supersedes"):
            bits.append(f"ersetzt {m['supersedes']}")
        if m.get("hidden"):
            bits.append("(entfernt)")
        if m.get("status") in UNREADABLE:
            bits.append("(nicht lesbar)")
        return " ".join(bits)
