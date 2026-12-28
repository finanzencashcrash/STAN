"""Eine Liste von vorn bis hinten: einmal planen, je Eintrag ein Zug, geprüfte Ergebnisse, nichts Kaputtes geht raus, nichts geht verloren.

Das Modell ist gespielt, aber mit Absicht mittelmäßig: Es übersieht etwas, verlangt Times New Roman, fällt mittendrin aus und schafft einen Eintrag nie."""

import json
import re

import pymupdf
import pytest

from conftest import FakeLLM
from conftest import ingest as _ingest
from test_letters import BODY, END, HEAD, LETTER, reference
from test_workflows import ctx

from stan import evaluate
from stan.agent.tools import run_tool
from stan.documents.make import make
from stan.llm.client import LLMBadOutput, LLMUnavailable
from stan.services import worklist
from stan.services.worker import Worker

TIMES = "@page {margin: 40pt} body {font-family: 'Times New Roman', serif; font-size: 12pt} p {text-align: left}"
PLACES = ("Kiel", "Hamburg", "Bremen", "Rostock", "Schwerin", "Lübeck", "Flensburg", "Husum", "Plön", "Preetz", "Eutin", "Heide", "Itzehoe", "Neumünster", "Rendsburg", "Schleswig", "Wismar", "Stade", "Cuxhaven")


def letter(n, **change):
    text = LETTER.replace("Werft Kiel AG", f"Werft {PLACES[n]} AG").replace("24143 Kiel", f"2414{n % 10} {PLACES[n]}")
    for a, b in (change.get("ersetzt") or {}).items():
        assert a in text
        text = text.replace(a, b, 1)
    return text + change.get("dahinter", "")


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=Clerk())
    e.app.warm_done = True
    with e.app.db.tx() as c:
        c.execute("DELETE FROM tasks")
    e.own = _ingest(e.app, "Mein Anschreiben.pdf", reference("sans-serif"))["document_id"]
    e.cv = _ingest(e.app, "Lebenslauf.md", ("# Lebenslauf\nMax Beispiel, Musterweg 1, 24103 Kiel, 0431 555010\nAssistenz im Projektmanagement seit drei Jahren").encode())["document_id"]
    e.app.llm.plan["unterlagen"] = [e.cv]
    return e


def old_file(e, name, text, *, css=TIMES, source=True, fmt="pdf"):
    """Eine Datei, wie frühere Fassungen sie ohne Prüfung angelegt haben."""
    d = e.app.documents
    r = d.process("owner", d.receive("owner", f"{name}.{fmt}", make(fmt, text, css), {"channel": "erstellt"}), title=name)
    if source:
        d.keep_source("owner", r.document_id, text, css)
    return r.document_id


def old_draft(e, subject, *docs):
    """Ein Entwurf aus der Zeit, als Anhänge noch nicht geprüft wurden."""
    return e.app.google.draft_create("", subject, "Guten Tag,\n\nanbei meine Unterlagen.\n\nMax Beispiel", None, None, [e.app.documents.original("owner", d) for d in docs], list(docs), None)["handle"]


def drain(e, n=400):
    w = Worker(e.app)
    for _ in range(n):
        with e.app.db.tx() as c:
            c.execute("UPDATE tasks SET not_before=NULL")
        if not (got := e.app.ledger.acquire("t", kinds=["work_list", "job"], lease_s=600)):
            return
        w.run_task(*got)


def face(data):
    return {re.sub(r"[-, ]?(Bold|Regular|Italic|Roman)$", "", f[3].split("+")[-1]).replace(" Regular", "").replace(" Bold", "") for p in pymupdf.open("pdf", data) for f in p.get_fonts()}


def newest(e, did):
    from stan.services.flow import latest
    return latest(e.app, "owner", did)["document_id"]


def start(e, **a):
    r = json.loads(run_tool(ctx(e), "work_list", {"titel": "Bewerbungen prüfen", "eintraege": ["Dokumente: Bewerbung"], "auftrag": "Prüfe jedes Anschreiben und korrigiere es, bis man es so abschicken kann.", **a}))
    assert r.get("status") == "gestartet", r
    return r


