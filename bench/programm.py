"""Wie schnell ist STANs eigener Code, wenn sich ein paar Jahre angesammelt haben? 1000 Dokumente, 10000 Textstellen, 20000 Nachrichten, ganz ohne Modell.

    python bench/programm.py [--json datei] [--tree andere/fassung] [--docs 1000]
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--json")
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--docs", type=int, default=1000)
args = ap.parse_args()
sys.path[:0] = [args.tree, str(HERE)]

from sim import SimLLM  # noqa: E402

from stan import evaluate  # noqa: E402
from stan.util import dump_yaml, iso  # noqa: E402

rnd = random.Random(7)
WORDS = ("Kostenrechnung Deckungsbeitrag Mietvertrag Rechnung Projektplan Statistik Klausur Bewerbung Vertrag Versicherung Nebenkosten Praktikum Semester Seminar Lieferant Angebot Bericht Termin "
         "Zahlung Konto Umsatz Marketing Strategie Personal Führung Lager Einkauf Verkauf Analyse Modell Risiko Budget").split()


def text(n: int) -> str:
    return " ".join(rnd.choice(WORDS) + rnd.choice(["", "", "en", "s", " 2026", ", und", " der", " mit"]) for _ in range(n))


def fill(app, docs: int) -> None:
    d = app.layout.manifests_dir("owner")
    chunks = []
    for i in range(100, 100 + docs):
        t = f"{rnd.choice(WORDS)} {rnd.choice(WORDS)} {i}"
        m = {"schema_version": 1, "document_id": f"D{i}", "scope": "owner", "original_sha256": f"{i:064d}", "original_path": f"documents/originals/owner/x/{i}.pdf", "source_kind": "pdf",
             "received_at": iso(), "parser_name": "pdf", "parser_version": "1", "pipeline_version": "1", "status": "ready", "knowledge_ids": [], "filename": f"{t}.pdf", "size_bytes": 1000, "title": t,
             "aliases": [], "doc_type": None, "provenance": [{"filename": f"{t}.pdf", "source": {"channel": "whatsapp"}, "received_at": iso()}], "dataset_ids": [], "segment_count": 10, "warnings": [],
             "supersedes": None, "superseded_by": None}
        (d / f"D{i}.yaml").write_text(dump_yaml(m), encoding="utf-8")
        chunks += [(f"D{i}:page:{p}:0", "segment", f"D{i}", f"D{i}", f"page:{p}", t, text(110), "active", None, iso()) for p in range(1, 11)]
    s = app.search("owner")
    with s.conn:
        s.conn.executemany("INSERT INTO chunks(chunk_id, source_type, ref_id, document_id, locator, title, text, status, embedding, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)", chunks)
    with app.sessions.conn:
        app.sessions.conn.executemany("INSERT INTO messages(conv_id, role, content, meta, archived, created_at) VALUES (?,?,?,'{}',1,?)",
                                      [(app.sessions.list()[0].conv_id, "user" if i % 2 else "assistant", text(18), iso()) for i in range(docs * 20)])


def measure(fn, n: int = 9) -> float:
    fn()
    out = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t) * 1000)
        if sum(out) > 6000:
            break
    return round(statistics.median(out), 3)


with tempfile.TemporaryDirectory() as tmp:
    e = evaluate.Env(Path(tmp))
    e.conv()
    fill(e.app, args.docs)
    app = e.app
    app.cfg.llm.context_tokens = 32768
    sim = app.__dict__["llm"] = SimLLM(app.cfg.llm)
    ask = iter(range(10 ** 6))

    def plain():
        sim.script = [{"action": "answer", "text": f"Antwort Nummer {next(ask)} mit etwas Text.", "stand": "auskunft"}]
        app.agent.handle(e.conv(), "Wie war das mit dem Vertrag?")

    def tool():
        sim.script = [{"action": "calc", "args": {"expression": f"1+{next(ask)}"}}, {"action": "answer", "text": f"Antwort Nummer {next(ask)}.", "stand": "auskunft"}]
        app.agent.handle(e.conv(), "Rechne das aus")

    out = {"Nachricht ohne Werkzeug": measure(plain, 5), "Nachricht mit einem Werkzeug": measure(tool, 5), "Dokumentliste": measure(lambda: app.documents.list("owner")),
           "ein Dokument nachschlagen": measure(lambda: app.documents.manifest("owner", "D500")), "schon vorhandene Datei erkennen": measure(lambda: app.documents._find_by_hash("owner", f"{777:064d}")),
           "Suche in Dokumenten": measure(lambda: app.search("owner").search("Nebenkosten Vertrag Versicherung", k=5)),
           "Suche mitten im Wort": measure(lambda: app.search("owner").search("rechnung vertrag", k=5)),
           "Suche im Chat": measure(lambda: app.sessions.search("owner", "Mietvertrag Nebenkosten")),
           "Suche im Chat, mitten im Wort": measure(lambda: app.sessions.search("owner", "ietvertra")),
           "Verlauf laden": measure(lambda: app.sessions.history(e.conv().conv_id, 200))}
for k, v in out.items():
    print(f"{k:<34} {v:>10.2f} ms")
if args.json:
    Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=1))
