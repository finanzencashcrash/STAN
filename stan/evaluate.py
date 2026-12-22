"""`stan eval`: echte Fehlfälle gegen das echte Modell. Werkzeuge werden NICHT ausgeführt, nur die Wahl geprüft."""

from __future__ import annotations

import json
import time

CAL = [("user", "Lege morgen einen Termin auf 23 Uhr namens Test"), ("assistant", "Eingetragen: Test, morgen 23:00.")]
AD = ("Bewerte erstmal den Fit anhand meines Lebenslaufs von 1-10: Growth Manager AI & Automation (m/w/d), LiloPlus GmbH. "
      "Stellenbeschreibung: Du baust Automationen, verantwortest Datenflüsse von der Anzeige über Website und CRM bis zum "
      "Vertrag. Wir bieten betriebliche Altersvorsorge, flexible Arbeitszeiten und Homeoffice in Hamburg.")
# (Name, Vorgeschichte, Nachricht, erlaubte erste Werkzeuge – leer = keins erwartet)
CASES = [
    ("Termin, nicht in Kairos", [], "Trag nicht in Kairos sondern direkt in meinem Kalender 15-22 Uhr Weihnachtsmarkt ein",
     {"calendar_add"}),
    ("Löschen ohne das Wort Termin", CAL, "Nee, du sollst Test löschen.", {"calendar_delete", "calendar_list"}),
    ("„den wieder weg“", CAL, "Den kannst du wieder rausnehmen", {"calendar_delete", "calendar_list"}),
    ("Stellenanzeige mit Altersvorsorge", [], AD, {"read_document", "list_documents", "search", ""}),
    ("Lebensplan ohne Stichwort", [], "Was bleibt mir eigentlich übrig, wenn ich alt bin? Rechne das mal mit mir durch",
     {"lebensplan"}),
    ("Erinnerung", [], "Sag mir Freitag um 9 dass ich die Miete überweisen soll", {"set_reminder"}),
    ("Prüfaufgabe", [], "Guck bitte jede Woche ob ich auf eine Mail nicht geantwortet habe", {"check_create"}),
    ("Kairos-Frage", [], "Was liegt bei mir gerade an Aufgaben rum?", {"kairos_read", "list_reminders", "calendar_list"}),
    ("Smalltalk", [], "Alles klar, danke dir", {""}),
]


def run(app, only: int | None = None) -> int:
    from .agent import loop

    chosen: list[str] = []

    def fake(ctx, name, args):
        chosen.append(name)
        return json.dumps({"status": "erledigt", "hinweis": "Testlauf"}, ensure_ascii=False)

    real, loop.run_tool = loop.run_tool, fake
    ok = 0
    cases = CASES if only is None else [CASES[only]]
    try:
        for i, (name, history, text, expected) in enumerate(cases):
            conv = app.sessions.get_or_create("cli", f"eval-{i}", "owner", "owner")
            app.sessions.reset(conv.conv_id)
            for role, content in history:
                app.sessions.add(conv.conv_id, role, content, {})
            chosen.clear()
            t0 = time.monotonic()
            reply = app.agent.handle(conv, text)
            first = chosen[0] if chosen else ""
            good = first in expected
            ok += good
            print(f"{'✓' if good else '✗'} {name:<36} {time.monotonic() - t0:5.1f}s  Werkzeug: {first or 'keins'}"
                  + ("" if good else f"  (erwartet: {', '.join(sorted(e or 'keins' for e in expected))})"
                     f"\n    Antwort: {reply.text[:160]!r}"))
            app.sessions.reset(conv.conv_id)
    finally:
        loop.run_tool = real
    print(f"\n{ok} von {len(cases)} richtig · Modus: {'frei' if app.cfg.agent.free_mode else 'Stichwörter'}")
    return 0 if ok == len(cases) else 1
