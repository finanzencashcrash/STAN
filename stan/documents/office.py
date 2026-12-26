"""Alte, offene und fremde Office-Formate (.doc, .xls, .ppt, .odt, .rtf, WordPerfect, Works, Lotus, Publisher, Visio …) mit dem vorhandenen LibreOffice in die heutigen umwandeln.

Eigenes leeres Profil je Aufruf (Makros bleiben aus), wenn möglich ohne Netz und ohne Sicht auf die Dateien des Owners.
"""

from __future__ import annotations

import io
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path

TARGET = {ext: to for to, group in {
    "docx": ".doc .dot .odt .ott .fodt .sxw .rtf .wps .wpd .wp .wri .hwp .abw .pages",
    "xlsx": ".xls .xlt .xla .ods .ots .fods .sxc .xlsb .wk1 .wk3 .wk4 .wks .wq1 .wq2 .wb2 .qpw .numbers .slk",
    "pptx": ".ppt .pps .pot .odp .otp .fodp .sxi .key",
    "pdf": ".pub .vsd .vsdx .vdx .cdr .odg .cwk .p65"}.items() for ext in group.split()}
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# Woran man den Inhalt erkennt. Ohne diese Prüfung machte LibreOffice aus einer kaputten Datei eine Tabelle voller Zeichensalat.
INSIDE = (("worddocument", ".doc"), ("workbook", ".xls"), ("book", ".xls"), ("powerpoint document", ".ppt"), ("__properties_version1.0", ".msg"), ("quill", ".pub"),
          ("visiodocument", ".vsd"), ("hwpsummaryinformation", ".hwp"), ("nativecontent_main", ".qpw"), ("matost", ".wps"), ("mn0", ".wps"), ("contents", ".wps"))
STARTS = ((b"{\\rtf", ".rtf"), (b"\xffWPC", ".wpd"), (b"\x31\xbe\0\0", ".wri"), (b"\x32\xbe\0\0", ".wri"), (b"\0\0\x02\0\x06\x04", ".wk1"), (b"\0\0\x02\0\x04\x04", ".wk1"),
          (b"\0\0\x02\0\x20\x51", ".wq1"), (b"\0\0\x02\0\x21\x51", ".wq2"), (b"\0\0\x1a\0", ".wk3"),
          (b"\x09\0\x04\0", ".xls"), (b"\x09\x02\x06\0", ".xls"), (b"\x09\x04\x06\0", ".xls"))
LOCK = threading.Lock()


def _entries(data: bytes) -> list[str]:
    """Namen der obersten Einträge einer alten Office-Datei, klein geschrieben. Eine angehängte Word-Datei macht aus einer Mail keine Word-Datei."""
    from .outlook import streams
    try:
        return [n.split("/")[0].strip("\x05\x03\x01").lower() for n in streams(data)]
    except Exception:  # noqa: BLE001 – beschädigt: dann eben irgendwo in der Datei
        low = data.lower()
        return [n for n, _ in INSIDE if n.encode("utf-16-le") in low]


def old_kind(data: bytes) -> str | None:
    """Was in einer alten Office-Datei wirklich steckt, als Endung."""
    if data[:8] == OLE:
        names = set(_entries(data))
        return next((ext for name, ext in INSIDE if name in names), None)
    return next((ext for start, ext in STARTS if data.startswith(start)), None)


def encrypted(data: bytes) -> bool:
    """Mit Passwort gespeichert? Neue Office-Dateien sind dann von außen eine alte mit einem verschlüsselten Paket, die alten tragen je einen eigenen Vermerk."""
    if data[:8] != OLE:
        return data[:2] == b"PK" and _manifest_locked(data)
    from .outlook import streams
    try:
        got = {n.lower(): v for n, v in streams(data).items()}
    except Exception:  # noqa: BLE001 – beschädigt: dann scheitert erst das Lesen
        return False
    book = got.get("workbook") or got.get("book") or b""
    return "encryptedpackage" in got or "encryptedsummary" in got or bool(got.get("worddocument", b"\0" * 12)[11] & 1) or b"\x2f\0\x36\0\x01\0" in book[:4096]


def _manifest_locked(data: bytes) -> bool:
    try:
        return b"encryption-data" in zipfile.ZipFile(io.BytesIO(data)).read("META-INF/manifest.xml")
    except Exception:  # noqa: BLE001
        return False


def boxed(d: str, *show: str) -> list[str]:
    """Davor gesetzt läuft ein Befehl ohne Netz und sieht von den Dateien des Owners nur den Ordner d, dazu lesend, was in show steht. Leer, wo es das nicht gibt."""
    bwrap = shutil.which("bwrap")
    cmd = [bwrap or "", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", str(Path.home()), "--tmpfs", "/tmp", "--bind", d, d, *(x for s in show for x in ("--ro-bind", s, s)),
           "--unshare-net", "--die-with-parent", "--new-session"]
    return cmd if bwrap and subprocess.run([*cmd, "true"], capture_output=True, timeout=20).returncode == 0 else []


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
        cmd = cmd if snap else [*boxed(d), *cmd]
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
