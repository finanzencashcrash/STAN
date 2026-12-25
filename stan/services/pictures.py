"""Bilder, die der Owner ohne Auftrag schickt, in seine Ordner einsortieren.

Wohin entscheidet das Vision-Modell anhand von Inhalt, Datum und den Ordnern, die es schon gibt. Der Code sorgt nur dafür, dass das Ziel in Bilder oder
Dokumente liegt und nichts überschrieben wird. Das Original bleibt zusätzlich als Dokument in STAN.
"""

from __future__ import annotations

import io
import re
from datetime import datetime
from pathlib import Path

from ..util import BERLIN, utcnow

MAX_FOLDERS = 60


def bases(home: Path) -> dict[str, Path]:
    """Bilder und Dokumente, wie sie auf diesem PC heißen (user-dirs.dirs)."""
    try:
        dirs = dict(re.findall(r'^XDG_(\w+)_DIR="\$HOME/([^"]+?)/?"', (home / ".config/user-dirs.dirs").read_text(encoding="utf-8"), re.M))
    except OSError:
        dirs = {}
    out = {}
    for key, usual, english in (("PICTURES", "Bilder", "Pictures"), ("DOCUMENTS", "Dokumente", "Documents")):
        name = dirs.get(key) or (english if not (home / usual).is_dir() and (home / english).is_dir() else usual)
        out[usual] = home / name
    return out


def taken(data: bytes) -> datetime | None:
    """Aufnahmedatum aus der Datei. WhatsApp entfernt es bei Fotos, bei „als Dokument“ geschickten bleibt es."""
    try:
        from PIL import Image
        exif = Image.open(io.BytesIO(data)).getexif()
        raw = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)
        return datetime.strptime(str(raw)[:19], "%Y:%m:%d %H:%M:%S") if raw else None
    except Exception:  # beschädigte oder fehlende Angaben sind kein Grund, das Bild nicht abzulegen
        return None


def when(data: bytes) -> tuple[datetime, bool]:
    t = taken(data)
    return (t, True) if t else (utcnow().astimezone(BERLIN), False)


def known(home: Path) -> list[str]:
    """Vorhandene Ordner, zuletzt benutzte zuerst."""
    found = []
    for name, base in bases(home).items():
        for pattern in ("*", "*/*"):
            try:
                found += [(d.stat().st_mtime, f"{name}/{d.relative_to(base)}") for d in base.glob(pattern)
                          if d.is_dir() and not d.is_symlink() and not any(x.startswith(".") for x in d.relative_to(base).parts)]
            except OSError:
                continue
    return [n for _, n in sorted(found, reverse=True)[:MAX_FOLDERS]]


def file(app, scope: str, doc_id: str, filename: str, data: bytes, folder: str, title: str) -> tuple[Path, str] | None:
    """Ablegen. Gibt den Ort und den Ordner zum Anzeigen zurück, oder None, wenn es dort nicht geht."""
    from ..documents.pipeline import safe_filename
    parts = [safe_filename(x) for x in re.split(r"[/\\]+", folder) if x.strip(" .")]
    roots = bases(app.pc.home)
    base = roots.get(parts[0]) if parts else None
    if base is None:
        base, parts = roots["Bilder"], ["Bilder", *parts]
    day, ext = when(data)[0], "." + filename.rsplit(".", 1)[-1].lower()
    name = f"{day:%Y-%m-%d} {safe_filename(title)[:60].strip() or 'Bild'}"
    target = base.joinpath(*parts[1:4]) / f"{name}{ext}"
    n = 1
    while target.exists() and not (target.is_file() and target.read_bytes() == data):
        n += 1
        target = target.with_name(f"{name} ({n}){ext}")
    shown = "/".join(parts[:4])
    if target.exists():
        return target, shown
    if app.pc.sensitive(app.pc.path(str(target))):  # Verknüpfung nach außerhalb: dafür nicht extra fragen, das Bild liegt ja in STAN
        return None
    res = app.executor.run("pc.write", {"pfad": str(target), "aus": doc_id}, scope=scope, role="runtime")
    return (target, shown) if res.ok else None


def summary(seen: list[dict]) -> str:
    """Eine kurze Antwort für alle Bilder zusammen."""
    if len(seen) == 1:
        s = seen[0]
        return s["kurz"] + (f"\nLiegt in {s['ordner']}." if s.get("ordner") else "")
    groups: dict[str, list[str]] = {}
    for s in seen:
        groups.setdefault(s.get("ordner") or "", []).append(s["kurz"].rstrip("."))
    return f"{len(seen)} Bilder angesehen:\n" + "\n".join(f"\n{g or 'Nicht einsortiert'}:\n" + "\n".join(f"• {k}" for k in v) for g, v in groups.items())
