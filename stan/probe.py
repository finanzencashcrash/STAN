"""Probelauf: Tut STAN mit diesem Programmstand noch, was er jeden Tag tut?

Dass alles lädt, genügt nicht: Ein Tippfehler in einer Funktion fällt erst auf, wenn sie gebraucht wird. Hier spielt ein Drehbuch das Modell, in einem Wegwerf-Ordner,
ohne Netz und ohne echte Daten: antworten, eine Datei erstellen, einen Brief setzen, eine Lerneinheit vorbereiten und bringen, vor dem Senden fragen, ein
Hintergrundlauf.
Ruft wache.Guarded auf, nachdem STAN sein eigenes Programm geändert hat. Von Hand: python -m stan.probe
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

LETTER = """Max Beispiel
Musterweg 1
24103 Kiel

Werft Kiel AG
24143 Kiel

**Bewerbung als Projektmanager**

Sehr geehrte Damen und Herren,

in den letzten drei Jahren habe ich Termine, Budgets und Abstimmungen für mehrere Vorhaben gleichzeitig begleitet und dabei gelernt, auch unter Zeitdruck den Überblick zu behalten.

Mit freundlichen Grüßen

Max Beispiel"""


class Script:
    """Statt des Modells: gibt der Reihe nach vor, was es täte."""

    def __init__(self):
        self.steps: list[dict] = []
        self.last = None

    def json(self, messages, schema, **kw):
        props = schema.get("properties", {})
        if "maengel" in props:
            return {"maengel": []}
        if "aenderungen" in props:
            return {"aenderungen": []}
        if "voran" in props:
            return {"voran": True, "grund": "", "anderer_weg": ""}
        if "karten" in props:
            return {"worum": "Es geht um Puffer.", "erklaerung": "Ein Puffer ist Zeitreserve.", "beispiel": "Ein Umzug.", "merken": ["Puffer = Reserve"], "karten": []}
        if "einheiten" in props:
            return {"einheiten": ["Puffer", "Netzplan", "Kosten"]}
        return self.steps.pop(0) if self.steps else {"action": "answer", "text": "Fertig.", "stand": "auskunft"}

    def chat(self, messages, on_token=None, **kw):
        from .llm.client import Completion
        self.last = Completion(text="Fertig.", prompt_tokens=10, cached_tokens=0, completion_tokens=2)
        if on_token:
            on_token("Fertig.")
        return self.last

    def prose(self, messages, **kw):
        return self.chat(messages, **kw)

    def text_in(self, messages, schema, **kw):
        return self.chat(messages, **kw)

    def health(self) -> dict:
        return {"ok": True, "status": "Probelauf", "n_ctx": 16384}


def run(folder: Path) -> None:
    from .evaluate import Env
    from .services.worker import Worker
    from .util import BERLIN
    llm = Script()
    e = Env(folder, llm=llm)
    app = e.app

    def say(text: str, *steps: dict) -> str:
        llm.steps = [*steps, {"action": "answer", "text": "Erledigt so weit.", "stand": "auskunft"}]
        return app.agent.handle(e.conv(), text).text

    def done(n: int, what: str) -> None:
        got = app.db.one("SELECT COUNT(*) n FROM executions WHERE state='committed'")["n"]
        assert got >= n, f"{what} hat nicht geklappt"
    assert "Erledigt" in say("Hallo"), "keine Antwort auf eine Nachricht"
    say("Schreib das als PDF", {"action": "create_file", "args": {"filename": "Brief", "format": "pdf", "content": LETTER}})
    done(1, "Datei erstellen")
    say("Als Word bitte", {"action": "create_file", "args": {"filename": "Brief", "format": "docx", "content": LETTER}})
    done(2, "Word-Datei erstellen")
    say("Bring mir Projektmanagement bei", {"action": "lernkurs", "args": {"was": "anlegen", "titel": "Projektmanagement"}})
    app.agent.handle(e.conv(), "ja")  # Neues, das von selbst läuft, gibt der Owner erst frei
    done(3, "Lernkurs anlegen")
    asked = say("Schreib an 0170 1234567: Bin gleich da", {"action": "send_message", "args": {"to": "491701234567", "text": "Bin gleich da"}})
    assert app.approvals.pending() and "Freigabe" in asked, "vor dem Senden kam keine Frage"
    app.agent.handle(e.conv(), f"nein {app.approvals.pending()[0].short_code}")
    assert not app.approvals.pending(), "ein Nein kommt nicht an"
    worker = Worker(app)
    for _ in range(12):
        if not (got := app.ledger.acquire("probe", kinds=["course"], lease_s=600)):
            break
        worker.run_task(*got)
    assert app.courses.tick(datetime.now(BERLIN).replace(hour=12)), "keine Lerneinheit gekommen"
    for text in ("/hilfe", "/status", "/freigaben", "/lernen"):
        assert app.agent.handle(e.conv(), text).text, f"{text} antwortet nicht"
    worker.tick()


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="stan-probe-", ignore_cleanup_errors=True) as folder:
        os.environ["HOME"] = folder
        run(Path(folder) / "stan")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
    print("in Ordnung")
