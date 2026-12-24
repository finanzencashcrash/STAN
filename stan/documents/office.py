"""Alte und offene Office-Formate (.doc, .xls, .ppt, .odt, .ods, .odp, .rtf) mit dem vorhandenen LibreOffice in die heutigen umwandeln.

Eigenes leeres Profil je Aufruf (Makros bleiben aus), wenn möglich ohne Netz und ohne Sicht auf die Dateien des Owners.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import threading
from pathlib import Path

TARGET = {".doc": "docx", ".dot": "docx", ".odt": "docx", ".rtf": "docx", ".xls": "xlsx", ".ods": "xlsx", ".ppt": "pptx", ".pps": "pptx", ".odp": "pptx"}
LOCK = threading.Lock()


def old_kind(data: bytes) -> str | None:
    """Was in einer alten Office-Datei wirklich steckt. Ohne diese Prüfung machte LibreOffice aus einer kaputten Datei eine Tabelle voller Zeichensalat."""
    if data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return None
    for name, ext in (("WordDocument", ".doc"), ("Workbook", ".xls"), ("Book", ".xls"), ("PowerPoint Document", ".ppt")):
        if name.encode("utf-16-le") in data:
            return ext
    return None


def find() -> str | None:
    return shutil.which("soffice") or shutil.which("libreoffice") or next((p for p in ("/snap/bin/libreoffice", "/opt/libreoffice/program/soffice") if Path(p).exists()), None)


def convert(data: bytes, ext: str, to: str | None = None, timeout_s: int = 180) -> tuple[bytes, str]:
    """(Inhalt, neue Endung). Wirft OSError, wenn es nicht geht."""
    exe, to = find(), to or TARGET[ext]
    if not exe:
        raise OSError("LibreOffice ist nicht installiert")
    snap = "/snap/" in exe
    base = Path.home() / "snap/libreoffice/common" if snap else None  # Snap-Programme sehen /tmp nicht
    if base:
        base.mkdir(parents=True, exist_ok=True)
    with LOCK, tempfile.TemporaryDirectory(prefix="stan-office-", dir=base, ignore_cleanup_errors=True) as d:
        Path(d, "datei" + ext).write_bytes(data)
        cmd = [exe, f"-env:UserInstallation=file://{d}/profil", "--headless", "--norestore", "--convert-to", to, "--outdir", f"{d}/aus", f"{d}/datei{ext}"]
        bwrap = shutil.which("bwrap")
        if bwrap and not snap:
            boxed = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", str(Path.home()), "--tmpfs", "/tmp", "--bind", d, d,
                     "--unshare-net", "--die-with-parent", "--new-session"]
            if subprocess.run([*boxed, "true"], capture_output=True, timeout=20).returncode == 0:
                cmd = boxed + cmd
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, start_new_session=True, env={**os.environ, "HOME": d})
        try:
            _, err = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise OSError("LibreOffice antwortet nicht") from None
        out = Path(d, "aus", f"datei.{to}")
        if not out.exists():
            raise OSError(f"LibreOffice konnte die Datei nicht umwandeln {err.decode('utf-8', 'replace')[-200:]}".strip())
        return out.read_bytes(), to
