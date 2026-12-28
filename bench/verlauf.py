"""Findet STAN im Chatverlauf wieder, was einmal gesagt wurde? Gemessen an LoCoMo: zehn Gespräche über Monate, Fragen mit der genauen Fundstelle.

    python bench/verlauf.py [--tree andere/fassung] [--gespraeche 5:10] [--json datei]

Eingestellt wurde an den Gesprächen 0 bis 4, was zählt, sind 5 bis 9. Gezählt wird, welcher Anteil der nötigen Nachrichten unter den acht Treffern ist und wie oft es alle sind.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

SOURCE = "https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json"
ap = argparse.ArgumentParser()
ap.add_argument("--tree", default=str(Path(__file__).resolve().parent.parent))
ap.add_argument("--daten", default=str(Path.home() / ".cache" / "stan-bench" / "locomo10.json"))
ap.add_argument("--gespraeche", default="5:10")
ap.add_argument("--json")
args = ap.parse_args()
sys.path[:0] = [args.tree]


def main() -> None:
    from stan.sandbox import make_app
    data = Path(args.daten)
    if not data.exists():
        data.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(SOURCE, data)
    some, whole, times = [], [], []
    a, b = map(int, args.gespraeche.split(":"))
    for talk in json.loads(data.read_text(encoding="utf-8"))[a:b]:
        with tempfile.TemporaryDirectory() as d:
            app, _, _ = make_app(Path(d))
            conv, place, n = app.sessions.get_or_create("whatsapp", "491700000001", "owner", "owner"), {}, 1
            while f"session_{n}" in talk["conversation"]:
                for m in talk["conversation"][f"session_{n}"]:
                    text = f"{m['speaker']}: {m['text']}"
                    app.sessions.add(conv.conv_id, "user", text)
                    place[text[:300]] = m["dia_id"]
                n += 1
            for q in talk["qa"]:
                want = {x for x in q.get("evidence") or [] if re.fullmatch(r"D\d+:\d+", x)}
                if not want or q["category"] == 5:  # Fangfragen ohne Antwort
                    continue
                t0 = time.perf_counter()
                got = {place.get(h["text"][:300]) for h in app.sessions.search("owner", q["question"])}
                times.append(1000 * (time.perf_counter() - t0))
                some.append(len(want & got) / len(want))
                whole.append(want <= got)
    out = {"fragen": len(whole), "anteil_gefunden": round(statistics.mean(some), 4), "alles_gefunden": round(statistics.mean(whole), 4), "ms_median": round(statistics.median(times), 1)}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
