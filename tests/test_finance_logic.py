"""Lebensplan: Stimmt das Ergebnis? Werte einzeln ändern, auch klein und extrem, und prüfen, ob es logisch bleibt."""

import copy

import pytest

from stan.finance import assumptions as A
from stan.finance import engine as E
from stan.finance import intake as I
from stan.finance import parse, rente, report
from stan.finance.advisor import Advisor, rentenbeginn
from stan.finance.service import new_plan
from test_finance_flow import QUICK, conv, say


def plan(alter=35, netto=2800, art="angestellt", anlage="aktien", **kw):
    p, c = new_plan(), {}
    I.a_alter(p, alter, c)
    I.prof(p).update(art=art, karriere=0.01, arbeitsbeginn=min(alter, 20), ruhestand="erhalten", wohnen="miete")
    I.a_netto(p, netto, c)
    I.a_anlage(p, anlage, c)
    p.update(fixkosten=1200, variableKosten=0, miete=700, bank0=10000)
    if art == "rente":
        I.prof(p).update(rente_fix=netto)
    I.set_public(p)
    p.update(kw)
    I.derive(p)
    return p


def end(p):
    r = E.compute(I.effective(p), with_irr=False)[-1]
    return r["vermoegen"] - r["luecke"]


def advisor(app, p=None):
    c = conv(app)
    if p is None:
        say(app, c, "/plan", *QUICK)
    else:
        app.finance.recompute("owner", p, {"defaults": []})
    return Advisor(app.finance, c, *app.finance.store.get("owner"), {"qa": []})


# ---------------- Zahlen verstehen ----------------
def test_numbers_in_everyday_text():
    assert parse.numbers("650 kalt") == [650] and parse.numbers("30.000 Kredit offen") == [30000]  # „k“ nur, wenn es allein steht
    assert parse.numbers("30.000 2030 Auto") == [30000, 2030] and parse.numbers("2 800") == [2800] and parse.numbers("2,8k") == [2800]
    assert parse.percent("1") == 0.01 and parse.percent("0,9") == pytest.approx(0.009) and parse.percent("0,02") == 0.02 and parse.percent("0,5 %") == 0.005
    p = new_plan()
    p["startjahr"], p["startalter"] = 2026, 29

    def ask(q, t):
        return I.QUESTIONS[q].parse(t, p, {})
    for text, betrag, jahr, label in [("30.000 2030 Auto", 30000, 2030, "Auto"), ("20.000 in 5 Jahren", 20000, 2031, "Ausgabe"), ("2000 2030 Urlaub", 2000, 2030, "Urlaub"),
                                      ("Weltreise mit 35 für 15000", 15000, 2032, "Weltreise"), ("+50.000 2040 Erbe", -50000, 2040, "Erbe"), ("in 3 Jahren 25k Hochzeit", 25000, 2029, "Hochzeit")]:
        assert ask("d_ereignis", text).value == {"betrag": betrag, "jahr": jahr, "label": label}, text
    assert ask("bank", "-1200").value == -1200 and ask("depot", "-5").error
    assert ask("b_zins", "0,9").value == pytest.approx(0.009) and ask("b_zins", "1").value == 0.01
    assert ask("o_nutzung", "ich will sie vermieten").value == ask("o_nutzung", "die Wohnung vermieten").value == "Vermietet"
    assert ask("o_nutzung", "ich will da wohnen").value == "Selbstnutzung" and ask("rentenalter", "40").value == 40


def test_amounts_are_shown_as_they_are_used():
    from stan.finance.fmt import eur
    assert [eur(x) for x in (950, 1250, 2834, 12345, 1.25e6)] == ["950 €", "1.250 €", "2.830 €", "12.000 €", "1,2 Mio. €"]


def test_gross_salary_is_not_taken_as_net(app):
    c = conv(app)
    r = say(app, c, "/plan", "29", "1", "3500 brutto")
    assert "brutto sind etwa" in r.text and "(ja/nein)" in r.text
    say(app, c, "ja")
    assert 2100 < app.finance.store.get("owner")[0]["netto"] < 2500


