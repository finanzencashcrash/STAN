"""Dokumentenänderungs- und Auswirkungsradar (E12) + Konfliktgedächtnis (E03).

Neue Version eines Dokuments => deterministischer Zahlen-/Datumsdiff, abhängige Knowledge-Items
werden als stale markiert, ein Eintrag landet in der Review-Inbox (eine Inbox statt vieler Meldungen).
Unabhängige Artefakte bleiben unverändert.
"""

from __future__ import annotations

import re

from ..paths import safe_write_bytes
from ..util import dump_yaml, iso, read_yaml

NUM_RE = re.compile(r"(?<![\w.,])-?\d+(?:[.,]\d+)*(?![\w])")
DATE_RE = re.compile(r"\b\d{1,2}\.\d{1,2}\.\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b")


def _tokens(app, scope, doc_id) -> tuple[set, set, str]:
    text = "\n".join(s["text"] for s in app.documents.segments(scope, doc_id))
    m = app.documents.manifest(scope, doc_id) or {}
    for ds_id in m.get("dataset_ids") or []:
        ds = app.tables.get(scope, ds_id)
        if ds:
            try:
                rows = app.tables.query(scope, [ds_id], f'SELECT * FROM "{ds.sql_table}" LIMIT 200')["rows"]
                text += "\n" + "\n".join(" ".join(str(v) for v in r.values()) for r in rows)
            except Exception:
                pass
    return set(DATE_RE.findall(text)), set(NUM_RE.findall(text)) - set(DATE_RE.findall(text)), text


def review_inbox_path(app):
    return app.layout.root / "staging" / "review_inbox.yaml"


def add_review(app, item: dict) -> None:
    p = review_inbox_path(app)
    data = {"items": [], **read_yaml(p, {}, {"items": [{"created_at": ""}]})}
    key = item.get("key")
    if key and any(x.get("key") == key for x in data["items"]):
        return
    data["items"].append({**item, "created_at": iso(), "status": "open"})
    safe_write_bytes(app.layout.root, p.relative_to(app.layout.root), dump_yaml(data).encode())


def record_document_change(app, scope: str, old: dict, new: dict, ordered: bool = False) -> dict:
    """ordered: STAN hat das Dokument gerade im Auftrag geändert. Dann gibt es nichts nachzusehen."""
    od, on, _ = _tokens(app, scope, old["document_id"])
    nd, nn, _ = _tokens(app, scope, new["document_id"])
    dependents = app.memory.knowledge_dependents(scope, old["document_id"])
    for meta in dependents:
        with app.db.tx() as c:
            c.execute("INSERT INTO projection_state(projection, scope, ref_id, revision, state, updated_at) "
                      "VALUES ('knowledge_source', ?, ?, ?, 'stale', ?) ON CONFLICT(projection, scope, ref_id) DO UPDATE "
                      "SET state='stale', updated_at=excluded.updated_at",
                      (scope, meta["knowledge_id"], meta.get("revision", 1), iso()))
    try:
        app.search(scope).set_document_status(old["document_id"], "superseded")
    except Exception:
        pass
    report = {
        "key": f"docchange:{old['document_id']}->{new['document_id']}",
        "type": "document_changed", "scope": scope,
        "old": old["document_id"], "new": new["document_id"], "title": new.get("title"),
        "dates_removed": sorted(od - nd)[:30], "dates_added": sorted(nd - od)[:30],
        "numbers_removed": sorted(on - nn)[:50], "numbers_added": sorted(nn - on)[:50],
        "stale_knowledge": [m["knowledge_id"] for m in dependents],
        "note": "Semantische Unterschiede sind nur Vorschläge; abhängiges Wissen nach Prüfung neu ableiten.",
    }
    if not ordered:
        add_review(app, report)
    return report


def stale_knowledge(app, scope: str = "owner") -> list[str]:
    return [r["ref_id"] for r in app.db.query(
        "SELECT ref_id FROM projection_state WHERE projection='knowledge_source' AND scope=? AND state='stale'", (scope,))]
