"""Die Qualitätsinstanz: findet Fehlerhaftes, lässt Richtiges in Ruhe, berichtigt nur die Stelle und hält zurück, was nicht zu retten ist."""

import json
import random
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import httpx
import pytest

from stan import flaws
from stan.llm.client import LLMClient
from stan.services.quality import changed, joined

TODAY = date(2026, 12, 28)
WRONG = [
    ('antwort', 'am 5.1.2027, einem Montag, um zehn'),
    ('antwort', 'Montag (05.01.2027) Übergabe'),
    ('antwort', 'Übergabe: Mo 5. Jan. 2027'),
    ('antwort', 'Montag, der 5. Januar 2027'),
    ('antwort', 'Insgesamt 45 € (12 Kartons zu je 3,50 €)'),
    ('antwort', '620,00 + 89,50 + 42,00 ergibt 781,50 €'),
    ('antwort', '12 mal 3,50 Euro sind 45 Euro'),
    ('antwort', '- Miete: 620,00 €\n- Wagen: 89,50 €\n- Kartons: 42,00 €\n- Gesamt: 781,50 €'),
    ('mail', 'Miete: 620,00 €\nWagen: 89,50 €\n\nSumme: 719,50 €'),
    ('antwort', 'Miete 620,00 €, Wagen 89,50 €, zusammen 719,50 €.'),
    ('antwort', '20 % von 250 € sind 45 €'),
    ('antwort', 'vom 3. bis 8. Januar 2027, also 9 Tage'),
    ('mail', 'Sehr geehrte <ANREDE>, vielen Dank.'),
    ('mail', 'Hallo {{name}}, bis morgen'),
    ('mail', 'Mein Gehaltswunsch liegt bei ______ Euro.'),
    ('mail', 'Ich erreiche Sie unter (Telefonnummer ergänzen).'),
    ('datei', 'Ihr Zeichen: [bitte ausfüllen]'),
    ('mail', 'Treffpunkt: [Ort und Zeit]'),
    ('mail', 'Als KI-Assistent kann ich das nicht beurteilen, aber anbei die Unterlagen.'),
    ('mail', 'Gerne! Hier ist der fertige Text für die Mail:\n\nGuten Tag Frau Petersen,\n\nanbei die Unterlagen.'),
    ('mail', 'Guten Tag,\n\nanbei die Unterlagen.\n\nViele Grüße\nTimo\n\nSoll ich noch etwas ändern?'),
    ('mail', 'Betreff: Übergabe\n\nGuten Tag,\n\nanbei die Unterlagen.'),
    ('antwort', 'Bitte melde den Strom rechtzeitig um, bevor du ausziehst. Bitte melde den Strom rechtzeitig um, bevor du ausziehst.'),
    ('antwort', 'Das Ger�t ist da und läuft'),
    ('mail', 'Die &Uuml;bergabe ist um 10 &amp; der Schl&uuml;ssel liegt bereit'),
    ('mail', 'Guten Tag,\\n\\nanbei die Unterlagen.\\n\\nViele Grüße'),
    ('mail', 'Die Übergabe ist am Dienstag. Let me know if you need anything else.'),
    ('mail', '{"action": "answer", "text": "Die Übergabe ist am Dienstag."}'),
    ('mail', 'Guten Tag,\n\n**Wichtig:** bitte den Vertrag mitbringen.'),
    ('datei', '| Posten | Betrag |\n|---|---|\n| Miete | 620,00 € |\n| Wagen | 89,50 € |\n| **Gesamt** | **719,50 €** |'),
    ('datei', '| Tag | Datum |\n|---|---|\n| Montag | 05.01.2027 |\n| Freitag | 08.01.2027 |'),
    ('mail', 'Die Übergabe und und die Schlüssel sind klar.'),
    ('mail', 'Siehe Anhang (D97) für Details.'),
    ('nachricht', 'Laut ENT14 ist alles klar.'),
    ('antwort', 'Der Preis beträgt 1.240 Euro Euro.'),
    ('antwort', 'Der Zahnarzttermin ist Donnerstag, 14.01.2027 um 8:30 – nein, am Mittwoch den 14.01.'),
    ('antwort', 'Abgabe bis spätestens Sonntag (31.01.2027)... und Samstag, 30.1.2027, sowie Freitag, 28.1.2027'),
    ('antwort', '**Mittwoch, 6. Januar 2027:** Zahnarzt\n**Donnerstag, 8. Januar 2027:** Übergabe'),
    ('nachricht', 'Wir sehen uns am Sa., 9.1., oder am So., 11.1.'),
    ('datei', '| Datum | Tag | Was |\n|---|---|---|\n| 05.01.2027 | Dienstag | Übergabe |\n| 06.01.2027 | Donnerstag | Arzt |'),
    ('antwort', 'Der Urlaub geht vom 12.07. bis 25.07.2027 (10 Tage).'),
    ('antwort', 'Vom 1. März bis 15. April 2027 sind das 3 Wochen'),
    ('antwort', '3 Übernachtungen à 89 € = 276 €'),
    ('antwort', '2.400 € / 12 = 210 €'),
    ('antwort', 'Du zahlst 49,99 € + 4,99 € Versand = 53,98 €'),
    ('antwort', 'Netto 200 € plus 19 % MwSt sind 248 €'),
    ('antwort', '15 % Rabatt auf 80 € macht 10 € weniger'),
    ('mail', 'Die Raten: 3 × 150 € = 400 €'),
    ('antwort', '1. Hotel: 267 €\n2. Bahn: 119 €\n3. Essen: 90 €\n\nInsgesamt: 576 €'),
    ('antwort', '• Strom: 85 €\n• Gas: 110 €\n• Internet: 40 €\nGesamtkosten: 253 €'),
    ('antwort', 'Das Hotel kostet 267 €, die Bahn 119 €. Zusammen sind das 368 €.'),
    ('datei', '| Monat | Ausgaben |\n|---|---|\n| Januar | 1.200 |\n| Februar | 950 |\n| März | 1.100 |\n| Gesamt | 3.520 |'),
    ('datei', '| Fach | ECTS |\n|---|---|\n| BWL | 6 |\n| VWL | 5 |\n| Recht | 5 |\n| Summe ECTS | 18 |'),
    ('mail', 'Sehr geehrte Frau [Nachname],\n\nhiermit kündige ich.'),
    ('mail', 'Mit freundlichen Grüßen\n[Dein Name]'),
    ('mail', 'Kundennummer: XXXXX'),
    ('mail', 'Ich wohne in der <Straße Hausnummer>.'),
    ('mail', 'Termin: TT.MM.JJJJ'),
    ('mail', 'Ort: ________, Datum: ________'),
    ('mail', 'Die Rechnung vom [DATUM] über [BETRAG] €'),
    ('mail', 'Natürlich, hier die überarbeitete Version:\n\nSehr geehrte Damen und Herren,\n\nich kündige.'),
    ('nachricht', 'Hallo Anna, bis morgen! --- Hinweis: Uhrzeit habe ich weggelassen, weil sie nicht genannt war.'),
    ('mail', 'Subject: Kündigung\n\nSehr geehrte Damen und Herren,\n\nich kündige.'),
    ('mail', 'Ich freue mich auf Ihre Antwort. Ich freue mich auf Ihre Antwort.'),
    ('mail', 'Bitte bis bis Freitag melden.'),
    ('nachricht', 'Ich kann am Montag nicht\n\nIch kann am Montag nicht'),
    ('mail', 'Die Unterlagen findest du findest du im Anhang.'),
    ('mail', 'Der Vertrag läuft bis 2028 und kann\xa0 всегда gekündigt werden.'),
    ('mail', 'Bitte beachten Sie die 注意 Fristen.'),
    ('mail', 'Die Frist endet morgen. Please make sure you have all the documents with you.'),
    ('datei', '# Übersicht\n\n## Kosten\n\n## Termine\n- 5.1. Übergabe'),
    ('datei', 'Zusammenfassung:\n\nDas Projekt startet im Mai und wird von der Stadt sowie dem'),
    ('mail', '```json\n{"name": "Übergabe"}\n```\nGuten Tag, anbei.'),
    ('antwort', 'create_file wurde aufgerufen, die Datei D88 liegt bereit.'),
]
RIGHT = [
    ('antwort', 'am 5.1.2027, einem Dienstag'),
    ('mail', 'Miete: 620,00 €\nWagen: 89,50 €\n\nSumme: 709,50 €'),
    ('antwort', 'Miete 620,00 €, Wagen 89,50 €, zusammen 709,50 €.'),
    ('antwort', 'Miete: 620 €\nDavon Gesamt offen: 100 €'),
    ('antwort', 'vom 3. bis 8. Januar 2027, also 6 Tage'),
    ('antwort', 'vom 3. bis 8. Januar 2027 (5 Nächte)'),
    ('mail', 'Ich muss das erst noch prüfen und melde mich.'),
    ('mail', 'Hinweis: Der Eingang ist hinten.'),
    ('mail', 'Können Sie mir sagen, ob das passt?'),
    ('mail', 'Soll ich noch etwas mitbringen?'),
    ('antwort', 'Die, die die Schlüssel haben, kommen.'),
    ('antwort', 'Das ist sehr, sehr wichtig.'),
    ('antwort', 'Drei Zeiten: 10 - 12 Uhr, 14 - 16 Uhr'),
    ('antwort', '- Miete: 620 €\n- Rabatt: 20 €\n- Gesamt: 600 €'),
    ('antwort', '- 2024: 620 €\n- 2025: 640 €\n- Gesamt: 1.260 €'),
    ('antwort', 'Umsatz: 100 €\nKosten: 40 €\nGewinn: 60 €'),
    ('mail', 'Netto: 100,00 €\nMwSt: 19,00 €\nBrutto: 119,00 €'),
    ('mail', 'Netto: 100,00 €\nRabatt 10 %\nSumme: 90,00 €'),
    ('antwort', '20 % von 250 € sind 50 €'),
    ('mail', 'Please let me know. Best regards'),
    ('antwort', 'Kosten: 100 €\nZinsen: 5 €\nGesamt mit Gebühr: 107 €'),
    ('datei', '- [ ] Vertrag\n- [x] Ausweis'),
    ('antwort', "def f(x):\n    return x['a']"),
    ('antwort', 'Der Pfad ist /home/{name}/stan'),
    ('datei', 'Die Quelle [2] sagt das.'),
    ('mail', 'Haus 3, 4. Stock, Klingel (Müller)'),
    ('mail', 'Ihre Rechnung Nr. 5512 vom 3.1.'),
    ('nachricht', 'Betreff ist egal, schreib einfach.'),
    ('antwort', 'Das hört bei der Tür auf'),
    ('nachricht', 'Ruf mich an'),
    ('nachricht', 'Danke, bis dann'),
    ('antwort', 'Donnerstag, 14.01.2027 um 8:30'),
    ('antwort', 'Der Urlaub geht vom 12.07. bis 25.07.2027 (14 Tage).'),
    ('antwort', 'vom 12.07. bis 25.07.2027 (2 Wochen)'),
    ('antwort', 'vom 1. März bis 15. April 2027, das sind 6 Wochen'),
    ('antwort', '3 Übernachtungen à 89 € = 267 €'),
    ('antwort', 'Netto 200 € plus 19 % MwSt sind 238 €'),
    ('antwort', 'Das Hotel kostet 267 €, die Bahn 119 €. Zusammen sind das 386 €.'),
    ('antwort', '• Strom: 85 €\n• Gas: 110 €\nGesamtkosten: 195 €'),
    ('antwort', 'Es gibt 3 Räume. 2 sind frei, 1 ist belegt.'),
    ('antwort', 'Fahrzeit: 2 Stunden 15 Minuten, Kosten: 40 €'),
    ('antwort', 'Gehalt: 3.200 €\nMiete: 900 €\nBleibt: 2.300 €'),
    ('antwort', 'Du hast 500 € gespart, dein Ziel sind 2.000 €, insgesamt fehlen noch 1.500 €.'),
    ('antwort', 'Zusammen mit den 200 € vom letzten Monat hast du 700 €.'),
    ('antwort', 'Der Kurs kostet 300 € für 10 Stunden, also 30 € je Stunde.'),
    ('nachricht', 'Hallo Anna,\n\nbis morgen!\n\nLG\nTimo'),
    ('mail', 'Guten Tag Herr Meier,\n\nkönnen wir den Termin verschieben? Ich könnte am 7. oder 8. Januar.\n\nMit freundlichen Grüßen\nTimo Beispiel\nMusterweg 1\n24103 Kiel\nTel. 0151 23456789'),
    ('nachricht', 'Hi, bist du heute Abend da?'),
    ('mail', 'Sehr geehrte Damen und Herren,\n\nhiermit kündige ich meinen Vertrag zum nächstmöglichen Zeitpunkt. Bitte bestätigen Sie mir das Datum schriftlich.\n\nMit freundlichen Grüßen\n\nTimo Beispiel\n\nAnlage: Vertrag'),
    ('mail', 'Liebe Oma,\n\nalles Gute!\n\nDein Timo\n\nP.S. Ich bringe Kuchen mit, wenn du magst.'),
    ('mail', 'Das Meeting ist um 10, das Follow-up um 14 Uhr. Bitte das Feedback vorher schicken.'),
    ('mail', 'Dear Ms Miller,\n\nthank you for the offer. I will let you know by Friday.\n\nBest regards\nTimo'),
    ('antwort', 'Die Band heißt „The The“ und spielt am Freitag.'),
    ('antwort', 'Er sagte, dass das das Beste sei.'),
    ('nachricht', 'Wir treffen uns bei der Eisdiele, die die blauen Stühle hat.'),
    ('datei', '## Kosten\n\nAlles zusammen 420 €.\n\n## Termine\n\n- 5.1. Übergabe'),
    ('datei', '# Bericht\n\n## Teil 1\n\n### Anfang\n\nText.'),
    ('antwort', 'Zutaten:\n- 200 g Mehl\n- 3 Eier\n\nZubereitung:\n1. Mischen\n2. Backen'),
    ('datei', '| Zeit | Mo | Di | Mi |\n|---|---|---|---|\n| 8 Uhr | Mathe | Bio | Sport |'),
    ('datei', '| Woche | Mo | Di |\n|---|---|---|\n| 1 | 04.01. | 05.01. |\n| 2 | 11.01. | 12.01. |'),
    ('antwort', 'Der Zug fährt 10:05 - 12:40 = 2 h 35 min'),
    ('antwort', 'Note: 1,7 (Gewicht 6), 2,3 (Gewicht 5), gesamt 1,97'),
    ('antwort', 'Python: `x = a[0] + b[1]` und f-Strings wie f"{name}"'),
    ('antwort', 'In HTML schreibst du `&nbsp;` für ein festes Leerzeichen.'),
    ('antwort', 'Dafür tippst du [Strg] + [C].'),
    ('antwort', 'Siehe [Mietvertrag](https://x.example/a) und Quelle [3].'),
    ('antwort', 'Das kostet 12 € im Monat, macht im Jahr 144 €.'),
    ('antwort', 'Zwei Tickets je 15 € und ein Getränk für 4 €, zusammen 34 €.'),
    ('antwort', 'Von den 24 Aufgaben sind 18 erledigt, das sind 75 %.'),
    ('antwort', 'Der Montag passt, 5. Januar 2027 wäre die Alternative.'),
    ('antwort', 'Montag bis Freitag, 4. bis 8. Januar 2027'),
    ('antwort', 'Fr 8.1. und Sa 9.1. sind frei'),
    ('antwort', 'Ab Dienstag, 5. Januar, bis Donnerstag, 7. Januar.'),
    ('mail', 'Rechnung 4711: 200 €\nRechnung 4712: 150 €\nGesamt: 350 €'),
    ('datei', 'Umsatz 2025: 10.000 €\nUmsatz 2026: 12.000 €\nSumme: 22.000 €'),
    ('datei', 'Startkapital: 1.000 €\nZinsen: 50 €\nGebühren: 10 €\nGesamt: 1.040 €'),
    ('antwort', 'Ich habe dir drei Vorschläge gemacht, such dir einen aus und sag mir Bescheid, ich trage ihn dann ein'),
    ('nachricht', 'Danke für die Info, ich melde mich, sobald ich mehr weiß, und dann sehen wir weiter,\n\nTimo'),
    ('datei', 'Kapitel 3\n\nDas ist der Punkt, um den es geht:\n\n- eins\n- zwei'),
]


