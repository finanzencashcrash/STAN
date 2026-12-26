"""Wie viel lässt sich tatsächlich benutzen? Nimmt die Beschreibungen aus dem Verzeichnis APIs.guru, baut daraus STANs Werkzeuge und stellt zu jeder Funktion eine Anfrage zusammen
(ohne sie abzuschicken). Gezählt wird nur, was dabei vollständig herauskommt.

python bench/umfang.py --apis ORDNER   (Inhalt von https://github.com/APIs-guru/openapi-directory, Ordner APIs)
"""

import argparse
import json
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Shelf:
    def __init__(self, path):
        self.path = path

    def spec(self, where):
        from stan.connectors.openapi import DIRECTORY, parse
        return json.loads(json.dumps(parse(Path(self.path).read_bytes()), default=str)), DIRECTORY


def sample(s: dict, deep: int = 0):
    """Eine Angabe, die zum Schema passt."""
    if s.get("enum"):
        return s["enum"][0]
    if s.get("anyOf"):
        rest = sample({k: v for k, v in s.items() if k != "anyOf"}, deep + 1) if s.get("properties") else None
        part = sample(s["anyOf"][0], deep + 1)
        return {**rest, **part} if isinstance(rest, dict) and isinstance(part, dict) else part
    kind = s.get("type")
    kind = next((k for k in kind if k != "null"), None) if isinstance(kind, list) else kind
    if kind == "object" or s.get("properties"):
        return {k: sample(v, deep + 1) for k, v in (s.get("properties") or {}).items() if k in (s.get("required") or [])}
    if kind == "array":
        return [sample(s.get("items") or {}, deep + 1)] * max(1, min(3, s.get("minItems") or 1))
    if kind in ("integer", "number"):
        n = s.get("minimum", min(1, s.get("maximum", 1)))
        return int(n) if kind == "integer" else n
    if kind == "boolean":
        return True
    return ("2027-01-15T10:00:00Z" if s.get("format") == "date-time" else "2027-01-15" if s.get("format") == "date" else "x" * max(3, min(200, s.get("minLength") or 3)))[: s.get("maxLength") or None] or "x"


def one(path: str) -> dict:
    import jsonschema
    from stan.connectors.openapi import Service, ServiceError
    out = Counter()
    try:
        s = Service(None, "x", {"openapi": path, "schluessel": ["K1", "K2"]}, Shelf(path))
    except ServiceError as exc:
        return {"dienst": 0, "grund": str(exc)[:80], "datei": path}
    except Exception as exc:
        return {"dienst": 0, "grund": f"ABSTURZ {type(exc).__name__}: {str(exc)[:80]}", "datei": path}
    if s.signs:
        return {"dienst": 0, "grund": "verlangt unterschriebene Anfragen", "unterschrift": 1, "datei": path}
    bad = ""
    for a in s.tools.values():
        try:
            args = sample(a.schema)
            jsonschema.Draft202012Validator(a.schema).validate(args)
            r = s._request(a, args)
            assert "{" not in r["url"].split("?")[0].replace(s.base, "", 1)
            out["funktionen"] += 1
            out["lesend"] += a.reads
        except Exception as exc:
            out["kaputt"] += 1
            bad = bad or f"{a.name}: {type(exc).__name__}: {str(exc)[:160]}"
    return {"dienst": 1, "offen": int(not s.logins), "datei": path, "grund": bad, **out}


def newest(folder: Path) -> list[str]:
    by: dict[Path, list[Path]] = {}
    for p in folder.rglob("*.yaml"):
        if p.name in ("openapi.yaml", "swagger.yaml"):
            by.setdefault(p.parents[1], []).append(p)
    return [str(max(v)) for v in by.values()]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apis", type=Path, required=True)
    ap.add_argument("--anteil", type=int, default=1, help="nur jeden N-ten Dienst")
    ap.add_argument("--fehler", type=int, default=0)
    a = ap.parse_args()
    files = newest(a.apis)[::a.anteil]
    with ProcessPoolExecutor(4) as ex:
        rows = list(ex.map(one, sorted(files, key=lambda f: -Path(f).stat().st_size), chunksize=1))
    total = Counter()
    for r in rows:
        total.update({k: v for k, v in r.items() if isinstance(v, int)})
    print(json.dumps({"beschreibungen": len(files), **total}, ensure_ascii=False, indent=1))
    for r in [r for r in rows if r["grund"]][: a.fehler]:
        print(r["datei"].split("/APIs/")[-1], "|", r["grund"])


if __name__ == "__main__":
    main()
