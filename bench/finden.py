"""Findet die Suche die richtige Textstelle? Gemessen an XQuAD: 1.190 von Menschen gestellte Fragen auf Deutsch zu 240 Textabschnitten.

    python bench/finden.py [--tree andere/fassung] [--daten xquad.de.json] [--haelfte entwicklung|pruefung|alle] [--json datei] [--fehler 10]

Alle Abschnitte liegen als Dokumente in einer Wegwerf-Ablage, jede Frage geht so an die Suche, wie sie dasteht. Gezählt wird, an welcher Stelle der Abschnitt
steht, zu dem die Frage gehört. An der Hälfte „entwicklung“ darf man Einstellungen ausprobieren; was zählt, ist „pruefung“, die beim Bauen niemand ansieht.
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

HERE = Path(__file__).resolve().parent
SOURCE = "https://raw.githubusercontent.com/google-deepmind/xquad/master/xquad.de.json"
ap = argparse.ArgumentParser()
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--daten", default=str(Path.home() / ".cache" / "stan-bench" / "xquad.de.json"))
ap.add_argument("--haelfte", default="alle", choices=["entwicklung", "pruefung", "alle"])
ap.add_argument("--json")
ap.add_argument("--fehler", type=int, default=0)
args = ap.parse_args()
sys.path[:0] = [args.tree]


def main() -> None:
    data = Path(args.daten)
    if not data.exists():
        data.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(SOURCE, data)
    from stan.sandbox import make_app
    with tempfile.TemporaryDirectory() as d:
        app, _, _ = make_app(Path(d))
        svc, asked = app.search("owner"), []
        for n, article in enumerate(json.loads(data.read_text(encoding="utf-8"))["data"], 1):
            rows = [(f"D{n}:{j}", "segment", f"D{n}", f"D{n}", f"page:{j}", f"Dokument {n}", p["context"], "active") for j, p in enumerate(article["paragraphs"], 1)]
            svc._replace(f"D{n}", rows)
            if args.haelfte == "alle" or (n % 2 == 0) == (args.haelfte == "entwicklung"):
                asked += [(q["question"], f"D{n}:{j}", q["answers"][0]["text"]) for j, p in enumerate(article["paragraphs"], 1) for q in p["qas"]]
        places, times, missed = [], [], []
        for question, right, answer in asked:
            t0 = time.perf_counter()
            hits = [h.chunk_id for h in svc.search(question, k=10)]
            times.append(1000 * (time.perf_counter() - t0))
            places.append(hits.index(right) + 1 if right in hits else 0)
            if places[-1] != 1:
                missed.append((places[-1], question, answer))
    n = len(places)
    out = {"fragen": n, "haelfte": args.haelfte, "auf_platz_1": sum(p == 1 for p in places) / n, "unter_3": sum(0 < p <= 3 for p in places) / n,
           "unter_6": sum(0 < p <= 6 for p in places) / n, "mrr": sum(1 / p for p in places if p) / n, "ms_median": statistics.median(times)}
    out["falsch_oben"] = 1 - out["auf_platz_1"]
    out["nicht_unter_6"] = 1 - out["unter_6"]
    print(json.dumps(out, ensure_ascii=False, indent=1))
    for p, q, a in missed[:args.fehler]:
        print(f"  Platz {p or '>10'}: {q}  ({a})")
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
