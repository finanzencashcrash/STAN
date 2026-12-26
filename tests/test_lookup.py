"""Schneller gemacht heißt nicht veraltet: Verzeichnis, Dateispeicher und Suche müssen jede Änderung sofort sehen."""

import sqlite3
import time

from stan.documents.catalog import Catalog
from stan.util import atomic_write_text, dump_yaml, fold, inside_query, read_yaml, substring_index

from conftest import ingest


def write_yaml(path, obj):
    atomic_write_text(path, dump_yaml(obj))


def test_yaml_is_read_again_only_after_a_change_and_never_shared(tmp_path):
    f = tmp_path / "a.yaml"
    assert read_yaml(f, {"leer": 1}) == {"leer": 1}
    write_yaml(f, {"a": [1]})
    one = read_yaml(f)
    one["a"].append(2)
    assert read_yaml(f) == {"a": [1]}  # eigene Kopie
    write_yaml(f, {"a": [3]})
    assert read_yaml(f) == {"a": [3]}
    with open(f, "a", encoding="utf-8") as fh:  # von Hand geändert
        fh.write("b: 4\n")
    assert read_yaml(f) == {"a": [3], "b": 4}
    f.unlink()
    assert read_yaml(f) is None


def test_the_catalog_sees_new_changed_and_deleted_documents(tmp_path):
    put = lambda n, **kw: write_yaml(tmp_path / f"D{n}.yaml", {"document_id": f"D{n}", "original_sha256": f"h{n}", **kw})
    c = Catalog(tmp_path / "fehlt")
    assert c.fresh().ids == []
    c = Catalog(tmp_path)
    put(2), put(10), put(1)
    assert c.fresh().ids == ["D1", "D2", "D10"]  # nach Nummer, nicht nach Buchstaben
    put(2, superseded_by="D10")
    assert c.fresh().ids == ["D1", "D10"] and [m["document_id"] for m in c.copies(True)] == ["D1", "D2", "D10"]
    mine = c.copies(False)
    mine[0]["document_id"] = "kaputt"
    assert c.copies(False)[0]["document_id"] == "D1"
    (tmp_path / "D10.yaml").unlink()
    assert c.fresh().ids == ["D1"] and "D10" not in c.by_id and c.by_hash["h2"]["document_id"] == "D2"
    with open(tmp_path / "D1.yaml", "a", encoding="utf-8") as fh:  # im Editor geändert: der Ordner selbst merkt davon nichts
        fh.write("title: Neu\n")
    end = time.monotonic() + 3
    while "title" not in c.fresh().by_id["D1"] and time.monotonic() < end:
        time.sleep(0.05)
    assert c.by_id["D1"]["title"] == "Neu"


def test_words_inside_words_are_found_as_before(tmp_path):
    db = sqlite3.connect(tmp_path / "x.sqlite")
    db.create_function("fold", 1, fold, deterministic=True)
    db.execute("CREATE TABLE m (id INTEGER PRIMARY KEY, t TEXT)")
    texts = ["Mein Mietvertrag läuft", "Verträge und Öffnungszeiten", 'Er sagte "nein" zu 5-3', "Straße 12", "nichts"]
    db.executemany("INSERT INTO m(t) VALUES (?)", [(t,) for t in texts[:2]])
    assert substring_index(db, "m_tri", "m", "fold({0}t)")  # alter Bestand wird nachgetragen
    db.executemany("INSERT INTO m(t) VALUES (?)", [(t,) for t in texts[2:]])
    db.execute("DELETE FROM m WHERE t='nichts'")
    for word in ("vertrag", "vertrage", "offnung", '"nein"', "5-3", "strasse", "nichts", "xyz", "NOT", "a*b"):
        want = [i for i, t in enumerate(texts[:4], 1) if fold(word) in fold(t)]
        assert [r[0] for r in db.execute("SELECT rowid FROM m_tri WHERE m_tri MATCH ? ORDER BY rowid", (inside_query(fold(word)),))] == want, word
    assert substring_index(db, "m_tri", "m", "fold({0}t)") and db.execute("SELECT count(*) FROM m_tri").fetchone()[0] == 4  # zweiter Start trägt nichts doppelt ein


def test_a_document_taken_away_is_not_found_any_more(app):
    ingest(app, "miete.txt", "Der Mietvertrag für die Wohnung kostet 540 Euro.".encode())
    assert "D1" in str(app.search("owner").search("vertrag"))
    assert app.executor.run("document.hide", {"document_id": "D1"}, role="owner").ok
    assert "540" not in str(app.search("owner").search("mietvertrag")) and app.documents.list("owner") == []
