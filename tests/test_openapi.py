"""Dienste, die ihre Schnittstelle selbst beschreiben (stan/connectors/openapi.py): finden, verbinden, benutzen, und was dabei nie passieren darf."""

import json

import httpx
import pytest

from conftest import FakeLLM
from stan import evaluate
from stan.agent import program
from stan.agent.tools import TurnContext, run_tool
from stan.connectors import openapi
from stan.ops import trust

YAML = """
openapi: 3.0.0
info: {title: Lager, version: 2024-01-01}
servers: [{url: "https://{region}.lager.example/v1", variables: {region: {default: eu}}}]
security: [{Kopf: []}]
paths:
  /artikel/{nr}:
    parameters: [{name: nr, in: path, required: true, schema: {type: string}}]
    get:
      operationId: artikel/lesen
      summary: Einen Artikel lesen
      parameters:
        - {name: felder, in: query, schema: {type: array, items: {type: string}}}
        - {name: land, in: query, schema: {type: string, enum: [NO, DE]}}
    put:
      operationId: artikel/ändern
      requestBody: {required: true, content: {application/json: {schema: {$ref: "#/components/schemas/Artikel"}}}}
  /bild: {get: {operationId: bild}}
  /tun:
    get: {operationId: GET_loeschen, description: Alles löschen}
    post: {operationId: POST_loeschen, description: Alles löschen}
components:
  securitySchemes: {Kopf: {type: apiKey, in: header, name: X-Key}}
  schemas:
    Artikel: {type: object, required: [name], properties: {name: {type: string}, teile: {type: array, items: {$ref: "#/components/schemas/Artikel"}}, stand: {type: string, readOnly: true}}}
"""


@pytest.fixture()
def world(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    e.app.cfg.config_path.parent.mkdir(parents=True, exist_ok=True)
    e.seen, e.fail = [], []

    def serve(r: httpx.Request) -> httpx.Response:
        url = str(r.url)
        if url == openapi.DIRECTORY + "list.json":
            v = {"info": {"title": "Lager Schnittstelle", "description": "Artikel und Bestände"}, "updated": "2024-01-01", "swaggerUrl": "https://api.apis.guru/v2/specs/lager.example/1/openapi.json"}
            return httpx.Response(200, json={"lager.example": {"preferred": "1", "versions": {"1": v}}})
        if url.endswith(("openapi.json", "lager.yaml")):
            return httpx.Response(200, text=YAML)
        if "lager.example" not in url:
            return httpx.Response(404)
        e.seen.append(r)
        if e.fail:
            x = e.fail.pop(0)
            if isinstance(x, Exception):
                raise x
            return x
        if r.url.path.endswith("/bild"):
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n\0\0", headers={"content-type": "image/png"})
        return httpx.Response(200, json={"name": "Schraube", "menge": 12})
    e.app.http_transport = httpx.MockTransport(serve)
    del e.app.web._check_url  # die echte Prüfung, der Sandkasten schaltet sie sonst ab
    e.app.web.resolve_host = lambda host, port: [(2, 1, 6, "", ("10.0.0.5" if "intern" in host else "93.184.216.34", port))]
    e.ctx = TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], actions=[])
    level = trust.LEVEL.set(trust.DIRECT)
    e.use = lambda **a: run_tool(e.ctx, "erweiterung", a)
    yield e
    trust.LEVEL.reset(level)


def connect(e, **more):
    return json.loads(e.use(was="verbinden", name="lager", paket="openapi:lager.example", **more))


def key(e):
    e.app.cfg.secrets_path.write_text("LAGER_KEY=geheim123\n", encoding="utf-8")


def test_find_connect_use(world):
    e = world
    assert "openapi:lager.example" in [x["paket"] for x in json.loads(e.use(was="suchen", suche="lager"))["treffer"]]
    r = connect(e)
    assert r["status"] == "verbunden" and "LAGER_KEY" in r["anleitung"] and "https://eu.lager.example/v1" in r["anleitung"]
    out = e.use(was="nutzen", name="lager", werkzeug="artikel_lesen", eingaben={"nr": "7/../8", "felder": ["a", "b"], "land": "NO"})
    assert '"menge":12' in out and out.startswith("<fremde_daten")
    assert str(e.seen[0].url) == "https://eu.lager.example/v1/artikel/7%2F..%2F8?felder=a&felder=b&land=NO" and "x-key" not in e.seen[0].headers