class Clerk(FakeLLM):
    """Gespieltes Modell für Listen: findet Offensichtliches beim Lesen, den Rest erst, wenn die Prüfung es nennt."""

    def __init__(self):
        super().__init__()
        self.plan = {"ziel": "Jede Bewerbung lässt sich so abschicken", "art": "datei", "unterlagen": [], "vorgehen": "Lies jeden Satz gegen den Lebenslauf.", "pruefpunkte": ["Keine Lücken", "Richtige Firma"],
                     "format": "", "gestaltung": "", "entwurf": False, "anhaenge": []}
        self.out, self.asked, self.planned, self.work, self.judge = 0, [], 0, self.reads, lambda text, messages: []

    def json(self, messages, schema, **kw):
        props = schema.get("properties", {})
        if self.out:
            self.out -= 1
            raise LLMUnavailable("weg")
        if "vorgehen" in props:
            self.planned += 1
            return dict(self.plan)
        if "maengel" in props and (m := re.search(r"<ergebnis>\n(.*?)\n</ergebnis>", messages[-1]["content"], re.S)):
            return {"maengel": self.judge(m[1], messages)}
        if "befund" in props:
            self.asked.append(messages)
            got = self.work(messages, props)
            return {"fehlt": "", "befund": "Geprüft.", "inhalt": "", "name": "", **({"dokument": props["dokument"]["enum"][0], "aenderungen": []} if "dokument" in props else {}),
                    **({"mail": {"an": "", "betreff": "", "text": ""}} if "mail" in props else {}), **got}
        return super().json(messages, schema, **kw)

    def reads(self, messages, props):
        text, said, out = messages[1]["content"], messages[-1]["content"], []
        if "NIE ZU SCHAFFEN" in text:
            return {}
        if "Hansa Logistik" in text:
            out.append({"alt": "bei der Hansa Logistik", "neu": "bei Ihnen"})
        if len(messages) > 2 and (m := re.search(r"Platzhalter oder Vermerk „([^“]+)“", said)):
            out.append({"alt": f" {m[1]}", "neu": ""})
        return {"aenderungen": out, "befund": "Eine Stelle berichtigt." if out else "Alles in Ordnung."}


def nineteen(e):
    """19 Bewerbungen, jede auf ihre Art kaputt."""
    made = {}
    for n in range(19):
        how, extra = ("times", {}) if n < 6 else (
            ("lücke", {"ersetzt": {"Lenkungskreise vor": "Lenkungskreise [Beispiel ergänzen] vor"}}) if n < 8 else ("vermerk", {"dahinter": "\n\n---\n\n**Skill-Check:** 9/10"}) if n < 10 else
            ("betreff", {"ersetzt": {"**Bewerbung als": "**Betreff: Bewerbung als"}}) if n < 12 else ("gruß", {"ersetzt": {"Mit freundlichen Grüßen": "Mit freundlichem Gruß"}}) if n == 12 else
            ("doppelt", {"ersetzt": {BODY[0]: BODY[0] + "\n\n" + BODY[0]}}) if n == 13 else ("firma", {"ersetzt": {"halte den Kontakt": "halte bei der Hansa Logistik den Kontakt"}}) if n == 14 else
            ("ohne text", {}) if n < 17 else ("datum", {"ersetzt": {"27. Dezember 2026": "3. März 2026"}}) if n == 17 else ("nie", {"ersetzt": {"Risikolisten": "Risikolisten [NIE ZU SCHAFFEN]"}}))
        made[n] = (how, old_file(e, f"Bewerbung {PLACES[n]}", letter(n, **extra), source=how != "ohne text"))
    return made


