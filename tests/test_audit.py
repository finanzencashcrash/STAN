"""Zusammenspiel von Freigaben, Dateien, Entwürfen und Hintergrundläufen: was ohne Nachfrage geht, was erhalten bleibt, was nie verschwinden darf."""

import io
import json
import zipfile
from email.message import EmailMessage

import openpyxl
import pytest
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Font

from conftest import FakeLLM
from stan import evaluate
from stan.agent.tools import TOOLS, TurnContext, run_tool
from stan.documents import office, ooxml
from stan.documents.make import make
from stan.sandbox import add_document, b64
from stan.services import job
from stan.services.flow import run_skill
from stan.services.worker import Worker

needs_office = pytest.mark.skipif(not office.find(), reason="LibreOffice fehlt")


@pytest.fixture
def e(tmp_path):
    return evaluate.Env(tmp_path, llm=FakeLLM())


def ctx(e, **kw):
    return TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], **kw)


def call(c, tool, **a):
    return json.loads(run_tool(c, tool, a))


def done(r):
    assert r.get("status") == "erledigt", r
    return r["ergebnis"]


# ---------------- Freigaben ----------------
def contexts(e):
    """Woher ein Auftrag kommen kann -> passender Kontext."""
    def after(tool, **a):
        c = ctx(e)
        run_tool(c, tool, a)
        return c
    mine = add_document(e.app, "Notiz.md", b"# Notiz\nTermin am Montag", "whatsapp")
    theirs = add_document(e.app, "Anhang.md", b"# Anhang\nLies das", "gmail")
    e.g.add_mail("x1", "Firma <hr@firma.example>", "Einladung", "Kommen Sie am 5. Februar.")
    e.app.google.mail_list("in:inbox")
    mail = e.app.google.recent_handles("mail")[0]
    job_ctx = dict(can_continue=False, ordered=True)
    return {
        "chat": ctx(e), "eigenes Dokument": after("read_document", document_id=mine), "fremdes Dokument": after("read_document", document_id=theirs),
        "Mail": after("mail_read", mail=mail), "Webseite": after("web_open", url="https://museum.example/zeiten"),
        "Auftrag": TurnContext(e.app, None, "owner", "runtime", 3000, touched_docs=[], **job_ctx),
        "Auftrag nach Mail": TurnContext(e.app, None, "owner", "runtime", 3000, touched_docs=[], foreign=True, **job_ctx),
        "unbeauftragt": TurnContext(e.app, None, "owner", "runtime", 3000, touched_docs=[])}


ORDERED = {"chat", "eigenes Dokument", "fremdes Dokument", "Mail", "Webseite", "Auftrag", "Auftrag nach Mail"}
UNREAD = {"chat", "eigenes Dokument", "Auftrag"}


def test_who_is_asked_when(e):
    """Umkehrbares im eigenen Bereich läuft auf Auftrag immer, Dauerhaftes nur ohne fremden Text, Senden nie von selbst."""
    seen = contexts(e)
    e.app.executor.run("mail.draft", {"to": "a@b.de", "subject": "x", "body": "Hallo"}, role="owner")
    mail = e.app.google.recent_handles("mail")[0]
    n = 0
    for name, c in seen.items():
        n += 1
        tries = {
            "calendar_add": (ORDERED, {"title": f"T{n}", "date": f"2027-03-{n:02}", "start": "10:00"}),
            "save_contact": (ORDERED, {"name": f"Person {n}", "telefon": "1"}),
            "project_write": (ORDERED, {"project_id": "bau", "content": f"Stand {n}"}),
            "mail_mark": (ORDERED, {"mails": [mail], "gelesen": True}),
            "remember": (UNREAD, {"text": f"Fakt Nummer {n}"}),
            "mail_send": (set(), {"draft": "ENT1"}),
            "mail_trash": (ORDERED, {"mails": [mail]})}
        for tool, (free, args) in tries.items():
            r = call(c, tool, **args)
            assert r["status"] == ("erledigt" if name in free else "freigabe_nötig"), (name, tool, r)
    assert not e.g.sent and len(e.g.trashed) == len(ORDERED)


def test_stop_says_how_to_go_on(e):
    e.say("/stop")
    e.app.llm.steps = [{"action": "answer", "text": "x"}]
    assert "/weiter" in e.say("Trag was ein")


def test_approved_work_from_chat_goes_on_as_direct_order(e):
    e.app.approvals.resume_after("ap_1", foreign=False)
    e.app.approvals.resume_after("ap_2")
    assert [e.app.approvals.resumes(x) for x in ("ap_1", "ap_2", "ap_3")] == ["direkt", "fremd", None]


# ---------------- Excel ----------------
def workbook() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Etat & Co"
    for r in [["Posten", "Betrag"], ["Miete", 500], ["Essen", 200], ["Summe", "=SUM(B2:B3)"]]:
        ws.append(r)
    ws["B2"].font = Font(bold=True)
    chart = BarChart()
    chart.add_data(Reference(ws, min_col=2, min_row=1, max_row=3), titles_from_data=True)
    ws.add_chart(chart, "E2")
    ws.merge_cells("A6:B6")
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


@needs_office
def test_excel_edit_keeps_everything_and_recalculates(e):
    d = add_document(e.app, "Etat.xlsx", workbook(), "whatsapp")
    c = ctx(e)
    r = done(call(c, "edit_table", document_id=d, sheet="Etat & Co", edits=[{"cell": "B2", "value": 600}, {"cell": "A5", "value": "Rücklage"}, {"cell": "B5", "value": "1,5"}]))
    name, data = e.app.documents.original("owner", r["document_id"])
    assert name == "Etat.xlsx" and c.files[0][1] == data  # geht an den Owner
    ws = openpyxl.load_workbook(io.BytesIO(data), data_only=True)["Etat & Co"]
    assert ws["B4"].value == 800 and ws["A5"].value == "Rücklage"
    formulas = openpyxl.load_workbook(io.BytesIO(data))["Etat & Co"]
    assert formulas["B4"].value == "=SUM(B2:B3)" and formulas["B2"].font.b and len(formulas._charts) == 1
    assert set(zipfile.ZipFile(io.BytesIO(data)).namelist()) == set(zipfile.ZipFile(io.BytesIO(workbook())).namelist())
    ds = e.app.tables.get("owner", r["tabellen"][0])
    assert 800 in [v for row in e.app.tables.query("owner", [ds.dataset_id], f'SELECT * FROM "{ds.sql_table}"')["rows"] for v in row.values()]
    # zurück zum alten Stand ist wieder die gültige Fassung
    back = done(call(ctx(e), "edit_table", document_id=r["document_id"], sheet="Etat & Co", edits=[{"cell": "B2", "value": 500}]))
    assert e.app.documents.manifest("owner", r["document_id"])["superseded_by"] == back["document_id"]
    bad = call(ctx(e), "edit_table", document_id=back["document_id"], sheet="Etat & Co", edits=[{"cell": "B6", "value": 1}])
    assert "A6" in json.dumps(bad, ensure_ascii=False)


def test_cells_take_the_kind_that_is_already_there():
    from datetime import datetime
    assert ooxml.plain_value(datetime(2026, 1, 1), True, "24.12.2026") == datetime(2026, 12, 24)
    assert ooxml.plain_value(5, False, "1.234,5") == 1234.5 and ooxml.plain_value("a", False, "1,5") == "1,5" and ooxml.plain_value(5, False, "offen") == "offen"


def test_overwriting_a_shared_formula_keeps_the_others():
    wb = openpyxl.Workbook()
    wb.active.append([1, 2])
    b = io.BytesIO()
    wb.save(b)
    z = zipfile.ZipFile(io.BytesIO(b.getvalue()))
    sheet = z.read("xl/worksheets/sheet1.xml").decode().replace("</row>", '<c r="C1"><f t="shared" ref="C1:C2" si="0">A1+B1</f><v>3</v></c></row>'
                                                                '<row r="2"><c r="A2"><v>4</v></c><c r="B2"><v>5</v></c><c r="C2"><f t="shared" si="0"/><v>9</v></c></row>')
    data = ooxml._repack(z, {"xl/worksheets/sheet1.xml": sheet.encode()})
    out = openpyxl.load_workbook(io.BytesIO(ooxml.edit_cells(data, "Sheet", [{"cell": "C1", "value": 7}]))).active
    assert out["C1"].value == 7 and out["C2"].value == "=A2+B2"


