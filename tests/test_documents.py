"""T03, T09, T10, T11, T12, T13, T19, T24, T25 + Manifest-/Knowledgeverträge."""

import io
import zipfile

import pytest
from conftest import BUDGET, NOTEN, ingest, make_docx, make_pdf, make_xlsx

from stan import schemas
from stan.paths import safe_read_bytes
from stan.util import sha256_bytes


# ---------- T09: PDF/Office mit Zahl/Tabelle -> korrekte Extraktion + Quellenanker ----------
def test_t09_pdf_page_anchors(app):
    pdf = make_pdf(["Kapitel 1\nEinleitung ohne Zahlen.", "Kapitel 2\nDie Bearbeitungsgebuehr betraegt 49,90 EUR."])
    d = ingest(app, "Gebuehren.pdf", pdf)
    segs = app.documents.segments("owner", d["document_id"])
    assert [s["locator"] for s in segs] == ["page:1", "page:2"]
    hits = app.search().search("49,90")
    assert hits and hits[0].locator == "page:2" and hits[0].document_id == d["document_id"]


def test_t09_docx_sections(app):
    d = ingest(app, "Skript.docx", make_docx([("Heading1", "Projektmanagement"), ("", "Ein Projekt ist einmalig."),
                                              ("Heading2", "Risiken"), ("", "Risikopuffer 15 Prozent.")]))
    segs = app.documents.segments("owner", d["document_id"])
    assert any(s["locator"].startswith("section:Risiken") and "15 Prozent" in s["text"] for s in segs)


def test_t09_xlsx_becomes_sql_table_with_row_anchor(app):
    d = ingest(app, "Notenuebersicht.xlsx", make_xlsx(NOTEN))
    assert d["dataset_ids"] == ["T1"]
    ds = app.tables.get("owner", "T1")
    assert [c["sql"] for c in ds.columns] == ["modul", "note", "ects"]
    assert ds.origin == "sheet:Noten!A3:C6"
    rows = app.tables.query("owner", ["T1"], f'SELECT _row, note FROM "{ds.sql_table}" WHERE modul=\'Leadership\'')["rows"]
    assert rows == [{"_row": 6, "note": 1.3}]
    avg = app.tables.query("owner", ["T1"], f'SELECT ROUND(SUM(note*ects)/SUM(ects), 2) s FROM "{ds.sql_table}"')
    assert avg["rows"][0]["s"] == 1.79
    m = app.documents.manifest("owner", d["document_id"])
    assert m["doc_type"] == "notenübersicht" and m["status"] == "ready" and m["knowledge_ids"]


def test_t09_csv_german_numbers(app):
    csv = "Datum;Betrag;Zweck\n01.01.2026;1.234,56;Miete\n02.01.2026;12,50;Essen\n".encode("cp1252")
    d = ingest(app, "konto.csv", csv)
    ds = app.tables.get("owner", d["dataset_ids"][0])
    r = app.tables.query("owner", [ds.dataset_id], f'SELECT SUM(betrag) s FROM "{ds.sql_table}"')
    assert abs(r["rows"][0]["s"] - 1247.06) < 1e-9


# ---------- T10: Scan ohne Textlayer -> Review statt falscher Sicherheit ----------
def test_t10_scan_without_text_needs_review(app):
    import pymupdf
    doc = pymupdf.open()
    doc.new_page()
    d = ingest(app, "scan.pdf", doc.tobytes())
    m = app.documents.manifest("owner", d["document_id"])
    assert m["status"] in ("needs_review", "parsed") and m["segment_count"] == 0
    assert any("Textlayer" in w or "OCR" in w for w in m["warnings"])


