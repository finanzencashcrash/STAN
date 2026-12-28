"""Türen: Was STAN schreibt, sagt oder speichert, geht durch genau eine Stelle, und die prüft.

Fehler kamen nie daher, dass eine Prüfung falsch gewesen wäre, sondern daher, dass ein Weg sie nicht aufrief. Deshalb ist die Prüfung nicht mehr etwas, woran jemand denken muss:
- Modelltext kommt nur geprüft aus llm/client.py. Ein Aufruf, der selbst prüft, nennt mit checked=, wo, und steht unten.
- Auf die Platte kommt etwas nur ganz oder gar nicht (util.atomic_write_*, paths.safe_write_bytes). Ausnahmen stehen unten.
- Kein anderer Weg führt zum Modell.
- Gelesen werden eigene Dateien und Datenbankzellen so, dass ein kaputtes Stück nur sich selbst wegnimmt (util.read_yaml, read_json, read_text, cell). Ausnahmen stehen unten.
Diese Datei liest das Programm und nennt jede Stelle, die daran vorbeiführt. Sie läuft in den Tests und bei jeder Änderung, die STAN an sich selbst vornimmt (wache.Guarded): Ein neuer Weg
daran vorbei wird nicht übernommen. Sie benutzt nichts aus stan, damit sich auch eine Kopie prüfen lässt.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

MODEL = ("json", "chat", "text_in", "prose")
AROUND = "umgeht mit checked= die Prüfung des Modelltexts. Weglassen, dann ist das Ergebnis geprüft, oder den Grund in stan/doors.py eintragen"
# Wer selbst prüft, weil er mehr weiß als der Client: Quellen, Empfänger, Dateiart
CHECKED = {
    "agent/turn.py": "das Gespräch: nachgerechnet gegen alles, was gelesen wurde", "agent/program.py": "Nachdenken: nur Notizen", "llm/warm.py": "liest nur voraus",
    "services/quality.py": "die Prüfung selbst", "services/round.py": "Aufträge: wie das Gespräch", "services/flow.py": "Abläufe: jeder Schritt gegen seine Unterlagen",
    "services/worklist.py": "Listen: jeder Eintrag gegen seine Quellen", "finance/advisor.py": "quality.fixed über die Antwort", "llm/client.py": "reicht weiter", "doors.py": "diese Liste",
    "services/repair.py": "eigenes Programm: Beweis durch Lauf in einer Kopie"}
RAW = {"llm/client.py", "connectors/vision.py", "services/tune.py", "sandbox.py", "doors.py"}  # dürfen den Modellserver selbst ansprechen
# Schreiben ohne Umweg: (Datei, Funktion) und warum das hier stimmt
WRITES = {
    ("util.py", "atomic_write_bytes"): "die Tür", ("paths.py", "safe_write_bytes"): "die Tür", ("wache.py", "*"): "darf nichts aus stan benutzen, schreibt selbst ganz oder gar nicht",
    ("ops/journal.py", "*"): "Sicherung vor der Änderung, umbenannt wird erst am Schluss", ("services/repair.py", "*"): "schreibt nur in die Kopie", ("ops/keep.py", "*"): "das Netz unter den Türen, schreibt selbst ganz oder gar nicht", ("ops/audit.py", "*"): "hängt an", ("services/selfcheck.py", "emit"): "hängt an",
    ("connectors/pc.py", "write"): "Liste der Sicherungen, hängt an", ("connectors/pc.py", "_checked"): "Wegwerfdatei", ("agent/tools.py", "*"): "Wegwerfordner",
    ("documents/office.py", "*"): "Wegwerfordner", ("documents/more.py", "*"): "Wegwerfordner", ("documents/apart.py", "*"): "Einstellung des Kernels", ("sandbox.py", "*"): "Probelauf",
    ("services/tune.py", "*"): "Sicherung, Merkzettel und Messbericht", ("cli.py", "*"): "Ausgaben, die der Owner von Hand verlangt", ("services/update.py", "*"): "leert das Protokoll",
    ("services/own.py", "*"): "leert das Protokoll", ("connectors/surf.py", "*"): "Merkzettel und Kopie eines Downloads"}

# Lesen ohne Netz: (Datei, Funktion) und warum das hier stimmt
READS = {
    ("util.py", "*"): "die Tür", ("wache.py", "*"): "darf nichts aus stan benutzen", ("ops/keep.py", "*"): "das Netz selbst", ("schemas/__init__.py", "*"): "gehört zum Programm", ("sandbox.py", "*"): "Probelauf",
    ("ops/executor.py", "*"): "ohne seine Angaben darf nichts ausgeführt werden: Es bleibt bei dieser einen Aktion", ("ops/approvals.py", "*"): "dito, für diese eine Freigabe",
    ("ops/work.py", "*"): "dito, für diese eine Aufgabe", ("ops/journal.py", "*"): "Zurückdrehen ganz oder gar nicht", ("ops/undo.py", "*"): "dito", ("tables/store.py", "*"): "ohne Spalten keine Tabelle: Es bleibt bei dieser einen",
    ("finance/store.py", "*"): "ein leerer Plan würde den echten überschreiben", ("kairos/store.py", "*"): "dito, für den Stand aus Kairos", ("services/checks.py", "*"): "eine Prüfaufgabe ohne Zeitplan darf nicht laufen",
    ("documents/pipeline.py", "process"): "ohne Begleitzettel keine Aufnahme: Es bleibt bei dieser einen Datei", ("services/about.py", "*"): "gehört zum Programm"}


def gaps(package: Path) -> list[str]:
    """Jede Stelle im Programm, die an einer Tür vorbeiführt, mit dem, was stattdessen zu tun ist."""
    out = []
    for p in sorted(package.rglob("*.py")):
        name = str(p.relative_to(package))
        try:
            tree = ast.parse(p.read_bytes())
        except SyntaxError as exc:
            out.append(f"stan/{name}:{exc.lineno}: {exc.msg}")
            continue
        for node, where in _calls(tree):
            if why := _model(node, name) or _write(node, name, where) or _read(node, name, where):
                out.append(f"stan/{name}:{node.lineno}: {why}")
    return out


def _calls(tree: ast.AST, where: str = ""):
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, (ast.Call, ast.Constant, ast.Dict)):
            yield node, where
        yield from _calls(node, node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else where)


def _text(node: ast.AST) -> str:
    return ast.unparse(node) if isinstance(node, (ast.Name, ast.Attribute)) else ""


def _model(node: ast.AST, name: str) -> str:
    if isinstance(node, ast.Dict):  # dasselbe über **how
        return AROUND if name not in CHECKED and any(isinstance(k, ast.Constant) and k.value == "checked" and isinstance(v, ast.Constant) and isinstance(v.value, str) for k, v in zip(node.keys, node.values)) else ""
    if isinstance(node, ast.Constant):
        return "spricht den Modellserver direkt an, statt app.llm zu benutzen" if isinstance(node.value, str) and node.value.endswith("/chat/completions") and name not in RAW else ""
    f = node.func
    if any(k.arg == "checked" for k in node.keywords) and name not in CHECKED and isinstance(f, ast.Attribute) and f.attr in MODEL:
        return AROUND
    if not isinstance(f, ast.Attribute):
        return "baut sich einen eigenen Zugang zum Modell statt app.llm" if _text(f) == "LLMClient" and name != "app.py" else ""
    if f.attr in ("_chat", "_json", "_record", "_once", "_run_chat") and _text(f.value).split(".")[-1] == "llm":
        return f"benutzt {f.attr} des Modellzugangs, das ist ungeprüft. {'/'.join(MODEL)} nehmen"
    return ""


def _write(node: ast.AST, name: str, where: str) -> str:
    if not isinstance(node, ast.Call) or (name, where) in WRITES or (name, "*") in WRITES:
        return ""
    f, last = _text(node.func), node.func.attr if isinstance(node.func, ast.Attribute) else _text(node.func)
    mode = next((a.value for a in [*node.args, *(k.value for k in node.keywords if k.arg == "mode")] if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value and set(a.value) <= set("rwaxbt+") and len(a.value) <= 3), "")
    direct = last in ("write_text", "write_bytes") or last in ("open", "fdopen") and set(mode) & set("wax") or f in ("shutil.copyfile", "shutil.copy", "shutil.copy2", "shutil.move", "os.replace", "os.rename")
    return f"{last} schreibt am Stück ins Ziel: Bei einem Absturz läge dort eine halbe Datei. atomic_write_text/atomic_write_bytes aus stan/util.py nehmen" if direct else ""


def _read(node: ast.AST, name: str, where: str) -> str:
    if not isinstance(node, ast.Call) or not node.args or (name, where) in READS or (name, "*") in READS:
        return ""
    if _text(node.func) not in ("json.loads", "yaml.safe_load", "load_yaml"):
        return ""
    for x in ast.walk(node.args[0]):
        if isinstance(x, ast.Subscript) and _text(x.value) in ("r", "row") and isinstance(x.slice, ast.Constant) and isinstance(x.slice.value, str):
            return "liest eine Datenbankzelle ungeschützt: Eine einzige unlesbare hielte alles an, was die Liste braucht. cell aus stan/util.py nehmen"
        if isinstance(x, ast.Attribute) and x.attr in ("read_text", "read_bytes") or _text(x) == "safe_read_bytes":
            return "liest eine Datei ungeschützt: Ist sie beschädigt, hielte das alles an, was sie braucht. read_yaml, read_json oder read_text aus stan/util.py nehmen"
    return ""


if __name__ == "__main__":
    print("\n".join(gaps(Path(sys.argv[1]))))
