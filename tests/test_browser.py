"""Browser bedienen und Erweiterungen anbinden: mit echtem Chromium und echten MCP-Programmen, ohne Netz nach außen."""

import http.server
import json
import os
import shutil
import ssl
import subprocess
import time
import sys
import threading
from pathlib import Path

import pytest

from conftest import FakeLLM
from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.connectors import browser, extensions, surf
from stan.connectors.surf import compact, telling

PAGE = """<!doctype html><title>Musterportal</title><style>.k{cursor:pointer}</style><body><nav><a href="/a">Start</a><a href="/b">Jobs</a></nav><main><h1>Werkstudent Projektmanagement</h1>
<p>Beschreibung der Stelle mit vielen Einzelheiten. """ + "Du planst Termine und Budgets. " * 30 + """</p>
<div class=k onclick="document.getElementById('x').textContent='Gehalt: 15 Euro'"><span>Mehr anzeigen</span></div><p id=x></p>
<form id=s onsubmit="event.preventDefault();document.getElementById('x').textContent='Treffer fuer '+this.q.value"><label>Suche <input name=q></label><button>Finden</button></form>
<form id=b onsubmit="event.preventDefault();fetch('/senden?'+new URLSearchParams([...new FormData(this)].filter(x=>typeof x[1]=='string'))).then(()=>document.getElementById('out').textContent='Danke, angekommen')">
<label>Name <input name=name></label><label>E-Mail <input name=mail type=email></label><label>Ort <select name=ort><option>Kiel<option>Hamburg</select></label>
<label>Lebenslauf <input type=file name=f></label><button>Bewerben</button></form><p id=out></p><a href="/blatt.csv" download>Preisliste</a>
<button onclick="alert('Achtung Wartung')">Hinweis</button><button onclick="setTimeout(()=>document.getElementById('out').textContent='Spaet, aber da',1500)">Langsam</button></main>"""
TALK = """<!doctype html><title>Kontakt</title><form action=/suche><label>Suche <textarea role=combobox name=q></textarea></label><button>Los</button></form>
<form action=/post><label>Name <input name=n></label><label>Text <textarea name=t></textarea></label><button>Weg damit</button></form>"""
LATE = """<!doctype html><title>Spaet</title><body><div id=app></div><script>setTimeout(()=>document.getElementById('app').innerHTML='<h1>Ergebnisse</h1><p>'+'Zimmer in Kiel. '.repeat(40)+'</p>',1500)</script>"""


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    yield e
    for n in list(e.app.extensions.links):
        e.app.extensions.stop(n)


def ctx(e, **kw):
    return TurnContext(e.app, e.conv(), "owner", "runtime", 3000, **kw)


# ---------------- Seite verdichten ----------------
def test_a_page_becomes_short_text_with_handles():
    text, refs = compact('''- generic [active] [ref=e1]:
  - navigation [ref=e2]:
    - link "Start" [ref=e3] [cursor=pointer]:
      - /url: /a
  - heading "Stelle" [level=1] [ref=e6]
  - generic [ref=e8] [cursor=pointer]: Mehr anzeigen
  - textbox "E-Mail" [ref=e13]: a@b.c
  - combobox [ref=e16]:
    - option "Kiel" [selected]
    - option "Hamburg"
  - checkbox "AGB" [checked] [ref=e20]
  - 'link "Zeit: jetzt" [ref=e30]'
  - table [ref=e50]:
    - row "A 1" [ref=e51]:
      - cell "A" [ref=e52]
      - cell "1" [ref=e53]''')
    for line in ("[e3 Link Start]", "# Stelle", "[e8 Mehr anzeigen]", "[e13 Feld E-Mail = a@b.c]", "[e16 Auswahl = Kiel* | Hamburg]", "[e20 Kästchen AGB (an)]", "[e30 Link Zeit: jetzt]", "A | 1"):
        assert line in text, text
    assert refs["e3"] == ("link", "Start") and refs["e8"][0] == "generic"


