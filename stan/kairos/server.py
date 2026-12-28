"""Empfang für Kairos – nur im Tailscale-Netz, nur mit Token.

Läuft als eigener kleiner Server neben der Web-UI (die bleibt auf 127.0.0.1). Doppelt abgesichert:
Absender muss aus dem Tailnet (100.64.0.0/10, fd7a:115c:a1e0::/48) oder von 127.0.0.1 kommen, und das
Bearer-Token muss stimmen. Kein Inhalt wird geloggt.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import shutil
import subprocess

from fastapi import FastAPI, HTTPException, Request

from ..web.body import fields, settled
from .store import SNAPSHOT

log = logging.getLogger("stan.kairos")
TAILNET = [ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48")]


def ip_allowed(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_loopback or any(a in n for n in TAILNET)


def token(app) -> str:
    return (getattr(app.cfg, "secrets", None) or {}).get("STAN_KAIROS_TOKEN") or os.environ.get("STAN_KAIROS_TOKEN", "")


def tailscale_ip() -> str | None:
    exe = shutil.which("tailscale")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=5).stdout.split()
        return out[0] if out and ip_allowed(out[0]) else None
    except Exception:
        return None


def create_api(app):
    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def check(request: Request) -> None:
        peer = request.client.host if request.client else ""
        if not ip_allowed(peer):
            raise HTTPException(403, "nur im Tailscale-Netz")
        tok = token(app)
        got = request.headers.get("authorization", "")
        if not tok or not hmac.compare_digest(got.encode(), f"Bearer {tok}".encode()):
            raise HTTPException(401, "Token falsch")

    @api.get("/kairos/v1/ping")
    def ping(request: Request):
        check(request)
        return {"ok": True, "name": "STAN"}

    @api.post("/kairos/v1/snapshot")
    async def snapshot(request: Request):
        check(request)
        data = await fields(request, SNAPSHOT)
        if data.get("version") != 1:
            raise HTTPException(400, "unbekannte Version")
        app.kairos.store.put_snapshot(data)
        log.info("Kairos-Stand empfangen (%d Aufgaben)", len(data.get("tasks") or []))
        return {"ok": True}

    @api.get("/kairos/v1/outbox")
    def outbox(request: Request):
        check(request)
        return {"items": app.kairos.store.pending_items()}

    @api.post("/kairos/v1/outbox/ack")
    async def ack(request: Request):
        check(request)
        data = await fields(request, {"acks": [{"id": "", "inboxIds?": [""]}]})
        n = app.kairos.store.ack(data.get("acks") or [])
        return {"ok": True, "acked": n}

    return settled(api)