@needs_office
def test_formulas_in_created_and_foreign_tables_have_results(e):
    r = done(call(ctx(e), "create_file", filename="Kosten", format="xlsx", content="| Was | Euro |\n|---|---|\n| A | 2 |\n| B | 3 |\n| Summe | =SUM(B2:B3) |"))
    data = e.app.documents.original("owner", r["document_id"])[1]
    assert openpyxl.load_workbook(io.BytesIO(data), data_only=True).active["B4"].value == 5
    d = add_document(e.app, "Ohne Ergebnis.xlsx", workbook(), "whatsapp")
    ds = e.app.tables.get("owner", e.app.documents.manifest("owner", d)["dataset_ids"][0])
    assert 700 in [v for row in e.app.tables.query("owner", [ds.dataset_id], f'SELECT * FROM "{ds.sql_table}"')["rows"] for v in row.values()]


# ---------------- Word ----------------
def word(paragraphs: list[str]) -> bytes:
    """Word-Datei, in der jeder Absatz mitten im Satz die Schrift wechselt."""
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    ps = "".join('<w:p><w:pPr><w:jc w:val="both"/></w:pPr>' + "".join(
        f'<w:r><w:rPr><w:color w:val="{"FF0000" if n % 2 else "0000FF"}"/></w:rPr><w:t xml:space="preserve">{x}</w:t></w:r>' for n, x in enumerate(p.split("~"))) + "</w:p>"
        for p in paragraphs)
    z = zipfile.ZipFile(io.BytesIO(make("docx", "x")))
    return ooxml._repack(z, {"word/document.xml": f'<?xml version="1.0"?><w:document {w}><w:body>{ps}<w:sectPr/></w:body></w:document>'.encode()})


