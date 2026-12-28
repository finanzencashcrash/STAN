"""Lebensplan im Gespräch: Datenaufnahme, Ergebnis, Trennung je Person, Folgefragen."""

from stan.finance import parse
from stan.finance.intake import effective
from stan.finance import engine as E


def conv(app, peer="491700000001", scope="owner", role="owner"):
    return app.sessions.get_or_create("whatsapp", peer, scope, role)


def say(app, c, *msgs):
    out = None
    for m in msgs:
        out = app.agent.handle(c, m)
    return out


# alter, beruf, netto, karriere, kosten, wohnen, miete, konto, depot, anlage, rentenalter, renteninfo, arbeitsbeginn,
# ruhestand, immobilie
QUICK = ["29", "angestellt", "2,8k", "2", "weiß nicht", "1", "650 warm", "12k", "0", "per ETF-Sparplan", "67", "weiß nicht",
         "20", "1", "nein"]


def test_parse_alltagszahlen():
    assert parse.money("2.800") == 2800 and parse.money("2,8k") == 2800 and parse.money("1.234,56") == 1234.56
    assert parse.money_month("42k im Jahr") == 3500 and parse.money("nichts") == 0 and parse.money("1,5 Mio") == 1.5e6
    assert parse.percent("3,5 %") == 0.035 and parse.percent("4") == 0.04 and parse.percent("0,02") == 0.02
    assert parse.year("in 5 Jahren", 2026) == 2031 and parse.year("mit 35", 2026, 30) == 2031


def test_intake_one_question_per_message_then_result(app):
    c = conv(app)
    app.llm.steps = [{"action": "lebensplan", "args": {"was": "starten"}}]
    r = say(app, c, "Stan, rechne mal meinen Lebensplan durch")
    app.sessions.reset(c.conv_id)
    assert "Wie alt bist du?" in r.text and "keine Anlage" in r.text and r.text.startswith("Gern") and "(1) Wie alt" in r.text
    r = say(app, c, "29")
    assert "Was machst du gerade?" in r.text and "(2) " in r.text and r.text.count("?") <= 2
    r = say(app, c, "angestellt", "2,8k")
    assert "berufliche Zukunft" in r.text and "in 10 Jahren etwa" in r.text and "Prozent" not in r.text
    for m in QUICK[3:]:
        r = say(app, c, m)
    assert "Dein Lebensplan" in r.text and "Mit 67" in r.text and "Ab 67 endet dein Arbeitseinkommen" in r.text
    assert "Ausgaben: Ich nehme" in r.text and "Entgeltpunkte" in r.text and "Stand Dezember 2026" in r.text
    assert r.files and r.files[0][2] == "image/png" and r.files[0][1][:4] == b"\x89PNG"
    plan, meta = app.finance.store.get("owner")
    assert plan["startalter"] == 29 and plan["netto"] == 2800 and plan["miete"] == 650 and plan["bank0"] == 12000
    assert plan["fixkosten"] == 1250 and 1300 < plan["nettorente"] < 1900 and meta["status"] == "done"
    assert plan["depotRendite"] == 0.035 and plan["inflation"] == 0.025 and abs(plan["gehaltswachstum"] - 0.03525) < 1e-9
    # nichts davon im Chatverlauf oder in der Chatsuche
    assert app.sessions.history(c.conv_id, 50) == []
    assert not app.sessions.search("owner", "2,8k")


def test_result_survives_reset_without_new_questions(app):
    c = conv(app)
    say(app, c, "/plan", *QUICK)
    before = app.finance.store.get("owner")[1]["text"]
    say(app, c, "/neu")
    r = say(app, c, "/plan")
    assert r.text == before and "Wie alt" not in r.text
    app.llm.steps = [{"action": "lebensplan", "args": {"was": "zeigen"}}]
    r = say(app, c, "Zeig mir nochmal mein Ergebnis")
    assert r.text == before


