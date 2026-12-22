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


QUICK = ["29", "2,8k", "weiß nicht", "650 warm", "12k", "0", "per ETF-Sparplan", "weiß nicht", "67", "nein"]


def test_parse_alltagszahlen():
    assert parse.money("2.800") == 2800 and parse.money("2,8k") == 2800 and parse.money("1.234,56") == 1234.56
    assert parse.money_month("42k im Jahr") == 3500 and parse.money("nichts") == 0 and parse.money("1,5 Mio") == 1.5e6
    assert parse.percent("3,5 %") == 0.035 and parse.percent("4") == 0.04 and parse.percent("0,02") == 0.02
    assert parse.year("in 5 Jahren", 2026) == 2031 and parse.year("mit 35", 2026, 30) == 2031
    assert parse.dont_know("keine Ahnung") and parse.dont_know("weiß ich nicht") and not parse.dont_know("3000")


def test_intake_one_question_per_message_then_result(app):
    c = conv(app)
    r = say(app, c, "Stan, rechne mal meinen Lebensplan durch")
    assert "Wie alt bist du?" in r.text and "keine Anlage" in r.text and "(1/10)" in r.text
    r = say(app, c, "29")
    assert "netto" in r.text.lower() and "(2/10)" in r.text and r.text.count("?") <= 2
    for m in QUICK[1:]:
        r = say(app, c, m)
    assert "Dein Lebensplan" in r.text and "Mit 67" in r.text
    assert "Ausgaben: Ich nehme" in r.text and "Rente: Richtwert" in r.text
    assert r.files and r.files[0][2] == "image/png" and r.files[0][1][:4] == b"\x89PNG"
    plan, meta = app.finance.store.get("owner")
    assert plan["startalter"] == 29 and plan["netto"] == 2800 and plan["miete"] == 650 and plan["bank0"] == 12000
    assert plan["fixkosten"] == 1250 and plan["nettorente"] == 1400 and meta["status"] == "done"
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
    r = say(app, c, "Zeig mir nochmal mein Ergebnis")
    assert r.text == before


def test_plans_are_isolated_per_person(app):
    app.cfg.whatsapp.shared_contacts = {"4915100000002": "person_anna"}
    me, anna = conv(app), conv(app, "4915100000002", "person_anna", "shared")
    say(app, me, "/plan", *QUICK)
    r = say(app, anna, "/plan")
    assert "Wie alt bist du?" in r.text  # Anna sieht nicht mein Ergebnis
    say(app, anna, "41", "4000", "1500", "900", "30000", "50000", "ja anlegen", "2000", "65", "nein")
    assert app.finance.store.get("person_anna")[0]["startalter"] == 41
    assert app.finance.store.get("owner")[0]["startalter"] == 29
    assert "Mit 65" in say(app, anna, "/plan").text and "Mit 67" in say(app, me, "/plan").text
    say(app, anna, "/plan löschen ja")
    assert app.finance.store.get("person_anna") is None and app.finance.store.get("owner")


def test_back_pause_and_plausibility(app):
    c = conv(app)
    say(app, c, "/plan", "29", "2000")
    r = say(app, c, "3000")
    assert "über deinem Netto" in r.text and "(ja/nein)" in r.text
    r = say(app, c, "nein")
    assert "richtige Zahl" in r.text
    r = say(app, c, "1200")
    assert "Miete" in r.text
    r = say(app, c, "zurück")
    assert "ohne Miete" in r.text  # wieder die Ausgaben-Frage
    r = say(app, c, "pause")
    assert "Pausiert" in r.text
    r = say(app, c, "weiter")
    assert "ohne Miete" in r.text


def test_property_purchase_and_existing_property(app):
    c = conv(app)
    r = say(app, c, "/plan", "30", "3500", "1400", "900", "20k", "10k", "ja", "weiß nicht", "67", "ja",
            "in 5 Jahren", "350k", "selbst wohnen")
    assert "Eigenkapital" in r.text  # Mietfrage bei Selbstnutzung übersprungen
    r = say(app, c, "70.000", "3,8%", "nein")
    assert "Immobilie 1 (Kauf" in r.text and "Kauf gegen Miete" in r.text
    o = app.finance.store.get("owner")[0]["objekte"][0]
    plan = app.finance.store.get("owner")[0]
    assert o["aktiv"] and o["kaufjahr"] == plan["startjahr"] + 5 and o["nutzung"] == "Selbstnutzung"
    assert abs(o["ekPct"] - 70000 / (350000 * 1.085)) < 1e-9 and o["sollzins"] == 0.038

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
    c = conv(app)
    say(app, c, "/plan", *QUICK)
    r = say(app, c, "Was wäre, wenn ich mit 63 in Rente gehe?")
    assert "Rente mit 63" in r.text and "übernehmen" in r.text
    r = say(app, c, "übernehmen")
    assert "Übernommen" in r.text and app.finance.store.get("owner")[0]["rentenalter"] == 63
    assert any(n.startswith("Vorheriger Plan") for n in app.finance.store.names("owner"))
    r = say(app, c, "Schick mir das PDF")
    assert r.files and r.files[0][1][:4] == b"%PDF"
    r = say(app, c, "Wann kann ich frühestens in Rente?")
    assert "Frühester Rentenbeginn" in r.text
    r = say(app, c, "Was passiert, wenn die Börse schlecht läuft?")
    assert "8 von 10" in r.text
    r = say(app, c, "300 € mehr sparen")
    assert "weniger Ausgaben" in r.text
    assert app.llm.calls == []  # alles ohne Sprachmodell


def test_llm_advisor_changes_plan_with_tools(app):
    c = conv(app)
    say(app, c, "/plan", *QUICK)
    app.llm.steps = [{"action": "aendern", "args": {"feld": "netto", "wert": 3200}},
                     {"action": "answer", "text": "Erledigt, dein Netto steht jetzt auf 3.200 €."}]
    r = say(app, c, "Ich hab eine Gehaltserhöhung bekommen, netto sind es jetzt 3200")
    assert "3.200" in r.text and app.finance.store.get("owner")[0]["netto"] == 3200
    sysmsg = app.llm.calls[0][1][0]["content"]
    user = app.llm.calls[0][1][1]["content"]
    assert "Finanzrechner" in sysmsg and "<plan>" in user and "Netto 2.800" in user
    assert app.sessions.history(c.conv_id, 50) == []


def test_other_topic_pauses_intake(app):
    c = conv(app)
    say(app, c, "/plan", "29")
    r = say(app, c, "Erinner mich morgen um 9 an den Zahnarzt")
    assert "pausiert" in r.text
    r = say(app, c, "weiter")
    assert "netto" in r.text.lower()


def test_cancel_discards_unfinished_plan(app):
    c = conv(app)
    say(app, c, "/plan", "29", "2000")
    r = say(app, c, "abbrechen")
    assert "verworfen" in r.text and app.finance.store.get("owner") is None
    assert say(app, c, "Hallo").text  # normaler Chat geht weiter


def test_finance_store_in_backup():
    from stan.bootstrap import BACKUP
    assert "finance" in BACKUP["include"]


def test_whatsapp_sends_result_files():
    from stan.channels.base import ChannelHub
    sent = []

    class Ch:
        def send_media(self, to, name, data, mime, caption=""):
            sent.append((to, name, mime))

    class Msg:
        reply_to, peer = "491700000001@s.whatsapp.net", "491700000001"

    class R:
        files = [("lebensplan.png", b"x", "image/png")]
    ChannelHub._send_files(None, Ch(), Msg(), R())
    assert sent == [("491700000001@s.whatsapp.net", "lebensplan.png", "image/png")]