@pytest.fixture
def judge(app, monkeypatch):
    real = flaws.wrong_days
    monkeypatch.setattr(flaws, "wrong_days", lambda text, seen="", today=None: real(text, seen, today or TODAY))  # Daten ohne Jahr hängen am heutigen Tag
    return app.quality


def test_faulty_texts_are_noticed(judge):
    missed = [(kind, text) for kind, text in WRONG if not judge.form(text, "", kind)]
    assert not missed


def test_correct_texts_are_left_alone(judge):
    alarms = [(text, bad) for kind, text in RIGHT if (bad := judge.form(text, "", kind))]
    assert not alarms


def test_no_text_can_break_or_stall_the_check(app, caplog):
    """Zufall und Boshaftes: Die Prüfung läuft bei jeder Ausgabe mit und darf weder stolpern noch hängen."""
    rnd = random.Random(7)
    bits = ["12", "3,50 €", " + ", " x ", "=", "Montag, ", "5. Januar 2027", " bis ", "31.12.", "|", "\n", "\n\n", "# ", "- ", "Summe: ", " und ", "ja ", "[", "]", "<", ">", "(", "%", " von ", "zusammen ", "D12 ", "ENT5", "🙂", "\\n", "\x00", "0", ".", ",", "Hallo", "20 % auf 0 € = "]
    texts = ["".join(rnd.choice(bits) for _ in range(rnd.randrange(1, 400))) for _ in range(400)] + [x * 4000 for x in ("1 + ", "12 x ", "ja ", "a", "| 1 ", "[Name ", "Montag, ", "1.", "Miete: 3 €\n", "\n", "die ")]
    for text in texts:
        t0 = time.monotonic()
        for kind in ("antwort", "mail", "datei"):
            app.quality.form(text, "", kind)
        assert time.monotonic() - t0 < 2, text[:80]
        assert not caplog.records, (text[:200], caplog.records[-1].exc_text)