def test_plans_are_isolated_per_person(app):
    app.cfg.whatsapp.shared_contacts = {"4915100000002": "person_anna"}
    me, anna = conv(app), conv(app, "4915100000002", "person_anna", "shared")
    say(app, me, "/plan", *QUICK)
    r = say(app, anna, "/plan")
    assert "Wie alt bist du?" in r.text  # Anna sieht nicht mein Ergebnis
    say(app, anna, "41", "1", "4000", "1", "1500", "1", "900", "30000", "50000", "1", "65", "2100", "2", "nein")
    assert app.finance.store.get("person_anna")[0]["startalter"] == 41
    assert app.finance.store.get("owner")[0]["startalter"] == 29
    assert "Mit 65" in say(app, anna, "/plan").text and "Mit 67" in say(app, me, "/plan").text
    say(app, anna, "/plan löschen ja")
    assert app.finance.store.get("person_anna") is None and app.finance.store.get("owner")


def test_back_pause_and_plausibility(app):
    c = conv(app)
    say(app, c, "/plan", "29", "1", "2000", "2")
    r = say(app, c, "3000")
    assert "über deinem Netto" in r.text and "(ja/nein)" in r.text
    r = say(app, c, "nein")
    assert "richtige Zahl" in r.text
    r = say(app, c, "1200")
    assert "Wie wohnst du?" in r.text
    r = say(app, c, "zurück")
    assert "ohne Miete" in r.text  # wieder die Ausgaben-Frage
    r = say(app, c, "pause")
    assert "Pausiert" in r.text
    app.llm.steps = [{"action": "lebensplan", "args": {"was": "weiter"}}]
    r = say(app, c, "weiter")
    assert "Fragebogen pausiert" in app.llm.calls[-1][1][-1]["content"]
    assert "ohne Miete" in r.text


def test_property_purchase_and_existing_property(app):
    c = conv(app)
    r = say(app, c, "/plan", "30", "1", "3500", "2", "1400", "1", "900", "20k", "10k", "1", "67", "2000", "1", "ja",
            "in 5 Jahren", "350k", "Kiel", "selbst wohnen")
    assert "eigenes Geld" in r.text and "Bauzins" in r.text  # Mietfrage bei Selbstnutzung übersprungen, Zins nicht gefragt
    r = say(app, c, "70.000", "nein")
    assert "Immobilie 1 (Kauf" in r.text and "Kauf gegen Miete" in r.text
    o = app.finance.store.get("owner")[0]["objekte"][0]
    plan = app.finance.store.get("owner")[0]
    assert o["aktiv"] and o["kaufjahr"] == plan["startjahr"] + 5 and o["nutzung"] == "Selbstnutzung"
    nk = 0.065 + 0.02 + 0.0357  # Schleswig-Holstein + Notar + Makler
    assert abs(o["nkPct"] - nk) < 1e-9 and abs(o["ekPct"] - 70000 / (350000 * (1 + nk))) < 1e-9 and o["sollzins"] == 0.04

    p = E.default_plan()
    p.update(startjahr=2026, startalter=40, depot0=0, bank0=5000)
    for x in p["objekte"]:
        x["aktiv"] = False
    p["objekte"][0].update(aktiv=True, bestand=True, kaufjahr=2026, preis=300000, ekPct=0.5, nutzung="Selbstnutzung",
                           instandModus="% Kaufpreis p.a.")
    row0 = E.compute(effective(p))[0]
    # heutiger Wert minus Restschuld (nach dem ersten Tilgungsjahr), ohne Nebenkosten, Eigenkapital nicht doppelt abgezogen
    assert 150000 <= row0["immoEK"] <= 154000 and abs(row0["bankAnfang"] - 155000) < 1
    assert abs(row0["kaufmittel"] - 150000) < 1 and row0["bankEnde"] + row0["depotEnde"] > 5000