def test_nineteen_broken_letters_come_back_ready_to_send(e):
    """Regression (28.12.): zwei Stunden für 19 Bewerbungen, auf einmal Times New Roman, am Ende trotzdem kaputte dabei."""
    made = nineteen(e)
    drafts = {n: old_draft(e, f"Bewerbung {PLACES[n]}", did, e.cv) for n, (_, did) in made.items() if n % 2 == 0}
    e.wa.texts.clear()
    assert start(e)["anzahl"] == 19  # der eigene Brief und der Lebenslauf sind keine Einträge
    drain(e)
    assert len(e.wa.texts) == 1 and "18 von 19 erledigt" in e.wa.texts[0] and "nicht mitgeschickt" in e.wa.texts[0] and "NIE ZU SCHAFFEN" in e.wa.texts[0].split("nicht mitgeschickt")[1]
    assert "muster=true" not in e.wa.texts[0] and "Nur Form und Aussehen berichtigt" in e.wa.texts[0]
    for n, (how, did) in made.items():
        now = newest(e, did)
        data = e.app.documents.original("owner", now)[1]
        text = re.sub(r"\s+", " ", "".join(p.get_text() for p in pymupdf.open("pdf", data)))
        if how == "nie":
            assert now == did  # liegt noch da wie vorher, ging aber nicht raus
            continue
        assert len(pymupdf.open("pdf", data)) == 1 and len(face(data)) == 1 and not re.search("roman|times|serif", str(face(data)), re.I), (n, how, face(data))
        assert "justify" in __import__("stan.documents.look", fromlist=["x"]).read(data, "x.pdf"), (n, how)
        assert not re.search(r"\[|\*\*|Betreff:|Skill-Check|Hansa|März", text) and f"Werft {PLACES[n]} AG" in text and text.count("mit großem Interesse") == 1 and text.rstrip().endswith("Max Beispiel"), (n, how, text)
    # Im Entwurf hängt die neue Fassung unter demselben Namen, der Lebenslauf bleibt dran, der Text auch
    raw = {str(e.g.mail(d)["Subject"]): e.g.mail(d) for d in e.g.drafts}
    for n, h in drafts.items():
        how, did = made[n]
        files = {p.get_filename(): p.get_payload(decode=True) for p in raw[f"Bewerbung {PLACES[n]}"].iter_attachments()}
        assert files[f"Bewerbung {PLACES[n]}.pdf"] == e.app.documents.original("owner", newest(e, did))[1] and "Lebenslauf.md" in files and len(files) == 2, (n, how)
    # Eine Datei zum Durchlesen statt 18 einzelner, das Misslungene ist nicht dabei
    (name, data), = [(f[0], f[1]) for f in e.wa.files]
    whole = pymupdf.open("pdf", data)
    assert "alle 18" in name and len(whole) == 18 and len(whole.get_toc()) == 18 and "NIE ZU SCHAFFEN" not in "".join(p.get_text() for p in whole)


def test_one_plan_and_one_reading_per_entry(e):
    """Was für alle gleich ist, steht vorn und Zeichen für Zeichen gleich: Nur so liest das Modell es ein einziges Mal."""
    for n in range(6):
        old_file(e, f"Bewerbung {PLACES[n]}", letter(n))
    start(e)
    drain(e)
    assert e.app.llm.planned == 1 and len(e.app.llm.asked) == 6
    assert len({m[0]["content"] for m in e.app.llm.asked}) == 1 and "Assistenz im Projektmanagement seit drei Jahren" in e.app.llm.asked[0][0]["content"]
    # Noch einmal dieselbe Prüfung: nichts zu ändern, keine neuen Fassungen, keine Dateien doppelt
    before, sent = len(e.app.documents.list("owner", include_superseded=True)), len(e.wa.files)
    start(e)
    drain(e)
    assert len(e.app.documents.list("owner", include_superseded=True)) == before and len(e.wa.files) == sent and "War schon in Ordnung" in e.wa.texts[-1] and "6 von 6 erledigt" in e.wa.texts[-1]


def test_outages_and_restarts_in_the_middle_cost_nothing(e):
    made = nineteen(e)
    start(e)
    w = Worker(e.app)
    for k in range(200):
        with e.app.db.tx() as c:
            c.execute("UPDATE tasks SET not_before=NULL")
        if k % 3 == 1:
            e.app.llm.out = 1
        got = e.app.ledger.acquire("t", kinds=["work_list"], lease_s=600)
        if not got:
            break
        if k % 7 == 5:  # Strom weg, bevor irgendetwas passiert ist: Der Stand liegt auf der Platte
            e.app.ledger.release_all()
            continue
        w.run_task(*got)
    assert "18 von 19 erledigt" in e.wa.texts[-1] and sum("erledigt" in t for t in e.wa.texts) == 1
    assert e.app.llm.planned == 1
    titles = [m["title"] for m in e.app.documents.list("owner") if m["title"].startswith("Bewerbung")]
    assert len(titles) == len(set(titles)) == len(made)


def test_heavy_faults_go_back_until_fixed_and_what_stays_wrong_is_withheld(e):
    old_file(e, "Bewerbung gut", letter(0, ersetzt={"Risikolisten": "Risikolisten mit SAP"}))
    old_file(e, "Bewerbung schlecht", letter(1, ersetzt={"Risikolisten": "Risikolisten mit Oracle"}))

    def work(messages, props):
        if "Oracle" in messages[1]["content"]:
            return {"aenderungen": [{"alt": "Termine, Budgets", "neu": f"Termine{len(messages)}x, Budgets"}] if len(messages) == 2 else []}
        return {"aenderungen": [{"alt": "Termine, Budgets", "neu": "Fristen, Budgets"}] if len(messages) == 2 else [{"alt": " mit SAP", "neu": ""}]}
    e.app.llm.work = work
    e.app.llm.judge = lambda text, m: [{"stelle": w, "was": "steht in keinem Lebenslauf", "schwer": True} for w in ("mit SAP", "mit Oracle") if w in text]
    start(e)
    drain(e)
    said = e.wa.texts[-1]
    assert "1 von 2 erledigt" in said and "mit Oracle" in said.split("nicht mitgeschickt")[1] and [f[0] for f in e.wa.files] == ["Bewerbung gut.pdf"]
    text = pymupdf.open("pdf", e.wa.files[0][1])[0].get_text()
    assert "SAP" not in text and "Fristen" in text


