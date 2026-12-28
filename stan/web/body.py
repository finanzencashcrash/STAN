"""Was von außen kommt, wird hier gelesen und nur hier: Danach hat jede Angabe die Form, auf die sich das Programm verlässt. Unbrauchbares bekommt eine Antwort, warum, keinen Absturz."""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from ..paths import PathViolation
from ..util import reason, shaped

log = logging.getLogger("stan.web")
MOST = 4 * 1024 * 1024


async def fields(request: Request, form: dict, need: tuple[str, ...] = (), most: int = MOST) -> dict[str, Any]:
    """Angaben einer Anfrage. form: die Form an einem Beispiel (util.shaped); need: ohne die geht es nicht."""
    raw = await request.body()
    if len(raw) > most:
        raise HTTPException(413, "zu groß")
    try:
        got = json.loads(raw or b"{}")
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "kein JSON") from exc
    if not isinstance(got, dict):
        raise HTTPException(400, "Objekt erwartet")
    got, bad = shaped(got, form)
    if gone := [k for k in need if got.get(k) is None]:
        raise HTTPException(400, f"„{gone[0]}“ fehlt oder passt nicht" + (f" ({bad[0]})" if bad else ""))
    if bad:
        log.info("Anfrage an %s mit unbrauchbaren Angaben, die fehlen jetzt: %s", request.url.path, "; ".join(bad[:5]))
    return got


def settled(api: FastAPI) -> FastAPI:
    """Was trotzdem schiefgeht, endet mit einer lesbaren Antwort und einem Eintrag im Protokoll (daraus wird ein Vorfall, services/control.py)."""
    @api.exception_handler(PathViolation)
    async def nowhere(request: Request, exc: PathViolation):
        return JSONResponse({"detail": str(exc)}, 400)

    @api.exception_handler(Exception)
    async def broken(request: Request, exc: Exception):
        log.error("Anfrage an %s gescheitert: %s", request.url.path, type(exc).__name__, exc_info=exc)
        return JSONResponse({"detail": reason(exc)}, 500)
    return api