# ---------------- Rente ----------------
def test_no_state_pension_before_63(app):
    assert rente.rentenbezug(50, 20) == 67 and rente.rentenbezug(58, 20) == 63 and rente.rentenbezug(58, 27) == 63 and rente.rentenbezug(65, 20) == 65
    assert rente.rentenbezug(55, 30, "beamter") == 63 and rente.rentenbezug(70, 20) == 70
    p = plan(rentenalter=58, depot0=400000)
    rows = {r["alter"]: r for r in E.compute(I.effective(p))}
    assert rows[58]["einkommen"] == rows[62]["einkommen"] == 0 and rows[63]["einkommen"] > 5000
    assert abs(rows[60]["zusatzAusgaben"] - 12 * A.KV_SELBST_MONAT) < 1 and rows[63]["zusatzAusgaben"] == 0  # Krankenversicherung zahlt man bis dahin selbst
    text = report.result_text(report.summary(p))
    assert "ist knapp. Sicherer wäre es mit" in text or report.summary(p)["fruehesterRentenbeginn"] <= 58
    assert "ab 63" in text and "noch keine Rente" in text and "Rente 0 €" not in text
    assert report.report_pdf(report.summary(p), "x")[:4] == b"%PDF"


def test_pension_letter_assumes_work_until_67():
    def info(ra):
        return rente.schaetzung(art="angestellt", netto_monat=2800, alter=40, startjahr=2026, rentenalter=ra, arbeitsbeginn=20, renteninfo_brutto=2300)["brutto_monat"]
    assert info(60) == pytest.approx(info(67) * 40 / 47 * (1 - 48 * A.ABSCHLAG_MONAT))
    assert info(70) > info(67)


def test_a_known_pension_shrinks_when_stopping_earlier(app):
    """Dauerhaft ändern muss dasselbe ergeben wie durchspielen. Früher blieb die volle Rente stehen."""
    a = advisor(app, plan())
    a.t_aendern({"feld": "rente", "wert": 2000})
    a.t_vergleich({"rentenalter": 63})
    var = a.st["variant"]["plan"]["nettorente"]
    a.t_aendern({"feld": "rentenalter", "wert": 63})
    assert a.plan["nettorente"] == var < 1700
    a.t_aendern({"feld": "rentenalter", "wert": 67})
    assert a.plan["nettorente"] == 2000


def test_people_already_retired(app):
    assert I.QUESTIONS["kosten"].default(plan(70, 1600, "rente"), {}) == 700  # aus der Rente, nicht aus einem erfundenen Netto
    s = report.summary(plan(70, 1600, "rente", fixkosten=700))
    text = report.result_text(s)
    assert s["fruehesterRentenbeginn"] is None and "0 % deines letzten" not in text and "None" not in text and "aufhörst" not in text


# ---------------- Logik ----------------
@pytest.mark.parametrize("p", [plan(), plan(52, 3500, anlage="konto"), plan(45, 4200, "beamter", "gemischt"), plan(40, 3000, "selbststaendig")], ids=["etf", "konto", "beamter", "selbst"])
def test_changes_point_the_right_way(p):
    b = end(p)

    def other(**kw):
        q = copy.deepcopy(p)
        I.prof(q).update({"netto": kw["netto"]} if "netto" in kw else {})
        q.update(kw)
        I.derive(q)
        return end(q)
    assert other(netto=p["netto"] + 200) > b and other(rentenalter=69) >= b and other(rentenalter=62) < b
    assert other(fixkosten=1300) < b and other(miete=800) < b and other(bank0=20000) > b
    for infl in (0.0, 0.04, 0.08):
        q = copy.deepcopy(p)
        I.set_inflation(q, infl)
        I.derive(q)
        assert (end(q) <= b + 1) if infl > p["inflation"] else (end(q) >= b - 1), infl  # Inflation macht niemanden reicher
        assert abs(q["nettorente"] - p["nettorente"]) <= 2


def test_savings_account_does_not_move_with_the_stock_market():
    s = report.summary(plan(anlage="konto"))
    assert s["schwankung"] == 0 and s["spanne"]["p10Rente"] == s["spanne"]["p90Rente"] and s["topf"] == "Tagesgeld"
    text = report.result_text(s)
    assert "Börse" not in text and report.chart_png(s)[:4] == b"\x89PNG"


def test_what_is_called_possible_survives_bad_markets():
    p = plan(depot0=100000)
    s = report.summary(p)
    assert I.spanne(I.effective({**p, "entnahmeMonat": s["zusatzRenteMonat"]}), 0.15, 120)["erfolg"] >= 0.85 and s["zusatzRenteMonat"] > 0
    q = copy.deepcopy(p)
    q["rentenalter"] = rentenbeginn(p)[0]
    I.derive(q)
    assert I.sicher(q)


