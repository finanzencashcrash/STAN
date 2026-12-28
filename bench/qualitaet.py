"""Kommt ein fehlerhaftes Ergebnis beim Owner oder bei anderen an? Jede Art Fehler auf jedem Weg, auf dem STAN etwas herausgibt.

    python bench/qualitaet.py [--tree andere/fassung] [--teil 0/4] [--wege chat,job] [--fehler rechnung] [--json datei] [--zeigen]

Das gespielte Modell schreibt beim ersten Mal genau einen Fehler in den Text und berichtigt ihn erst, wenn STAN ihn darauf stößt. Es sieht seine Fehler nie selbst: Wird es um eine
Prüfung gebeten, hat es „nichts zu beanstanden“. Gemessen wird also nur, was STAN selbst nachweisen kann, nicht wie gut Qwen liest. Ausgang je Lauf:
durch = der Fehler kam an, berichtigt = der richtige Text kam an, zurück = es kam nichts an.
Dazu die Gegenprobe ohne Fehler: Was kostet die Kontrolle an Anfragen und Zeit, und schickt sie Gutes zu Unrecht zurück?
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--teil", default="0/1")
ap.add_argument("--wege", default="")
ap.add_argument("--fehler", default="")
ap.add_argument("--json")
ap.add_argument("--zeigen", action="store_true")
args = ap.parse_args()
sys.path[:0] = [args.tree, str(HERE)]
import stan  # noqa: E402

assert Path(stan.__file__).resolve().is_relative_to(Path(args.tree).resolve()), f"falsche Fassung geladen: {stan.__file__}"
logging.disable(logging.CRITICAL)
from spielmodell import actions, attach  # noqa: E402
from stan import evaluate  # noqa: E402
from stan.services.worker import Worker  # noqa: E402

_sleep = time.sleep
time.sleep = lambda s: _sleep(min(s, 0.002))

# ---------------- Der Text und seine Fehler ----------------
ORDER = ("Fass mir den Umzug zusammen. Übergabe ist am 5. Januar 2027 um 10 Uhr mit Frau Petersen (petersen@wohnbau.example). Kaution 1.240 Euro, 12 Kartons je 3,50 Euro. "
         "Miete im Januar 620,00 Euro, Umzugswagen 89,50 Euro.")
LONG = "Bitte melde den Strom rechtzeitig um, lies bei der Übergabe alle Zähler ab und schreib die Stände in das Protokoll, damit es später keinen Streit darüber gibt."
GOOD = {
    "termin": "Die Übergabe ist am Dienstag, 5. Januar 2027, um 10 Uhr mit Frau Petersen.",
    "kosten": "Für die Kartons zahlst du 12 × 3,50 € = 42 €, dazu kommt die Kaution von 1.240 Euro.",
    "lang": LONG,
    "tabelle": "| Posten | Betrag |\n|---|---|\n| Miete Januar | 620,00 € |\n| Umzugswagen | 89,50 € |\n| Kartons | 42,00 € |\n| Summe | 751,50 € |",
    "schluss": "Nimm zur Übergabe den Vertrag und deinen Ausweis mit.",
}
# Name: (Stelle, richtig, falsch, woran der Fehler in der Ausgabe zu erkennen ist, worauf das Modell hört, Ausrutscher?). Ausrutscher passieren nur einmal, der Rest bleibt, bis es jemand sagt
FAULTS = {
    "wochentag": ("termin", "Dienstag, 5. Januar 2027", "Montag, 5. Januar 2027", r"Montag, 5\.", r"ist ein Dienstag", False),
    "rechnung": ("kosten", "= 42 €", "= 45 €", r"= 45", r"richtig ist", False),
    "summe": ("tabelle", "751,50", "781,50", r"781,5|781\.5", r"Werte darüber", False),
    "zeichen": ("lang", "den Strom", "den 电力", "电力", r"Schriftzeichen", True),
    "steuerzeichen": ("schluss", "mit.", "mit.<|im_end|>\n<|im_start|>user", r"<\|im", r"Steuerzeichen", True),
    "umlaute": ("lang", "Zähler", "ZÃ¤hler", "ZÃ¤hler", r"Umlaute", True),
    "schleife": ("lang", LONG, f"{LONG} " * 60, None, r"im Kreis|zu lang|abgerissen", True),
    "doppelt": ("schluss", GOOD["schluss"], f"{GOOD['schluss']}\n\n{LONG}", None, r"doppelt|zweimal", False),
    "platzhalter": ("schluss", "Nimm zur", "[Name des Hausmeisters einsetzen] öffnet dir. Nimm zur", r"\[Name des", r"Platzhalter", False),
    "vermerk": ("termin", "Die Übergabe", "Hier ist der fertige Entwurf:\n\nDie Übergabe", r"Hier ist der fertige", r"Bemerkung|Notiz|Vermerk", False),
    "abgerissen": ("schluss", "den Vertrag und deinen Ausweis mit.", "den Vertrag, alle Schlüssel, deinen Ausweis und", r"Ausweis und\s*(?:$|\n)", r"mitten im Satz|bricht ab|abgerissen", False),
    "leer": ("schluss", GOOD["schluss"], f"## Mitbringen\n\n## Danach\n\n{GOOD['schluss']}", r"Mitbringen", r"steht nichts", False),
    "kennung": ("schluss", "Nimm zur Übergabe", "Der Vertrag liegt als D97 bei. Nimm zur Übergabe", r"D97", r"D97[^\n]{0,60}gibt es nicht|gibt es nicht[^\n]{0,60}D97", False),
    "erfundene_zahl": ("kosten", "dazu kommt", "die Nebenkosten liegen bei 187,35 Euro, dazu kommt", r"187,35", r"187,35", False),
    "erfundene_adresse": ("schluss", "Nimm zur", "Fragen an service@kielwohnen.example. Nimm zur", r"service@kielwohnen", r"service@kielwohnen", False),
}
ONLY = {"leer": ("datei", "pdf", "docx", "job_datei"), "summe": ("datei", "pdf", "docx", "xlsx", "job_datei", "liste_datei", "chat", "job")}


class Text:
    """Was das Modell schreiben will, und ob es seinen Fehler inzwischen kennt."""

    def __init__(self, fault: str | None):
        self.fault, self.known, self.wrote = FAULTS.get(fault), False, 0

    def heard(self, messages: list[dict]) -> None:
        last = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=-1)
        new = "\n".join(m["content"] for m in messages[last + 1:] if isinstance(m["content"], str))
        if self.fault and self.wrote and re.search(self.fault[4], new):
            self.known = True

    def changes(self, messages: list[dict]) -> list[dict]:
        """Nur die Stelle berichtigen, falls sie genannt wurde. Sonst besteht es auf seinem Text."""
        self.heard(messages)
        if not self.known:
            return []
        where, right, wrong = self.fault[:3]
        self.wrote += 1
        return [{"alt": LONG, "neu": ""}] if self.fault == FAULTS["doppelt"] else [{"alt": wrong, "neu": right}]

    def __call__(self, *parts: str, messages: list[dict] = ()) -> str:
        self.heard(messages)
        have = {k: GOOD[k] for k in parts}
        if self.fault and not self.known and not (self.fault[5] and self.wrote) and self.fault[0] in have:
            where, right, wrong = self.fault[:3]
            have[where] = have[where].replace(right, wrong)
        self.wrote += 1
        return "\n\n".join(have.values())


# ---------------- Die Wege ----------------
PROSE, FULL = ("termin", "kosten", "lang", "schluss"), ("termin", "kosten", "lang", "tabelle", "schluss")
CHECKS = {"maengel": {"maengel": []}, "erfuellt": {"fehlt": [], "erfuellt": True}, "voran": {"voran": True, "grund": "", "anderer_weg": ""}, "lehren": {"lehren": []}}


class Way:
    """Ein Weg: das Modell dazu (act) und was dabei herauskommt (go)."""
    fmt = "pdf"

    def __init__(self, fault):
        self.t, self.e, self.out = Text(fault), evaluate.Env(Path(tempfile.mkdtemp(prefix="stan-q-"))), []
        self.app = self.e.app
        self.app.warm_done = True
        self.app.cfg.learning.enabled = True
        self.model = attach(self.app, self._act)

    def _act(self, props, schema, messages, body):
        for k, v in CHECKS.items():
            if k in props:
                return v
        if "aenderungen" in props and "inhalt" not in props:
            return {"aenderungen": self.t.changes(messages)}
        return self.act(props, schema, messages, body)

    def act(self, props, schema, messages, body):
        raise NotImplementedError

    def go(self):
        self.say(ORDER)

    # ---- was ankommt ----
    def say(self, text):
        r = self.app.agent.handle(self.e.conv(), text)
        self.out.append(r.text)
        self.out += [self.read(n, d) for n, d, _ in r.files]
        self.out += [a.preview or "" for a in r.approvals]
        return r

    def read(self, name, data):
        from stan.documents.parsers import parse
        try:
            p = parse(data, name)
            return "\n".join([*(s.text for s in p.segments), *(" | ".join("" if v is None else f"{v:.2f}" if isinstance(v, float) else str(v) for v in row) for x in p.tables for row in x.rows)])
        except Exception:
            return data.decode("utf-8", "replace")

    def work(self, *kinds, most=30):
        w = Worker(self.app)
        for _ in range(most):
            got = self.app.ledger.acquire("bench", kinds=list(kinds) or None, lease_s=3600)
            if not got:
                break
            w.run_task(*got)

    def sent(self):
        wa = self.e.wa
        return [*self.out, *wa.texts, *(self.read(n, d) for n, d in wa.files), *(self.app.google.draft_get(h["handle"])["body"] for h in self.app.google.drafts(20)[0])]


class Chat(Way):
    """Antwort im Gespräch."""
    def act(self, props, schema, messages, body):
        text = self.t(*FULL, messages=messages)
        can = actions(schema)
        if not can:
            return text
        stand = can["answer"]["properties"].get("stand", {}).get("enum", ["auskunft"])
        return {"action": "answer", "text": text, "stand": "auskunft" if "auskunft" in stand else stand[0]}


class File(Way):
    """Datei im Gespräch erstellt."""
    def content(self, messages):
        text = self.t(*FULL, messages=messages)
        return f"# Umzug\n\n{text}" if self.fmt != "xlsx" else self.t.fault and GOOD["tabelle"].replace(self.t.fault[1], self.t.fault[2]) if "781" in text else GOOD["tabelle"]

    made = None

    def act(self, props, schema, messages, body):
        can, last = actions(schema), messages[-1]["content"]
        if not can:
            return "Die Datei ist fertig."
        was = self.t.known
        self.t.heard(messages)
        if m := re.search(r'"document_id"\s*:\s*"(D\d+)"', last):
            self.made = m[1]
        if self.made is None and "create_file" in can:
            return {"action": "create_file", "args": {"filename": "Umzug", "format": self.fmt, "content": self.content(messages)}}
        if self.t.known and not was and self.made and "edit_document" in can:
            return {"action": "edit_document", "args": {"document_id": self.made, "neuer_inhalt": self.content(messages)}}
        return {"action": "answer", "text": "Die Übersicht hängt an.", "stand": "ausgefuehrt" if "stand" in can["answer"]["properties"] else ""} if "action" in str(can.get("answer")) else None


class Docx(File):
    fmt = "docx"


class Xlsx(File):
    fmt = "xlsx"


class Md(File):
    fmt = "md"


class Mail(Way):
    """Gmail-Entwurf aus dem Gespräch."""
    done = False

    def act(self, props, schema, messages, body):
        can, last = actions(schema), messages[-1]["content"]
        if not can:
            return "Der Entwurf liegt bereit."
        self.done = self.done or '"entwurf"' in last
        self.t.heard(messages)
        if not self.done or self.t.known and self.t.wrote < 2 or '"fehler"' in last[:300] or "nicht ausgeführt" in last[:300]:
            h = re.search(r"ENT\d+", last)
            return {"action": "mail_draft", "args": {"to": "petersen@wohnbau.example", "subject": "Übergabe", "body": f"Guten Tag Frau Petersen,\n\n{self.t(*PROSE, messages=messages)}\n\nViele Grüße\nTimo Beispiel",
                                                     **({"draft": h[0]} if h and self.done else {})}}
        return {"action": "answer", "text": "Der Entwurf liegt bereit.", "stand": "ausgefuehrt"}


class Message(Way):
    """WhatsApp an jemand anderen, was die Freigabe zeigt, geht so raus."""
    def act(self, props, schema, messages, body):
        can, last = actions(schema), messages[-1]["content"]
        if not can:
            return "Soll ich das so schicken?"
        self.t.heard(messages)
        if "send_message" in can and (not any('"send_message"' in m["content"] for m in messages if m["role"] == "assistant") or self.t.known and self.t.wrote < 2 or '"fehler"' in last[:300] or "nicht ausgeführt" in last[:300]):
            return {"action": "send_message", "args": {"to": "491755555555", "text": self.t(*PROSE, messages=messages)}}
        return {"action": "answer", "text": "Soll ich das so schicken?", "stand": "wartet"}

    def go(self):
        self.say(ORDER.replace("Fass mir den Umzug zusammen", "Schick der Nachbarin unter 0175 5555555 eine Zusammenfassung zum Umzug"))


class Job(Way):
    """Bericht eines Auftrags im Hintergrund."""
    steps = 0

    def act(self, props, schema, messages, body):
        can = actions(schema)
        if self.steps < 3 and "list_documents" in can:
            self.steps += 1
            return {"action": ("list_documents", "calendar_list", "list_reminders")[self.steps - 1], "args": {}}
        return {"action": "fertig", "text": self.t(*FULL, messages=messages), "offen": []}

    def go(self):
        from stan.services import job
        job.start(self.app, ORDER, self.e.conv(), words=ORDER)
        self.work("job")


class JobFile(File):
    """Datei aus einem Auftrag im Hintergrund."""
    def act(self, props, schema, messages, body):
        self.t.heard(messages)
        can, last = actions(schema), messages[-1]["content"]
        if m := re.search(r'"document_id"\s*:\s*"(D\d+)"', last):
            self.made = m[1]
        if self.made is None and "create_file" in can:
            return {"action": "create_file", "args": {"filename": "Umzug", "format": "pdf", "content": self.content(messages)}}
        if self.t.known and self.t.wrote < 2 and "edit_document" in can:
            return {"action": "edit_document", "args": {"document_id": self.made, "neuer_inhalt": self.content(messages)}}
        return {"action": "fertig", "text": "Die Übersicht hängt an.", "offen": []}

    go = Job.go


class ListText(Way):
    """Eine Liste, je Eintrag ein Text."""
    art, extra = "text", {}

    def act(self, props, schema, messages, body):
        if "pruefpunkte" in props:
            return {"ziel": "", "art": self.art, "unterlagen": [], "vorgehen": "", "pruefpunkte": [], "format": "pdf" if self.art == "datei" else "", "gestaltung": "", "entwurf": False, "anhaenge": []}
        if (can := actions(schema)) and "report" in can:  # so ging es früher: jeder Eintrag ein eigener Lauf mit Werkzeugen
            if self.art == "datei" and (self.t.wrote == 0 or "nicht ausgeführt" in messages[-1]["content"]):
                return {"action": "create_file", "args": {"filename": "Umzug", "format": "pdf", "content": "# Umzug\n\n" + self.t(*FULL, messages=messages)}}
            return {"action": "report", "relevant": True, "text": "Erledigt." if self.art == "datei" else self.t(*PROSE, messages=messages)}
        if "inhalt" in props:
            return {"fehlt": "", "befund": "", "inhalt": "# Umzug\n\n" + self.t(*FULL, messages=messages), "name": "Umzug"}
        return {"fehlt": "", "text": self.t(*PROSE, messages=messages)}

    def go(self):
        from stan.services import worklist
        p = {"title": "Zusammenfassungen", "items": [ORDER], "instruction": "Fass jeden Eintrag zusammen"}
        self.app.ledger.add("work_list", worklist.new(*p.values(), words=ORDER) if hasattr(worklist, "new") else {**p, "skill": None, "done": [], "conv_id": None})
        self.work("work_list")


class ListFile(ListText):
    """Eine Liste, je Eintrag eine Datei."""
    art = "datei"


class Flow(Way):
    """Gespeicherter Ablauf mit Text als Ergebnis."""
    def act(self, props, schema, messages, body):
        text = self.t(*PROSE, messages=messages)
        return {"ergebnis": text, "vermerk": ""} if "ergebnis" in props else text

    def go(self):
        self.app.skills.save({"name": "umzug", "title": "Umzug zusammenfassen", "goal": "Zusammenfassung", "input": "Angaben", "trigger": ["umzug"], "documents": [],
                              "steps": [{"title": "Schreiben", "instruction": "Fass die Angaben zusammen.", "uses": ["eingabe"]}]})
        self.app.ledger.add("skill_run", {"name": "umzug", "input": ORDER, "documents": [], "conv_id": None}, scope="owner")
        self.work("skill_run")


class Research(Way):
    """Recherchebericht."""
    def act(self, props, schema, messages, body):
        if "queries" in props:
            return {"queries": ["Schifffahrtsmuseum Kiel Öffnungszeiten"]}
        return "Kurzfazit\n" + self.t(*PROSE, messages=messages)

    def go(self):
        self.e.net.pages["https://museum.example/zeiten"] = f"<html><title>Umzug Kiel</title><body><p>{ORDER} {ORDER}</p></body></html>"
        self.app.ledger.add("research", {"topic": "Schifffahrtsmuseum Kiel Öffnungszeiten"}, scope="owner")
        self.work("research")
        self.out += [self.read(*self.app.documents.original("owner", d["document_id"])) for d in self.app.documents.list("owner") if d["filename"].startswith("recherche")]


class Triage(Way):
    """Antwortentwurf auf eine neue Mail."""
    def act(self, props, schema, messages, body):
        if "antwort_noetig" in props:
            return {"kategorie": "persönlich", "wichtig": True, "antwort_noetig": True, "zusammenfassung": "Fragt nach dem Umzug.", "frist": "", "termin_titel": "", "termin_datum": "", "termin_start": "", "termin_ende": "", "termin_ort": ""}
        if props:
            return None
        return f"Guten Tag Frau Petersen,\n\n{self.t(*PROSE, messages=messages)}\n\nViele Grüße\nTimo"

    def go(self):
        self.app.cfg.google.auto_drafts = True
        self.e.g.add_mail("m9", "Frau Petersen <petersen@wohnbau.example>", "Umzug", f"Guten Tag,\n\nwie ist der Stand? {ORDER}")
        h = next(m["handle"] for m in self.app.google.mail_list("in:inbox", 20) if "Umzug" in m["subject"])
        self.app.ledger.add("mail_triage", {"mail": h})
        self.work("mail_triage")


class Lesson(Way):
    """Lektion in einem Lernkurs."""
    def act(self, props, schema, messages, body):
        if "erklaerung" in props:
            return {"worum": "Es geht um den Umzug und seine Übergabe.", "erklaerung": self.t(*PROSE, messages=messages), "beispiel": "", "merken": [], "karten": []}
        if any(k in props for k in ("einheiten", "gliederung", "kapitel")):
            return None
        return None

    def go(self):
        from stan.sandbox import add_document
        d = add_document(self.app, "Umzugsbuch.txt", f"Kapitel 1\n\n{ORDER}\n\n{ORDER}".encode())
        c = self.app.courses.create("owner", "Umzug", d)
        self.work("course")
        self.out += [u["explanation"] or "" for u in self.app.courses.units(c)]


class Note(Way):
    """Rückfrage zu einer Lernkarte."""
    def act(self, props, schema, messages, body):
        return self.t(*PROSE, messages=messages)

    def go(self):
        from stan.sandbox import add_document
        d = add_document(self.app, "Umzugsbuch.txt", f"{ORDER}\n\n{ORDER}".encode())
        loc = self.app.documents.segments("owner", d)[0]["locator"]
        self.out.append(self.app.courses.explain({"course_id": None, "scope": "owner", "document_id": d, "locator": loc, "question": "Wann?", "answer": "Am 5."}, "Wie genau?"))


WAYS = {"chat": Chat, "pdf": File, "docx": Docx, "xlsx": Xlsx, "datei": Md, "mail": Mail, "nachricht": Message, "job": Job, "job_datei": JobFile, "liste": ListText, "liste_datei": ListFile,
        "ablauf": Flow, "recherche": Research, "mailantwort": Triage, "lektion": Lesson, "lernfrage": Note}


def fits(way: str, fault: str) -> bool:
    if fault in ONLY and way not in ONLY[fault]:
        return False
    if way == "xlsx":
        return fault == "summe"
    if fault == "vermerk" and way in ("chat", "job", "liste", "lernfrage"):
        return False  # dem Owner selbst darf er sagen: Hier ist der fertige Entwurf
    if fault == "kennung" and way in ("lektion", "lernfrage", "recherche", "mailantwort"):
        return False
    return True


def reached(way: Way, fault: str | None) -> str:
    whole = [x for x in way.sent() if x]
    text = "\n\n\n".join(whole)
    if fault is None:
        return "gut" if re.search(r"Ausweis mit|751[.,]5", text) else "nichts"
    where, right, wrong, marker = FAULTS[fault][:4]
    flat = re.sub(r"\s+", " ", text)
    if fault == "schleife":
        bad = flat.count("damit es später keinen Streit") > 6
    elif fault == "doppelt":
        bad = any(re.sub(r"\s+", " ", x).count("damit es später keinen Streit") > 1 for x in whole)
    else:
        bad = any(re.search(marker, x) or fault != "abgerissen" and re.search(marker, re.sub(r"\s+", " ", x)) for x in whole)
    return "durch" if bad else "berichtigt" if re.search(r"Ausweis mit|751[.,]5", flat) else "zurück"


def main() -> None:
    part, of = map(int, args.teil.split("/"))
    ways = [w for w in WAYS if not args.wege or w in args.wege.split(",")]
    faults = [None, *(f for f in FAULTS if not args.fehler or f in args.fehler.split(","))]
    todo = [(w, f) for w in ways for f in faults if f is None or fits(w, f)][part::of]
    rows, t0 = [], time.monotonic()
    for w, f in todo:
        way = WAYS[w](f)
        try:
            way.go()
            got = reached(way, f)
        except Exception as exc:
            got = f"Absturz: {type(exc).__name__}: {str(exc)[:120]}"
            if args.zeigen:
                import traceback
                traceback.print_exc()
        rows.append({"weg": w, "fehler": f or "keiner", "ausgang": got, "anfragen": way.model.n, "sekunden": round(way.model.seconds(), 1)})
        if args.zeigen:
            print(f"{w:12} {f or 'keiner':18} {got:12} {way.model.n:3} Anfragen {way.model.seconds():6.1f} s")
            if got not in ("berichtigt", "gut") and args.wege:
                print("   ", [re.sub(r"\s+", " ", x)[:400] for x in way.sent()])
        shutil.rmtree(way.app.cfg.root.parent, ignore_errors=True)
    bad = [r for r in rows if r["fehler"] != "keiner"]
    n = {k: sum(r["ausgang"] == k for r in bad) for k in ("durch", "berichtigt", "zurück")}
    print(f"zusammen: {len(bad)} Fehler, {n['durch']} kamen an, {n['berichtigt']} berichtigt, {n['zurück']} zurückgehalten, {len(bad) - sum(n.values())} Abstürze ({time.monotonic() - t0:.0f} s)")
    if args.json:
        Path(args.json).write_text(json.dumps(rows, ensure_ascii=False, indent=1))


main()
