"""Welche Dateien kann STAN lesen? Gemessen an einer Sammlung, die andere zusammengestellt haben: den Testdateien von Apache Tika.

    git clone --depth 1 https://github.com/apache/tika tika
    python bench/formate.py --dateien tika [--tree andere/fassung] [--zeigen] [--json datei]

Gezählt werden Dokumentformate (Text, Office, Mail, E-Book, Archiv, Web, Tabelle), nicht Bilder, Ton, Film, Schlüssel und Programme. Gelesen heißt: Es kommt Text oder eine
Tabelle heraus. Manche Dateien sind absichtlich leer, beschädigt oder mit Passwort geschützt; die kann niemand ganz lesen, sie bleiben trotzdem in der Zählung.
"""

from __future__ import annotations

import argparse
import collections
import json
import logging
import multiprocessing as mp
import signal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--dateien", type=Path, required=True)
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--json")
ap.add_argument("--zeigen", action="store_true")
args = ap.parse_args()
sys.path.insert(0, args.tree)

DOCS = set("""docx docm dotx dotm doc dot rtf odt ott fodt sxw wps wpd wp wri pages hwp hwpx abw txt md rst log text tex latex pdf ai ps epub fb2 mobi azw azw3 chm djvu xps oxps
xlsx xlsm xltx xltm xlsb xls xlt xla ods ots fods sxc numbers csv tsv dbf dif slk wk1 wq1 qpw mdb accdb db sqlite sqlite3 xpt sas7bdat dta sav parquet
pptx pptm potx ppsx ppsm ppt pot pps odp otp fodp sxi key eml msg mbox emlx pst ics vcf vcs html htm xhtml mht mhtml xml rss atom json jsonl yaml yml toml ini svg srt vtt sub
zip tar gz tgz bz2 tbz2 xz 7z rar z lz4 zst jar war one vsd vsdx pub mpp dwg dxf enex opml bib ris geojson kml gpx ipynb""".split())
SLOW = 60


class Hangs(BaseException):
    pass


def one(path: str) -> tuple[str, str, int]:
    from stan.documents.parsers import parse
    p = Path(path)

    def stop(*_):
        raise Hangs
    signal.signal(signal.SIGALRM, stop)
    signal.alarm(SLOW)
    try:
        d = parse(p.read_bytes(), p.name)
        n = sum(len(s.text.strip()) for s in d.segments) + sum(len(str(c)) for t in d.tables for r in [t.columns, *t.rows] for c in r if c is not None)
        return path, "" if n else "leer", n
    except Hangs:
        return path, f"über {SLOW} s", 0
    except Exception as exc:  # noqa: BLE001
        return path, f"{type(exc).__name__}: {exc}"[:160], 0
    finally:
        signal.alarm(0)


def main() -> None:
    logging.disable(logging.CRITICAL)
    seen, files = set(), []
    for f in sorted(args.dateien.rglob("*")):
        if f.is_file() and "test-documents" in str(f) and f.suffix.lower().lstrip(".") in DOCS and f.stat().st_size:
            key = (f.name, f.stat().st_size)
            if key not in seen:
                seen.add(key)
                files.append(str(f))
    with mp.get_context("spawn").Pool(4, maxtasksperchild=60) as pool:
        rows = pool.map(one, files, chunksize=4)
    kinds: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
    for path, why, _ in rows:
        k = kinds[Path(path).suffix.lower()]
        k[0] += 1
        k[1] += not why
    ok = sum(not why for _, why, _ in rows)
    full = [k for k, (n, g) in kinds.items() if g == n]
    print(f"{ok} von {len(rows)} Dateien gelesen ({100 * ok / len(rows):.1f} %), {sum(g > 0 for _, g in kinds.values())} von {len(kinds)} Formaten, {len(full)} davon vollständig")
    if args.zeigen:
        for k, (n, g) in sorted(kinds.items(), key=lambda x: x[1][1] - x[1][0]):
            why = collections.Counter(w for p, w, _ in rows if w and Path(p).suffix.lower() == k).most_common(3)
            print(f"{k:<9} {g:>3}/{n:<3}", " | ".join(f"{c}x {w}" for w, c in why))
    if args.json:
        Path(args.json).write_text(json.dumps({"dateien": len(rows), "gelesen": ok, "formate": {k: v for k, v in kinds.items()}, "nicht": [(p.split("/")[-1], w) for p, w, _ in rows if w]}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