def test_waiting_does_not_make_a_house_cheaper(app):
    p = plan(depot0=60000)
    c = {"obj": 0}
    I.a_obj_kaufjahr(p, p["startjahr"] + 10, c)
    p["objekte"][0].update(preis=300000, nutzung="Selbstnutzung", mietwert=0)
    I.derive(p)
    r = next(x for x in E.compute(I.effective(p)) if x["alter"] == 45)
    assert r["immoWert"] > 300000  # real, also mindestens so teuer wie heute
    b, _ = report.bestes_kaufjahr(p, 0)
    assert b is None or b["alter"] <= 67


def test_second_home_is_compared_not_the_one_you_own(app):
    p = plan(45, 4500, depot0=150000)
    I.a_wohnen(p, "eigentum", {})
    p["objekte"][0].update(preis=300000, ekPct=1.0)
    I.derive(p)
    a = advisor(app, p)
    assert "kein Immobilienkauf" in a.t_kaufjahr({})
    assert "gehört der Person schon" in str(pytest.raises(ValueError, a.t_immobilie, {"nr": 1, "kaufjahr": p["startjahr"] + 3}).value)
    a.t_immobilie({"nr": 2, "preis": 200000, "nutzung": "vermieten", "kaufjahr": p["startjahr"] + 3})
    s = a.meta["result"]
    assert s["kaufVsMiete"]["nr"] == 2 and s["kaufVsMiete"]["ohne"] == "nicht zu kaufen" and "Immobilie 2" in a.t_kaufjahr({})


# ---------------- Nachfragen und Ändern ----------------
def test_percent_and_inflation_in_followups(app):
    a = advisor(app)
    assert "Rendite 1,0 %" in a.t_vergleich({"rendite": 1}) and "Rendite 0,5 %" in a.t_vergleich({"rendite": 0.5})
    for call in ({"rendite": 0.035}, {"rendite": 80}):
        with pytest.raises(ValueError):
            a.t_vergleich(call)
    vorher = a.meta["result"]["vermoegenBeiRente"]
    a.t_aendern({"feld": "inflation", "wert": 6})
    assert a.meta["result"]["vermoegenBeiRente"] <= vorher and "6,0 %" in a.t_ergebnis({})


def test_impossible_values_are_refused_and_plan_stays(app):
    a = advisor(app)
    before = app.finance.store.get("owner")[0]
    for tool, args in [("aendern", {"feld": "rentenalter", "wert": 20}), ("aendern", {"feld": "alter", "wert": 80}), ("aendern", {"feld": "alter", "wert": -5000}), ("aendern", {"feld": "rendite", "wert": 300}), ("aendern", {"feld": "miete", "wert": -5}),
                       ("ziel", {"betrag": 1e6, "alter": 20}), ("ereignis", {"betrag": 5, "jahr": 1999}), ("ereignis", {"loeschen": 1}), ("immobilie", {"nr": 1, "kaufjahr": 2030}),
                       ("immobilie", {"nr": 1, "preis": 300000, "kaufjahr": 2019}), ("angaben", {"beruf": "rente"}), ("angaben", {})]:
        with pytest.raises(ValueError):
            getattr(a, "t_" + tool)(args)
    assert app.finance.store.get("owner")[0] == before


def test_everything_can_be_tried_changed_and_undone(app):
    a = advisor(app)
    before = app.finance.store.get("owner")[0]
    assert "Durchgespielt" in a.t_immobilie({"nr": 1, "preis": 300000, "nur_testen": True}) and app.finance.store.get("owner")[0] == before
    a.t_ereignis({"betrag": 20000, "jahr": before["startjahr"] + 4, "label": "Auto"})
    assert "Ereignis 1: Auto" in a._plan_block()
    assert "zurück zum Stand" in a.t_variante({"name": "letzter stand"}) and not app.finance.store.get("owner")[0]["ereignisse"]
    a.t_variante({"name": "Letzter Stand"})  # und wieder vor
    assert "entfernt" in a.t_ereignis({"loeschen": 1}) and not a.plan["ereignisse"]
    a.t_angaben({"ruhestand": "ausgeben", "anlage": "gemischt"})
    assert a.plan["entnahmeMonat"] > 0 and a.meta["result"]["schwankung"] == 0.08
    a.t_immobilie({"nr": 1, "preis": 300000, "restschuld": 90000, "kaufjahr": 2019, "nutzung": "selbst"})
    assert a.plan["objekte"][0]["bestand"] and "offen 90.000 €" in a.svc.store.get("owner")[1]["text"] + a.t_immobilie({"nr": 1, "zins": 1})


