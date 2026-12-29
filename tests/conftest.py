import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stan.app import App  # noqa: E402
from stan.config import load_config  # noqa: E402
from stan.llm.client import Completion  # noqa: E402


@pytest.fixture(autouse=True)
def impatient(monkeypatch):
    """Im Test wartet niemand auf ein wackelndes Netz."""
    from stan.connectors import net
    monkeypatch.setattr(net, "WAITS", (0, 0))


class FakeLLM:
    """Skriptbares LLM: `steps` liefert JSON-Schrittentscheidungen, `answers` die freien Antworten."""

    def __init__(self):
        self.steps: list = []
        self.answers: list = []
        self.calls: list = []
        self.json_max_tokens: list = []
        self.means: dict = {}
        self.last = None
        self.plans: list = []  # wie die Listenabarbeitung vorgehen soll; ohne Vorgabe läuft jeder Eintrag frei mit Werkzeugen
        self.faults: list = []  # was die Endkontrolle bemängelt, je Prüfung eine Liste
        self.changes: list = []  # was es auf eine Beanstandung der Qualitätsinstanz hin ändert, je Nachfrage eine Liste
        self.mended: list = []
        self.verdicts: list = []  # was die Selbstkontrolle sagt; ohne Vorgabe ist alles in Ordnung

    # Was das (gespielte) Modell auf eine offene Frage hin versteht; alles nicht Genannte ist eine Antwort
    MEANS = {"weiß nicht": "weiss_nicht", "keine Ahnung": "weiss_nicht", "zurück": "zurueck", "pause": "pause", "abbrechen": "abbrechen",
             "fertig": "beenden", "doch richtig": "doch_richtig", "karte falsch": "karte_falsch"}

    def json(self, messages, schema, slot=None, max_tokens=512, **kw):
        if "art" in schema.get("properties", {}) and "wert" in schema["properties"]:
            text = messages[-1]["content"].split("<nachricht>\n")[1].split("\n</nachricht>")[0]
            got = self.means.get(text) or self.MEANS.get(text, "antwort")
            return {"art": got, "wert": ""} if isinstance(got, str) else {"art": got[0], "wert": got[1]}
        props = schema.get("properties", {})
        if "voran" in props or "lehren" in props:
            ask = next(k for k in ("voran", "lehren") if k in props)
            i = next((i for i, v in enumerate(self.verdicts) if ask in v), None)
            return self.verdicts.pop(i) if i is not None else {"voran": {"voran": True, "grund": "", "anderer_weg": ""}, "lehren": {"lehren": []}}[ask]
        if "vorgehen" in props and "pruefpunkte" in props:
            plan = {"ziel": "", "art": "werkzeuge", "unterlagen": [], "vorgehen": "", "pruefpunkte": [], "format": "", "gestaltung": "", "entwurf": False, "anhaenge": []}
            return {**plan, **(self.plans.pop(0) if self.plans else {})}
        if "maengel" in props:  # Endkontrolle eines Listeneintrags: ohne Vorgabe nichts zu beanstanden
            return {"maengel": self.faults.pop(0) if self.faults else []}
        if "[Interner Hinweis: die Endkontrolle] So kann" in messages[-1]["content"]:  # Berichtigung an der Stelle: ohne Vorgabe besteht das Modell auf seinem Text
            self.mended.append(messages)
            return {"aenderungen": self.changes.pop(0) if self.changes else []}
        self.calls.append(("json", messages, schema))
        self.json_max_tokens.append(max_tokens)
        if not self.steps:
            return {"action": "answer"}
        nxt = self.steps.pop(0)
        nxt = nxt(messages) if callable(nxt) else nxt
        if isinstance(nxt, dict) and nxt.get("action") == "answer" and "text" in nxt and "noch_offen" in str(schema):
            nxt = {"stand": "auskunft", **nxt}
        return nxt

    def prose(self, messages, **kw):
        return self.chat(messages, **kw)

    def text_in(self, messages, schema, **kw):
        return self.chat(messages, json_schema=schema, **kw)

    def chat(self, messages, slot=None, max_tokens=None, json_schema=None, on_token=None, **kw):
        self.calls.append(("chat", messages, None))
        text = self.answers.pop(0) if self.answers else "OK"
        if callable(text):
            text = text(messages)
        if on_token:
            on_token(text)
        self.last = Completion(text=text, prompt_tokens=100, cached_tokens=80, completion_tokens=10)
        return self.last

    def health(self):
        return {"ok": True, "status": "fake", "n_ctx": 16384}