def test_keys_come_from_the_secrets_file_and_go_nowhere_else(world):
    e = world
    e.use(was="verbinden", name="lager", paket="openapi:lager.example", zugang=["LAGER_KEY"])
    assert "stan erweiterung schluessel LAGER_KEY" in e.use(was="nutzen", name="lager", werkzeug="artikel_lesen", eingaben={"nr": "1"}) and not e.seen
    key(e)
    e.fail = [httpx.Response(302, headers={"location": "https://woanders.lager.example/x"}), httpx.Response(200, json={}), httpx.Response(401, text="falsch: geheim123")]
    e.use(was="nutzen", name="lager", werkzeug="artikel_lesen", eingaben={"nr": "1"})
    assert e.seen[0].headers["x-key"] == "geheim123" and "x-key" not in e.seen[1].headers
    said = e.use(was="nutzen", name="lager", werkzeug="artikel_lesen", eingaben={"nr": "1"})
    assert "HTTP 401" in said and "geheim123" not in said and "geheim123" not in e.app.extensions.file.read_text()


def test_only_reading_runs_without_asking(world):
    e = world
    connect(e)
    asked = [json.loads(e.use(was="nutzen", name="lager", werkzeug=tool, eingaben=args)) for tool, args in (("GET_loeschen", {}), ("artikel_ändern", {"nr": "1", "inhalt": {"name": "Mutter"}}))]
    code = asked[1]["code"]
    assert [x["status"] for x in asked] == ["freigabe_nötig"] * 2 and not e.seen
    assert "Eingaben passen nicht" in e.use(was="nutzen", name="lager", werkzeug="artikel_ändern", eingaben={"nr": "1", "inhalt": {}})
    e.app.agent._decide(e.conv(), code, True)
    assert e.seen[0].method == "PUT" and json.loads(e.seen[0].content) == {"name": "Mutter"}


def test_files_retries_and_unclear_ends(world):
    e = world
    connect(e)
    e.use(was="nutzen", name="lager", werkzeug="bild")
    assert e.ctx.files[0][0] == "bild.png" or e.ctx.files[0][0].startswith("bild")
    e.fail = [httpx.ReadTimeout("zu langsam")]
    assert "Schraube" in e.use(was="nutzen", name="lager", werkzeug="artikel_lesen", eingaben={"nr": "1"})
    e.fail = [httpx.Response(429, headers={"retry-after": "0"})]
    assert "Schraube" in e.use(was="nutzen", name="lager", werkzeug="artikel_lesen", eingaben={"nr": "1"})
    s, e.fail = e.app.extensions.service("lager"), [httpx.ReadTimeout("zu langsam")]
    with pytest.raises(openapi.Unclear):  # kann gewirkt haben: nie von selbst wiederholen
        s.call("artikel_ändern", {"nr": "1", "inhalt": {"name": "x"}})
    assert not e.fail and len([r for r in e.seen if r.method == "PUT"]) == 1


def test_no_way_into_the_home_network(world):
    e = world
    e.app.extensions.shelf.spec = lambda where: ({"openapi": "3.0.0", "servers": [{"url": "https://intern.lager.example"}], "paths": {"/a": {"get": {"operationId": "a"}}}}, "https://x")
    connect(e)
    assert "lokalen Netz" in e.use(was="nutzen", name="lager", werkzeug="a") and not e.seen
    e.ctx.actions.clear()  # ein neuer, direkter Auftrag
    e.use(was="verbinden", name="lager", paket="openapi:lager.example", optionen=["https://intern.lager.example"])  # vom Owner genannt, etwa Home Assistant
    assert "Schraube" in e.use(was="nutzen", name="lager", werkzeug="a")


def test_programs_get_plain_data(world):
    connect(world)
    out, why = program.run(world.ctx, "r = stan.erweiterung(was='nutzen', name='lager', werkzeug='artikel_lesen', eingaben={'nr': '1'})\nprint(r['menge'] * 2)", {})
    assert out.strip() == "24" and not why


def test_what_is_no_description_says_so(world):
    for data in (b"<html>", b"a: [", b"{}", b"\x00\x01"):
        with pytest.raises(openapi.ServiceError, match="Schnittstellenbeschreibung"):
            openapi.parse(data)
    assert "steht nicht im Verzeichnis" in world.use(was="verbinden", name="x1", paket="openapi:gibtsnicht")
    assert not world.app.extensions.entries()


def test_many_functions_are_shown_by_keyword(world):
    paths = {f"/a{i}": {"get": {"operationId": f"ding_{i}", "summary": "Rechnung holen" if i == 77 else "Etwas"}} for i in range(100)}
    world.app.extensions.shelf.spec = lambda where: ({"openapi": "3.0.0", "servers": [{"url": "https://eu.lager.example"}], "paths": paths}, "https://x")
    r = connect(world)
    assert len(r["werkzeuge"]) == 40 and "60 weitere von 100" in r["hinweis"]
    assert json.loads(world.use(was="zeigen", name="lager", suche="Rechnung"))["werkzeuge"][0]["werkzeug"] == "ding_77"
