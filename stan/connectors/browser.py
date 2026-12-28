"""Seiten lesen, die ihren Inhalt erst per Skript aufbauen: ein unsichtbarer Chrome/Chromium lädt sie und gibt den fertigen Text heraus.

- Eigenes leeres Profil je Aufruf: keine Anmeldungen, keine Cookies des Owners.
- Alles läuft durch einen kleinen Filter, der nur öffentliche Adressen über HTTPS durchlässt. Eine fremde Seite kann so weder den
  llama-server noch den WhatsApp-Dienst oder den Router ansprechen.
- Er gibt sich als das aus, was er ist. Seiten, die automatische Besucher ablehnen, bleiben zu.
"""

from __future__ import annotations

import logging
import os
import selectors
import shutil
import socket
import socketserver
import tempfile
import threading
from pathlib import Path
from typing import Callable

from .. import procs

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
                with selectors.DefaultSelector() as ends:  # nicht select(): das bricht ab, sobald im Prozess mehr als 1024 Dateien offen sind
                    ends.register(self.connection, selectors.EVENT_READ, up)
                    ends.register(up, selectors.EVENT_READ, self.connection)
                    while ready := ends.select(30):
                        for key, _ in ready:
                            data = key.fileobj.recv(65536)
                            if not data:
                                return
                            key.data.sendall(data)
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
    with LOCK, _Server(("127.0.0.1", 0), _filter(addresses)) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(prefix="stan-browser-", dir=base, ignore_cleanup_errors=True) as profile:
                cmd = [binary, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions", "--disable-sync", "--mute-audio",
                       "--disable-background-networking", "--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                       f"--user-data-dir={profile}", f"--proxy-server=http://127.0.0.1:{srv.server_address[1]}", "--proxy-bypass-list=<-loopback>",
                       "--blink-settings=imagesEnabled=false", "--virtual-time-budget=10000", *extra, "--dump-dom", url]
                code, out, err = procs.run(cmd, timeout_s)
            if out.strip():
                return out[:MAX_BYTES].decode("utf-8", "replace")
            log.warning("Browser gab nichts aus (Rückgabe %s): %s", code, err[-300:].decode("utf-8", "replace").strip())
        except TimeoutError:
            return None
        except OSError as exc:
            log.info("Browser startet nicht: %s", exc)
        finally:
            srv.shutdown()
    return None
