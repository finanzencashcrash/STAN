"""Eingebaute Funktionen zum Ansehen. Für den Owner ist der Lebensplan genauso ein „Skill“ wie ein selbst angelegter Ablauf: Fragt er, wie gut etwas
funktioniert oder was sich verbessern lässt, muss STAN hineinsehen können, statt nur gespeicherte Abläufe zu kennen."""

from __future__ import annotations

import json
import re
import sys
from importlib import metadata
from pathlib import Path


def repo() -> Path | None:
    """Ordner mit Programm und Beschreibung. Installiert liegt das Programm woanders, pip merkt sich aber, woher es kam."""
    here = Path(__file__).resolve().parents[2]
    try:
        came_from = json.loads(metadata.distribution("stan").read_text("direct_url.json") or "{}").get("url", "")
    except (metadata.PackageNotFoundError, ValueError, TypeError):
        came_from = ""
    for p in (here, Path(came_from.removeprefix("file://"))):
        if p.is_absolute() and (p / "docs" / "BETRIEB.md").is_file() and (p / "stan").is_dir():
            return p
    return None


def _described(root: Path, name: str) -> str:
    """Der Abschnitt der Betriebsanleitung dazu, sonst die Absätze, die das Werkzeug nennen."""
    parts = re.split(r"(?m)^(?=## )", (root / "docs" / "BETRIEB.md").read_text(encoding="utf-8"))
    whole = [p for p in parts if p.startswith("## ") and re.search(rf"(?i)\b{re.escape(name)}", p.split("\n", 1)[0])]
    if whole:
        return "\n".join(whole).strip()
    return "\n\n".join(x.strip() for p in parts for x in p.split("\n\n") if f"`{name}`" in x)


def about(app, name: str) -> dict | None:
    """Was eine eingebaute Funktion kann, wie sie aufgebaut ist und wo ihr Programm liegt. None = gibt es nicht."""
    from ..agent.tools import TOOLS
    name, root = name.strip(), repo()
    tool = TOOLS.get(name) or TOOLS.get(name.lower())
    text = _described(root, tool.name if tool else name) if root and len(name) >= 3 else ""
    if not tool and not text:
        return None
    out = {"name": tool.name if tool else name, "art": "fest eingebaute Funktion"}
    if tool:
        out["kann"] = tool.description
    look = "Willst du sie bewerten, nenn nur, was du hier wirklich gesehen hast."
    if root and app.cfg.pc.enabled:
        named = [root / f for f in dict.fromkeys(re.findall(r"\b(?:stan|tests)/[\w/]+\.py\b", text))]
        folders = [f.parent for f in named if f.parent.parent == root / "stan" and f.parent.name not in ("services", "agent", "ops")]  # eigener Ordner: alles darin gehört dazu
        files = [f for f in dict.fromkeys([*named, *(x for d in dict.fromkeys(folders) for x in sorted(d.glob("*.py")))]) if f.is_file() and f.name != "__init__.py"]
        if not files and tool:  # kein eigener Ordner: dort, wo das Werkzeug anfängt
            files = [root / "stan" / "agent" / "tools.py"]
            out["einstieg"] = f"def {tool.run.__name__}"
        if files:
            pakete = {f"stan.{d.name}" for d in folders}  # wie ein Durchlauf aussieht und was schon geprüft wird, steht in den Tests
            files += [t for t in sorted((root / "tests").glob("test_*.py")) if t not in files and any(p in t.read_text(encoding="utf-8") for p in pakete)]
            out["programm"] = [str(f) for f in files]
            look = (f"Zum Bewerten oder Verbessern: Programm mit pc_read lesen, auch die Tests, bevor du sagst, dass etwas fehlt. Rechnungen mit pc_shell ausprobieren ({sys.executable}), mit Beispielwerten statt echten Daten. "
                    f"Tests: cd {root} && {sys.executable} -m pytest -q tests/NAME.py. Ob ein Ergebnis stimmt, zeigt erst ein Gegencheck: Werte einzeln ändern, "
                    "auch klein und extrem, und prüfen, ob das Ergebnis logisch bleibt. Nenn nur, was du wirklich gesehen hast. "
                    "Verbesserungen erst vorschlagen. Will er sie haben, änderst du die genannten Dateien; wirksam wird es, wenn er danach deploy/update.sh startet. "
                    "Ändert ein späteres Update dieselbe Datei, muss man beides zusammenführen, sag ihm das vorher.")
    return {**out, "hinweis": look, **({"aufbau": text} if text else {})}