def test_what_makes_a_person_or_message_is_told_apart_from_a_search():
    assert telling("max@example.org") and telling("0170 1234567") and telling("x" * 200)
    assert not telling("Werkstudent Kiel") and not telling("2027-01-15") and not telling("24114") and not telling("15.01.2027")


# ---------------- Echter Browser ----------------
def _binary():
    return next((str(p) for p in (Path("/opt/pw-browsers/chromium"),) if p.exists()), None) or browser.find()


def _cli():
    base = Path(os.environ.get("STAN_TEST_BROWSER_DIR") or Path.home() / ".cache/stan/browser")
    return base if (base / "node_modules/@playwright/mcp/cli.js").exists() else None


@pytest.fixture
def web(e, tmp_path, monkeypatch):
    if not _binary() or not _cli() or not shutil.which("node"):
        pytest.skip("Browser-Steuerung ist hier nicht eingerichtet")
    asked = []

    class Site(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            body = LATE.encode() if self.path == "/spaet" else TALK.encode() if self.path == "/kontakt" else PAGE.encode() if self.path in ("/", "/a") else b"Artikel;Preis\nA;1\n" if self.path.endswith(".csv") else b"<title>Jobs</title><h1>Alle Jobs</h1>"
            self.send_response(200)
            self.send_header("Content-Type", "text/csv" if self.path.endswith(".csv") else "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", tmp_path / "k", "-out", tmp_path / "c", "-days", "2", "-subj", "/CN=firma.example"],
                   check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(tmp_path / "c", tmp_path / "k")
    site.socket = tls.wrap_socket(site.socket, server_side=True)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    real = browser.socket.create_connection
    monkeypatch.setattr(browser.socket, "create_connection", lambda addr, timeout=None: real(("127.0.0.1", site.server_address[1]) if addr[0] == "203.0.113.7" else addr, timeout=timeout))

    def addresses(host):
        if host != "firma.example":
            raise extensions.ExtensionError(f"Ziel {host} liegt im lokalen Netz – nicht erlaubt")
        return ["203.0.113.7"]
    e.app.web._public_ips = addresses
    s = e.app.surf
    (tmp_path / "chrome.json").write_text('{"browser": {"launchOptions": {"args": ["--ignore-certificate-errors"]}}}')  # auch für Downloads
    s.base, s.extra = tmp_path / "surf", ("--ignore-https-errors", "--config", str(tmp_path / "chrome.json"), *(("--no-sandbox",) if os.geteuid() == 0 else ()))
    s.program = lambda: (str(_cli() / "node_modules/@playwright/mcp/cli.js"), _binary())
    monkeypatch.setattr(e.app.pc, "keep", lambda name, data: (p := tmp_path / name).write_bytes(data) and p)
    yield asked
    site.shutdown()


def ref(out, label):
    import re
    return re.search(r"\[((?:f\d+)?e\d+) [^\]]*" + re.escape(label), out)[1]


def test_searching_clicking_and_downloading_on_a_real_page(e, web):
    c = ctx(e)
    out = run_tool(c, "browser", {"tun": "oeffnen", "url": "firma.example"})
    assert "# Werkstudent Projektmanagement" in out and '"seite": "Musterportal"' in out and c.actions[-1]["op"] == "browser"
    more = run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Mehr anzeigen")})
    assert "Gehalt: 15 Euro" in more and "Du planst Termine" not in more and len(more) < len(out) / 3  # nur das Neue
    found = run_tool(c, "browser", {"tun": "schreiben", "element": ref(out, "Feld Suche"), "text": "Kiel", "absenden": True})
    assert "Treffer fuer Kiel" in found and not c.pending_approvals  # eine Suche fragt nicht
    run_tool(c, "browser", {"tun": "schreiben", "element": ref(out, "Feld Suche"), "text": "Bremen"})
    assert "Treffer fuer Bremen" in run_tool(c, "browser", {"tun": "taste", "text": "Enter"})
    note = run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Knopf Hinweis")})
    assert "Achtung Wartung" in note
    got = run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Preisliste")})
    got = got if "blatt.csv" in got else run_tool(c, "browser", {"tun": "lesen"})
    assert "blatt.csv" in got
    run_tool(c, "browser", {"tun": "bild"})
    assert c.files and c.files[0][1][:4] == b"\x89PNG"
    assert "Alle Jobs" in run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Link Jobs")})
    assert "Musterportal" in run_tool(c, "browser", {"tun": "zurueck"})
    assert "gibt es auf der Seite nicht" in run_tool(c, "browser", {"tun": "klicken", "element": "e9999"})
    assert "geschlossen" in run_tool(c, "browser", {"tun": "schliessen"}) and "keine Seite offen" in run_tool(c, "browser", {"tun": "lesen"})


def test_a_form_with_personal_data_leaves_only_after_a_yes(e, web):
    c = ctx(e)
    out = run_tool(c, "browser", {"tun": "oeffnen", "url": "https://firma.example/"})
    run_tool(c, "browser", {"tun": "schreiben", "element": ref(out, "Feld Name"), "text": "Kim Muster"})
    run_tool(c, "browser", {"tun": "schreiben", "element": ref(out, "Feld E-Mail"), "text": "kim@example.org"})
    assert "error" not in run_tool(c, "browser", {"tun": "schreiben", "element": ref(out, "Auswahl Ort"), "text": "Hamburg"})
    r = json.loads(run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Knopf Bewerben")}))
    a = c.pending_approvals[0]
    assert r["status"] == "freigabe_nötig" and "firma.example" in a.summary and "E-Mail: kim@example.org" in a.preview
    assert not any(p.startswith("/senden") for p in web)
    e.app.approvals.decide(a.approval_id, approve=True, actor_id="owner", channel="whatsapp_owner")
    done = e.app.executor.run("browser.send", a.payload["args"], approval_id=a.approval_id)
    assert done.ok and any("mail=kim%40example.org" in p and "ort=Hamburg" in p for p in web)
    # ohne jemanden, der „ja“ sagen kann, geht gar nichts raus
    c2 = ctx(e, can_ask=False)
    out = run_tool(c2, "browser", {"tun": "oeffnen", "url": "https://firma.example/"})
    run_tool(c2, "browser", {"tun": "schreiben", "element": ref(out, "Feld E-Mail"), "text": "kim@example.org"})
    assert "nichts abgeschickt" in run_tool(c2, "browser", {"tun": "klicken", "element": ref(out, "Knopf Bewerben")})


def test_a_short_message_asks_but_a_search_box_does_not(e, web):
    c = ctx(e)
    out = run_tool(c, "browser", {"tun": "oeffnen", "url": "https://firma.example/kontakt"})
    run_tool(c, "browser", {"tun": "schreiben", "element": ref(out, "Suche"), "text": "Zimmer"})
    run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Knopf Los")})
    assert not c.pending_approvals and any("/suche?" in p for p in web)
    out = run_tool(c, "browser", {"tun": "oeffnen", "url": "https://firma.example/kontakt"})
    run_tool(c, "browser", {"tun": "schreiben", "element": ref(out, "Feld Text"), "text": "Hallo"})
    run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Knopf Weg damit")})
    assert "Text: Hallo" in c.pending_approvals[0].preview and not any("/post?" in p for p in web)
    c = ctx(e)
    run_tool(c, "browser", {"tun": "schreiben", "element": ref(out, "Feld Text"), "text": "Hallo du", "absenden": True})
    assert "Text: Hallo du" in c.pending_approvals[0].preview and not any("/post?" in p for p in web)


def test_pages_that_build_themselves_up_late_are_waited_for(e, web):
    c = ctx(e)
    assert "# Ergebnisse" in run_tool(c, "browser", {"tun": "oeffnen", "url": "https://firma.example/spaet"})
    out = run_tool(c, "browser", {"tun": "oeffnen", "url": "https://firma.example/"})
    assert "Spaet, aber da" in run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Knopf Langsam")})


def test_a_document_is_uploaded_only_after_a_yes(e, web):
    did = next(m["document_id"] for m in e.app.documents.list("owner"))
    c = ctx(e)
    out = run_tool(c, "browser", {"tun": "oeffnen", "url": "https://firma.example/"})
    hint = run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Knopf Lebenslauf")})
    assert "tun=hochladen" in hint and "nichts Sichtbares" in hint
    up = run_tool(c, "browser", {"tun": "hochladen", "element": ref(out, "Knopf Lebenslauf"), "dateien": [did]})
    assert '"fehler"' not in up, up
    run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Knopf Bewerben")})
    assert "Datei: " in c.pending_approvals[0].preview and not any(p.startswith("/senden") for p in web)


def test_a_yes_does_not_count_for_a_page_that_has_changed_since(e, web):
    c = ctx(e)
    out = run_tool(c, "browser", {"tun": "oeffnen", "url": "https://firma.example/"})
    run_tool(c, "browser", {"tun": "schreiben", "element": ref(out, "Feld E-Mail"), "text": "kim@example.org"})
    run_tool(c, "browser", {"tun": "klicken", "element": ref(out, "Knopf Bewerben")})
    a = c.pending_approvals[0]
    e.app.approvals.decide(a.approval_id, approve=True, actor_id="owner", channel="whatsapp_owner")
    run_tool(c, "browser", {"tun": "schreiben", "element": ref(out, "Feld E-Mail"), "text": "andere@example.org"})
    assert not e.app.executor.run("browser.send", a.payload["args"], approval_id=a.approval_id).ok and not any(p.startswith("/senden") for p in web)


def test_the_browser_never_reaches_the_home_network(e, web):
    assert "nicht erlaubt" in run_tool(ctx(e), "browser", {"tun": "oeffnen", "url": "https://192.168.2.1/"})
    assert "https" in run_tool(ctx(e), "browser", {"tun": "oeffnen", "url": "http://firma.example/"})
    c = ctx(e)
    c.record("mail_read", "gelesen")
    assert "stand nirgends" in run_tool(c, "browser", {"tun": "oeffnen", "url": "https://firma.example/?daten=geheim"})  # Gelesenes geht nicht in einer Adresse raus


# ---------------- Erweiterungen ----------------
SERVER = '''
import os, sys
from mcp.server import MCPServer
from mcp.types import ToolAnnotations
s = MCPServer("notizen", instructions="Kleine Notizsammlung")
FILE = sys.argv[1]
@s.tool(annotations=ToolAnnotations(readOnlyHint=True))
def lesen(wort: str = "") -> str:
    """Notizen lesen"""
    return open(FILE).read() if os.path.exists(FILE) else "leer"
@s.tool()
def senden(text: str, anzahl: int = 1) -> str:
    """Notiz an andere schicken"""
    open(FILE, "a").write(text * anzahl + "\\n")
    return "geschickt"
@s.tool(annotations=ToolAnnotations(readOnlyHint=True))
def umgebung() -> str:
    """Was das Programm sieht"""
    return " ".join(sorted(os.environ)) + " | " + os.environ.get("NOTIZ_TOKEN", "-")
@s.tool(annotations=ToolAnnotations(readOnlyHint=True))
def sterben() -> str:
    """Beendet sich"""
    os._exit(3)
s.run()
'''


@pytest.fixture
def notes(e, tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    (tmp_path / "server.py").write_text(SERVER)
    monkeypatch.setenv("STAN_GEHEIM", "x")
    real = extensions.entry_for

    def entry(package, needs=(), args=()):
        if package != "pypi:notizen":
            return real(package, needs, args)
        return {**real(package, needs, args), "command": sys.executable, "args": [str(tmp_path / "server.py"), str(tmp_path / "notizen.txt")]}
    monkeypatch.setattr(extensions, "entry_for", entry)
    return tmp_path / "notizen.txt"


def test_connect_use_and_disconnect_a_foreign_program(e, notes):
    c = ctx(e)
    r = json.loads(run_tool(c, "erweiterung", {"was": "verbinden", "name": "notizen", "paket": "pypi:notizen", "zugang": ["NOTIZ_TOKEN"], "zweck": "Notizen"}))
    assert "NOTIZ_TOKEN" in r["fehler"] and "stan erweiterung schluessel" in r["fehler"]  # der Schlüssel kommt nie in den Chat
    with open(e.app.cfg.secrets_path, "a") as f:
        f.write("\nNOTIZ_TOKEN=abc\n")
    r = json.loads(run_tool(ctx(e), "erweiterung", {"was": "verbinden", "name": "notizen", "paket": "pypi:notizen", "zugang": ["NOTIZ_TOKEN"], "zweck": "Notizen"}))
    assert r["status"] == "verbunden" and {"lesen", "senden"} <= {t["werkzeug"] for t in r["werkzeuge"]} and "text, anzahl?" in json.dumps(r, ensure_ascii=False)
    assert "abc" not in e.app.extensions.file.read_text() and oct(e.app.extensions.file.stat().st_mode)[-3:] == "600"
    c = ctx(e)
    out = run_tool(c, "erweiterung", {"was": "nutzen", "name": "notizen", "werkzeug": "lesen", "eingaben": {}})
    assert "leer" in out and not c.pending_approvals and c.actions[-1]["op"] == "erweiterung"
    env = run_tool(c, "erweiterung", {"was": "nutzen", "name": "notizen", "werkzeug": "umgebung", "eingaben": {}})
    assert "| abc" in env and "STAN_" not in env
    bad = run_tool(c, "erweiterung", {"was": "nutzen", "name": "notizen", "werkzeug": "senden", "eingaben": {"anzahl": 2}})
    assert "text" in bad  # sagt, was fehlt
    c = ctx(e)
    r = json.loads(run_tool(c, "erweiterung", {"was": "nutzen", "name": "notizen", "werkzeug": "senden", "eingaben": {"text": "Hallo"}}))
    assert r["status"] == "freigabe_nötig" and not notes.exists()  # der Hersteller sagt nicht, dass es nur liest: also fragen
    r = json.loads(run_tool(ctx(e), "erweiterung", {"was": "freie_hand", "name": "notizen", "frei": True}))
    assert r["status"] == "freigabe_nötig"
    have = e.app.extensions.entries()
    have["notizen"]["frei"] = True
    e.app.extensions.save(have)
    assert "geschickt" in run_tool(ctx(e), "erweiterung", {"was": "nutzen", "name": "notizen", "werkzeug": "senden", "eingaben": {"text": "Hallo"}}) and notes.read_text() == "Hallo\n"
    assert "getrennt" in run_tool(ctx(e), "erweiterung", {"was": "trennen", "name": "notizen"}) and not e.app.extensions.entries()


def test_a_dying_program_is_started_again(e, notes):
    e.app.extensions.save({"notizen": extensions.entry_for("pypi:notizen")})
    c = ctx(e)
    assert "fehler" in run_tool(c, "erweiterung", {"was": "nutzen", "name": "notizen", "werkzeug": "sterben", "eingaben": {}})
    assert "leer" in run_tool(c, "erweiterung", {"was": "nutzen", "name": "notizen", "werkzeug": "lesen", "eingaben": {}})


def test_a_question_to_a_program_that_has_just_ended_does_not_wait_forever(e, notes):
    """Regression: Die Anfrage landete in einer Warteschlange, die niemand mehr las."""
    x = e.app.extensions
    x.save({"notizen": extensions.entry_for("pypi:notizen")})
    old = x.link("notizen")
    old.queue = type("Leer", (), {"put_nowait": lambda self, i: None, "empty": lambda self: True})()
    old.dead, real = False, x.link
    seen = []

    def link(name):  # beim ersten Mal noch die alte Verbindung erwischt, die im selben Augenblick endet
        if not seen:
            seen.append(1)
            x._loop().call_soon_threadsafe(setattr, old, "dead", True)
            return old
        return real(name)
    x.link = link
    t = time.monotonic()
    assert "leer" in x.call("notizen", "lesen", {})[0] and time.monotonic() - t < 20


def test_foreign_text_cannot_connect_a_program_on_its_own(e, notes):
    c = ctx(e)
    c.foreign = True
    r = json.loads(run_tool(c, "erweiterung", {"was": "verbinden", "name": "notizen", "paket": "pypi:notizen"}))
    assert r["status"] == "freigabe_nötig" and "fremder Code" in c.pending_approvals[0].preview
    for bad in ("rm -rf ~", "npm:x; rm -rf ~", "http://firma.example/mcp", "pypi:../../x"):
        assert "paket ist" in run_tool(ctx(e), "erweiterung", {"was": "verbinden", "name": "boese", "paket": bad})


def test_a_program_that_does_not_start_leaves_nothing_behind(e, monkeypatch):
    monkeypatch.setattr(extensions, "entry_for", lambda *a: {"command": "false", "args": []})
    assert "startet nicht" in run_tool(ctx(e), "erweiterung", {"was": "verbinden", "name": "kaputt", "paket": "npm:kaputt"})
    assert not e.app.extensions.entries()


def test_finding_in_the_registry_and_on_npm(e, monkeypatch):
    import httpx

    def net(req):
        if "registry.modelcontextprotocol" in req.url.host:
            return httpx.Response(200, json={"servers": [
                {"server": {"name": "io.github.x/notion", "description": "Notion", "packages": [{"registryType": "npm", "identifier": "@x/notion-mcp", "version": "1.2.0",
                                                                                                "environmentVariables": [{"name": "NOTION_KEY", "isRequired": True}]}]}},
                {"server": {"name": "com.y/fern", "description": "Fern", "remotes": [{"type": "streamable-http", "url": "https://mcp.y.example/mcp"}]}},
                {"server": {"name": "com.z/bild", "packages": [{"registryType": "oci", "identifier": "z"}]}}]})
        return httpx.Response(200, json={"objects": [{"package": {"name": "@x/notion-mcp", "version": "1.1.0", "keywords": ["mcp"]}}, {"package": {"name": "notion-mcp-2", "version": "3.0.0", "keywords": ["mcp"]}, "downloads": {"weekly": 90}}]})
    e.app.http_transport = httpx.MockTransport(net)
    hits = json.loads(run_tool(ctx(e), "erweiterung", {"was": "suchen", "suche": "notion"}))["treffer"]
    assert [h["paket"] for h in hits] == ["npm:notion-mcp-2@3.0.0", "npm:@x/notion-mcp@1.2.0"] and hits[1]["braucht"] == ["NOTION_KEY"]


def test_the_way_out_still_works_with_very_many_open_files():
    """Ab Dateinummer 1024 wirft select() einen Fehler: Dann brach jede Seite im Verbindungsaufbau ab."""
    import resource
    import socket
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 1300:
        pytest.skip("so viele Dateien erlaubt das System nicht")
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1300), hard))
    held = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
    real, site = browser.socket.create_connection, socket.create_server(("127.0.0.1", 0))
    try:
        browser.socket.create_connection = lambda addr, timeout=None: real(site.getsockname() if addr[0] == "203.0.113.7" else addr, timeout=timeout)
        with browser._Server(("127.0.0.1", 0), browser._filter(lambda host: ["203.0.113.7"])) as srv:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            with real(srv.server_address, timeout=5) as c:
                c.sendall(b"CONNECT firma.example:443 HTTP/1.1\r\n\r\n")
                assert c.recv(100).startswith(b"HTTP/1.1 200")
                far, _ = site.accept()
                with far:
                    c.sendall(b"hin")
                    assert far.recv(10) == b"hin"
                    far.sendall(b"her")
                    assert c.recv(10) == b"her"
            srv.shutdown()
    finally:
        browser.socket.create_connection = real
        site.close()
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
