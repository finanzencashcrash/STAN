"""Bewerbungen und Verträge: Stand aus Mails, Nachfragen, Kontoauszug, Fristen."""

import json
from datetime import date, timedelta

import pytest

from conftest import FakeLLM, ingest, make_pdf
from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.llm.client import LLMBadOutput, LLMBusy
from stan.services import contracts
from stan.services.mailwatch import triage
from stan.services.worker import Worker


@pytest.fixture
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    e.wa.replier = lambda to: (lambda text: e.wa.send_text(to, text))
    e.conv()
    return e


def tool(e, which, **a):
    return json.loads(run_tool(TurnContext(e.app, e.conv(), "owner", "runtime", 3000), which, a))


def says(**kw):
    return {"art": "neu", "nr": 0, "firma": "", "stelle": "", "stand": "beworben", "beleg": ""} | kw


def work(e, kind):
    w = Worker(e.app)
    while got := e.app.ledger.acquire("t", kinds=[kind], lease_s=600):
        w.run_task(*got)


def age(e, days):
    with e.app.db.tx() as c:
        c.execute("UPDATE applications SET seit=?", ((date.today() - timedelta(days=days)).isoformat(),))


# ---------------- Bewerbungen ----------------
def test_from_sent_mail_to_rejection_without_the_owner_doing_anything(e):
    a = e.app.applications
    e.g.add_mail("s1", "ich@example.org", "Bewerbung als Werkstudent", "Guten Tag, hiermit bewerbe ich mich als Werkstudent Controlling.", sent_to="jobs@hansewind.example")
    a.poll_sent()
    e.app.llm.steps = [says(firma="Hansewind Energie GmbH", stelle="Werkstudent Controlling", beleg="hiermit bewerbe ich mich als Werkstudent Controlling")]
    work(e, "application_mail")
    assert a.poll_sent() == 0 and "Als Bewerbung eingetragen: Hansewind Energie GmbH, Werkstudent Controlling" in e.wa.texts[-1]
    # Absagen kommen gern von no-reply-Adressen: Der Newsletter-Filter darf sie nicht schlucken
    e.g.add_mail("a1", "Hansewind <no-reply@hansewind.example>", "Ihre Bewerbung", "Leider haben wir uns für andere Bewerber entschieden.")
    h = e.app.google.mail_infos(["a1"])[0]["handle"]
    triage(e.app, h)
    e.app.llm.steps = [says(art="vorhanden", nr=1, stand="absage", beleg="Leider haben wir uns für andere Bewerber entschieden.")]
    work(e, "application_mail")
    x = a.list()[0]
    assert x["stand"] == "absage" and x["mail"] == h and "jetzt „absage“" in e.wa.texts[-1] and len(a.list()) == 1


def test_a_claim_without_a_quote_changes_nothing_and_states_do_not_fall_back(e):
    a = e.app.applications
    x, _ = a.add("Nordwerk", "Praktikum", "gespräch")
    info = {"handle": "M9", "from": "hr@nordwerk.example", "to": "", "subject": "Bewerbung", "body": "Danke für Ihre Bewerbung, sie ist eingegangen."}
    e.app.llm.steps = [says(art="vorhanden", nr=1, stand="absage", beleg="Wir müssen Ihnen leider absagen")]
    assert a.from_mail(info) == "" and a.get(1)["stand"] == "gespräch"
    e.app.llm.steps = [says(art="vorhanden", nr=1, stand="beworben", beleg="Danke für Ihre Bewerbung, sie ist eingegangen")]
    assert a.from_mail(info) == "" and a.get(1)["stand"] == "gespräch"
    assert tool(e, "bewerbungen", was="aendern", nr="B1", stand="beworben")["ergebnis"]["stand"] == "beworben"  # der Owner selbst darf


def test_other_mail_costs_no_model_call_and_a_busy_model_is_made_up_for(e):
    a = e.app.applications
    n = len(e.app.llm.calls)
    assert a.from_mail({"handle": "M9", "from": "shop@x.example", "to": "", "subject": "Rabatt", "body": "50 Prozent"}) == "" and len(e.app.llm.calls) == n
    e.g.add_mail("b1", "Frau Petersen <p@firma.example>", "Ihre Bewerbung", "Wann passt Ihnen ein Gespräch?")
    h = e.app.google.mail_infos(["b1"])[0]["handle"]

    def busy(m):
        raise LLMBusy("belegt")
    e.app.llm.steps = [{"kategorie": "bewerbung", "wichtig": True, "antwort_noetig": False, "zusammenfassung": "Einladung", "frist": "", "termin_titel": "", "termin_datum": "", "termin_start": "", "termin_ende": "", "termin_ort": ""}, busy]
    triage(e.app, h)
    assert "Einladung" in e.wa.texts[-1] and any(t.kind == "application_mail" for t in e.app.ledger.list())