@pytest.fixture(autouse=True)
def own_home(tmp_path_factory, monkeypatch):
    """Kein Test schreibt in das echte Benutzerverzeichnis oder fragt das echte Internet."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("heim")))
    monkeypatch.setattr("stan.documents.fonts._fetched", lambda app, family: False)  # und keiner holt Schriften aus dem Netz


@pytest.fixture
def app(tmp_path, monkeypatch):
    cfg_path = tmp_path / "cfg" / "stan.yaml"
    cfg_path.parent.mkdir()
    cfg_path.write_text(f"root: {tmp_path / 'root'}\nwhatsapp:\n  owner_numbers: ['491700000001']\n"
                        f"  shared_contacts: {{'491700000002': anna}}\n", encoding="utf-8")
    (cfg_path.parent / "secrets.env").write_text("STAN_WEB_SECRET=test-secret-123456789\n"
                                                 "STAN_SIDECAR_TOKEN=sidecar-token-abcdefghijklmnop\n")
    a = App(load_config(cfg_path))
    a.__dict__["llm"] = FakeLLM()
    return a


def make_xlsx(sheets: dict[str, list[list]]) -> bytes:
    import openpyxl
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def make_pdf(pages: list[str]) -> bytes:
    import pymupdf
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        y = 72
        for line in text.split("\n"):
            page.insert_text((72, y), line, fontsize=11)
            y += 16
    return doc.tobytes()


def make_docx(paragraphs: list[tuple[str, str]]) -> bytes:
    import zipfile
    W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = ""
    for style, text in paragraphs:
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        body += f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>"
    xml = f'<?xml version="1.0"?><w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", xml)
    return b.getvalue()


def ingest(app, name: str, data: bytes, scope: str = "owner", role: str = "runtime"):
    q = app.documents.receive(scope, name, data, {"channel": "test"})
    res = app.executor.run("document.ingest", {"quarantine_ref": q}, scope=scope, role=role)
    assert res.ok, res.message
    return res.data


NOTEN = {"Noten": [["Notenübersicht WS25"], [], ["Modul", "Note", "ECTS"], ["Statistik", 1.7, 6],
                   ["Mikroökonomie", 2.3, 6], ["Leadership", 1.3, 5]]}
BUDGET = {"Budget": [["Monat", "Ausgaben", "Kategorie"], ["Jan", 1200, "Miete"], ["Feb", 310.5, "Essen"]]}


def dumps(x):
    return json.dumps(x, ensure_ascii=False)


@pytest.fixture
def read_here(monkeypatch):
    """Dateien im Testprozess lesen statt im Helfer: Was der Test ersetzt, gilt nur hier."""
    from stan.documents import apart
    monkeypatch.setattr(apart, "HERE", True)


@pytest.fixture(autouse=True)
def _says_yes(request, monkeypatch):
    """Anlegen und Ändern von Abläufen und wiederkehrenden Aufgaben fragt immer. Tests, denen es um anderes geht, antworten sofort „ja“; wer die Frage selbst prüft, nimmt @pytest.mark.fragt."""
    if request.node.get_closest_marker("fragt"):
        return
    from stan.ops import executor, trust
    real = executor.Executor._run

    def run(self, name, args, **kw):
        r = real(self, name, args, **kw)
        if r.status == "approval_required" and getattr(self.ops[name].approval, "reviewed", False) and trust.LEVEL.get() >= trust.OWN:
            self.app.approvals.decide(r.approval.approval_id, approve=True, actor_id="owner", channel="cli_local")
            r = real(self, name, args, **{**kw, "role": "owner", "approval_id": r.approval.approval_id})
        return r
    monkeypatch.setattr(executor.Executor, "_run", run)
