"""Verzeichnis der Dokumente im Arbeitsspeicher. Die YAML-Dateien bleiben die Wahrheit, gelesen wird nur, was sich geändert hat.

Bei jeder Nachricht wird rund sechzig Mal gefragt, welche Dokumente es gibt. Dafür jedes Mal alle Dateien zu lesen, kostete mit hundert Dokumenten vier Sekunden.
"""

from __future__ import annotations

import os
import pickle
import threading
import time
from pathlib import Path

from ..util import file_mark, read_yaml

SWEEP_S = 1.0  # spätestens dann fällt auch auf, was jemand von Hand in einer Datei geändert hat


# Worauf sich das Programm bei jedem Dokument verlässt
RECORD = {"document_id": "", "original_sha256": "", "filename": "", "title": "", "source_kind": "", "status": "", "received_at": "", "doc_type": "", "aliases": [""], "warnings": [""], "dataset_ids": [""],
          "knowledge_ids": [""], "provenance": [{"source?": {}, "received_at?": "", "filename?": ""}], "superseded_by": "", "supersedes": "", "original_path": ""}


def record(path: Path) -> dict:
    """Die Karteikarte eines Dokuments. Ist sie nicht zu retten, fehlt dieses eine Dokument, nicht die ganze Ablage."""
    m = read_yaml(path, {}, RECORD)
    return m if m.get("document_id") == path.stem and m.get("original_sha256") else {}


class Catalog:
    def __init__(self, folder: Path):
        self.folder = folder
        self._lock = threading.RLock()
        self._files: dict[str, tuple[tuple, dict]] = {}
        self._dir_mark: tuple | None = None
        self._swept = float("-inf")
        self._derive()

    def _derive(self) -> None:
        self.all = sorted((m for _, m in self._files.values() if m), key=lambda m: int(m["document_id"][1:]))
        self.active = [m for m in self.all if not (m.get("superseded_by") or m.get("hidden"))]
        self.ids = [m["document_id"] for m in self.active]
        self.by_id = {m["document_id"]: m for m in self.all}
        self.by_hash: dict[str, dict] = {}
        for m in self.all:
            self.by_hash.setdefault(m.get("original_sha256"), m)
        self._blobs: dict[bool, bytes] = {}

    def changed(self) -> None:
        with self._lock:
            self._dir_mark = None

    def fresh(self) -> Catalog:
        """Stand prüfen. Ersetzen, Anlegen und Löschen ändert den Ordner selbst, das kostet nur eine Abfrage."""
        with self._lock:
            try:
                mark = file_mark(os.stat(self.folder))
            except FileNotFoundError:
                if self._files:
                    self._files = {}
                    self._derive()
                return self
            if mark == self._dir_mark and time.monotonic() - self._swept < SWEEP_S:
                return self
            seen, dirty = {}, False
            with os.scandir(self.folder) as it:
                for entry in it:
                    if not (entry.name.startswith("D") and entry.name.endswith(".yaml")):
                        continue
                    try:
                        now = file_mark(entry.stat())
                    except FileNotFoundError:
                        continue
                    old = self._files.get(entry.name)
                    if old and old[0] == now:
                        seen[entry.name] = old
                    else:
                        seen[entry.name] = (now, record(Path(entry.path)))
                        dirty = True
            if dirty or len(seen) != len(self._files):
                self._files = seen
                self._derive()
            self._dir_mark, self._swept = mark, time.monotonic()
            return self

    def copies(self, everything: bool) -> list[dict]:
        """Eigene Kopien zum Weiterverarbeiten."""
        with self._lock:
            c = self.fresh()
            if everything not in c._blobs:
                c._blobs[everything] = pickle.dumps(c.all if everything else c.active, pickle.HIGHEST_PROTOCOL)
            return pickle.loads(c._blobs[everything])  # noqa: S301 – selbst erzeugt, nur im Speicher