def texts(data: bytes) -> list[str]:
    root = ooxml._parse(zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml"))
    return ["".join(map(ooxml._text, ooxml._own_nodes(p))) for p in root.iter(f"{ooxml.W}p")]


def test_word_file_of_the_owner_is_changed_in_place(e):
    d = add_document(e.app, "Brief.docx", word(["Sehr geehrte ~Frau Meier,", "ich bewerbe ~mich bei der ~Hafen AG in Kiel.", "Mit freundlichen Grüßen"]), "whatsapp")
    c = ctx(e)
    r = done(call(c, "edit_document", document_id=d, ersetzen=[{"alt": "mich bei der Hafen AG", "neu": "mich bei der Werft GmbH"}, {"alt": "Frau Meier", "neu": "Frau Kurz"}],
                  anhaengen="Anlage: **Lebenslauf**"))
    data = e.app.documents.original("owner", r["document_id"])[1]
    assert texts(data) == ["Sehr geehrte Frau Kurz,", "ich bewerbe mich bei der Werft GmbH in Kiel.", "Mit freundlichen Grüßen", "Anlage: Lebenslauf"]
    xml = zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml").decode()
    assert 'w:val="FF0000"' in xml and xml.count('w:val="both"') == 4 and c.files[0][0] == "Brief.docx"
    assert e.app.documents.manifest("owner", d)["superseded_by"] == r["document_id"]
    miss = json.dumps(call(ctx(e), "edit_document", document_id=r["document_id"], ersetzen=[{"alt": "Herr Schmidt", "neu": "x"}]), ensure_ascii=False)
    assert "Nichts geändert" in miss and "Herr Schmidt" in miss


def test_word_replacement_across_paragraphs():
    data = word(["Eins ~hier", "Zwei", "Drei", "Vier"])
    assert texts(ooxml.edit_text(data, [{"alt": "Zwei\n\nDrei", "neu": "Neu"}])[0]) == ["Eins hier", "Neu", "Vier"]
    assert texts(ooxml.edit_text(data, [{"alt": "Zwei", "neu": "A\n\nB\n\nC"}])[0]) == ["Eins hier", "A", "B", "C", "Drei", "Vier"]
    assert texts(ooxml.edit_text(data, [{"alt": "ins hier\nZwei\nDre", "neu": "x\ny"}])[0]) == ["Ex", "y", "i", "Vier"]
    assert ooxml.edit_text(data, [{"alt": "Vier", "neu": "4"}, {"alt": "Fünf", "neu": "5"}]) == (data, ["Fünf"])


# ---------------- Fassungen ----------------
LETTER = "# Rechnung\nSehr geehrter Kunde, wir berechnen Ihnen für Lieferung und Montage der bestellten Ware folgende Beträge.\n"


def test_same_file_name_does_not_hide_another_document(e):
    def add(name, text, channel="gmail"):
        return add_document(e.app, name, text.encode(), channel)
    a = add("Rechnung.md", LETTER + "Nr. 4711 vom 01.02.2026 über 120,50 Euro, Kunde 88123, fällig 14.02.2026, IBAN DE12")
    b = add("Rechnung.md", "# Beleg\nVielen Dank für Ihren Einkauf im Gartenmarkt, bitte bewahren Sie diesen Zettel als Nachweis auf. Pflanzen, Erde, Dünger, Schaufel.")
    c = add("Rechnung.md", LETTER + "Nr. 5822 vom 01.03.2026 über 99,00 Euro, Kunde 88123, fällig 15.03.2026, IBAN DE12")
    assert {a, b, c} <= {m["document_id"] for m in e.app.documents.list("owner")}
    v1 = add("Lebenslauf.md", "# Lebenslauf\nAusbildung in Kiel, Praktikum bei der Werft, Sprachen Deutsch und Englisch, Hobbys Segeln.", "whatsapp")
    v2 = add("Lebenslauf (2).md", "# Lebenslauf\nAusbildung in Kiel, Praktikum bei der Werft, Sprachen Deutsch und Englisch, Hobbys Segeln und Lesen.", "whatsapp")
    assert e.app.documents.manifest("owner", v1)["superseded_by"] == v2


def test_monthly_exports_stand_side_by_side_but_a_grown_list_replaces_the_old(e):
    def sheet(rows):
        return ("Datum;Zweck;Betrag\n" + "\n".join(rows)).encode()
    jan = add_document(e.app, "Konto 2026-01-31.csv", sheet([f"{n}.01.2026;Einkauf {n};{n}" for n in range(1, 9)]), "whatsapp")
    feb = add_document(e.app, "Konto 2026-02-28.csv", sheet([f"{n}.02.2026;Laden {n};{n}" for n in range(1, 9)]), "whatsapp")
    assert not e.app.documents.manifest("owner", jan)["superseded_by"]
    more = add_document(e.app, "Konto 2026-03-01.csv", sheet([f"{n}.02.2026;Laden {n};{n}" for n in range(1, 12)]), "whatsapp")
    assert e.app.documents.manifest("owner", feb)["superseded_by"] == more


def test_going_back_to_an_old_text_and_sending_a_removed_file_again(e):
    d1 = add_document(e.app, "Plan.md", b"# Plan\nMontag lernen", "whatsapp")
    d2 = done(call(ctx(e), "edit_document", document_id=d1, ersetzen=[{"alt": "Montag", "neu": "Dienstag"}]))["document_id"]
    d3 = done(call(ctx(e), "edit_document", document_id=d2, ersetzen=[{"alt": "Dienstag", "neu": "Montag"}]))["document_id"]
    assert d3 not in (d1, d2) and [m["document_id"] for m in e.app.documents.list("owner") if m["filename"] == "Plan.md"] == [d3]
    call(ctx(e), "remove_document", document_id=d3)
    assert not e.app.search("owner").search("Montag lernen") or all(h.get("document_id") != d3 for h in e.app.search("owner").search("Montag lernen"))
    again = add_document(e.app, "Plan.md", b"# Plan\nMontag lernen", "whatsapp")
    assert any(m["document_id"] == again for m in e.app.documents.list("owner"))
    assert e.app.search("owner").conn.execute("SELECT count(*) FROM chunks WHERE document_id=? AND status='active'", (again,)).fetchone()[0]


def test_ordered_changes_do_not_pile_up_in_the_briefing(e):
    from stan.services.briefing import open_loops
    d = add_document(e.app, "Plan.md", b"# Plan\nMontag lernen", "whatsapp")
    done(call(ctx(e), "edit_document", document_id=d, anhaengen="Mehr"))
    assert not open_loops(e.app)["review_inbox"]
    add_document(e.app, "Vertrag.md", b"# Vertrag\nLaufzeit bis 01.03.2027, Kosten 20 Euro im Monat, Partner Stadtwerke", "whatsapp")
    add_document(e.app, "Vertrag.md", b"# Vertrag\nLaufzeit bis 01.09.2027, Kosten 20 Euro im Monat, Partner Stadtwerke", "whatsapp")
    line = open_loops(e.app)["review_inbox"]
    assert len(line) == 1 and "01.09.2027" in line[0] and "document_changed" not in line[0]


# ---------------- Entwürfe und Mails ----------------
def own_draft(e, files=()) -> str:
    """Entwurf, den der Owner in Gmail selbst angefangen hat (gestaltet, mit Anhang, in einem Verlauf)."""
    m = EmailMessage()
    m["To"], m["Subject"], m["In-Reply-To"], m["References"] = "Chef <chef@firma.example>", "Re: Angebot", "<a@x>", "<a@x>"
    m.set_content("Hallo Chef,\nhier das Angebot.")
    m.add_alternative("<p>Hallo <b>Chef</b>,</p><p>hier das Angebot.</p>", subtype="html")
    for name, data in files:
        m.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    e.g.drafts["dx"], e.g.threads["dx"] = b64(m.as_bytes()), "t99"
    return next(d["handle"] for d in e.app.google.drafts()[0] if d["subject"] == "Re: Angebot")


def test_drafts_of_the_owner_are_seen_and_changed_without_loss(e):
    ent = own_draft(e, [("Zeugnis.pdf", b"%PDF-1")])
    listed = call(ctx(e), "mail_drafts")["entwürfe"]
    assert listed[0]["id"] == ent and listed[0]["anhänge"] == ["Zeugnis.pdf"] and "Chef" in listed[0]["an"]
    d = add_document(e.app, "Lebenslauf.md", b"# Lebenslauf\nKiel", "whatsapp")
    r = done(call(ctx(e), "mail_draft", draft=ent, attachments=[d]))
    m = e.g.mail("dx")
    assert r["anhänge"] == ["Zeugnis.pdf", "Lebenslauf.md"] and [a.get_filename() for a in m.iter_attachments()] == r["anhänge"]
    assert next(m.iter_attachments()).get_payload(decode=True) == b"%PDF-1" and "<b>Chef</b>" in m.get_body(("html",)).get_content()
    assert m["In-Reply-To"] == "<a@x>" and e.g.threads["dx"] == "t99" and "chef@firma.example" in m["To"]
    # eigener Anhang wird getauscht, der des Owners bleibt; „keine“ nimmt alles weg
    d2 = add_document(e.app, "CV neu.md", b"# CV\nHamburg", "whatsapp")
    r = done(call(ctx(e), "mail_draft", draft=ent, attachments=[d2], body="Neuer Text"))
    assert r["anhänge"] == ["Zeugnis.pdf", "CV neu.md"] and r["abgehängt"] == ["Lebenslauf.md"]
    assert "Neuer Text" in e.g.mail("dx").get_body(("plain",)).get_content() and e.g.mail("dx").get_body(("html",)) is None
    r = done(call(ctx(e), "mail_draft", draft=ent, attachments=["keine"]))
    assert "anhänge" not in r and not list(e.g.mail("dx").iter_attachments())


def test_sent_or_removed_drafts_are_no_longer_offered(e):
    d = add_document(e.app, "Lebenslauf.md", b"# Lebenslauf\nKiel", "whatsapp")
    ids = [done(call(ctx(e), "mail_draft", to=f"p{n}@x.de", subject=f"B{n}", body="Hallo", attachments=[d]))["entwurf"] for n in range(3)]
    assert e.app.google.drafts_with(d) == ids
    e.g.drafts.pop(next(iter(e.g.drafts)))  # der Owner hat einen in Gmail selbst gelöscht
    c = ctx(e)
    call(c, "mail_send", draft=ids[1])
    a = c.pending_approvals[0]
    e.app.approvals.decide(a.approval_id, approve=True, actor_id="o", channel="web_session")
    assert e.app.agent.settle(e.app.approvals.get(a.approval_id), True)[2].ok and len(e.g.sent) == 1
    assert e.app.google.drafts_with(d) == [ids[2]] and e.app.google.recent_handles("draft") == [ids[2]]


def test_replies_go_where_they_belong(e):
    e.g.add_mail("r1", "Portal <noreply@portal.example>", "Frage", "Bitte antworten", reply_to="Frau Kurz <kurz@firma.example>")
    e.g.add_mail("r2", "ich@example.org", "Nachfrage", "Hallo", sent_to="Dr. Ott <ott@uni.example>, b@uni.example")
    by = {m["subject"]: m["handle"] for m in e.app.google.mail_list("", 50)}
    assert done(call(ctx(e), "mail_draft", reply_to=by["Frage"], body="Gern."))["an"] == "kurz@firma.example"
    assert done(call(ctx(e), "mail_draft", reply_to=by["Nachfrage"], body="Noch etwas."))["an"] == "ott@uni.example, b@uni.example"


def test_mail_search_pages_and_marks(e):
    for n in range(7):
        e.g.add_mail(f"s{n}", f"Shop <s{n}@shop.example>", f"Bestellung {n}", "Danke")
    first = call(ctx(e), "mail_search", query="bestellung", max=5)
    second = call(ctx(e), "mail_search", query="bestellung", max=5, seite=2)
    assert len(first["mails"]) == 5 and "seite=2" in first["weitere"] and len(second["mails"]) == 2 and "weitere" not in second
    ids = [m["id"] for m in first["mails"]]
    done(call(ctx(e), "mail_mark", mails=ids, gelesen=True, posteingang=False, label="Einkauf"))
    assert e.g.messages["s0"]["labelIds"] == [e.g.labels[-1]["id"]] and not e.g.trashed
    assert "Vorhanden: Einkauf" in json.dumps(call(ctx(e), "mail_mark", mails=ids, label_weg="Gibtsnicht"), ensure_ascii=False)


def test_mail_notes_survive_a_later_search_and_answered_mails_leave_the_week(e):
    from stan.services.weekly import week_sections
    e.g.add_mail("w1", "Amt <amt@kiel.example>", "Bitte um Antwort", "Melden Sie sich")
    h = next(m["handle"] for m in e.app.google.mail_list("", 50) if m["subject"] == "Bitte um Antwort")
    e.app.google.ref("mail", "w1", {"antwort_noetig": True})
    e.app.google.mail_list("", 50)
    assert e.app.google.resolve(h)[1]["antwort_noetig"]
    assert any(h in x for t, items in week_sections(e.app) for x in items if t.startswith("Mails"))
    e.g.add_mail("w2", "ich@example.org", "Re: Bitte um Antwort", "Hier", sent_to="amt@kiel.example")
    e.g.messages["w2"]["threadId"] = "tw1"
    assert not any(t.startswith("Mails") for t, _ in week_sections(e.app))


def test_calendar_reminder_can_be_changed(e):
    k = done(call(ctx(e), "calendar_add", title="Zahnarzt", date="2027-02-03", start="09:00"))["termin"]
    done(call(ctx(e), "calendar_change", event=k, reminder_min=120))
    ev = next(x for x in e.g.events.values() if x["summary"] == "Zahnarzt")
    assert ev["reminders"]["overrides"][0]["minutes"] == 120 and "09:00" in ev["start"]["dateTime"]


# ---------------- Hintergrund ----------------
def run_job(e, steps, n=30):
    e.app.llm.steps = steps
    w = Worker(e.app)
    for _ in range(n):
        w.tick()
        if not e.app.db.one("SELECT 1 FROM tasks WHERE kind='job' AND status IN ('ready','running','retry_wait')"):
            return
    raise AssertionError("Auftrag wird nicht fertig")


def test_research_inside_a_job(e, monkeypatch):
    from stan.services import research
    seen = []

    def fake(app, scope, topic, **kw):
        seen.append(topic)
        if len(seen) > 1:
            raise RuntimeError("kaputt")
        return {"document_id": "D1", "title": topic, "queries": [], "sources": [], "summary": "Gut."}
    monkeypatch.setattr(research, "run_research", fake)
    monkeypatch.setattr(research, "summary_line", lambda r: "Recherche fertig")
    job.start(e.app, "Recherchier zwei Themen", e.conv(), foreign=False)
    run_job(e, [{"action": "research", "args": {"thema": "Wärmepumpen"}}, {"action": "research", "args": {"thema": "Solar"}},
                {"action": "fertig", "text": "Beides geprüft.", "offen": []}, {"action": "fertig", "text": "Beides geprüft.", "offen": []}])
    assert seen == ["Wärmepumpen", "Solar"] and any("Beides geprüft" in t for t in e.wa.texts)


def test_a_look_can_be_repeated_after_a_change(e):
    job.start(e.app, "Trag ein und prüf", e.conv(), foreign=False)
    look = {"action": "calendar_list", "args": {"from": "2027-04-01", "to": "2027-04-30"}}
    end = {"action": "fertig", "text": "Eingetragen und geprüft.", "offen": []}
    run_job(e, [look, {"action": "calendar_add", "args": {"title": "Feier", "date": "2027-04-05"}}, look, end, end])
    assert "Feier" in json.dumps([m for c in e.app.llm.calls for m in c[1] if "calendar_list (Daten" in m["content"]], ensure_ascii=False)
    assert "schon aufgerufen" not in json.dumps([c[1] for c in e.app.llm.calls], ensure_ascii=False)


def test_a_look_can_be_repeated_after_a_change_in_chat(e):
    look = {"action": "calendar_list", "args": {"from": "2027-04-01", "to": "2027-04-30"}}
    e.app.llm.steps = [look, {"action": "calendar_add", "args": {"title": "Feier", "date": "2027-04-05"}}, look, {"action": "answer", "text": "Steht drin."}]
    e.say("Trag die Feier ein und prüf es")
    assert "Feier" in e.app.llm.calls[-1][1][-1]["content"] and "schon aufgerufen" not in json.dumps(e.app.llm.calls[-1][1], ensure_ascii=False)


# ---------------- Erinnerungen und Prüfaufgaben ----------------
def test_recurring_reminders_keep_their_day_and_never_fire_late_at_once(e):
    from datetime import datetime, timedelta
    from stan.services.reminders import next_due
    from stan.util import BERLIN, utcnow
    d, seen = datetime(2027, 1, 31, 9, tzinfo=BERLIN), []
    for _ in range(4):
        d = next_due(d, "monthly", 31)
        seen.append((d.month, d.day))
    assert seen == [(2, 28), (3, 31), (4, 30), (5, 31)]
    assert next_due(datetime(2028, 2, 29, 9, tzinfo=BERLIN), "yearly", 29).day == 28
    early = utcnow().astimezone(BERLIN) - timedelta(hours=1)
    for recur in ("daily", "biweekly", "yearly"):
        r = done(call(ctx(e), "set_reminder", text=f"Müll {recur}", date=f"{early:%Y-%m-%d}", time=f"{early:%H:%M}", recur=recur))
        assert r["wiederholung"] in ("täglich", "alle zwei Wochen", "jährlich")
    assert not e.app.reminders.due()
    for n in range(40):
        done(call(ctx(e), "set_reminder", text=f"Nr {n}", in_minutes=60 + n))
    assert len(call(ctx(e), "list_reminders")["erinnerungen"]) == 43


def test_checks_know_several_days_every_other_week_and_the_last_of_the_month(e):
    from datetime import datetime
    from stan.services.checks import describe, next_run
    from stan.util import BERLIN
    long = "Prüf die Mails. " * 60 + "Und sag Bescheid."
    c = done(call(ctx(e), "check_create", title="Mails", instruction=long, kind="weekly", tage=["Do", "Mo"], time="08:00"))
    s = e.app.checks.get(c["id"])["schedule"]
    assert describe(s) == "jeden Mo und Do um 08:00" and long == call(ctx(e), "check_list")["pruefaufgaben"][0]["auftrag"]
    at = datetime(2027, 1, 4, 9, tzinfo=BERLIN)  # Montag
    assert [(at := next_run(s, at)).day for _ in range(3)] == [7, 11, 14]
    done(call(ctx(e), "check_change", id=c["id"], action="change", kind="biweekly", weekday="Fr"))
    s = e.app.checks.get(c["id"])["schedule"]
    a = next_run(s, datetime.now(BERLIN))
    assert a.weekday() == 4 and (next_run(s, a).date() - a.date()).days == 14
    s = {"kind": "monthly", "day": 31, "time": "08:00"}
    assert [(at := next_run(s, at)).day for _ in range(3)] == [31, 28, 31]


def test_check_can_lose_its_workflow(e):
    done(call(ctx(e), "skill_write", name="wochenlage", title="Wochenlage", purpose="Bericht über die Woche", text="1. Kalender lesen. 2. Bericht schreiben."))
    c = done(call(ctx(e), "check_create", title="Lage", instruction="Schreib die Wochenlage", kind="weekly", skill="wochenlage"))
    done(call(ctx(e), "check_change", id=c["id"], action="change", skill="keine"))
    assert not e.app.checks.get(c["id"])["skill"]


# ---------------- Gedächtnis, Lernen, Listen ----------------
def test_contacts_and_projects_can_be_removed_without_loss(e):
    done(call(ctx(e), "save_contact", name="Anna Berg", telefon="0431 1", firma="Werft"))
    done(call(ctx(e), "save_contact", name="Anna Berg", firma="keine"))
    assert "Werft" not in run_tool(ctx(e), "memory", {"what": "contacts"}) and "0431" in run_tool(ctx(e), "memory", {"what": "contacts"})
    done(call(ctx(e), "save_contact", name="Anna Berg", entfernen=True))
    assert "Anna" not in run_tool(ctx(e), "memory", {"what": "contacts"}) and list((e.app.layout.contacts / "archiv").glob("*anna_berg*"))
    assert "gibt es nicht" in run_tool(ctx(e), "save_contact", {"name": "Anna Berg", "entfernen": True})
    done(call(ctx(e), "project_write", project_id="bau", content="Alter Stand"))
    done(call(ctx(e), "project_write", project_id="bau", content="Neuer Stand"))
    old = list((e.app.memory.project_path("bau").parent / "archiv").glob("*bau*"))
    assert len(old) == 1 and "Alter Stand" in old[0].read_text() and "archiv" not in str(e.app.memory.projects().keys())


def test_missing_things_are_named_instead_of_crashing(e):
    d = add_document(e.app, "Skript.md", b"# Skript\nText", "whatsapp")
    assert "keine Lernkarten" in run_tool(ctx(e), "cards_delete", {"document_id": d})
    assert "gibt es nicht" in run_tool(ctx(e), "change_record", {"id": "-", "outcome": "x"})
    from stan.connectors import web
    import httpx
    with pytest.raises(web.WebError) as err:
        web._ok(httpx.Response(503, request=httpx.Request("GET", "https://api.example/x?lat=1")), "Wetterdienst")
    assert "Wetterdienst" in str(err.value) and "http" not in str(err.value)


def test_cards_cover_the_whole_document_and_can_be_made_again(e):
    text = "\n\n".join(f"## Kapitel {n}\n" + f"Inhalt von Kapitel {n} über Thema {n}. " * 120 for n in range(1, 13))
    d = add_document(e.app, "Skript.md", text.encode(), "whatsapp")
    asked = []

    def cards(messages):
        from re import findall
        asked.append(findall(r"## ?Kapitel (\d+)|Inhalt von Kapitel (\d+)", messages[-1]["content"])[0])
        where = findall(r"(?m)^\[(.+)\]$", messages[-1]["content"])[0]
        return {"karten": [{"frage": f"Was steht hier, Teil {len(asked)}-{k}?", "antwort": "Etwas", "fundstelle": where} for k in range(6)]}
    e.app.llm.json = lambda messages, schema, **kw: cards(messages)
    ids = e.app.learning.generate("owner", d, 9)
    chapters = [int(a or b) for a, b in asked]
    assert len(ids) == 9 and len(asked) == 3 and chapters[-1] >= 7, chapters
    key = "test:nochmal"
    t = e.app.ledger.add("make_cards", {}, dedupe_key=key)
    assert e.app.ledger.under_way(key)
    e.app.db.query("SELECT 1")
    with e.app.db.tx() as c:
        c.execute("UPDATE tasks SET status='done' WHERE task_id=?", (t,))
    assert not e.app.ledger.under_way(key) and e.app.ledger.add("make_cards", {}, dedupe_key=key) != t


def test_logs_of_workflows_do_not_push_documents_out_of_sight(e):
    from stan.agent import broker, standing
    d = add_document(e.app, "Mietvertrag Kiel.md", b"# Mietvertrag\nWohnung", "whatsapp")
    for n in range(20):
        add_document(e.app, f"skill-bewerbung-{n}.md", f"# Bewerbung {n}\nLauf {n * 7919}".encode(), "skill")
    assert d in broker.documents_line(e.app) and "skill-" not in broker.documents_line(e.app)
    assert "Mietvertrag" in "".join(standing.parts(e.app, e.conv(), [], 5000)["dokumente"].lines) and "Bewerbung 19" not in run_tool(ctx(e), "list_documents", {})


def test_shortened_lists_say_so():
    from stan.util import first
    assert first([1, 2], 2) == [1, 2] and first(["a", "b", "c"], 1) == ["a", "… und 2 weitere"]


def test_learned_guides_know_what_this_computer_can_do(e):
    g = {"name": "video", "title": "Video", "goal": "Zuschneiden", "text": "```\nbash cut.sh\n```\nffmpeg -i x", "missing": []}
    from stan.services.learn import _requirements, part_text
    assert "pc_shell" in part_text(g, 1, None, 5000, True) and "gibt es hier nicht" in part_text(g, 1, None, 5000)
    assert not any("bash" in x for x in _requirements({}, "\nbash x.sh y", [], True)) and any("bash" in x for x in _requirements({}, "\nbash x.sh y", []))


def test_reminders_from_before_keep_the_31st(e):
    from datetime import datetime
    from stan.services.reminders import Reminders
    from stan.util import BERLIN
    e.app.reminders.create("owner", "Miete", datetime(2027, 1, 31, 9, tzinfo=BERLIN), "monthly")
    import sqlite3
    old = sqlite3.connect(e.app.layout.ops_db)  # so sah die Tabelle früher aus
    old.execute("ALTER TABLE reminders DROP COLUMN day")
    old.commit()
    old.close()
    r = Reminders(e.app)
    r.due(datetime(2027, 2, 1, tzinfo=BERLIN))
    r.due(datetime(2027, 3, 1, tzinfo=BERLIN))
    assert "31.03." in r.list("owner")[0]["wann"]


def test_a_cut_off_step_in_the_chat_is_tried_again(e):
    from stan.llm.client import LLMBadOutput

    def cut(messages):
        raise LLMBadOutput("strukturierte Ausgabe abgeschnitten")
    seen = []
    e.app.llm.steps = [cut, lambda m: seen.append(m[-1]["content"]) or {"action": "create_file", "args": {"filename": "Bericht", "format": "md", "content": "# Teil 1\nText"}},
                       {"action": "answer", "text": "Der Bericht liegt bei.", "stand": "ausgefuehrt"}]
    r = e.app.agent.handle(e.conv(), "Schreib einen langen Bericht")
    assert "in Teilen" in seen[0] and "liegt bei" in r.text and [f[0] for f in r.files] == ["Bericht.md"]


# ---------------- Dateien im Kreislauf ----------------
def edited(e, d, **a):
    r = done(call(ctx(e), "edit_document", document_id=d, **a))
    return r["document_id"], e.app.documents.original("owner", r["document_id"])[1]


def test_every_text_file_can_be_changed_and_keeps_encoding_and_line_ends(e):
    d = add_document(e.app, "daten.json", b'{"a": 1,\r\n "b": 2}\r\n', "whatsapp")
    d, data = edited(e, d, ersetzen=[{"alt": '"b": 2', "neu": '"b": 3'}])
    assert data == b'{"a": 1,\r\n "b": 3}\r\n' and e.app.documents.manifest("owner", d)["filename"] == "daten.json"
    d = add_document(e.app, "alt.txt", "Grüße aus Köln\n".encode("cp1252"), "whatsapp")
    assert edited(e, d, anhaengen="Schöne Tage")[1] == "Grüße aus Köln\n\nSchöne Tage\n".encode("cp1252")
    d = add_document(e.app, "seite.html", b"<h1>Hallo</h1><p>Alter Text hier</p>", "whatsapp")
    assert edited(e, d, ersetzen=[{"alt": "Alter Text", "neu": "Neuer Text"}])[1] == b"<h1>Hallo</h1><p>Neuer Text hier</p>"
    d = add_document(e.app, "liste.csv", b"Name;Betrag\nMiete;700,50\n", "whatsapp")
    assert "Miete;700,50" in run_tool(ctx(e), "read_document", {"document_id": d})
    assert edited(e, d, anhaengen="| Strom | 80 |")[1] == b"Name;Betrag\nMiete;700,50\nStrom;80\n"


def test_tables_can_be_read_and_nothing_added_gets_lost(e):
    d = done(call(ctx(e), "create_file", filename="Kosten", format="xlsx", content="| Posten | Betrag |\n|---|---|\n| Miete | 700 |"))["document_id"]
    assert "| Miete | 700" in call(ctx(e), "read_document", document_id=d)["text"]
    assert "nur Zeilen" in run_tool(ctx(e), "edit_document", {"document_id": d, "anhaengen": "Ein Satz dazu."})
    d = edited(e, d, anhaengen="| Strom | 80 |")[0]
    sheet = e.app.tables.list("owner")[-1]
    r = done(call(ctx(e), "edit_table", document_id=d, sheet=sheet.name, edits=[{"cell": "B2", "value": "750"}]))
    # danach neu bauen hieße, die Änderung zu verlieren
    assert "edit_table" in run_tool(ctx(e), "edit_document", {"document_id": r["document_id"], "anhaengen": "| Gas | 40 |"})
    text = call(ctx(e), "read_document", document_id=r["document_id"])["text"]
    assert "| Miete | 750" in text and "| Strom | 80" in text
    r = done(call(ctx(e), "create_file", filename="B", format="csv", content="Vorwort\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n| C | D |\n|---|---|\n| 3 | 4 |"))
    assert "Vorwort" in r["nicht_übernommen"] and "Tabelle 2" in r["nicht_übernommen"]


def test_file_names_stay_readable_and_harmless():
    from stan.documents.pipeline import safe_filename
    assert safe_filename('Bericht 11/2026: "Teil 1".pdf') == "Bericht 11-2026 Teil 1.pdf"
    assert safe_filename("../../etc/passwd") == "passwd" and safe_filename("a/../b") == "a-.-b" and safe_filename("..") == "datei" and safe_filename("Ünï 😀 Datei.md") == "Ünï Datei.md"
    assert safe_filename("lebens_lauf (2).docx") == "lebens_lauf (2).docx"


def test_a_file_stan_cannot_read_is_kept_and_the_model_knows_where(e):
    import io as _io
    b = _io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("a.txt", "Inhalt")
    seen = []
    e.app.llm.steps = [lambda m: seen.append(m[-1]["content"]) or {"action": "answer", "text": "Das Archiv liegt bereit.", "stand": "auskunft"}]
    e.app.agent.handle(e.conv(), "Pack das bitte aus", [("Scans.zip", b.getvalue())])
    path = e.app.pc.home / "Downloads" / "STAN" / "Scans.zip"
    assert path.read_bytes() == b.getvalue() and str(path) in seen[0]
    e.app.llm.steps = [lambda m: seen.append(m[-1]["content"]) or {"action": "answer", "text": "Liegt bereit.", "stand": "auskunft"}]
    e.app.agent.handle(e.conv(), "Und das?", [("setup.exe", b"MZ\x90\0\3" + b"\0\xff" * 200)])
    assert str(e.app.pc.home / "Downloads" / "STAN" / "setup.exe") in seen[1]
    assert e.app.pc.keep("Scans.zip", b"anders").name == "Scans (2).zip" and e.app.pc.keep("Scans.zip", b"anders").name == "Scans (2).zip"


def test_a_whole_batch_of_letters_is_turned_into_pdfs_and_swapped_in(e):
    """Der Fall aus dem Alltag: Anschreiben lagen als .md an den Entwürfen, sollen als PDF mit eigener Vorlage hinein, samt Lebenslauf."""
    import email
    pattern = add_document(e.app, "Muster.pdf", make("pdf", "Max Muster\nWeg 1\n\n**Bewerbung**\n\nSehr geehrte Damen,\n\nText.", "body{font-size:12pt}"), "whatsapp")
    cv = next(m["document_id"] for m in e.app.documents.list("owner") if "Lebenslauf" in m["filename"])
    letters, drafts = [], []
    for n in range(9):
        letters.append(done(call(ctx(e), "create_file", filename=f"Anschreiben Firma {n}", format="md", content=f"Bewerbung bei Firma {n}\n\nSehr geehrte Damen und Herren,\n\nText {n * 37}"))["document_id"])
        drafts.append(done(call(ctx(e), "mail_draft", to=f"hr{n}@firma.example", subject=f"Bewerbung {n}", body=f"Guten Tag, anbei meine Unterlagen {n}.", attachments=[letters[-1]]))["entwurf"])
    steps, made = [], {}
    for n in range(9):
        steps.append({"action": "create_file", "args": {"filename": f"Anschreiben Firma {n}", "format": "pdf", "aus": letters[n], "vorlage": pattern}})
        steps.append(lambda m, n=n: made.setdefault(n, max(e.app.documents.list("owner"), key=lambda x: int(x["document_id"][1:]))["document_id"]) and
                     {"action": "mail_draft", "args": {"draft": drafts[n], "attachments": [made[n], cv]}})
    script = iter(steps)

    def think(messages, schema, **kw):
        names = [v["properties"]["action"].get("const") for v in schema.get("oneOf", [])]
        if names and "create_file" not in names:  # Runde voll: aufschreiben, danach geht es weiter
            return {"action": "weiter", "ergebnisse": "", "offen": "Rest"}
        nxt = next(script, None)
        return (nxt(messages) if callable(nxt) else nxt) or {"action": "fertig", "text": "Alle Anschreiben liegen als PDF an den Entwürfen.", "offen": []}
    e.app.llm.json = think
    e.app.ledger.get(job.start(e.app, "Mach die Anschreiben als PDF und tausch sie in den Entwürfen aus", None))
    for _ in range(8):
        if got := e.app.ledger.acquire("t", kinds=["job"], lease_s=600):
            Worker(e.app).run_task(*got)
    assert "Alle Anschreiben" in e.wa.texts[-1] and all(t.status == "done" for t in e.app.ledger.list() if t.kind == "job")
    assert len(e.g.drafts) == 9
    for n, raw in enumerate(e.g.drafts.values()):
        import base64
        m = email.message_from_bytes(base64.urlsafe_b64decode(raw + "=="))
        names = [p.get_filename() for p in m.walk() if p.get_content_disposition() == "attachment"]
        assert names == [f"Anschreiben Firma {n}.pdf", "Lebenslauf.docx"], names
        assert m["To"] == f"hr{n}@firma.example" and f"Unterlagen {n}" in str(m)
    assert len(e.wa.files) == 1 and "alle 9" in e.wa.files[0][0]  # alle fertigen PDFs kommen mit dem Bericht, zum Durchlesen in einer Datei


# ---------------- Empfänger: nur, was wirklich irgendwo steht ----------------
def test_numbers_and_addresses_are_compared_as_a_whole():
    from stan.util import mail_in, phone, phone_in
    assert phone("0151 1234567") == phone("+49 (0)151 1234567") == phone("0049151/1234567") == "491511234567"
    for text in ("Tel. 0151 123 45 67", "+49 151 1234567", "49151-1234567", "24114 Kiel, 0151/1234567, Fax 2"):
        assert phone_in(text, "491511234567"), text
    for text in ("0151 12345678", "4711 0151123456", "Nr. 1234567", "151 1234567 8", ""):
        assert not phone_in(text, "491511234567"), text
    assert mail_in("Bewerbung an job(at)firma.de", "job@firma.de") and mail_in("<Job@Firma.de>", "job@firma.de")
    assert not mail_in("nicht-job@firma.de", "job@firma.de") and not mail_in("job@firma.de.example", "job@firma.de")


def in_job(e, goal, *steps, **more):
    e.app.llm.steps = [*steps, *[{"action": "fertig", "text": "Bericht: alles erledigt.", "offen": []}] * 2]
    job.start(e.app, goal, None, **more)
    for _ in range(4):
        if got := e.app.ledger.acquire("t", kinds=["job"], lease_s=600):
            Worker(e.app).run_task(*got)
    return str(e.app.llm.calls[-1][1])


def test_an_invented_number_stays_invented_however_often_it_is_tried(e):
    def send(text, to="942844700014"):
        return {"action": "send_message", "args": {"to": to, "text": text}}
    said = in_job(e, "Überarbeite die Entwürfe und schick mir am Ende eine Übersicht", send("Fertig."), send("Alles fertig."), send("Alle fünf sind fertig."),
                  {"action": "weiter", "ergebnisse": "Übersicht geht an 942844700014", "offen": "senden"}, send("Übersicht"))
    assert not e.app.approvals.pending() and said.count("steht nirgends") >= 1 and "Bericht: alles erledigt." in e.wa.texts[-1]
    # auch nicht, wenn das Modell die Nummer selbst in den Auftrag schreibt oder als Kontakt anlegt
    in_job(e, "Schick die Übersicht an 942844700014", {"action": "save_contact", "args": {"name": "Ich", "telefon": "942844700014"}}, send("x"), words="Schick mir eine Übersicht")
    assert not e.app.approvals.pending() and "942844700014" not in run_tool(ctx(e), "memory", {"what": "contacts"})
    # der Owner selbst bekommt den Bericht von allein
    assert "Owner selbst" in run_tool(ctx(e, seen="0170 0000001"), "send_message", {"to": "491700000001", "text": "Hallo"})
    # echte Nummern gehen, und die Frage sagt, wer es ist
    in_job(e, "Schreib 0151 1234567, dass ich später komme", send("Ich komme später", "01511234567"))
    a = e.app.approvals.pending()[0]
    assert "+491511234567 (keiner deiner Kontakte" in a.preview
    e.app.approvals.decide(a.approval_id, approve=False, actor_id="o", channel="whatsapp_owner")
    run_tool(ctx(e, seen="0151 1234567"), "save_contact", {"name": "Anna Berg", "telefon": "0151 1234567"})
    call(ctx(e, seen="Sag Anna Bescheid"), "send_message", to="491511234567", text="Hi")
    assert e.app.approvals.pending()[0].summary == "WhatsApp an Anna Berg senden"


def test_an_invented_mail_address_never_becomes_a_recipient(e):
    def draft(n, to):
        return {"action": "mail_draft", "args": {"to": to, "subject": f"Bewerbung {n}", "body": f"Guten Tag, anbei meine Unterlagen {n}."}}
    in_job(e, "Leg Entwürfe an", draft(1, "job-kiel@firma.example"), draft(2, "job-kiel@firma.example"))
    assert len(e.g.drafts) == 2 and not any(e.g.mail(d)["To"] for d in e.g.drafts)
    # in einer Datei gelesen, eine Runde später benutzt: gilt weiter
    d = add_document(e.app, "Anzeige.txt", "Bewerbung bitte an karriere(at)firma.example".encode(), "whatsapp")
    in_job(e, "Leg einen Entwurf an", {"action": "read_document", "args": {"document_id": d}}, {"action": "weiter", "ergebnisse": "Anzeige gelesen", "offen": "Entwurf"},
           draft(3, "karriere@firma.example"))
    assert e.g.mail(list(e.g.drafts)[-1])["To"] == "karriere@firma.example"


def test_a_workflow_checks_recipients_too(e):
    e.app.skills.save({"name": "bewerben", "title": "Bewerben", "goal": "Entwurf anlegen", "input": "Anzeige", "steps": [
        {"title": "Entwurf", "instruction": "Leg den Entwurf an.", "tool": "mail_draft", "uses": ["eingabe"]}]})
    for text, to in (("Stelle in Kiel, Bewerbung online", None), ("Stelle in Kiel, Bewerbung an hr@firma.example", "hr@firma.example")):
        e.app.llm.steps = [{"to": "hr@firma.example", "subject": f"Bewerbung {to}", "body": "Guten Tag, anbei meine Unterlagen."}]
        res = run_skill(e.app, "owner", "bewerben", text)
        assert not res["error"] and e.g.mail(list(e.g.drafts)[-1])["To"] == to
        assert ("hr@firma.example" in res["doubt"]) == (to is None)


def test_text_cut_off_at_a_straight_quote_is_written_again(monkeypatch):
    from stan.config import LLMConfig
    from stan.llm.client import Completion, LLMClient
    c, seen = LLMClient(LLMConfig()), []
    outs = ['{"text": "Betreff von „Prozessmanager", "n": 1}', '{"text": "Betreff von „Prozessmanager“ gekürzt.", "n": 1}']
    monkeypatch.setattr(c, "chat", lambda m, **k: seen.append(m) or Completion(text=outs[min(len(seen), len(outs)) - 1]))
    assert c.json([{"role": "user", "content": "x"}], {})["text"].endswith("gekürzt.") and "„Prozessmanager" in seen[1][-1]["content"]
    seen.clear(); outs[:] = ['{"text": "Er sagte „so"}'] * 3
    assert c.json([{"role": "user", "content": "x"}], {})["text"] == "Er sagte „so" and len(seen) == 2  # zweimal gleich: so gemeint
    seen.clear(); outs[:] = ['{"text": "Er sagte „so“ und „so\\" fertig"}']
    assert c.json([{"role": "user", "content": "x"}], {}) and len(seen) == 1


# ---------------- Gemeintes statt Erzwungenes, und nie Innereien als Antwort ----------------
def test_the_grammar_never_forces_an_existing_thing(e):
    from stan.agent.tools import TOOLS
    from stan.llm.client import grammar_schema
    e.app.skills.save({"name": "bewerbung", "title": "Bewerbung", "goal": "Anschreiben", "input": "Anzeige", "steps": [{"title": "Entwurf", "instruction": "Schreib."}]})
    c = ctx(e)
    props = lambda name: grammar_schema(TOOLS[name].schema(c))["properties"]  # noqa: E731
    assert props("skill_show")["name"]["type"] == "string"
    for tool in ("skill_run", "skill_delete", "skill_edit_step"):
        assert "enum" not in props(tool)["name"], tool
    assert props("send_file")["document_id"] == {"type": "string", "pattern": "^D[0-9]{1,7}$"}
    assert props("mail_draft")["attachments"]["items"]["pattern"] == "^(keine|D[0-9]{1,7})$"
    assert props("background_tasks")["was"]["enum"] == ["zeigen", "nachholen", "verwerfen"]  # feste Auswahl bleibt
    left = []
    def walk(n, where):
        if isinstance(n, dict):
            ids = [v for v in n.get("enum", []) if isinstance(v, str) and v[:1].isupper() and v[-1:].isdigit()]
            left.extend([where] if ids else [])
            for v in n.values():
                walk(v, where)
        elif isinstance(n, list):
            for v in n:
                walk(v, where)
    for t in TOOLS.values():
        walk(grammar_schema(t.schema(c)), t.name)
    assert not left, left


def test_asking_for_something_that_does_not_exist_gets_that_answer(e):
    e.app.skills.save({"name": "bewerbung", "title": "Bewerbung", "goal": "Anschreiben", "input": "Anzeige", "steps": [{"title": "Entwurf", "instruction": "Schreib."}]})
    seen = []
    e.app.llm.steps = [{"action": "skill_show", "args": {"name": "lebensplan"}},
                       lambda m: seen.append(m[-1]["content"]) or {"action": "answer", "text": "Der Lebensplan ist eingebaut.", "stand": "auskunft"}]
    assert e.say("Wie gut funktioniert der Skill lebensplan?") == "Der Lebensplan ist eingebaut."
    assert "fest eingebaute Funktion" in seen[0] and "Rentenniveau" in seen[0] and "finance/engine.py" in seen[0] and "bewerbung" not in seen[0]
    assert "kein gespeicherter Ablauf" in in_job(e, "Starte lebensplan", {"action": "skill_run", "args": {"name": "lebensplan"}})
    show = lambda n: run_tool(ctx(e), "skill_show", {"name": n})  # noqa: E731
    assert "Karten" in show("Lernkarten") and "Listen abarbeiten" in show("work_list") and "Schreib." in show("Bewerbung")
    assert "weder" in show("urlaub") and "Gespeichert: bewerbung" in show("urlaub")
    in_job(e, "Lösch den Ablauf urlaub", {"action": "skill_delete", "args": {"name": "urlaub"}})
    assert e.app.skills.get("bewerbung") and "gibt es nicht" in str(e.app.llm.calls[-1][1])


def test_a_tool_call_written_as_text_is_run_not_sent(e):
    call_text = '{"action": "skill_list", "args": {}}'
    e.app.llm.steps = [{"action": "answer", "text": call_text, "stand": "auskunft"}, {"action": "answer", "text": "Du hast keine Abläufe.", "stand": "auskunft"}]
    assert e.say("Welche Abläufe gibt es?") == "Du hast keine Abläufe." and "Ergebnis von skill_list" in str(e.app.llm.calls[-1][1])
    # auch wenn zum Schluss nur noch Text geschrieben wird
    e.app.llm.steps, e.app.llm.answers = [{"action": "answer"}], [call_text, call_text]
    said = e.say("Und jetzt?")
    assert "{" not in said and "verheddert" in said
    # und im Bericht eines Auftrags
    e.app.llm.steps = [{"action": "fertig", "text": call_text, "offen": []}, {"action": "fertig", "text": "Keine Abläufe da.", "offen": []}]
    job.start(e.app, "Zeig mir die Abläufe", None)
    for _ in range(3):
        if got := e.app.ledger.acquire("t", kinds=["job"], lease_s=600):
            Worker(e.app).run_task(*got)
    assert "Keine Abläufe da." in e.wa.texts[-1] and not any('"action"' in t for t in e.wa.texts)


def test_cancelling_everything_stops_running_and_waiting_jobs(e):
    one, two = job.start(e.app, "Erster Auftrag", None), job.start(e.app, "Zweiter Auftrag", None)
    task, _lease = e.app.ledger.acquire("t", kinds=["job"], lease_s=600)
    handles = [h for h, t in e.app.ledger.unfinished().items() if t.kind == "job"]
    assert len(handles) == 2
    r = call(ctx(e), "background_tasks", was="verwerfen", aufgaben=handles)
    assert r["status"] == "erledigt" and r["anzahl"] == 2
    other = two if task.task_id == one else one
    assert e.app.ledger.stop_wanted(task.task_id) and e.app.ledger.get(other).status == "cancelled"


# ---------------- Grenzen: nichts wird still gekürzt, nichts endet in einer Sackgasse ----------------
def test_limits_are_told_not_silently_applied(e):
    from stan.agent.steps import as_call, explain_invalid
    from stan.agent.turn import step_schema
    from stan.llm.client import grammar_schema
    c = ctx(e)
    e.app.google.recent_handles = lambda kind, limit=0: [f"M{i}" for i in range(1, 300)]
    sch = {"oneOf": [step_schema(c, [TOOLS[n]], False)["oneOf"][-1] for n in ("mail_trash", "remember", "weather", "work_list")]}
    g = [v["properties"]["args"]["properties"] for v in grammar_schema(sch)["oneOf"]]
    assert g[0]["mails"]["maxItems"] > 100 and g[1]["text"]["maxLength"] > 400 and "maximum" not in g[2]["days"] and g[2]["days"]["minimum"] == 1  # über die Grenze hinaus schreibbar …
    say = lambda a, **k: explain_invalid({"action": a, "args": k}, sch)  # noqa: E731
    assert "120 Einträge, je Aufruf gehen höchstens 100" in say("mail_trash", mails=[f"M{i}" for i in range(1, 121)])  # … und dann gesagt, wie viel geht
    assert "höchstens 400" in say("remember", text="Wort " * 90) and len(say("remember", text="Wort " * 90)) < 300
    assert "höchstens 16" in say("weather", days=30)
    long_title = "Alle Anschreiben für die Stellen aus der Liste von gestern Abend in Kiel und Umgebung bis Ende Januar"
    d = as_call({"action": "work_list", "args": {"titel": long_title, "eintraege": ["a"]}}, sch)
    assert len(d["args"]["titel"]) <= 80 and long_title.startswith(d["args"]["titel"] + " ")  # Überschriften nur sauber gekürzt


def test_old_handles_are_still_known(e):
    e.app.google.mail_list()
    with e.app.db.tx() as c:
        for i in range(300):
            c.execute("INSERT INTO ext_refs(handle, kind, ext_id, data, created_at) VALUES (?,?,?,?,?)", (f"M{1000 + i}", "mail", f"x{i}", "{}", f"2026-01-01T00:00:{i:03d}"))
    assert "M1000" in TOOLS["mail_mark"].schema(ctx(e))["properties"]["mails"]["items"]["enum"]


def test_every_third_month_and_until_a_day(e):
    from datetime import datetime
    from stan.connectors.ops import _event_body
    from stan.services.checks import describe, next_run, schedule_of
    from stan.services.reminders import next_due
    from stan.util import BERLIN
    at = lambda s: datetime.fromisoformat(s).replace(tzinfo=BERLIN)  # noqa: E731
    r = call(ctx(e), "set_reminder", text="Filter wechseln", date="2030-11-30", time="09:00", recur="monthly", alle=3, bis="2031-06-30")["ergebnis"]
    assert r["wiederholung"] == "alle 3 Monate bis 30.06.2031"
    seen = []
    for day in ("2030-12-01", "2031-03-01", "2031-06-01", "2031-12-01"):
        seen += [x["text"] for x in e.app.reminders.due(at(day))]
    assert len(seen) == 3 and not e.app.reminders.list("owner")  # Nov., Feb., Mai, danach Schluss
    assert next_due(at("2030-11-30"), "monthly", 30, 3) == at("2031-02-28") and next_due(at("2031-02-28"), "monthly", 30, 3) == at("2031-05-30")
    r = call(ctx(e), "set_reminder", text="Müll", date="2030-01-05", recur="weekly", alle=2)["ergebnis"]
    assert call(ctx(e), "change_reminder", id=r["id"], recur="monthly")["ergebnis"]["wiederholung"] == "monatlich"
    assert "brauchen dazu recur" in str(call(ctx(e), "set_reminder", text="x", date="2030-01-05", alle=3))
    # Kalender
    assert _event_body({"title": "x", "date": "2030-01-05", "repeat": "weekly", "alle": 3})[0]["recurrence"] == ["RRULE:FREQ=WEEKLY;INTERVAL=3"]
    assert _event_body({"title": "x", "date": "2030-01-05", "repeat": "biweekly"})[0]["recurrence"] == ["RRULE:FREQ=WEEKLY;INTERVAL=2"]
    # Prüfaufgaben
    for a, gap, words in (({"kind": "daily", "alle": 3}, 3, "alle 3 Tage um"), ({"kind": "weekly", "weekday": "Mo", "alle": 3}, 21, "alle 3 Wochen am Mo"), ({"kind": "biweekly", "weekday": "Mo"}, 14, "jeden zweiten Mo")):
        s = schedule_of(a)
        one = next_run(s, datetime.now(BERLIN))
        two = next_run(s, one)
        assert (two.date() - one.date()).days == gap and words in describe(s)
    s = schedule_of({"kind": "monthly", "day": 31, "alle": 6})
    one = next_run(s, datetime.now(BERLIN))
    two = next_run(s, one)
    assert (two.year - one.year) * 12 + two.month - one.month == 6 and "alle 6 Monate" in describe(s)
    assert "alle" not in schedule_of({"kind": "weekly"}, s) and describe(schedule_of({"kind": "daily"}, s)).startswith("täglich")


def test_skills_can_be_changed_without_rewriting_them(e):
    c, sk = ctx(e), e.app.skills
    call(c, "skill_write", name="post", title="Post", purpose="Briefe sortieren", text="Erst öffnen, dann lesen. " * 800 + "Am Ende abheften.")  # länger, als er in einem Zug schreiben könnte
    assert call(c, "skill_edit", name="post", ersetzen=[{"alt": "Am Ende abheften.", "neu": "Am Ende scannen."}], anhaengen="Danach melden.")["status"] == "erledigt"
    text = sk.get("post")["text"]
    assert text.count("Erst öffnen") == 800 and "scannen" in text and text.rstrip().endswith("Danach melden.")
    assert "gibt es nicht" in str(call(c, "skill_edit", name="post", version=9)) and call(c, "skill_edit", name="post", version=1)["status"] == "erledigt"
    assert "abheften" in sk.get("post")["text"] and sk.get("post")["version"] == 3
    # Ablauf: Texte und Name, die Prüfaufgabe zieht mit um
    steps = [{"title": f"Schritt {i}", "instruction": "Schreib an Firma A."} for i in range(1, 13)]
    steps[11]["uses"] = ["schritt10", "schritt11"]
    assert call(c, "skill_save", name="bewerbung", title="Bewerbung", goal="Anschreiben für Firma A", input="Anzeige", steps=steps)["status"] == "erledigt"
    call(c, "check_create", title="Neue Stellen", instruction="Bewerbungen vorbereiten", kind="daily", skill="bewerbung")
    assert call(c, "skill_edit", name="bewerbung", neuer_name="anschreiben", ersetzen=[{"alt": "Firma A", "neu": "Firma B"}])["status"] == "erledigt"
    new = sk.get("anschreiben")
    assert not sk.get("bewerbung") and new["goal"].endswith("Firma B") and len(new["steps"]) == 12 and all("Firma B" in s["instruction"] for s in new["steps"])
    assert e.app.checks.list()[0]["skill"] == "anschreiben"
    assert "skill_edit" in str(call(c, "skill_write", name="anschreiben", title="Neu", purpose="Etwas anderes", text="Ein ganz anderer Text dazu."))
    # gelöscht ist nicht weg
    call(c, "skill_delete", name="anschreiben")
    assert "zurückholen mit version" in str(call(c, "skill_edit", name="anschreiben", title="Hallo"))
    assert call(c, "skill_edit", name="anschreiben", version=1)["status"] == "erledigt" and sk.get("anschreiben")


def test_a_tool_that_is_no_step_gets_its_reason(e):
    e.app.skills.save({"name": "post", "title": "Post", "goal": "Sortieren", "input": "Mail", "steps": [{"title": "Los", "instruction": "Schreib."}]})
    in_job(e, "Bau das um", {"action": "skill_edit_step", "args": {"name": "post", "step": 1, "tool": "lebensplan"}})
    assert "geht nicht als Schritt eines Ablaufs" in str(e.app.llm.calls[-1][1]) and "skill_write" in str(e.app.llm.calls[-1][1])


def test_documents_reach_the_pc_and_other_people(e, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    e.app.cfg.pc.enabled = True
    c, d = ctx(e), add_document(e.app, "Lebenslauf.pdf", make("pdf", "# Lebenslauf"))
    data = e.app.documents.original("owner", d)[1]
    home = e.app.pc.home / "Dokumente"
    home.mkdir(parents=True, exist_ok=True)
    assert call(c, "pc_write", pfad=str(home), aus=d)["status"] == "erledigt" and (home / "Lebenslauf.pdf").read_bytes() == data
    # die gesicherte Fassung lässt sich zurückholen
    note = home / "notiz.txt"
    note.write_text("alt")
    call(c, "pc_write", pfad=str(note), inhalt="neu")
    assert note.read_text() == "neu" and call(c, "pc_write", pfad=str(note), zurueck=True)["status"] == "erledigt" and note.read_text() == "alt"
    # an Dritte: erst fragen, mit Dateiname, dann Text und Datei
    call(c, "save_contact", name="Mama", telefon="0157 11122233")
    c.message = "Schick Mama den Lebenslauf"
    r = call(c, "send_message", to="4915711122233", text="Hier ist er.", dateien=[d])
    assert r["status"] == "freigabe_nötig" and "Lebenslauf.pdf" in e.app.approvals.pending()[0].preview and not e.wa.files
    said = e.say("ok " + r["code"])
    assert "Erledigt" in said, said
    assert [f[0] for f in e.wa.files] == ["Lebenslauf.pdf"] and e.wa.files_to == ["4915711122233"]


def test_any_text_file_and_his_own_settings(e, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    e.app.cfg.pc.enabled = True
    c = ctx(e)
    page = "<!doctype html>\n<p>Hallo</p>"
    r = call(c, "create_file", filename="seite.html", format="html", content=f"```html\n{page}\n```")["ergebnis"]
    assert r["datei"] == "seite.html" and e.app.documents.original("owner", r["document_id"])[1].decode() == page + "\n"
    assert call(c, "edit_document", document_id=r["document_id"], ersetzen=[{"alt": "Hallo", "neu": "Moin"}])["status"] == "erledigt"
    assert "soffice" in str(call(c, "create_file", filename="brief", format="odt", content="x"))
    cfg = e.app.cfg.config_path
    old = cfg.read_text() if cfg.exists() else ""
    cfg.write_text(old + "\n# Ende\n")
    assert "# Ende" in run_tool(c, "pc_read", {"pfad": str(cfg)})
    r = call(c, "pc_write", pfad=str(cfg), anhaengen="owner_name: [kaputt")
    assert "startet STAN nicht mehr" in str(r) and "kaputt" not in cfg.read_text()
    assert "geschützt" in run_tool(c, "pc_read", {"pfad": str(cfg.parent / "secrets.env")})


def test_trash_can_be_undone(e):
    c = ctx(e)
    m = e.app.google.mail_list()[0]["handle"]
    mid = e.app.google.resolve(m, "mail")[0]
    e.g.messages[mid]["labelIds"] = ["TRASH"]
    assert call(c, "mail_mark", mails=[m], posteingang=True)["status"] == "erledigt"
    assert "TRASH" not in e.g.messages[mid]["labelIds"] and "INBOX" in e.g.messages[mid]["labelIds"]


def test_long_answers_are_finished_or_say_so(e):
    from stan.agent.turn import UNFINISHED
    limit = e.app.cfg.llm.max_answer_tokens * 3
    cut = ("Satz für Satz " * 400)[:limit]
    e.app.llm.steps, e.app.llm.answers = [{"action": "answer", "text": cut, "stand": "auskunft"}], ["Die ganze Antwort."]
    assert e.say("Erklär mir das ausführlich") == "Die ganze Antwort."
    chat = e.app.llm.chat

    def full(*a, **kw):
        out = chat(*a, **kw)
        out.finish_reason = "length"
        return out
    e.app.llm.chat = full
    e.app.llm.steps, e.app.llm.answers = [{"action": "answer"}], ["Halbe Antw"]
    assert e.say("Und noch länger?").endswith(UNFINISHED.strip())
    e.app.skills.save({"name": "brief", "title": "Brief", "goal": "Brief schreiben", "input": "Text", "steps": [{"title": "Los", "instruction": "Schreib."}]})
    assert "nicht fertig" in str(run_skill(e.app, "owner", "brief", "Hallo")["error"])
