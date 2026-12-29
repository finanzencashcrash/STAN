"""Lokale Web-UI + interner Sidecar-Endpunkt (FastAPI).

Sicherheit: bindet standardmäßig an 127.0.0.1. GET zeigt nur an, Mutationen nur per POST mit Session + CSRF.
Freigaben werden nie per GET-Link erteilt.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import queue
import threading
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from ..ops.approvals import ApprovalError
from .auth import Sessions, verify_password
from .body import fields, settled

STATIC = Path(__file__).with_name("static")
COOKIE = "stan_session"
INBOUND = {"from": "", "text": "", "message_id": "", "chat_id": "", "reply_jid": "", "is_group": True, "self_chat": True, "probe": True, "quoted": {"text": ""},
           "media": {"filename": "", "data_b64": "", "too_large": True, "voice": True}}  # was der Helfer meldet (sidecar/whatsapp)


def create_app(app, worker=None) -> FastAPI:
    secret = app.cfg.secrets.get("STAN_WEB_SECRET")
    if not secret:
        raise RuntimeError("STAN_WEB_SECRET fehlt in secrets.env – `stan init` ausführen")
    sessions = Sessions(secret, app.cfg.web.session_hours)
    sidecar_token = app.cfg.secrets.get("STAN_SIDECAR_TOKEN", "")
    api = FastAPI(title="STAN", docs_url=None, redoc_url=None, openapi_url=None)

    def require(request: Request, mutate: bool = False) -> str:
        tok = request.cookies.get(COOKIE)
        if not sessions.valid(tok):
            raise HTTPException(401, "nicht angemeldet")
        if mutate and not sessions.csrf_ok(tok, request.headers.get("x-csrf")):
            raise HTTPException(403, "CSRF-Prüfung fehlgeschlagen")
        return tok

    def conv():
        return app.sessions.get_or_create("web", "owner", "owner", "owner")

    @api.get("/", response_class=HTMLResponse)
    def index(request: Request):
        if not sessions.valid(request.cookies.get(COOKIE)):
            return RedirectResponse("/login")
        return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"))

    ICONS = {p.name: p for p in (STATIC / "icons").iterdir()}
    TYPES = {".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}

    @api.get("/icons/{name}")
    def icon(name: str):
        p = ICONS.get(name)
        if not p:
            raise HTTPException(404)
        return Response(p.read_bytes(), media_type=TYPES[p.suffix], headers={"Cache-Control": "max-age=86400"})

    @api.get("/favicon.ico")
    def favicon():
        return icon("favicon.ico")

    @api.get("/manifest.webmanifest")
    def manifest():
        return JSONResponse({"name": "STAN", "short_name": "STAN", "start_url": "/", "display": "standalone",
                             "background_color": "#000000", "theme_color": "#000000",
                             "icons": [{"src": "/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
                                       {"src": "/icons/icon-512.png", "sizes": "512x512", "type": "image/png"}]},
                            media_type="application/manifest+json")

    @api.get("/login", response_class=HTMLResponse)
    def login_page():
        return HTMLResponse((STATIC / "login.html").read_text(encoding="utf-8"))

    @api.post("/login")
    def login(password: str = Form(...)):
        if not app.cfg.web.password_hash:
            return HTMLResponse("Kein Passwort gesetzt. Auf dem Rechner `stan passwd` ausführen.", status_code=403)
        if not verify_password(password, app.cfg.web.password_hash):
            app.audit.write(actor_role="unknown", operation="web.login", scope="owner", status="denied")
            return RedirectResponse("/login?fehler=1", status_code=303)
        tok = sessions.issue()
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(COOKIE, tok, httponly=True, samesite="strict", max_age=app.cfg.web.session_hours * 3600)
        return resp

    @api.post("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    @api.get("/api/session")
    def session_info(request: Request):
        tok = require(request)
        return {"csrf": sessions.csrf(tok), "owner": app.cfg.owner_name}

    @api.get("/api/history")
    def history(request: Request):
        require(request)
        c = conv()
        return {"messages": app.sessions.history(c.conv_id, 60), "working_set": c.working_set}

    @api.post("/api/chat")
    async def chat(request: Request, text: str = Form(""), files: list[UploadFile] = File(default=[])):
        require(request, mutate=True)
        attachments = [(f.filename or "datei", await f.read()) for f in files]
        q: queue.Queue = queue.Queue()

        def work():
            try:
                c = conv()
                with app.channels.turn(f"{c.channel}:{c.peer}"):  # zwei Fenster, ein Gespräch: nacheinander
                    reply = app.agent.handle(c, text, attachments, on_token=lambda t: q.put(("token", t) if t is not None else ("neu", "")))
                if reply.files:
                    reply.text += "\n\nDateien abgelegt: " + ", ".join(app.finance.export(c.scope, reply.files))
                q.put(("done", {"text": reply.text, "stats": reply.stats, "steps": reply.steps}))
            except Exception as exc:  # pragma: no cover
                q.put(("done", {"text": f"Fehler: {exc}", "stats": "", "steps": []}))

        threading.Thread(target=work, daemon=True).start()

        async def stream():
            while True:
                try:
                    kind, data = await asyncio.to_thread(q.get, True, 1800)
                except Exception:
                    break
                yield f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                if kind == "done":
                    break

        return StreamingResponse(stream(), media_type="text/event-stream")

    @api.post("/api/reset")
    def reset(request: Request):
        require(request, mutate=True)
        app.sessions.reset(conv().conv_id)
        return {"ok": True}

    @api.get("/api/documents")
    def documents(request: Request):
        require(request)
        return {"documents": app.documents.list("owner", include_superseded=True)}

    @api.get("/api/documents/{doc_id}")
    def document(request: Request, doc_id: str, locator: str | None = None):
        require(request)
        m = app.documents.manifest("owner", doc_id.upper())
        if not m:
            raise HTTPException(404)
        tables = []
        for ds_id in m.get("dataset_ids") or []:
            ds = app.tables.get("owner", ds_id)
            if ds:
                tables.append({"id": ds_id, "describe": ds.describe(), "sample": app.tables.sample("owner", ds, 20)})
        return {"manifest": m, "source": app.documents.read_locator("owner", doc_id, locator, 20000), "tables": tables}

    @api.get("/api/documents/{doc_id}/file")
    def document_file(request: Request, doc_id: str):
        require(request)
        try:
            name, data = app.documents.original("owner", doc_id.upper())
        except Exception:
            raise HTTPException(404)
        from urllib.parse import quote
        return Response(data, media_type="application/octet-stream",  # nie im Browser ausführen
                        headers={"content-disposition": f"attachment; filename*=UTF-8''{quote(name)}", "x-content-type-options": "nosniff"})

    @api.post("/api/documents/{doc_id}/alias")
    async def alias(request: Request, doc_id: str):
        require(request, mutate=True)
        body = await fields(request, {"alias": ""}, need=("alias",))
        res = app.executor.run("document.set_meta", {"document_id": doc_id.upper(), "aliases": [body["alias"]]}, role="owner")
        return {"status": res.status, "message": res.message}

    @api.get("/api/approvals")
    def approvals(request: Request):
        require(request)
        return {"pending": [a.__dict__ for a in app.approvals.pending()]}

    @api.post("/api/approvals/{approval_id}")
    async def decide(request: Request, approval_id: str):
        require(request, mutate=True)
        body = await fields(request, {"approve": True, "payload_sha256": ""}, need=("approve",))
        approve = body["approve"]
        try:
            a = app.approvals.decide(approval_id, approve=approve, actor_id="web:owner", channel="web_session",
                                     expected_payload_sha256=body.get("payload_sha256"))
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc
        text, action, res = await asyncio.to_thread(app.agent.settle, a, approve)
        c = app.channels.asked_in(a.short_code)
        if c:  # sonst hielte das Modell die Freigabe im Gespräch noch für offen
            app.sessions.add(c.conv_id, "assistant", text, {"actions": [action], "announce": False, "notice": True})
        if not approve:
            return {"status": "denied"}
        from ..services import job
        how = app.approvals.resumes(a.approval_id)
        if c and res.ok and how:
            def go_on():
                if job.go_on(app, [a.approval_id], text):
                    return
                r = app.agent.carry_on(c, a.summary, "fremd" in how, "+pc" in how)
                if c.channel == "whatsapp" or r.files:
                    app.channels.notify_owner(r.text, files=r.files, remember=False)
            threading.Thread(target=go_on, daemon=True, name="carry-on").start()
        return {"status": res.status, "message": res.message, "data": res.data}

    @api.get("/api/status")
    def status(request: Request):
        require(request)
        from ..services.cockpit import status as st
        return JSONResponse(json.loads(json.dumps(st(app), default=str)))

    @api.post("/api/stop")
    async def stop(request: Request):
        require(request, mutate=True)
        body = await fields(request, {"active": True, "reason": ""}, need=("active",))
        if body["active"]:
            app.executor.run("stop.set", {"reason": body.get("reason", "Web-UI"), "actor": "web"}, role="owner")
        else:
            app.executor.run("stop.clear", {}, role="owner")
        return {"stop": app.stop.active()}

    @api.get("/api/whatsapp/qr")
    def wa_qr(request: Request):
        require(request)
        wa = app.channels.get("whatsapp")
        if not wa:
            return {"state": "deaktiviert", "qr": None}
        try:
            return wa.qr()
        except Exception as exc:
            return {"state": f"Sidecar nicht erreichbar: {exc}", "qr": None}

    @api.post("/internal/whatsapp/inbound")
    async def wa_inbound(request: Request):
        client = request.client.host if request.client else ""
        if client not in ("127.0.0.1", "::1"):
            raise HTTPException(403)
        if not sidecar_token or not hmac.compare_digest(request.headers.get("x-stan-token", ""), sidecar_token):
            raise HTTPException(401)
        wa = app.channels.get("whatsapp")
        if not wa:
            raise HTTPException(503, "WhatsApp deaktiviert")
        payload = await fields(request, INBOUND, need=("from",), most=(app.cfg.whatsapp.max_media_mb * 2 + 8) * 1024 * 1024)
        accepted = await asyncio.to_thread(wa.concerns if payload.get("probe") else wa.handle_inbound, payload)
        return {"accepted": accepted}

    return settled(api)
