"""Kommandozeile `stan`."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import secrets
import statistics
import sys
import time
from pathlib import Path

from .config import DEFAULT_CONFIG, DEFAULT_CONFIG_YAML, load_config
from .util import atomic_write_text, reason


def _app(args, **kw):
    from .app import App
    return App.from_config(args.config, args.root, **kw)


def _settings(path: Path, text: str) -> None:
    """Einstellungen und Zugangsdaten: ganz oder gar nicht, und nur für den Owner lesbar. Eine Verknüpfung bleibt eine."""
    atomic_write_text(Path(os.path.realpath(path)), text, mode=0o600)


def cmd_init(args) -> int:
    cfg_path = Path(args.config or os.environ.get("STAN_CONFIG") or DEFAULT_CONFIG).expanduser()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg_path.parent, 0o700)
    if not cfg_path.exists():
        text = DEFAULT_CONFIG_YAML
        if args.root:
            text = text.replace("root: ~/stan-data", f"root: {args.root}")
        _settings(cfg_path, text)
        print(f"Konfiguration angelegt: {cfg_path}")
    sec = cfg_path.parent / "secrets.env"
    existing = sec.read_text(encoding="utf-8") if sec.exists() else ""
    lines = []
    for key in ("STAN_WEB_SECRET", "STAN_SIDECAR_TOKEN"):
        if f"{key}=" not in existing:
            lines.append(f"{key}={secrets.token_urlsafe(32)}")
    if "STAN_NTFY_TOPIC=" not in existing:
        # ntfy-Topics sind öffentlich adressierbar – ein zufälliger Name ist das Geheimnis
        lines.append(f"STAN_NTFY_TOPIC=stan-{secrets.token_hex(12)}")
    if lines:
        _settings(sec, "".join(x + "\n" for x in [*existing.splitlines(), *lines]))
        print(f"Secrets ergänzt: {sec}")
    os.chmod(sec, 0o600)
    cfg = load_config(cfg_path, args.root)
    from .bootstrap import init_root
    created = init_root(cfg.root)
    print(f"ROOT: {cfg.root} ({len(created)} Dateien neu angelegt, bestehende unverändert)")
    print("Nächste Schritte: `stan passwd`, llama-server starten (deploy/), `stan doctor`, `stan serve`.")
    return 0


def cmd_passwd(args) -> int:
    from .web.auth import hash_password
    import re
    cfg = load_config(args.config, args.root)
    pw = getpass.getpass("Neues Web-Passwort: ")
    if len(pw) < 10:
        print("Mindestens 10 Zeichen.")
        return 1
    if pw != getpass.getpass("Wiederholen: "):
        print("Stimmt nicht überein.")
        return 1
    h = hash_password(pw)
    text = cfg.config_path.read_text(encoding="utf-8")
    if re.search(r"(?m)^\s*password_hash:.*$", text):
        text = re.sub(r"(?m)^(\s*)password_hash:.*$", lambda m: f"{m.group(1)}password_hash: \"{h}\"", text, count=1)
    else:
        text += f"\nweb:\n  password_hash: \"{h}\"\n"
    _settings(cfg.config_path, text)
    print("Passwort gesetzt.")
    return 0


def cmd_serve(args) -> int:
    import uvicorn
    from .services.worker import Worker
    from .web.server import create_app
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from . import wache
    from .ops.work import duty, first_time
    wache.load_all()
    app = _app(args)
    if app.cfg.whatsapp.enabled:
        from .channels.whatsapp import WhatsAppChannel
        app.channels.register("whatsapp", WhatsAppChannel(app))
    app.warm_done = False
    app.selfcheck.watch_logs()
    app.live = True
    worker = Worker(app)
    worker.start()
    if n := app.channels.resume():
        logging.info("%s unbeantwortete Nachricht(en) von vor dem Neustart wieder aufgenommen", n)
    import threading
    from .services import heal
    ending = threading.Event()
    threading.Thread(target=heal.guard, args=(app, ending), name="stan-waechter", daemon=True).start()

    def watch() -> None:
        for why in wache.finish(app.cfg.root / wache.ROOM):
            logging.warning("Eine unterbrochene Änderung am eigenen Programm wurde verworfen: %s", why)
        wache.proven(ending)
    threading.Thread(target=watch, name="stan-wache", daemon=True).start()

    def rescued(why: str, when: str) -> None:
        with duty(app):
            if first_time(app, f"gerettet:{when}"):
                app.channels.notify_owner(f"Die zuletzt eingespielte Fassung von mir war kaputt ({why}). Ich laufe wieder mit der letzten, die funktioniert hat.", push="STAN: Wieder da")
    wache.report(rescued)
    from .llm import warm
    threading.Thread(target=warm.startup, args=(app,), name="stan-warmup", daemon=True).start()
    api = create_app(app, worker)
    if app.cfg.kairos.enabled:
        _start_kairos_server(app)
    host = args.host or app.cfg.web.host
    if host not in ("127.0.0.1", "localhost", "::1"):
        logging.warning("Web-UI lauscht auf %s – nur in vertrauenswürdigem Netz verwenden!", host)
    try:
        uvicorn.run(api, host=host, port=args.port or app.cfg.web.port, log_level="warning")
    finally:
        ending.set()
        worker.stop()
        for name in list(app.extensions.links):
            app.extensions.stop(name)
        warm.save_all(app, wait_s=30)
    return 0


def _start_kairos_server(app) -> None:
    """Empfang für Kairos nur auf der Tailscale-Adresse (nie 0.0.0.0)."""
    import threading
    import uvicorn
    from .kairos.server import create_api, ip_allowed, tailscale_ip, token
    host = app.cfg.kairos.host or tailscale_ip()
    if not host or not ip_allowed(host):
        logging.warning("Kairos: keine Tailscale-Adresse gefunden (tailscale ip -4) – Empfang aus. kairos.host setzen?")
        return
    if not token(app):
        logging.warning("Kairos: STAN_KAIROS_TOKEN fehlt – `stan kairos token` ausführen")
        return
    srv = uvicorn.Server(uvicorn.Config(create_api(app), host=host, port=app.cfg.kairos.port, log_level="warning"))
    srv.install_signal_handlers = lambda: None
    threading.Thread(target=srv.run, name="stan-kairos", daemon=True).start()
    logging.info("Kairos-Empfang auf http://%s:%s", host, app.cfg.kairos.port)


def cmd_kairos(args) -> int:
    from .kairos.server import tailscale_ip, token
    from .kairos.service import new_token
    app = _app(args)
    if args.action == "token":
        sec = app.cfg.config_path.parent / "secrets.env"
        lines = sec.read_text().splitlines() if sec.exists() else []
        tok = new_token()
        lines = [ln for ln in lines if not ln.startswith("STAN_KAIROS_TOKEN=")] + [f"STAN_KAIROS_TOKEN={tok}"]
        _settings(sec, "\n".join(lines) + "\n")
        ip = app.cfg.kairos.host or tailscale_ip()
        print("Neues Token (in Kairos → Einstellungen → STAN einfügen):\n")
        print(f"  {tok}\n")
        print(f"Adresse für Kairos: http://{ip or '<Tailscale-IP>'}:{app.cfg.kairos.port}")
        print("Danach: kairos.enabled: true in stan.yaml und `systemctl --user restart stan`.")
        return 0
    age = app.kairos.store.age_hours()
    print(f"Kairos: {'an' if app.cfg.kairos.enabled else 'aus'} · Tailscale-IP: {app.cfg.kairos.host or tailscale_ip() or 'nicht gefunden'}"
          f" · Token: {'✓' if token(app) else '✗'}")
    print("Letzter Stand: " + ("keiner" if age is None else f"vor {age:.1f} h") + f" · Warteschlange: {app.kairos.store.queued_count()}")
    return 0


def cmd_extension(args) -> int:
    """Angebundene Programme (MCP): was eingetragen ist, und Zugänge, die nicht in den Chat gehören."""
    import re
    app = _app(args)
    ext = app.extensions
    if args.action == "schluessel":
        if not args.name or not re.fullmatch(r"[A-Z][A-Z0-9_]{2,60}", args.name):
            print("Aufruf: stan erweiterung schluessel NAME (den Namen nennt dir STAN)")
            return 1
        import getpass
        value = getpass.getpass(f"{args.name} (Eingabe bleibt unsichtbar): ").strip()
        if not value or "\n" in value:
            print("Nichts gespeichert.")
            return 1
        sec = app.cfg.secrets_path
        lines = [ln for ln in (sec.read_text(encoding="utf-8").splitlines() if sec.exists() else []) if not ln.startswith(f"{args.name}=")]
        _settings(sec, "\n".join([*lines, f"{args.name}={value}"]) + "\n")
        print("Gespeichert. Sag STAN, dass er es noch einmal versuchen soll.")
        return 0
    entries = ext.entries()
    print("\n".join(f"{n}: {e.get('zweck') or e.get('url') or ' '.join([e.get('command', ''), *e.get('args', [])])}" + (f"  (fehlt: {', '.join(m)})" if (m := ext.missing(e)) else "")
                    + ("  (ohne Rückfrage)" if e.get("frei") else "") for n, e in entries.items()) or "Noch nichts angebunden. Sag STAN im Chat, welchen Dienst er nutzen soll.")
    return 0


def cmd_eval(args) -> int:
    """Durchläufe mit dem echten Modell in einer Wegwerf-Umgebung; eigene Daten bleiben unberührt."""
    from .config import load_config
    if args.denken:
        from .puzzles import run
        run(load_config(args.config, args.root), args.denken, args.verbose)
        return 0
    from .evaluate import run
    return run(load_config(args.config, args.root), args.nr or None, args.verbose)


def cmd_chat(args) -> int:
    app = _app(args)
    conv = app.sessions.get_or_create("cli", getpass.getuser(), "owner", "owner")
    print("STAN-Chat (Ctrl-D zum Beenden, /hilfe für Befehle). Dateien: @/pfad/zur/datei.pdf Frage …")
    while True:
        try:
            line = input("\nDu> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        attachments, words = [], []
        for w in line.split():
            if w.startswith("@") and Path(w[1:]).expanduser().is_file():
                p = Path(w[1:]).expanduser()
                attachments.append((p.name, p.read_bytes()))
            else:
                words.append(w)
        print("STAN> ", end="", flush=True)
        streamed = []
        reply = app.agent.handle(conv, " ".join(words), attachments,
                                 on_token=lambda t: (streamed.append(t), print(t, end="", flush=True)))
        if not streamed or reply.text.strip() != "".join(streamed).strip():
            if streamed:
                print()
            print(reply.text)
        if reply.files:
            print("  Dateien:", ", ".join(app.finance.export(conv.scope, reply.files)))
        if reply.stats:
            print(f"\n  [{reply.stats}; {len(reply.steps)} Werkzeugschritte]")


def cmd_ask(args) -> int:
    app = _app(args)
    conv = app.sessions.get_or_create("cli", f"ask-{getpass.getuser()}", "owner", "owner")
    if args.fresh:
        app.sessions.reset(conv.conv_id)
    atts = [(Path(f).name, Path(f).read_bytes()) for f in args.file or []]
    reply = app.agent.handle(conv, " ".join(args.text), atts)
    print(reply.text)
    if reply.files:
        print("Dateien:", ", ".join(app.finance.export(conv.scope, reply.files)))
    if reply.stats:
        print(f"[{reply.stats}]", file=sys.stderr)
    return 0


def cmd_import(args) -> int:
    app = _app(args)
    rc = 0
    for f in args.files:
        p = Path(f).expanduser()
        q = app.documents.receive(args.scope, p.name, p.read_bytes(), {"channel": "cli", "path": str(p)})
        res = app.executor.run("document.ingest", {"quarantine_ref": q, **({"aliases": [args.alias]} if args.alias else {})},
                               scope=args.scope, role="owner")
        if res.ok:
            d = res.data
            print(f"{p.name}: [{d['document_id']}] {d['title']} status={d['status']} tabellen={d['dataset_ids']}"
                  + (" (Duplikat)" if d["duplicate"] else "") + (f" ersetzt {d['supersedes']}" if d.get("supersedes") else ""))
        else:
            print(f"{p.name}: {res.status} {res.message}")
            rc = 1
    return rc


def cmd_docs(args) -> int:
    app = _app(args)
    for m in app.documents.list(args.scope, include_superseded=args.all):
        print(app.documents.catalog_line(m) + (f"  [ersetzt durch {m['superseded_by']}]" if m.get("superseded_by") else ""))
    return 0


def cmd_search(args) -> int:
    app = _app(args)
    for h in app.search(args.scope).search(" ".join(args.query), k=args.k):
        print(f"[{h.cite()}] ({h.source_type}, {h.score:.3f}) {h.title}\n    {h.text[:200].replace(chr(10), ' ')}")
    return 0


def cmd_sql(args) -> int:
    app = _app(args)
    res = app.tables.query(args.scope, [args.dataset], args.sql)
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_status(args) -> int:
    from .services.cockpit import status_text, write_status_file
    app = _app(args)
    print(status_text(app))
    if args.write:
        write_status_file(app)
    return 0


def cmd_approvals(args) -> int:
    app = _app(args)
    if args.code:
        a = app.approvals.by_code(args.code)
        if not a:
            print("Kein offener Code.")
            return 1
        print(f"{a.summary}\n{a.preview}")
        if not args.yes and input("Freigeben? [j/N] ").strip().lower() not in ("j", "ja", "y"):
            app.approvals.decide(a.approval_id, approve=False, actor_id=f"cli:{getpass.getuser()}", channel="cli_local")
            print("Abgelehnt.")
            return 0
        a = app.approvals.decide(a.approval_id, approve=True, actor_id=f"cli:{getpass.getuser()}", channel="cli_local")
        p = a.payload
        res = app.executor.run(p["operation"], p["args"], scope=p["scope"], role="runtime", approval_id=a.approval_id)
        print(res.status, res.message, res.data or "")
        return 0
    for a in app.approvals.pending():
        print(f"[{a.short_code}] {a.summary} (bis {a.expires_at})\n{a.preview}\n")
    return 0


def cmd_stop(args) -> int:
    app = _app(args)
    app.executor.run("stop.set", {"reason": " ".join(args.reason) or "CLI", "actor": "cli"}, role="owner")
    print("STOP aktiv.")
    return 0


def cmd_resume(args) -> int:
    app = _app(args)
    app.executor.run("stop.clear", {}, role="owner")
    print("STOP aufgehoben.")
    return 0


def cmd_reindex(args) -> int:
    app = _app(args)
    print(app.executor.run("search.rebuild", {}, scope=args.scope, role="owner").data)
    return 0


def cmd_compile(args) -> int:
    from .documents.compiler import compile_document
    app = _app(args)
    print(compile_document(app, args.scope, args.document_id.upper()))
    return 0


def cmd_worker(args) -> int:
    from .services.worker import Worker
    app = _app(args)
    w = Worker(app)
    for _ in range(args.ticks):
        w.tick()
    print(app.ledger.counts())
    return 0


def cmd_backup(args) -> int:
    from .services import backup
    app = _app(args)
    try:
        if args.action == "check":
            print("Backupziel ok:", backup.check_target(app))
        elif args.action == "run":
            res = app.executor.run("backup.run", {}, role="owner")
            print(res.status, res.message, json.dumps(res.data, ensure_ascii=False, indent=2) if res.data else "")
        elif args.action == "restore-test":
            print(backup.restore_test(app, args.target))
    except backup.BackupError as exc:
        print("Fehler:", exc)
        return 1
    return 0


def cmd_briefing(args) -> int:
    from .services.briefing import build_briefing
    print(build_briefing(_app(args)))
    return 0


def cmd_reflection(args) -> int:
    from .services.reflection import write_reflection
    print("Bericht:", write_reflection(_app(args)))
    return 0


def cmd_google(args) -> int:
    from .connectors.google import GoogleError
    app = _app(args)
    g = app.google
    try:
        if args.action == "login":
            if not app.cfg.google.enabled:
                print("Hinweis: google.enabled ist in stan.yaml noch false – nach dem Login auf true setzen.")
            res = g.login(open_browser=not args.no_browser)
            print("✓ Google verbunden. Rechte:", ", ".join(x.rsplit("/", 1)[-1] for x in res["scopes"]))
        elif args.action == "logout":
            g.logout()
            print("Google-Verbindung entfernt.")
        else:
            print(f"aktiviert: {app.cfg.google.enabled} · Stufe: {app.cfg.google.stage} · "
                  f"Client: {'✓' if g.client_file.exists() else '✗ ' + str(g.client_file)} · "
                  f"Token: {'✓' if g.token_file.exists() else '✗ (stan google login)'}")
            if g.connected():
                ms = g.mail_list("in:inbox", 3)
                print(f"Gmail ✓ ({len(ms)} Mails gelesen)")
                print(f"Kalender ✓ ({len(g.today_and_tomorrow())} Termine heute/morgen)")
    except GoogleError as exc:
        print("Fehler:", exc)
        return 1
    return 0


def cmd_cards(args) -> int:
    app = _app(args)
    if args.action == "make":
        if not args.document_id:
            print("Nutzung: stan cards make D3")
            return 1
        ids = app.learning.generate(args.scope, args.document_id.upper(), args.max)
        print(f"{len(ids)} Karten erstellt: {', '.join(ids[:20])}{' …' if len(ids) > 20 else ''}")
    elif args.action == "export":
        out = Path(args.file or "lernkarten.tsv")
        docs = [args.document_id.upper()] if args.document_id else None
        out.write_text(app.learning.export_tsv(args.scope, docs), encoding="utf-8")
        print(f"Exportiert nach {out} (Tab-getrennt, z. B. in Anki importierbar)")
    else:
        st = app.learning.stats(args.scope)
        for d in st["stapel"]:
            print(f"{d['document_id']:>5}  {d['deck'][:40]:40}  {d['n']:4} Karten  {d['faellig'] or 0:4} fällig")
        print(f"fällig gesamt: {st['fällig_gesamt']}")
    return 0


QUESTIONS = [
    ("name", "Wie soll STAN dich nennen?"),
    ("current_situation", "Aktuelle Situation in 1–2 Sätzen (Studium/Job/Wohnort …)?"),
    ("goals", "Deine wichtigsten Ziele (mit ; trennen)?"),
    ("communication_style", "Wie soll STAN kommunizieren (z. B. direkt, knapp, Du-Form)?"),
    ("decision_principles", "Entscheidungsprinzipien (mit ; trennen, optional)?"),
]


def cmd_identity(args) -> int:
    app = _app(args)
    print("Identität aufbauen. Leer lassen = überspringen. Nur was du hier eingibst, wird gespeichert.")
    for key, q in QUESTIONS:
        ans = input(f"{q}\n> ").strip()
        if not ans:
            continue
        val = [x.strip() for x in ans.split(";") if x.strip()] if key in ("goals", "decision_principles") else ans
        res = app.executor.run("identity.set", {"key": key, "value": val}, role="owner")
        print("  gespeichert" if res.ok else f"  {res.message}")
    app.executor.run("identity.set", {"key": "status", "value": "confirmed"}, role="owner")
    return 0


def _node_path() -> str:
    from .connectors.extensions import node_path
    return node_path()


def cmd_doctor(args) -> int:
    import shutil
    app = _app(args)
    ok = True
    print(f"Konfiguration: {app.cfg.config_path} {'✓' if app.cfg.config_path.exists() else '✗ fehlt (stan init)'}")
    print(f"ROOT: {app.cfg.root}")
    h = app.llm.health()
    print(f"llama-server {app.cfg.llm.base_url}: {'✓' if h.get('ok') else '✗'} {h.get('status')} n_ctx={h.get('n_ctx')}")
    ok &= bool(h.get("ok"))
    if h.get("n_ctx") and h["n_ctx"] < app.cfg.agent.history_tokens + app.cfg.agent.context_tokens + app.cfg.llm.max_answer_tokens + 2000:
        print("  ⚠ Kontext pro Slot klein für die eingestellten Budgets (agent.* / llm.context_tokens prüfen)")
    if app.cfg.embed.enabled:
        print(f"Embedding-Server: {'✓' if app.embedder.health() else '✗'}")
    print(f"Web-Passwort: {'✓' if app.cfg.web.password_hash else '✗ (stan passwd)'}")
    print(f"Secrets: {'✓' if app.cfg.secrets.get('STAN_WEB_SECRET') else '✗ (stan init)'}")
    from .documents import ocr
    print(f"OCR (Scans/Fotos): {'✓ ' + ocr.engine() if ocr.engine() else '– fehlt (deploy/ocr.sh)'}")
    for tool, why in (("borg", "Backup"), ("node", "WhatsApp-Sidecar"),
                      ("ffmpeg", "Sprachantworten"), (app.cfg.voice.piper_bin, "Sprachantworten (Piper)")):
        print(f"{tool}: {'✓' if shutil.which(tool) else '– nicht installiert'} ({why})")
    g = app.cfg.google
    print(f"Google (Gmail/Kalender): {'aus' if not g.enabled else ('✓ verbunden, Stufe ' + g.stage) if app.google.connected() else '✗ nicht angemeldet (stan google login)'}")
    o = app.cfg.online
    print(f"Websuche: {o.searxng_url or 'aus'} · Wetter: {o.weather_place or 'aus'} · Newsfeeds: {len(o.news_feeds)}")
    from .connectors import browser
    node = shutil.which("node", path=_node_path())
    print(f"Webseiten bedienen: {'✓' if node and browser.find() else '– Node 20 fehlt' if not node else '✓ (Browser wird beim ersten Mal geladen)'} · Erweiterungen: {', '.join(app.extensions.entries()) or 'keine'}")
    v = app.cfg.voice
    print(f"Sprachnachrichten: Transkription {'✓' if app.voice.can_transcribe() else '– aus/fehlt (pip install stan[stt])'}"
          f" · Sprachantwort {'✓' if app.voice.can_speak() else 'aus' if not v.reply_with_voice else '✗ Piper/Modell/ffmpeg fehlt'}")
    if app.cfg.vision.enabled:
        try:
            import httpx
            vok = httpx.get(app.cfg.vision.base_url.rstrip("/") + "/health", timeout=3).status_code == 200
        except Exception:
            vok = False
        print(f"Vision-Server {app.cfg.vision.base_url}: {'✓' if vok else '✗ (systemctl --user start stan-vision)'}")
    print(f"Handy-Push (ntfy): {'✓ ' + app.cfg.notify.ntfy_url if app.push.enabled else 'aus'}")
    print(f"Audit-Kette: {'✓' if app.audit.verify_chain()[0] else '✗ gebrochen'}")
    print(f"STOP: {'AKTIV' if app.stop.active() else 'aus'}")
    return 0 if ok else 1


BENCH_CASES = [
    ("gruß", "Hallo, wie geht's?"),
    ("kurz", "kurz: Was ist ein Kapitalwert?"),
    ("rechnen", "Berechne den NPV bei 5 % für -1000, 300, 400, 500."),
    ("wissen", "Was steht in meinen Dokumenten zu Stakeholdern?"),
]


def _speed(calls: list[dict]) -> dict:
    """Aus den Messwerten der Modellaufrufe: Einlese- und Schreibtempo, Cache-Anteil."""
    prompt = sum(c["prompt"] for c in calls)
    cached = sum(c["cached"] for c in calls)
    return {"aufrufe": len(calls), "prompt": prompt, "cache_pct": round(100 * cached / prompt) if prompt else 0}


def cmd_push(args) -> int:
    """Handy-Push einschalten und ausprobieren."""
    import re
    cfg = load_config(args.config, args.root)
    if not cfg.secrets.get("STAN_NTFY_TOPIC"):
        print("Es fehlt noch ein Kanalname. Einmal `stan init` ausführen, dann erneut `stan push`.")
        return 1
    if not cfg.notify.ntfy_url:
        text = cfg.config_path.read_text(encoding="utf-8")
        new, n = re.subn(r"(?m)^(\s+ntfy_url:)[ \t]*(null|~|\"\"|'')?(?=[ \t]*(#|$))", r"\1 https://ntfy.sh", text, count=1)
        if not n:
            new, n = re.subn(r"(?m)^notify:[ \t]*(#.*)?$", "notify:\n  ntfy_url: https://ntfy.sh", text, count=1)
        if not n:
            new = text.rstrip() + "\n\nnotify:\n  ntfy_url: https://ntfy.sh\n"
        _settings(cfg.config_path, new)
        cfg = load_config(args.config, args.root)
        print("Push ist eingeschaltet. Er gilt nach: systemctl --user restart stan\n")
    print("Am Handy: App „ntfy“ installieren, auf + tippen und diesen Kanal abonnieren (nicht weitergeben, er ist wie ein Passwort):\n\n"
          f"  {cfg.secrets['STAN_NTFY_TOPIC']}\n\nServer: {cfg.notify.ntfy_url}\n")
    if sys.stdin.isatty():
        input("Abonniert? Dann Enter für eine Probenachricht … ")
    ok = _app(args).push.send("STAN: Probe", "Push funktioniert.")
    print("Probenachricht verschickt." if ok else "Probenachricht ging nicht raus. Internet und ntfy_url in stan.yaml prüfen.")
    return 0 if ok else 1


def cmd_zeiten(args) -> int:
    """Wofür die Zeit der letzten Antworten draufging – gemessen im echten Betrieb, ohne das Modell zu benutzen."""
    app = _app(args)
    rows = app.sessions.last_times(args.n)
    if not rows:
        print("Noch keine Messwerte. Sie entstehen ab jetzt mit jeder Antwort.")
        return 0
    print(f"{'Wann':<12} {'gesamt':>7} {'warten':>7} {'lesen':>7} {'schreiben':>9} {'rest':>6}   neu gelesen / aus dem Cache / geschrieben (Token), Schritte")
    for when, z in rows:
        print(f"{when:<12} {z['gesamt']:>6.0f}s {z['warten']:>6.0f}s {z['lesen']:>6.0f}s {z['schreiben']:>8.0f}s {z['rest']:>5.0f}s   "
              f"{z['gelesen']} / {z['aus_cache']} / {z['geschrieben']}, {z['aufrufe']} Modellaufrufe: {', '.join(z['schritte']) or 'direkt geantwortet'}")
    return 0


def cmd_bench(args) -> int:
    """Benchmark (Blueprint §9.2): kalt (neues Gespräch) und warm (Folgefrage), Median, langsamster Lauf,
    Modellaufrufe pro Antwort, Cache-Anteil, Einlese-/Schreibtempo."""
    app = _app(args)
    h = app.llm.health()
    if not h.get("ok"):
        print(f"llama-server nicht bereit: {h.get('status')}")
        return 1
    results = {}
    print(f"{'Fall':<10} {'Lauf':<5} {'Zeit':>6} {'Aufr.':>5} {'Prompt':>7} {'Cache':>6} {'Einlesen':>11} {'Schreiben':>11}")
    for name, prompt in BENCH_CASES:
        runs = []
        for i in range(args.runs):
            conv = app.sessions.get_or_create("cli", f"bench-{name}-{i}", "owner", "owner")
            app.sessions.reset(conv.conv_id)
            for kind, text in (("kalt", prompt), ("warm", "Danke, und in einem Satz?")):
                n0 = len(app.llm.history)
                t0 = time.monotonic()
                app.agent.handle(conv, text)
                dt = time.monotonic() - t0
                last = app.llm.last
                sp = _speed(app.llm.history[n0:])
                pp = (last.prompt_tokens - last.cached_tokens) / (last.prompt_ms / 1000) if last and last.prompt_ms else 0
                tg = last.completion_tokens / (last.gen_ms / 1000) if last and last.gen_ms else 0
                runs.append({"art": kind, "s": round(dt, 2), **sp, "einlesen_tok_s": round(pp), "schreiben_tok_s": round(tg, 1)})
                print(f"{name:<10} {kind:<5} {dt:>5.1f}s {sp['aufrufe']:>5} {sp['prompt']:>7} {sp['cache_pct']:>5}% "
                      f"{pp:>7.0f} t/s {tg:>7.1f} t/s")
        for kind in ("kalt", "warm"):
            secs = [r["s"] for r in runs if r["art"] == kind]
            results[f"{name}_{kind}"] = {"median_s": statistics.median(secs), "max_s": max(secs)}
        results[name + "_runs"] = runs
    print("\nRichtwerte (9700X, MoE ~3B aktiv): Einlesen 100–250 t/s, Schreiben 20–35 t/s, warm > 80 % Cache.")
    print("Langsamer? `stan tune` misst die schnellste Einstellung für diesen PC aus. Hilft das nicht: RAM-Takt (EXPO) im BIOS prüfen.")
    out = app.layout.root / "implementation" / "reports" / f"bench-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"model": app.cfg.llm.model_id, "llm": h, "results": results}, ensure_ascii=False, indent=2))
    print(f"Bericht: {out}")
    return 0


def cmd_tune(args) -> int:
    """Schnellste Einstellung des Modellservers auf diesem PC ausmessen und übernehmen."""
    import signal

    from .config import load_config
    from .services import tune

    def leave(*_):
        raise KeyboardInterrupt
    for sig in (signal.SIGTERM, signal.SIGHUP):  # Fenster zu heißt aufhören, aber aufgeräumt: Das Modell muss wieder an
        signal.signal(sig, leave)
    cfg = load_config(args.config, args.root)
    print("Ich probiere verschiedene Einstellungen aus. Das dauert etwa 10 bis 20 Minuten, abbrechen geht mit Strg+C.")
    try:
        r = tune.tune(cfg, keep=not args.nur_messen)
    except KeyboardInterrupt:
        print("\nAbgebrochen, nichts verändert. Das Modell läuft wieder an.")
        return 1
    except (RuntimeError, OSError) as exc:
        print(exc)
        return 1
    tune.save(cfg, r)
    print("\n" + tune.report(r))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="stan", description="STAN – persönliches lokales Assistenzsystem")
    p.add_argument("--config", help="Pfad zu stan.yaml (Standard ~/.config/stan/stan.yaml)")
    p.add_argument("--root", help="ROOT-Verzeichnis überschreiben")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Konfiguration, Secrets und ROOT anlegen").set_defaults(fn=cmd_init)
    sub.add_parser("passwd", help="Web-Passwort setzen").set_defaults(fn=cmd_passwd)
    s = sub.add_parser("serve", help="Web-UI, WhatsApp-Endpunkt und Hintergrunddienste starten")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.set_defaults(fn=cmd_serve)
    sub.add_parser("chat", help="Interaktiver Chat im Terminal").set_defaults(fn=cmd_chat)
    s = sub.add_parser("ask", help="Einzelne Frage")
    s.add_argument("text", nargs="+")
    s.add_argument("--file", "-f", action="append")
    s.add_argument("--fresh", action="store_true")
    s.set_defaults(fn=cmd_ask)
    for name, fn, h in (("import", cmd_import, "Dateien importieren"),):
        s = sub.add_parser(name, help=h)
        s.add_argument("files", nargs="+")
        s.add_argument("--scope", default="owner")
        s.add_argument("--alias")
        s.set_defaults(fn=fn)
    s = sub.add_parser("docs", help="Dokumente auflisten")
    s.add_argument("--scope", default="owner")
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_docs)
    s = sub.add_parser("search", help="Suchen")
    s.add_argument("query", nargs="+")
    s.add_argument("--scope", default="owner")
    s.add_argument("-k", type=int, default=8)
    s.set_defaults(fn=cmd_search)
    s = sub.add_parser("sql", help="Read-only SQL auf eine Tabelle (z. B. stan sql T2 'SELECT * FROM t2_noten')")
    s.add_argument("dataset")
    s.add_argument("sql")
    s.add_argument("--scope", default="owner")
    s.set_defaults(fn=cmd_sql)
    s = sub.add_parser("status", help="System-Cockpit")
    s.add_argument("--write", action="store_true")
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("approvals", help="Offene Freigaben anzeigen/entscheiden")
    s.add_argument("code", nargs="?")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_approvals)
    s = sub.add_parser("stop", help="STOP setzen")
    s.add_argument("reason", nargs="*")
    s.set_defaults(fn=cmd_stop)
    sub.add_parser("resume", help="STOP aufheben").set_defaults(fn=cmd_resume)
    s = sub.add_parser("reindex", help="Suchindex neu aufbauen")
    s.add_argument("--scope", default="owner")
    s.set_defaults(fn=cmd_reindex)
    s = sub.add_parser("compile", help="Knowledge für ein Dokument jetzt kompilieren")
    s.add_argument("document_id")
    s.add_argument("--scope", default="owner")
    s.set_defaults(fn=cmd_compile)
    s = sub.add_parser("worker", help="Hintergrund-Tasks im Vordergrund abarbeiten")
    s.add_argument("--ticks", type=int, default=10)
    s.set_defaults(fn=cmd_worker)
    s = sub.add_parser("eval", help="Echte Aufträge mit deinem Modell durchspielen (simuliertes Postfach, eigene Daten unberührt)")
    s.add_argument("nr", nargs="*", type=int, help="nur diese Fälle, z. B. 8 9")
    s.add_argument("--denken", nargs="?", type=int, const=2, help="stattdessen Rechen- und Knobelaufgaben, je zweimal: ohne und mit Programmen und Bedenkzeit (Zahl = Durchgänge zu je 10 Aufgaben)")
    s.add_argument("-v", "--verbose", action="store_true", help="Verlauf immer zeigen")
    s.set_defaults(fn=cmd_eval)
    s = sub.add_parser("kairos", help="Kairos-Verbindung: token | status")
    s.add_argument("action", choices=["token", "status"], nargs="?", default="status")
    s.set_defaults(fn=cmd_kairos)
    s = sub.add_parser("tune", help="Ausmessen, mit welchen Einstellungen das Modell auf diesem PC am schnellsten ist, und sie übernehmen")
    s.add_argument("--nur-messen", action="store_true", help="nichts ändern")
    s.set_defaults(fn=cmd_tune)
    s = sub.add_parser("erweiterung", help="Angebundene Programme: liste | schluessel NAME")
    s.add_argument("action", choices=["liste", "schluessel"], nargs="?", default="liste")
    s.add_argument("name", nargs="?")
    s.set_defaults(fn=cmd_extension)
    s = sub.add_parser("backup", help="Backup: check | run | restore-test ZIEL")
    s.add_argument("action", choices=["check", "run", "restore-test"])
    s.add_argument("target", nargs="?")
    s.set_defaults(fn=cmd_backup)
    sub.add_parser("briefing", help="Open-Loop-Briefing anzeigen").set_defaults(fn=cmd_briefing)
    sub.add_parser("reflection", help="Monatsreflexion schreiben").set_defaults(fn=cmd_reflection)
    sub.add_parser("identity", help="Identität im Frage-Antwort-Verfahren aufbauen").set_defaults(fn=cmd_identity)
    sub.add_parser("doctor", help="Installation prüfen").set_defaults(fn=cmd_doctor)
    s = sub.add_parser("google", help="Gmail/Kalender: login | logout | status")
    s.add_argument("action", choices=["login", "logout", "status"])
    s.add_argument("--no-browser", action="store_true", help="Link nur anzeigen")
    s.set_defaults(fn=cmd_google)
    s = sub.add_parser("cards", help="Lernkarten: list | make D3 | export [D3] --file x.tsv")
    s.add_argument("action", choices=["list", "make", "export"])
    s.add_argument("document_id", nargs="?")
    s.add_argument("--scope", default="owner")
    s.add_argument("--max", type=int)
    s.add_argument("--file")
    s.set_defaults(fn=cmd_cards)
    sub.add_parser("push", help="Benachrichtigungen aufs Handy einschalten und testen").set_defaults(fn=cmd_push)
    s = sub.add_parser("zeiten", help="Wofür die Zeit der letzten Antworten draufging")
    s.add_argument("-n", type=int, default=15)
    s.set_defaults(fn=cmd_zeiten)
    s = sub.add_parser("bench", help="LLM-/Agenten-Benchmark")
    s.add_argument("--runs", type=int, default=3)
    s.set_defaults(fn=cmd_bench)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.cmd not in ("serve",):
        logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if args.cmd == "serve":
        return args.fn(args) or 0
    try:  # eine Tür für alle Befehle: im Terminal steht, woran es lag, kein Programmabsturz
        return args.fn(args) or 0
    except KeyboardInterrupt:
        print()
        return 130
    except BrokenPipeError:  # „stan docs | head“
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except Exception as exc:
        why = reason(exc)
        if why.startswith("Unerwartet"):
            logging.getLogger("stan.cli").error("%s: %s", args.cmd, type(exc).__name__, exc_info=exc)
        print(f"Das ging nicht: {why}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