def test_new_files_with_drafts_for_any_kind_of_list(e):
    """Dieselbe Technik für etwas ganz anderes: Rechnungen, je Kunde eine Datei und ein Entwurf."""
    e.app.llm.plan.update(entwurf=True, format="pdf", unterlagen=[], anhaenge=[e.cv])

    def work(messages, props):
        who = re.search(r"Kunde (\w+)", messages[1]["content"])[1]
        return {"inhalt": f"# Rechnung {who}\n\n| Leistung | Betrag |\n|---|---|\n| Beratung | 80 € |\n\nBitte überweisen Sie bis zum Monatsende.", "name": f"Rechnung {who}",
                "mail": {"an": f"{who.lower()}@kunde.example", "betreff": f"Rechnung {who}", "text": f"Guten Tag,\n\nanbei die Rechnung für {who}."}}
    e.app.llm.work = work
    start(e, titel="Rechnungen", eintraege=["Kunde Meyer, meyer@kunde.example, Beratung 80 €", "Kunde Schulze, Beratung 80 €"], auftrag="Schreib je Kunde eine Rechnung und einen Mailentwurf dazu.")
    drain(e)
    mails = [e.g.mail(d) for d in e.g.drafts]
    assert [str(m["Subject"]) for m in mails] == ["Rechnung Meyer", "Rechnung Schulze"] and str(mails[0]["To"]) == "meyer@kunde.example"
    assert not mails[1]["To"] and "Empfänger im Entwurf ist noch leer" in e.wa.texts[-1]  # diese Adresse hat sich das Modell ausgedacht
    assert [[p.get_filename() for p in m.iter_attachments()] for m in mails] == [["Rechnung Meyer.pdf", "Lebenslauf.md"], ["Rechnung Schulze.pdf", "Lebenslauf.md"]]
    assert sorted(f[0] for f in e.wa.files) == ["Rechnung Meyer.pdf", "Rechnung Schulze.pdf"]


def test_the_owners_own_files_are_never_overwritten(e):
    mine = _ingest(e.app, "Bewerbung von mir.pdf", make("pdf", LETTER))["document_id"]
    e.app.llm.work = lambda messages, props: {"aenderungen": [{"alt": "Termine, Budgets", "neu": "Fristen, Budgets"}] if len(messages) == 2 and "Termine, Budgets" in messages[1]["content"] else []}
    start(e, eintraege=[mine])
    drain(e)
    assert newest(e, mine) == mine and "1 von 1 erledigt" in e.wa.texts[-1]
    assert [f[0] for f in e.wa.files] == ["Bewerbung von mir überarbeitet.pdf"] and "Fristen" in pymupdf.open("pdf", e.wa.files[0][1])[0].get_text()


def test_an_entry_that_needs_more_gets_tools_and_a_bad_plan_is_replaced(e):
    llm, n = e.app.llm, []
    llm.work = lambda messages, props: n.append(1) or {"fehlt": "Die Gehaltsangabe steht nicht in der Anzeige."}
    llm.steps = [{"action": "report", "relevant": True, "text": "Nachgesehen, steht jetzt dabei."}]
    start(e, eintraege=["Stelle Hafen AG"], auftrag="Schreib je Stelle eine Notiz.")
    drain(e)
    assert "1 von 1 erledigt" in e.wa.texts[-1] and len(n) == 1  # ein Zug reichte nicht, mit Werkzeugen ging es

    def fails(messages, props):
        raise LLMBadOutput("Kauderwelsch")
    llm.work, llm.planned = fails, 0
    llm.steps = [{"action": "report", "relevant": True, "text": "Fertig."}] * 4
    plan = llm.plan
    llm.plan = type("Zwei", (dict,), {"__iter__": dict.__iter__})(plan)
    first = llm.json
    llm.json = lambda messages, schema, **kw: {**plan, "art": "werkzeuge"} if "vorgehen" in schema.get("properties", {}) and "gescheitert" in messages[-1]["content"] else first(messages, schema, **kw)
    start(e, titel="Notizen", eintraege=["Stelle A", "Stelle B", "Stelle C", "Stelle D"], auftrag="Schreib je Stelle eine Notiz.")
    drain(e)
    assert "4 von 4 erledigt" in e.wa.texts[-1]


