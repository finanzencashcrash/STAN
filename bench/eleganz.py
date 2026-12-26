"""Wie gut lässt sich das Programm lesen und ändern? Vier übliche Maße, je kleiner desto besser:

- verwickelt: Funktionen mit mehr als 15 Verzweigungen (nach McCabe), und die Summe dessen, was über 15 liegt
- lang: Funktionen über 80 Zeilen, und die Summe der Zeilen darüber
- doppelt: Zeilen in Blöcken ab 6 Zeilen, die (ohne Rücksicht auf Namen und Texte) noch einmal vorkommen
- unbenutzt: Funktionen, deren Name sonst nirgends steht

python bench/eleganz.py [--tree ORDNER] [--zeigen N]
"""

import argparse
import ast
import json
import re
from collections import defaultdict
from pathlib import Path

BRANCH = (ast.If, ast.For, ast.While, ast.AsyncFor, ast.ExceptHandler, ast.IfExp, ast.comprehension, ast.Assert, ast.match_case)
DEEP, LONG, BLOCK = 15, 80, 6


def inside(node):
    """Alles in einer Funktion, ohne die Funktionen darin: Die zählen für sich."""
    for x in ast.iter_child_nodes(node):
        if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield x
        yield from inside(x)


def branches(node) -> int:
    return 1 + sum(1 if isinstance(x, BRANCH) else len(x.values) - 1 if isinstance(x, ast.BoolOp) else 0 for x in inside(node))


class Bare(ast.NodeTransformer):
    """Namen und Texte vereinheitlichen, damit umbenannte Kopien auffallen."""

    def visit_Name(self, n):
        return ast.Name("n", n.ctx)

    def visit_Constant(self, n):
        return ast.Constant(type(n.value).__name__)


def measure(root: Path) -> dict:
    files = sorted((root / "stan").rglob("*.py"))
    texts = {f: f.read_text(encoding="utf-8") for f in files}
    extra = "\n".join(p.read_text(encoding="utf-8", errors="replace") for d in ("tests", "bench", "deploy", "sidecar") if (root / d).is_dir() for p in (root / d).rglob("*") if p.suffix in (".py", ".sh", ".js", ".mjs") and "node_modules" not in p.parts)
    words = defaultdict(int)
    for t in texts.values():
        for w in re.findall(r"\w+", t):
            words[w] += 1
    funcs, blocks = [], defaultdict(list)
    for f, text in texts.items():
        tree = ast.parse(text)
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs.append((branches(n), n.end_lineno - n.lineno + 1, n.name, f"{f.relative_to(root)}:{n.lineno}", bool(n.decorator_list)))
            for field in ("body", "orelse", "finalbody"):
                body = getattr(n, field, None)
                if not isinstance(body, list) or isinstance(n, ast.Module):
                    continue
                shapes = [ast.dump(Bare().visit(ast.parse(ast.unparse(s)))) for s in body if isinstance(s, ast.stmt)]
                for i in range(len(shapes)):
                    for j in range(i + 1, min(len(shapes), i + 6) + 1):
                        lines = body[j - 1].end_lineno - body[i].lineno + 1
                        if lines >= BLOCK:
                            blocks["|".join(shapes[i:j])].append((f, body[i].lineno, body[j - 1].end_lineno))
                            break
    twice = set()
    for places in blocks.values():
        for f, a, b in places[1:] if len(places) > 1 else []:
            twice |= {(f, i) for i in range(a, b + 1)}
    dead = [x for x in funcs if words[x[2]] == 1 and not x[4] and not x[2].startswith(("__", "visit_", "handle_", "do_", "log_"))]
    return {"zeilen": sum(t.count("\n") for t in texts.values()), "funktionen": len(funcs),
            "verwickelt": sum(x[0] > DEEP for x in funcs), "verwickelt_ueberhang": sum(max(0, x[0] - DEEP) for x in funcs), "verwickeltste": max(x[0] for x in funcs),
            "lang": sum(x[1] > LONG for x in funcs), "lang_ueberhang": sum(max(0, x[1] - LONG) for x in funcs), "laengste": max(x[1] for x in funcs),
            "doppelt": len(twice), "unbenutzt": len([x for x in dead if x[2] not in extra]), "nur_in_tests": len([x for x in dead if x[2] in extra]),
            "_liste": sorted(funcs, reverse=True), "_unbenutzt": [(x[2], x[3], x[2] in extra) for x in dead],
            "_doppelt": sorted({f"{f.relative_to(root)}:{min(i for g, i in twice if g == f)}-{max(i for g, i in twice if g == f)} ({sum(g == f for g, _ in twice)})" for f, _ in twice})}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tree", type=Path, default=Path(__file__).resolve().parents[1])
    ap.add_argument("--zeigen", type=int, default=0)
    a = ap.parse_args()
    r = measure(a.tree)
    print(json.dumps({k: v for k, v in r.items() if k[0] != "_"}, indent=1))
    if a.zeigen:
        print("\n".join(f"{b:4} {l:4} {n} {w}" for b, l, n, w, _ in r["_liste"][: a.zeigen]))
        print("unbenutzt:", *r["_unbenutzt"], sep="\n  ")
        print("doppelt:", *r["_doppelt"], sep="\n  ")


if __name__ == "__main__":
    main()
