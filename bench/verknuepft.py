"""Bringt eine einzige Suche alles zusammen, was eine Frage braucht? Gemessen an Fragen, deren Antwort auf zwei bis vier Texte verteilt ist.

    python bench/verknuepft.py [--tree andere/fassung] [--satz 2wikimultihopqa,musique,hotpotqa] [--haelfte entwicklung|pruefung] [--fragen 500] [--json datei]

Die Fragen haben andere geschrieben (2WikiMultihopQA, MuSiQue, HotpotQA, je 1.000 mit 6.000 bis 12.000 Texten, wie bei HippoRAG). Jeder Text liegt als Dokument mit Titel in einer
Wegwerf-Ablage. Gezählt wird, welcher Anteil der nötigen Texte unter den ersten fünf steht und wie oft es alle sind. Eingestellt wurde an „entwicklung“, was zählt, ist „pruefung“.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

SOURCE = "https://raw.githubusercontent.com/OSU-NLP-Group/HippoRAG/main/reproduce/dataset/"
ap = argparse.ArgumentParser()
ap.add_argument("--tree", default=str(Path(__file__).resolve().parent.parent))
ap.add_argument("--satz", default="2wikimultihopqa,musique,hotpotqa")
ap.add_argument("--daten", default=str(Path.home() / ".cache" / "stan-bench"))
ap.add_argument("--haelfte", default="pruefung", choices=["entwicklung", "pruefung"])
ap.add_argument("--fragen", type=int, default=500)
ap.add_argument("--json")
args = ap.parse_args()
sys.path[:0] = [args.tree]


def load(name: str):
    p = Path(args.daten) / name
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(SOURCE + name, p)
    return json.loads(p.read_text(encoding="utf-8"))


def needed(q: dict) -> set[tuple]:
    if "paragraphs" in q:
        return {(p["title"], p["paragraph_text"]) for p in q["paragraphs"] if p["is_supporting"]}
    return {(title, None) for title, _ in q["supporting_facts"]}


def measure(name: str) -> dict:
    from stan.sandbox import make_app
    corpus, place = load(f"{name}_corpus.json"), {}
    for i, c in enumerate(corpus):
        place[c["title"], c["text"]] = i
        place.setdefault((c["title"], None), i)
    questions = [q for n, q in enumerate(load(f"{name}.json")) if (n % 2 == 0) == (args.haelfte == "entwicklung")][:args.fragen]
    with tempfile.TemporaryDirectory() as d:
        app, _, _ = make_app(Path(d))
        svc = app.search("owner")
        rows = [(f"D{i}:p:0", "segment", f"D{i}", f"D{i}", "page:1", c["title"], c["text"], "active") for i, c in enumerate(corpus, 1)]
        with svc.conn:
            for r in rows:
                svc._replace(r[2], [r])
        if hasattr(svc, "_follow_links"):  # die Namen kämen sonst aus den Karteikarten der Dokumente
            from stan.retrieval import notes
            notes._take(svc, "dokumente", [notes.Note(f"D{i}", "", "", "", (c["title"].split(" (")[0],)) for i, c in enumerate(corpus, 1)], "x")
            notes.L.clear()  # die Ablage selbst soll nicht mitspielen
        some = whole = ten = 0.0
        times = []
        for q in questions:
            want = {place[k] + 1 for k in needed(q) if k in place}
            t0 = time.perf_counter()
            got = [int(h.ref_id[1:]) for h in svc.search(q["question"], k=10)]
            times.append(1000 * (time.perf_counter() - t0))
            some += len(want & set(got[:5])) / len(want)
            whole += want <= set(got[:5])
            ten += want <= set(got)
    n = len(questions)
    return {"satz": name, "fragen": n, "texte": len(corpus), "anteil_unter_5": round(some / n, 4), "alles_unter_5": round(whole / n, 4), "alles_unter_10": round(ten / n, 4), "ms_median": round(statistics.median(times), 1)}


if __name__ == "__main__":
    out = [measure(x) for x in args.satz.split(",")]
    if len(out) > 1:
        out.append({"satz": "Mittel", **{k: round(statistics.mean(o[k] for o in out), 4) for k in ("anteil_unter_5", "alles_unter_5", "alles_unter_10", "ms_median")}})
    print(json.dumps(out, ensure_ascii=False, indent=1))
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False))