def test_followups_what_if_adopt_and_pdf(app):
    """Folgefragen zum Plan: Das Modell wählt die Rechnung, die Zahlen kommen aus dem Rechenkern."""
    c = conv(app)
    say(app, c, "/plan", *QUICK)

    def ask(text, tool, args=None, was="frage"):
        app.llm.steps = [{"action": "lebensplan", "args": {"was": was, "frage": text}}, {"action": tool, "args": args or {}},
                         lambda m: {"action": "answer", "text": m[-1]["content"]}]
        return say(app, c, text)
    assert "Rente mit 63" in ask("Und wenn ich mit 63 aufhöre?", "vergleich", {"rentenalter": 63}).text
    assert "Übernommen" in ask("Ja, so machen wir das", "uebernehmen").text and app.finance.store.get("owner")[0]["rentenalter"] == 63
    assert any(n.startswith("Vorheriger Plan") for n in app.finance.store.names("owner"))
    assert ask("Gib mir das zum Ausdrucken", "pdf").files[0][1][:4] == b"%PDF"
    assert "Frühestes Alter zum Aufhören" in ask("Ab wann reicht es?", "rentenbeginn").text
    assert "8 von 10" in ask("Und wenn es an der Börse kracht?", "spanne").text


def test_everyday_answers_are_understood(app):
    """„So zweieinhalb“ hat keine Ziffer, „2 bis 3, eher 2500“ mehrere: Dann zählt, was das Modell verstanden hat."""
    c = conv(app)
    say(app, c, "/plan", "29", "1")
    app.llm.means = {"so zweieinhalb netto": ("antwort", "2500 € im Monat"), "irgendwas zwischen 1000 und 1400, sag 1300": ("antwort", "1300 €")}
    say(app, c, "so zweieinhalb netto", "2", "irgendwas zwischen 1000 und 1400, sag 1300")
    plan = app.finance.store.get("owner")[0]
    assert plan["netto"] == 2500 and plan["fixkosten"] == 1300


def test_llm_advisor_changes_plan_with_tools(app):
    c = conv(app)
    say(app, c, "/plan", *QUICK)
    app.llm.steps = [{"action": "lebensplan", "args": {"was": "frage", "frage": "Netto jetzt 3200"}},
                     {"action": "aendern", "args": {"feld": "netto", "wert": 3200}},
                     {"action": "answer", "text": "Erledigt, dein Netto steht jetzt auf 3.200 €."}]
    r = say(app, c, "Ich hab eine Gehaltserhöhung bekommen, netto sind es jetzt 3200")
    assert "3.200" in r.text and app.finance.store.get("owner")[0]["netto"] == 3200
    sysmsg = app.llm.calls[1][1][0]["content"]
    user = app.llm.calls[1][1][1]["content"]
    assert "Finanzrechner" in sysmsg and "<plan>" in user and "Netto 2.800" in user
    assert app.finance.store.get("owner")[0]["profil"]["netto"] == 3200


def test_other_topic_pauses_intake(app):
    c = conv(app)
    say(app, c, "/plan", "29", "1")
    app.llm.means = {"Erinner mich morgen um 9 an den Zahnarzt": "anderes"}
    r = say(app, c, "Erinner mich morgen um 9 an den Zahnarzt")
    assert "pausiert" in r.text and app.finance.store.get("owner")[0]["startalter"] == 29
    r = say(app, c, "/plan")
    assert "netto" in r.text.lower()


def test_cancel_discards_unfinished_plan(app):
    c = conv(app)
    say(app, c, "/plan", "29", "1", "2000")
    r = say(app, c, "abbrechen")
    assert "verworfen" in r.text and app.finance.store.get("owner") is None
    assert say(app, c, "Hallo").text  # normaler Chat geht weiter


def test_finance_store_in_backup():
    from stan.bootstrap import BACKUP
    assert "finance" in BACKUP["include"]


def test_whatsapp_sends_result_files(app):
    sent = []

    class Ch:
        def send_text(self, to, text):
            pass

        def send_media(self, to, name, data, mime, caption=""):
            sent.append((to, name, mime))

    app.channels.register("whatsapp", Ch())
    app.channels._tell("whatsapp", "491700000001@s.whatsapp.net", "Hier", [("lebensplan.png", b"x", "image/png")])
    assert sent == [("491700000001@s.whatsapp.net", "lebensplan.png", "image/png")]