def test_several_changes_in_one_message_and_honest_errors(app):
    c = conv(app)
    say(app, c, "/plan", *QUICK)
    frage = {"action": "lebensplan", "args": {"was": "frage", "frage": "x"}}
    felder = [("netto", 3200), ("miete", 800), ("rentenalter", 65), ("konto", 20000), ("depot", 5000)]
    app.llm.steps = [frage, *[{"action": "aendern", "args": {"feld": f, "wert": w}} for f, w in felder], {"action": "answer", "text": "Alles drin."}]
    assert say(app, c, "Netto 3200, Miete 800, …").text == "Alles drin."
    p = app.finance.store.get("owner")[0]
    assert (p["netto"], p["miete"], p["rentenalter"], p["bank0"], p["depot0"]) == (3200, 800, 65, 20000, 5000)
    # kommt keine Rechnung zustande, fragt er nach, statt Zahlen zu nennen
    app.llm.steps, app.llm.answers = [frage, *[{"action": "aendern", "args": {"feld": "rendite", "wert": 200 + i}} for i in range(9)]], ["Welche Rendite meinst du?"]
    assert say(app, c, "Rendite 200").text == "Welche Rendite meinst du?"
    assert "keine Rechnung zustande" in app.llm.calls[-1][1][-1]["content"]
    # ein Programmfehler heißt nicht „das Sprachmodell antwortet nicht“
    app.llm.steps = [frage]
    Advisor._schema, keep = (lambda self: 1 / 0), Advisor._schema
    try:
        r = say(app, c, "Und?").text
    finally:
        Advisor._schema = keep
    assert "Fehler im Programm" in r and "Sprachmodell antwortet nicht" not in r


# ---------------- Ältere und abgebrochene Pläne ----------------
def test_plans_from_older_versions_still_open(app):
    c = conv(app)
    say(app, c, "/plan", *QUICK)
    p, m = app.finance.store.get("owner")
    for k in ("bankMin", "diskont", "bezugsalter", "form", "szenarien"):
        p.pop(k, None)
    p["objekte"][2].pop("refiZins")
    m["result"] = {"alter": 29}
    app.finance.store.save("owner", p, m)
    assert say(app, c, "/plan pdf").files[0][1][:4] == b"%PDF" and "Dein Lebensplan" in say(app, c, "/plan").text


def test_aborting_a_new_start_keeps_the_old_plan(app):
    c = conv(app)
    say(app, c, "/plan", *QUICK)
    before = app.finance.store.get("owner")[0]
    r = say(app, c, "/plan neu", "41", "abbrechen")
    assert "bisheriger Plan gilt weiter" in r.text and app.finance.store.get("owner")[0] == before
    assert "Plan vor dem Neustart" not in app.finance.store.names("owner")


def test_plan_from_last_year_is_rolled_forward(app, monkeypatch):
    from stan.finance import service
    a = advisor(app)
    jahr = a.plan["startjahr"]
    monkeypatch.setattr(service, "_now_year", lambda: jahr + 1)
    assert f"von {jahr}" in say(app, conv(app), "/plan").text
    a.t_aendern({"feld": "konto", "wert": 15000})
    assert a.plan["startjahr"] == jahr + 1 and a.plan["startalter"] == 30 and a.plan["bank0"] == 15000


def test_long_report_goes_on_next_page():
    import pymupdf
    p = plan(45, 9000, depot0=500000)
    for i in range(5):
        I.a_obj_kaufjahr(p, p["startjahr"] + i, {"obj": i})
        p["objekte"][i].update(preis=100000, nutzung="Vermietet", mietwert=400)
    I.derive(p)
    s = report.summary(p, ["Ausgaben: Ich nehme 1.200 € an (etwa 45 % vom Netto)."] * 12)
    doc = pymupdf.open(stream=report.report_pdf(s, "x"), filetype="pdf")
    text = "".join(page.get_text() for page in doc).replace("\n", " ")
    assert text.count("Ausgaben: Ich nehme") == 12 and "Notgroschen" in text