def test_silence_leads_to_one_suggestion(e):
    a = e.app.applications
    a.add("Nordwerk", "Praktikum", "beworben")
    a.add("Südwerk", "", "gefunden")
    assert not a.remind()
    age(e, 15)
    assert a.remind() and "Nordwerk, Praktikum (B1, still seit 15 Tagen)" in e.wa.texts[-1] and "Südwerk" not in e.wa.texts[-1] and not a.remind()


def test_same_application_is_kept_once(e):
    r = tool(e, "bewerbungen", was="eintragen", firma="Nordwerk GmbH", stelle="Werkstudent", link="https://n.example/1")
    r2 = tool(e, "bewerbungen", was="eintragen", firma="Nordwerk", stelle="Werkstudent", stand="beworben")
    assert r["ergebnis"]["neu"] and not r2["ergebnis"]["neu"] and r2["ergebnis"]["id"] == "B1"
    tool(e, "bewerbungen", was="eintragen", firma="Nordwerk", stelle="Trainee")
    v = tool(e, "bewerbungen", was="zeigen")
    assert v["anzahl"] == {"gefunden": 1, "beworben": 1} and v["bewerbungen"][-1]["link"] == "https://n.example/1"
    assert tool(e, "bewerbungen", was="loeschen", nr="B1")["status"] == "erledigt" and "gibt es nicht" in tool(e, "bewerbungen", was="loeschen", nr="B1")["fehler"]


# ---------------- Verträge ----------------
def row(d, betrag, wer, kat="sonstiges", rh="einmalig"):
    return {"datum": d, "betrag": betrag, "wer": wer, "zweck": "", "kategorie": kat, "rhythmus": rh}


PAGE = "\n".join(["Kontoauszug November 2026", "Kontostand am 01.11.2026 1.000,00 EUR", "02.11. NETFLIX COM 13,99-", "03.11. Miete Meyer 612,50-", "15.11. REWE SAGT DANKE 84,20-", "28.11. Gehalt Nordwerk 1.450,00+",
                  "Kontostand am 30.11.2026 1.739,31 EUR"])
ROWS = [row("2026-11-02", "-13,99", "Netflix", "streaming_abo", "monatlich"), row("2026-11-03", "-612,50", "Meyer", "miete", "monatlich"), row("2026-11-15", "-84,20", "Rewe", "lebensmittel"), row("2026-11-28", "1.450,00", "Nordwerk", "einkommen")]


def statement(e, name, page, rows, a="1.000,00", b="1.739,31"):
    did = ingest(e.app, name, make_pdf([page]))["document_id"]
    assert tool(e, "vertraege", was="auswerten", document_id=did)["status"] == "erledigt"
    e.app.llm.steps = [{"buchungen": rows, "stand_anfang": a, "stand_ende": b}]
    work(e, "statement")
    return e.wa.texts[-1]


def test_statement_gives_contracts_and_the_sum_is_checked(e):
    text = statement(e, "Auszug11.pdf", PAGE, ROWS)
    assert "4 Buchungen" in text and "passt genau" in text and "Netflix: 13,99 € im Monat" in text and "Rewe" not in text
    v = tool(e, "vertraege", was="zeigen")
    assert v["zusammen_im_monat"] == "626,49 €" and {x["kündigen_bis"] for x in v["verträge"]} == {"unbekannt"}
    s = tool(e, "vertraege", was="ausgaben")
    assert s["im_monat"]["lebensmittel"] == "84,20 €" and s["einnahmen_im_monat"] == "1.450,00 €" and "Miete 612 €" in s["für_den_lebensplan"] and "98 € im Monat" in s["für_den_lebensplan"]


def test_misread_bookings_are_dropped_and_the_gap_is_named(e):
    bad = [ROWS[0] | {"betrag": "-99,99"}, ROWS[1] | {"datum": "2026-11-09"}, *ROWS[2:]]
    text = statement(e, "Auszug11.pdf", PAGE, bad)
    assert "2 Buchungen" in text and "fehlen 626,49 €" in text


def test_next_statement_updates_instead_of_doubling_and_names_price_rises(e):
    statement(e, "Auszug11.pdf", PAGE, ROWS)
    dez = PAGE.replace(".11.", ".12.").replace("November", "Dezember").replace("13,99", "15,99")
    rows = [r | {"datum": r["datum"].replace("-11-", "-12-")} for r in ROWS]
    rows[0]["betrag"] = "-15,99"
    text = statement(e, "Auszug12.pdf", dez + "\n02.11. NETFLIX COM 13,99-", [*rows, ROWS[0]], "", "")
    assert "Netflix: 13,99 € → 15,99 €" in text and "1 kannte ich schon" in text and len(e.app.contracts.list()) == 2