def test_done_is_not_believed_when_the_file_was_never_touched(e):
    """Auf dem freien Weg meldet das Modell „fertig“, ohne die Datei anzufassen. Sie wird gelesen, bevor das gilt."""
    wrong = old_file(e, "Bewerbung", letter(0, ersetzt={"halte den Kontakt": "halte bei der Hansa Logistik den Kontakt"}))
    e.app.llm.plan.update(art="datei")
    e.app.llm.work = lambda messages, props: {"fehlt": "Dafür brauche ich Werkzeuge."}
    e.app.llm.judge = lambda text, messages: [{"stelle": "Hansa Logistik", "was": "falsche Firma", "schwer": True}] if "Hansa" in text else []
    fix = {"action": "edit_document", "args": {"document_id": wrong, "ersetzen": [{"alt": "halte bei der Hansa Logistik den Kontakt", "neu": "halte den Kontakt"}]}}
    e.app.llm.steps = [{"action": "report", "relevant": True, "text": "Fertig."}, fix, {"action": "report", "relevant": True, "text": "Berichtigt."}]
    start(e, eintraege=[wrong])
    drain(e)
    assert "1 von 1 erledigt" in e.wa.texts[-1] and not e.app.llm.steps
    assert "Hansa" not in pymupdf.open("pdf", e.wa.files[-1][1])[0].get_text()


def test_a_job_hands_many_entries_to_the_list(e):
    """„Prüf alle Bewerbungen“ landet oft als Auftrag: Er arbeitet die Einträge nicht mehr einzeln und frei ab."""
    from stan.services import job
    for n in range(4):
        old_file(e, f"Bewerbung {PLACES[n]}", letter(n))
    job.start(e.app, "Prüf alle Bewerbungen und schick sie mir", e.conv(), foreign=False)
    e.app.llm.steps = [{"action": "work_list", "args": {"titel": "Bewerbungen", "eintraege": ["Dokumente: Bewerbung"], "auftrag": "Prüfe jedes Anschreiben."}}, {"action": "fertig", "text": "Alle vier sind gut.", "offen": []}]
    w = Worker(e.app)
    for k in range(60):
        with e.app.db.tx() as c:
            c.execute("UPDATE tasks SET not_before=NULL")
        e.app.llm.out = int(k % 2 == 1)  # auch hier fällt das Modell zwischendurch aus
        if not (got := e.app.ledger.acquire("t", kinds=["job", "work_list"], lease_s=600)):
            break
        w.run_task(*got)
    assert "Alle vier sind gut." in e.wa.texts[-1] and len(e.wa.files) == 4 and e.app.llm.planned == 1
    assert not any(re.search("roman|times|serif", str(face(f[1])), re.I) for f in e.wa.files)