def test_a_quote_is_no_slip(judge):
    source = "Im Schreiben steht: Montag, 5. Januar 2027, Platzhalter [Name einsetzen], 3 x 4 = 13."
    assert judge.form(source) and not judge.form(source, source)


def served(app, *texts, seen=None):
    """Der echte Client vor einem Server, der diese Texte der Reihe nach stückweise schreibt."""
    LLMClient.PAUSE_S = 0
    left, sent = list(texts), [] if seen is None else seen

    def answer(request):
        body, text = json.loads(request.content), left.pop(0) if len(left) > 1 else left[0]
        sent.append(body)
        parts = [text[i:i + 16] for i in range(0, len(text), 16)]
        lines = "".join(f"data: {json.dumps({'choices': [{'delta': {'content': x}}]})}\n\n" for x in parts)
        return httpx.Response(200, text=lines + "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]}) + "\n\ndata: [DONE]\n\n", headers={"content-type": "text/event-stream"})
    llm = LLMClient(app.cfg.llm)
    llm._http = llm._bg_http = httpx.Client(base_url="http://llm", transport=httpx.MockTransport(answer))
    return llm, sent


ASK = [{"role": "user", "content": "Wann ist die Übergabe?"}]


@pytest.mark.parametrize("broken", ["Die Übergabe<|im_end|>\n<|im_start|>user", "Die Ãœbergabe ist am Dienstag.", "Die 交付 ist am Dienstag um zehn Uhr in der Wohnung.", "Die Übergabe ist am Dienstag. " * 200])
def test_garbage_is_written_again_before_anyone_sees_it(app, broken):
    llm, sent = served(app, broken, "Die Übergabe ist am Dienstag.")
    assert llm.chat(ASK, max_tokens=2000).text == "Die Übergabe ist am Dienstag." and len(sent) == 2


def test_a_loop_is_stopped_while_it_is_written(app):
    llm, _ = served(app, "Punkt eins steht fest. " * 4000)
    got = llm.chat(ASK, max_tokens=20000)
    assert len(got.text) < 200 and got.text.startswith("Punkt eins steht fest.")


def test_only_the_faulty_spot_is_changed(app):
    q, text = app.quality, "Guten Tag,\n\ndie Übergabe ist am Montag, 5. Januar 2027.\n\nViele Grüße\nTimo"
    app.llm.changes = [[{"alt": "Montag, 5. Januar 2027", "neu": "Dienstag, 5. Januar 2027"}]]
    got = q.fixed([{"role": "user", "content": "Schreib an die Vermieterin: Übergabe am 5. Januar 2027"}, {"role": "assistant", "content": text}], text, "mail")
    assert got == text.replace("Montag", "Dienstag") and len(app.llm.mended) == 1


def test_a_clean_text_costs_no_request(app):
    app.llm.answers = ["Die Übergabe ist am Dienstag, 5. Januar 2027."]
    assert app.quality.write([{"role": "user", "content": "Wann ist die Übergabe? 5. Januar 2027"}]) == "Die Übergabe ist am Dienstag, 5. Januar 2027."
    assert len(app.llm.calls) == 1 and not app.llm.mended


def test_changes_that_do_not_fit_leave_the_text_alone():
    text = "Projektmanagement ist wichtig. Projektmanagement macht Spaß."
    assert changed(text, [{"alt": "Projektmanage", "neu": "Projektleitung"}]) == (text, ["Projektmanage"])
    assert changed(text, [{"alt": "Projektmanagement", "neu": "X"}])[0] == text  # mehrdeutig
    twice = "Bitte melde den Strom rechtzeitig vor dem Auszug um."
    assert changed(f"{twice}\n\nDanach alles Weitere.\n\n{twice}", [{"alt": twice, "neu": ""}])[0] == f"{twice}\n\nDanach alles Weitere."


def test_a_cut_text_gets_its_end():
    assert joined("Der Schlüssel liegt bei der", "liegt bei der Nachbarin.") == "Der Schlüssel liegt bei der Nachbarin."


def test_results_worked_out_in_the_text_need_no_source(app):
    seen = "12 Kartons zu 3,50 €"
    assert not app.quality.sourceless("12 × 3,50 € = 42 €, also 42 € insgesamt.", seen)
    assert app.quality.sourceless("Die Kaution beträgt 1.375 €, Fragen an amt@erfunden.example.", seen) == ["1.375", "amt@erfunden.example"]


def test_every_way_out_corrects_what_the_model_got_wrong(tmp_path):
    """Der Prüfstand im Kleinen: ein Modell, das sich vertut, und was beim Empfänger ankommt. Ganz: bench/qualitaet.py."""
    root = Path(__file__).resolve().parents[1]
    runs = [subprocess.Popen([sys.executable, "bench/qualitaet.py", "--wege", ways, "--fehler", faults], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for ways, faults in (("chat,mail,datei,nachricht", "wochentag,platzhalter"), ("job_datei,liste,ablauf,recherche,mailantwort,lektion,lernfrage", "zeichen,abgerissen"))]
    for run in runs:
        said = run.communicate(timeout=120)[0]
        n, through, _, held, crashed = map(int, re.search(r"zusammen: (\d+) Fehler, (\d+) kamen an, (\d+) berichtigt, (\d+) zurückgehalten, (\d+) Abstürze", said).groups())
        assert n >= 8 and not (through or held or crashed), said