def test_long_part_is_halved_and_a_restart_goes_on(e):
    lines = [f"{d:02d}.11. Laden{d} {d},50-" for d in range(1, 29)]
    did = ingest(e.app, "Lang.pdf", make_pdf(["\n".join(lines)]))["document_id"]

    def cut(m):
        raise LLMBadOutput("abgeschnitten")

    def read(m):
        out = [x.split() for x in m[-1]["content"].splitlines() if x[:1].isdigit()]
        return {"buchungen": [row(f"2026-11-{x[0][:2]}", "-" + x[2][:-1], x[1]) for x in out], "stand_anfang": "", "stand_ende": ""}
    state, saved = {}, []

    def save():
        saved.append(1)
        if len(saved) == 1:
            raise KeyboardInterrupt
    e.app.llm.steps = [cut, read, read]
    with pytest.raises(KeyboardInterrupt):
        e.app.contracts.read(did, state, save)
    assert e.app.contracts.read(did, json.loads(json.dumps(state)), save)["buchungen"] == 28


def test_csv_statement_is_readable(e):
    did = ingest(e.app, "umsatz.csv", "Datum;Empfänger;Betrag\n02.11.2026;Netflix;-13,99\n03.11.2026;Meyer;-612,50\n".encode())["document_id"]
    text = e.app.contracts.text_of(did)
    assert "Netflix" in text and "13.99" in text and contracts.cents("-13.99") == -1399


def test_amounts():
    c = contracts.cents
    assert [c("1.234,56"), c("-12,99"), c("12,99-"), c("1.450,00 H"), c("9,90 S"), c("−5,00"), c("ohne")] == [123456, -1299, -1299, 145000, -990, -500, None]


def test_two_contracts_with_one_provider_stay_apart_and_shopping_is_no_contract(e):
    assert not e.app.contracts.list()
    with e.app.db.tx() as t:
        for m in (9, 10, 11):
            for cent, who, kat in ((-1999, "Telekom", "internet_handy"), (-4495, "Telekom", "internet_handy"), (-8000 - m, "Rewe", "lebensmittel"), (-2500, "Studio Fit", "mitgliedschaft")):
                t.execute("INSERT INTO bookings(document_id, datum, cent, wer, kategorie) VALUES ('D1',?,?,?,?)", (f"2026-{m:02d}-05", cent, who, kat))
    e.app.contracts.detect()
    assert sorted((c["name"], c["cent"], c["monate"]) for c in e.app.contracts.list()) == [("Studio Fit", 2500, 1), ("Telekom", 1999, 1), ("Telekom", 4495, 1)]
    e.app.contracts.detect()
    assert len(e.app.contracts.list()) == 3


def test_cancellation_deadline_is_reminded_twice_and_rolls_over(e, monkeypatch):
    end = date.today() + timedelta(days=50)
    r = tool(e, "vertraege", was="eintragen", name="Fitnessstudio", betrag=29.9, laeuft_bis=end.isoformat(), frist_tage=30, verlaengert_monate=12)["ergebnis"]
    limit = end - timedelta(days=30)
    assert r["kündigen_bis"] == limit.isoformat() and r["kosten"] == "29,90 € im Monat"
    ct = e.app.contracts
    assert ct.remind() == 1 and ct.remind() == 0 and "verlängert er sich um 12 Monate" in e.wa.texts[-1]
    monkeypatch.setattr(contracts, "_today", lambda: limit - timedelta(days=2))
    assert ct.remind() == 1 and "das sind 2 Tage" in e.wa.texts[-1]
    monkeypatch.setattr(contracts, "_today", lambda: limit + timedelta(days=1))
    assert ct.remind() == 0 and ct.deadline(ct.get("V1")) == contracts.add_months(end, 12) - timedelta(days=30)
    tool(e, "vertraege", was="aendern", nr="V1", status="gekündigt")
    assert ct.deadline(ct.get("V1")) is None and tool(e, "vertraege", was="zeigen")["gekündigt"] == ["Fitnessstudio"]


def test_daily_reminders_run_once_a_day(e, monkeypatch):
    calls = []
    monkeypatch.setattr(e.app.applications, "remind", lambda: calls.append(1))

    class Noon(__import__("datetime").datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz).replace(hour=12)
    monkeypatch.setattr("stan.services.worker.datetime", Noon)
    w = Worker(e.app)
    w.schedule()
    w.schedule()
    assert calls == [1]