def test_nothing_broken_leaves_on_any_way(e):
    """Ein Tor für alle Wege: Anhang, freier Auftrag, eigenes Programm, gespeicherter Ablauf."""
    from stan.services import job
    from stan.services.flow import run_skill
    gap = {"Lenkungskreise vor": "Lenkungskreise [Beispiel ergänzen] vor"}
    bad = old_file(e, "Bewerbung kaputt", letter(0, ersetzt=gap))
    r = json.loads(run_tool(ctx(e), "mail_draft", {"subject": "Bewerbung", "body": "Guten Tag,\n\nanbei meine Unterlagen.", "attachments": [bad]}))
    assert "Beispiel ergänzen" in r["fehler"] and not e.g.drafts
    # Im freien Auftrag: einmal zurück zum Ausbessern, dann geht das Gute raus und das Kaputte nicht
    good = old_file(e, "Bewerbung gut", letter(1))
    raw = old_file(e, "Bewerbung aus eigenem Programm", letter(2, ersetzt=gap), source=False)
    job.start(e.app, "Schick mir die Bewerbungen", e.conv(), foreign=False)
    fertig = {"action": "fertig", "text": "Hier sind sie.", "offen": []}
    seen = []
    e.app.llm.steps = [*({"action": "send_file", "args": {"document_id": d}} for d in (bad, good, raw)), fertig, lambda m: seen.append(m[-1]["content"]) or fertig]
    drain(e)
    assert "geht es nicht raus" in seen[0] and [f[0] for f in e.wa.files] == ["Bewerbung gut.pdf"]
    assert "Nicht mitgeschickt" in e.wa.texts[-1] and "Bewerbung kaputt" in e.wa.texts[-1] and "eigenem Programm" in e.wa.texts[-1]
    # Der Ablauf bessert nach, statt abzubrechen
    assert e.app.executor.run("skill.save", {"skill": {"name": "brief", "title": "Brief", "goal": "Brief als PDF", "input": "Stelle", "documents": [], "steps": [
        {"title": "Schreiben", "uses": ["eingabe"], "instruction": "Schreib den Brief.", "show": True}, {"title": "PDF", "tool": "create_file", "bind": {"content": "schritt1", "format": "=pdf", "filename": "=Brief Neu"}}]}}, role="owner").ok
    e.app.llm.answers = [letter(3, ersetzt={"als früher.": "als"})]
    e.app.llm.steps = [{"aenderungen": [{"alt": "weniger Zeit als", "neu": "weniger Zeit als früher."}]}]
    res = run_skill(e.app, "owner", "brief", "Werft Rostock AG, Herr Jansen, 24143 Rostock, 27. Dezember 2026, Musterweg 1, 24103 Kiel")
    assert not res["error"] and [f[0] for f in res["files"]] == ["Brief Neu.pdf"] and "weniger Zeit als früher." in res["final"]
    # Ein Muster mit gewollten Lücken bleibt möglich
    r = json.loads(run_tool(ctx(e), "create_file", {"filename": "Muster", "format": "pdf", "content": letter(0, ersetzt=gap), "muster": True}))
    from stan.documents.ops import unfit
    assert r["status"] == "erledigt" and not unfit(e.app, "owner", r["ergebnis"]["document_id"]) and unfit(e.app, "owner", bad)


def test_job_that_cannot_go_on_waits_with_everything_it_has(e):
    """Regression: Nach fünf Stunden oder zu vielen Runden war Schluss, Halbes ging raus, und „mach weiter“ fing von vorn an."""
    from stan.services import job
    did = old_file(e, "Bewerbung Kiel", letter(0))
    job.start(e.app, "Prüf die Bewerbung und such die Adresse", e.conv(), foreign=False)
    stuck = {"action": "weiter", "ergebnisse": "Brief geprüft.", "offen": "Adresse suchen"}
    e.app.llm.steps = [{"action": "send_file", "args": {"document_id": did}}, *[stuck] * 12]
    drain(e, 12)
    task, = (t for t in e.app.ledger.unfinished().values() if t.kind == "job")
    assert task.status == "blocked" and not e.wa.files and "Mach weiter" in e.wa.texts[-1] and "noch nicht fertig" in e.wa.texts[-1] and e.app.ledger.heal() == 0
    seen = []
    e.app.llm.steps = [lambda m: seen.append(str(m)) or {"action": "fertig", "text": "Adresse gefunden, alles fertig.", "offen": []}]
    assert e.app.ledger.resolve([task.task_id], "retry")
    drain(e, 5)
    assert "Brief geprüft." in seen[0] and "alles fertig" in e.wa.texts[-1] and [f[0] for f in e.wa.files] == ["Bewerbung Kiel.pdf"]


def test_many_forms_to_name_entries(e):
    ids = [old_file(e, f"Bewerbung {PLACES[n]}", letter(n)) for n in range(3)]
    run_tool(ctx(e), "mail_draft", {"subject": "Bewerbung Kiel", "body": "Guten Tag,\n\nanbei.", "attachments": [ids[0]]})
    assert [x.split(":")[0] for x in worklist.pick(e.app, "Dokumente: bewerbung")] == ids and worklist.pick(e.app, "Entwürfe") == ["ENT1: Bewerbung Kiel"]
    assert worklist.pick(e.app, "Dokumente: gibtsnicht") == [] and worklist.pick(e.app, "Brief an die Bank") is None
    r = json.loads(run_tool(ctx(e), "work_list", {"titel": "Nichts", "eintraege": ["Dokumente: gibtsnicht"], "auftrag": "Prüfe jedes davon."}))
    assert "list_documents" in r["fehler"]
    assert worklist.named("ENT4: Brief zu D12, https://x.example/D99") == ["ENT4", "D12"]
    assert END and HEAD
