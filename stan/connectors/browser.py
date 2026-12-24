"""Seiten lesen, die ihren Inhalt erst per Skript aufbauen: ein unsichtbarer Chrome/Chromium lädt sie und gibt den fertigen Text heraus.

- Eigenes leeres Profil je Aufruf: keine Anmeldungen, keine Cookies des Owners.
- Alles läuft durch einen kleinen Filter, der nur öffentliche Adressen über HTTPS durchlässt. Eine fremde Seite kann so weder den
  llama-server noch den WhatsApp-Dienst oder den Router ansprechen.
- Er gibt sich als das aus, was er ist. Seiten, die automatische Besucher ablehnen, bleiben zu.
"""

from __future__ import annotations

import logging
import os
import select
import shutil
import socket
import socketserver
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Callable

log = logging.getLogger("stan.browser")

NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge", "brave-browser")
MAX_BYTES = 8 * 1024 * 1024
LOCK = threading.Lock()  # einer nach dem anderen: Das Modell braucht den Arbeitsspeicher


def find() -> str | None:
    for n in NAMES:
        p = shutil.which(n) or (f"/snap/bin/{n}" if Path(f"/snap/bin/{n}").exists() else None)
        if p:
            return p
    return None


def _filter(addresses: Callable[[str], list[str]]):
    class Handler(socketserver.StreamRequestHandler):
        timeout = 30

        def handle(self):
            try:
                method, target, _ = self.rfile.readline(4096).decode("latin-1").split(" ", 2)
                while self.rfile.readline(8192).strip():
                    pass
                host, _, port = target.rpartition(":")
                if method != "CONNECT" or port != "443":
                    raise PermissionError(target)
                ips = addresses(host.strip("[]"))  # geprüft wird genau die Adresse, zu der danach verbunden wird
                up = socket.create_connection((ips[0], 443), timeout=15)
            except Exception as exc:
                log.debug("gesperrt: %s", exc)
                self.wfile.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            with up:
                self.wfile.write(b"HTTP/1.1 200 OK\r\n\r\n")
                pair = {self.connection: up, up: self.connection}
                while True:
                    ready, _, _ = select.select(list(pair), [], [], 30)
                    if not ready:
                        return
                    for s in ready:
                        data = s.recv(65536)
                        if not data:
                            return
                        pair[s].sendall(data)
    return Handler


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):  # abgerissene Verbindungen sind beim Schließen normal
        pass


def render(url: str, addresses: Callable[[str], list[str]], *, binary: str | None = None, timeout_s: int = 40, extra: tuple = ()) -> str | None:
    """HTML nach Ausführung der Skripte. None, wenn kein Browser da ist oder er nicht antwortet."""
    binary = binary or find()
    if not binary or not url.startswith("https://"):
        return None
    # Snap-Programme sehen /tmp nicht, nur ihren eigenen Ordner
    base = Path.home() / "snap/chromium/common" if "/snap/" in os.path.realpath(binary) or binary.startswith("/snap/") else None
    if base:
        base.mkdir(parents=True, exist_ok=True)
    with LOCK, _Server(("127.0.0.1", 0), _filter(addresses)) as srv, \
            tempfile.TemporaryDirectory(prefix="stan-browser-", dir=base, ignore_cleanup_errors=True) as profile:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        cmd = [binary, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions", "--disable-sync", "--mute-audio",
               "--disable-background-networking", "--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
               f"--user-data-dir={profile}", f"--proxy-server=http://127.0.0.1:{srv.server_address[1]}", "--proxy-bypass-list=<-loopback>",
               "--blink-settings=imagesEnabled=false", "--virtual-time-budget=10000", *extra, "--dump-dom", url]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, start_new_session=True)
            try:
                out, _ = proc.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                import signal
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
                return None
        except OSError as exc:
            log.info("Browser startet nicht: %s", exc)
            return None
        finally:
            srv.shutdown()
    return out[:MAX_BYTES].decode("utf-8", "replace") if out else None