# ---------- T11: kaputter/großer/traversierender/halbfertiger Input ----------
def test_t11_broken_inputs_are_rejected_safely(app):
    d = ingest(app, "kaputt.pdf", b"%PDF-1.4 kaputt")
    assert app.documents.manifest("owner", d["document_id"])["status"] == "needs_review"
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("word/document.xml", "<x/>")
        z.writestr("../../evil.txt", "boom")
    d2 = ingest(app, "evil.docx", b.getvalue())
    assert app.documents.manifest("owner", d2["document_id"])["status"] == "needs_review"
    q = app.documents.receive("owner", "alt.xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100, {})
    r = app.executor.run("document.ingest", {"quarantine_ref": q}, role="runtime")
    assert r.status == "failed" and "nicht unterstützt" in r.message
    from stan.documents import pipeline
    old = pipeline.MAX_BYTES
    pipeline.MAX_BYTES = 10
    try:
        with pytest.raises(Exception):
            app.documents.receive("owner", "gross.txt", b"x" * 100, {})
    finally:
        pipeline.MAX_BYTES = old


def test_t11_filename_is_sanitized(app):
    d = ingest(app, "../../etc/passwd.txt", b"hallo welt")
    m = app.documents.manifest("owner", d["document_id"])
    assert ".." not in m["original_path"] and m["filename"] == "passwd.txt"


def test_t11_halfwritten_inbox_file_waits(app):
    from stan.services.worker import Worker
    w = Worker(app)
    (app.layout.inbox / "upload.pdf.part").write_bytes(b"%PDF")
    p = app.layout.inbox / "notiz.txt"
    p.write_text("Erste Fassung")
    w.scan_inbox()                     # erster Blick: noch nicht stabil
    assert app.documents.list() == []
    w.scan_inbox()                     # unverändert => verarbeiten
    docs = app.documents.list()
    assert len(docs) == 1 and docs[0]["filename"] == "notiz.txt"
    w.scan_inbox()
    assert len(app.documents.list()) == 1  # kein Doppelimport


# ---------- T12: gleicher Import, Versionswechsel ----------
def test_t12_duplicate_and_new_version(app):
    data = make_xlsx(NOTEN)  # einmal erzeugen: openpyxl schreibt einen Zeitstempel in die Datei
    a = ingest(app, "Noten.xlsx", data)
    b = ingest(app, "Noten.xlsx", data)
    assert b["duplicate"] and b["document_id"] == a["document_id"]
    m = app.documents.manifest("owner", a["document_id"])
    assert len(m["provenance"]) == 2
    noten2 = {"Noten": NOTEN["Noten"] + [["Statistik II", 2.0, 6]]}
    c = ingest(app, "Noten (1).xlsx", make_xlsx(noten2))
    assert c["supersedes"] == a["document_id"]
    assert [x["document_id"] for x in app.documents.list()] == [c["document_id"]]
    assert app.documents.manifest("owner", a["document_id"])["superseded_by"] == c["document_id"]
    assert [d.dataset_id for d in app.tables.list("owner")] == c["dataset_ids"]


# ---------- T13: Original unverändert, Zahl auffindbar ----------
def test_t13_original_bytes_preserved(app):
    data = make_pdf(["Vertrag\nKuendigungsfrist 3 Monate zum Quartalsende."])
    d = ingest(app, "Vertrag.pdf", data)
    m = app.documents.manifest("owner", d["document_id"])
    stored = safe_read_bytes(app.layout.root, m["original_path"])
    assert stored == data and sha256_bytes(stored) == m["original_sha256"]
    assert m["original_path"].endswith("Vertrag.pdf")
    src = app.documents.read_locator("owner", d["document_id"], "page:1")
    assert "3 Monate" in src["text"]
    schemas.validate("manifest", {k: m[k] for k in schemas.bundle()["$defs"]["manifest"]["properties"] if k in m})


# ---------- T03: Shared-Scope sieht keine Ownerdaten ----------
def test_t03_shared_scope_isolation(app):
    ingest(app, "Gehalt.txt", b"Mein Gehalt betraegt 4321 EUR.")
    assert app.search("person_anna").search("Gehalt 4321") == []
    assert app.documents.list("person_anna") == []
    assert app.tables.list("person_anna") == []
    d = ingest(app, "anna.txt", b"Annas Liste: Brot, Milch.", scope="person_anna", role="shared")
    assert app.search("owner").search("Annas Liste Milch") == []
    assert app.search("person_anna").search("Milch")[0].document_id == d["document_id"]
    m = app.documents.manifest("person_anna", d["document_id"])
    assert (app.layout.root / "shared" / "person_anna" / m["original_path"]).exists()
    # Shared-Rolle darf nicht in den Owner-Scope schreiben
    r = app.executor.run("event.append", {"date": "2026-01-01", "type": "x", "domain": "y", "description": "z"},
                         scope="owner", role="shared")
    assert r.status == "blocked"


# ---------- T19: Tabellenbearbeitung ----------
def test_t19_table_edit_snapshot_delta_new_version(app):
    d = ingest(app, "Noten.xlsx", make_xlsx(NOTEN))
    m = app.documents.manifest("owner", d["document_id"])
    orig = safe_read_bytes(app.layout.root, m["original_path"])
    args = {"document_id": d["document_id"], "sheet": "Noten", "edits": [{"cell": "B5", "value": 2.0}], "note": "Korrektur"}
    r = app.executor.run("table.edit", args, role="runtime")
    assert r.status == "approval_required"
    assert "B5: 2.3 -> 2.0" in r.approval.preview
    # auch Owner braucht für persönliche Tabellen eine explizite Delta-Bestätigung
    assert app.executor.run("table.edit", args, role="owner").status == "approval_required"
    app.approvals.decide(r.approval.approval_id, approve=True, actor_id="o", channel="web_session")
    r2 = app.executor.run("table.edit", args, role="runtime", approval_id=r.approval.approval_id)
    assert r2.ok, r2.message
    new_id = r2.data["new_document_id"]
    assert safe_read_bytes(app.layout.root, m["original_path"]) == orig
    assert (app.layout.root / r2.data["snapshot"]).read_bytes() == orig
    ds = app.tables.get("owner", r2.data["dataset_ids"][0])
    note = app.tables.query("owner", [ds.dataset_id], f'SELECT note FROM "{ds.sql_table}" WHERE modul=\'Mikroökonomie\'')
    assert note["rows"][0]["note"] == 2.0
    assert app.documents.manifest("owner", new_id)["supersedes"] == d["document_id"]


# ---------- T25: Quellenupdate -> abhängige Ableitungen stale ----------
def test_t25_change_radar_marks_only_dependents(app):
    from stan.services.radar import stale_knowledge
    a = ingest(app, "Noten.xlsx", make_xlsx(NOTEN))
    b = ingest(app, "Haushalt.xlsx", make_xlsx(BUDGET))
    ka = app.documents.manifest("owner", a["document_id"])["knowledge_ids"]
    kb = app.documents.manifest("owner", b["document_id"])["knowledge_ids"]
    noten2 = {"Noten": [r if r[:1] != ["Mikroökonomie"] else ["Mikroökonomie", 1.0, 6] for r in NOTEN["Noten"]]}
    ingest(app, "Noten (2).xlsx", make_xlsx(noten2))
    stale = stale_knowledge(app)
    assert set(ka) <= set(stale) and not set(kb) & set(stale)
    from stan.util import read_yaml
    inbox = read_yaml(app.layout.root / "staging" / "review_inbox.yaml")
    item = inbox["items"][-1]
    assert "2.3" in item["numbers_removed"] and "1.0" in item["numbers_added"]


# ---------- T24: Inbox-Client kann nicht außerhalb schreiben ----------
def test_t24_inbox_symlink_ignored(app, tmp_path):
    import os
    from stan.services.worker import Worker
    secret = tmp_path / "geheim.txt"
    secret.write_text("x")
    os.symlink(secret, app.layout.inbox / "link.txt")
    w = Worker(app)
    w.scan_inbox()
    w.scan_inbox()
    assert app.documents.list() == []


# ---------- Knowledge-Vertrag ----------
def test_table_knowledge_frontmatter_valid(app):
    d = ingest(app, "Noten.xlsx", make_xlsx(NOTEN))
    kid = app.documents.manifest("owner", d["document_id"])["knowledge_ids"][0]
    meta, body = app.memory.knowledge("owner", kid)
    schemas.validate("knowledge", {k: v for k, v in meta.items() if k in schemas.bundle()["$defs"]["knowledge"]["properties"]})
    assert meta["extraction_model_digest"] == "non_llm"
    assert "## Definitionen" in body


def test_search_rebuild_is_reproducible(app):
    ingest(app, "a.txt", b"# Titel\nApfelkuchen Rezept mit 200 g Zucker")
    before = app.search().search("Apfelkuchen")[0].chunk_id
    app.executor.run("search.rebuild", {}, role="owner")
    assert app.search().search("Apfelkuchen")[0].chunk_id == before


def test_scanned_pdf_is_read_by_the_vision_model(app):
    import pymupdf
    from stan.documents.parsers import parse
    d = pymupdf.open()
    d.new_page()  # Seite ohne Textlayer
    data = d.tobytes()
    p = parse(data, "scan.pdf", read_image=lambda png: "Arbeitsvertrag, Beginn 01.02.2027" if png[:4] == b"\x89PNG" else "")
    assert p.segments and "Arbeitsvertrag" in p.segments[0].text
    app.cfg.vision.enabled = True
    app.vision.transcribe = lambda png, mime="image/png": "Gescannter Vertrag"
    r = ingest(app, "scan.pdf", data)
    assert app.documents.manifest("owner", r["document_id"])["segment_count"] == 1