def test_owner_with_home_student_and_retiree(app):
    from stan.finance import intake as I
    c = conv(app)
    # eigene Wohnung: Wert, Restschuld, Rate, Zins
    r = say(app, c, "/plan", "45", "1", "4200", "1", "1800", "2", "380k", "150k", "1100", "2,1 %", "20k", "40k", "1", "67",
            "weiß nicht", "22", "2", "nein")
    plan = app.finance.store.get("owner")[0]
    o = plan["objekte"][0]
    assert o["bestand"] and o["nutzung"] == "Selbstnutzung" and plan["miete"] == 0 and o["sollzins"] == 0.021
    assert abs(o["tilgung"] - (1100 * 12 / 150000 - 0.021)) < 1e-9 and plan["entnahmeMonat"] > 0
    assert "aus deinem Ersparten" in r.text and "85 von 100" in r.text and "schuldenfrei" in r.text
    # Studium: jetzt wenig Geld, später Einstiegsgehalt
    say(app, c, "/plan löschen ja")
    say(app, c, "/plan", "23", "4", "900", "in 2 Jahren", "2500", "3", "600", "3", "1700", "500", "0", "3", "67", "weiß nicht", "2", "nein")
    plan = app.finance.store.get("owner")[0]
    rows = E.compute(I.effective(plan))
    assert abs(rows[0]["einkommen"] - 900 * 12) < 1 and abs(rows[2]["einkommen"] - 2500 * 12) < 1
    assert plan["depotRendite"] < 0.01
    assert abs(rows[0]["lebenskosten"] - 600 * 12) < 1 and abs(rows[2]["lebenskosten"] - 1700 * 12) < 1  # nach dem Studium lebt man teurer
    # schon in Rente
    say(app, c, "/plan löschen ja")
    r = say(app, c, "/plan", "70", "5", "1600", "1500", "1", "700", "ja", "40k", "0", "3", "1", "nein")
    plan = app.finance.store.get("owner")[0]
    assert plan["rentenalter"] == 70 and plan["nettorente"] == 1600 and "Dein Lebensplan" in r.text
    assert "Ab 70 endet" not in r.text and "Du brauchst etwa" in r.text


def test_flows_and_chart_panels(app):
    c = conv(app)
    r = say(app, c, "/plan", *QUICK)
    s = app.finance.store.get("owner")[1]["result"]
    ser = s["serie"]
    vor, nach = next(x for x in ser if x["alter"] == 66), next(x for x in ser if x["alter"] == 67)
    assert vor["arbeit"] > 0 and vor["rente"] == 0 and nach["arbeit"] == 0 and nach["rente"] > 0
    assert r.files[0][1][:4] == b"\x89PNG"


AD = ("Erste Stellenanzeige, davor bewerte den Fit von 1-10:\nGrowth Manager (m/w/d)\nBeispiel GmbH\nStellenbeschreibung\n"
      "Wir bieten betriebliche Altersvorsorge. " + "Du baust Automationen und pflegst das CRM. " * 6)


def test_job_ad_never_starts_the_life_plan(app):
    from conftest import ingest
    ingest(app, "Lebenslauf.md", b"# Lebenslauf\nBWL, Excel.")
    c = conv(app)
    app.llm.steps = [{"action": "answer", "text": "Fit: 6/10"}]
    r = say(app, c, AD)
    assert r.text.startswith("Fit: 6/10") and app.finance.store.flow("owner") is None


def test_stop_anywhere_and_neu_end_the_questions(app):
    c = conv(app)
    say(app, c, "/plan")
    app.llm.means = {"Junge stop": "abbrechen"}
    assert "verworfen" in say(app, c, "Junge stop").text
    say(app, c, "/plan", "/neu")
    assert app.finance.store.flow("owner") is None
