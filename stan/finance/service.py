"""Lebensfinanzplanung im Gespräch: Datenaufnahme, Ergebnis, Folgefragen – getrennt je Person.

Datenschutz: Pläne liegen nur im FinanceStore (eigene Datei). Diese Gespräche landen NICHT im Chatverlauf,
nicht im Gedächtnis und nicht in der Suche. Jede Person (Scope) sieht nur ihren eigenen Plan.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

from ..util import BERLIN
from . import engine as E
from . import intake as I
from . import parse
from .fmt import eur, eur_m, pct
from .report import DISCLAIMER, chart_png, report_pdf, result_text, summary
from .store import MAIN, FinanceStore

log = logging.getLogger("stan.finance")

CMD = re.compile(r"^[/!](plan|finanzplan|lebensplan)\b\s*(.*)$", re.I | re.S)
# Bedeutungen einer Nachricht, während eine Frage des Plans offen ist (das Modell wählt aus, stan/agent/intent.py)
MEANINGS = {"weiss_nicht": "weiß es nicht, will schätzen lassen, überspringen oder den Standardwert",
            "zurueck": "will die vorige Antwort ändern oder eine Frage zurück",
            "pause": "will später weitermachen",
            "abbrechen": "will den Fragebogen ganz beenden",
            "anderes": "will etwas anderes von STAN, stellt eine Gegenfrage oder schickt einen fremden Text"}
BUTTONS = {"weiß nicht": "weiss_nicht", "zurück": "zurueck", "pause": "pause", "abbrechen": "abbrechen"}  # so angesagt
BEFORE = "Plan vor dem Neustart"  # nur solange die neuen Fragen laufen
PAUSED = "\n\n(Dein Lebensplan ist pausiert. „weiter mit dem Plan“ oder /plan macht bei der letzten Frage weiter.)"
LABELS = {"kosten": "Ausgaben", "miete": "Miete", "bank": "Konto", "depot": "Depot", "anlage": "Anlage",
          "rente": "Rente", "rentenalter": "Rentenalter", "immo": "Immobilie", "o_kaufjahr": "Kaufjahr",
          "o_nutzung": "Nutzung", "o_miete": "Mieteinnahme", "o_ek": "Eigenkapital", "o_zins": "Kreditzins",
          "d_gehalt": "Gehaltssteigerung", "d_zusatz": "Nebeneinkünfte", "d_rendite": "Rendite",
          "d_inflation": "Inflation", "d_notgroschen": "Notgroschen", "karriere": "Einkommensentwicklung",
          "beruf": "Beruf", "wohnen": "Wohnen", "b_rate": "Kreditrate", "b_zins": "Kreditzins", "ruhestand": "Ruhestand",
          "studium_ende": "Berufseinstieg", "studium_netto": "Einstiegsgehalt", "arbeitsbeginn": "Arbeitsbeginn",
          "o_ort": "Kaufnebenkosten", "studium_kosten": "Ausgaben nach dem Studium"}
NO_DEFAULT_NOTE = {"renteninfo"}  # wird im Ergebnis eigens erklärt


@dataclass
class FinReply:
    text: str | None
    files: list[tuple[str, bytes, str]] = field(default_factory=list)
    suffix: str = ""          # Hinweis an eine normale STAN-Antwort (Plan pausiert)


def _now_year() -> int:
    return datetime.now(BERLIN).year


def new_plan() -> dict:
    p = E.default_plan()
    p["startjahr"] = _now_year()
    for o in p["objekte"]:
        o["aktiv"] = False
    p["name"] = MAIN
    return p


class FinanceService:
    def __init__(self, app):
        self.app = app
        self.store = FinanceStore(app.layout.root / "finance" / "plans.sqlite")

    def export(self, scope: str, files) -> list[str]:
        """Für Web/CLI (kein Dateiversand): Dateien lokal ablegen, nur für diesen Scope."""
        import os
        d = self.app.layout.root / "finance" / "exports" / scope
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        out = []
        for name, data, _ in files or []:
            p = d / name
            p.write_bytes(data)
            os.chmod(p, 0o600)
            out.append(str(p))
        return out

    # ---------------- Einstieg ----------------
    def handle(self, conv, text: str) -> FinReply | None:
        text = (text or "").strip()
        if not text:
            return None
        scope = conv.scope
        m = CMD.match(text)
        if m:
            return self.command(conv, m.group(2).strip())
        fl = self.store.flow(scope)
        if text.startswith(("/", "!")) or not fl or fl["mode"] != "intake":
            return None  # alles andere entscheidet das Modell im normalen Gespräch (Werkzeug „lebensplan“)
        return self._intake(conv, text, fl)

    def resume(self, conv) -> FinReply:
        """Pausierten Fragebogen fortsetzen, sonst Ergebnis zeigen oder neu beginnen."""
        fl = self.store.flow(conv.scope)
        if fl and fl["mode"] in ("intake", "paused") and self.store.get(conv.scope):
            self.store.set_flow(conv.scope, "intake", fl["state"])
            return FinReply("Weiter geht's.\n\n" + self._ask(conv.scope, fl["state"]))
        return self.command(conv, "")

    # ---------------- Befehle ----------------
    def command(self, conv, arg: str) -> FinReply:
        scope = conv.scope
        a = arg.lower()
        got = self._result(scope) or self.store.get(scope)
        if a in ("", "ergebnis", "zeigen", "anzeigen"):
            if got and got[1].get("status") == "done":
                self.store.set_flow(scope, "qa", {"qa": []})
                alt = (f"\n\nDieser Plan ist von {got[0]['startjahr']}. Sag mir, wie alt du bist und was heute auf Konto und Depot liegt, "
                       "dann rechne ich ab jetzt weiter.") if got[0]["startjahr"] < _now_year() else ""
                return FinReply(got[1]["text"] + alt)
            fl = self.store.flow(scope)
            if fl and fl["mode"] in ("intake", "paused"):
                self.store.set_flow(scope, "intake", fl["state"])
                return FinReply("Dein Plan ist noch nicht fertig. Weiter bei der letzten Frage:\n\n" + self._ask(scope, fl["state"]))
            return self.start(conv)
        if a in ("neu", "neustart", "von vorn", "von vorne"):
            if got and got[1].get("status") == "done":
                stamp = datetime.now(BERLIN).strftime("%d.%m.%Y %H:%M")
                self.store.save(scope, got[0], got[1], name=f"Vorheriger Plan {stamp}")
            else:
                self.store.delete(scope, BEFORE)
            return self.start(conv)
        if a in ("pdf", "bericht"):
            return self._pdf(scope)
        if a in ("grafik", "bild", "diagramm"):
            return self._png(scope)
        if a in ("genauer", "details", "vertiefen"):
            return self._deep(conv)
        if a.startswith("löschen") or a.startswith("loeschen"):
            if not re.search(r"\b(ja|sicher|bestätig\w*)\b", a):
                return FinReply("Das löscht deinen Lebensplan samt aller Varianten endgültig. Sicher? Dann „/plan löschen ja“.")
            n = self.store.delete(scope)
            return FinReply(f"Gelöscht ({n} Plan{'e' if n != 1 else ''}). Es ist nichts mehr davon gespeichert.")
        if a in ("varianten", "liste"):
            names = self.store.names(scope)
            return FinReply("Gespeicherte Pläne:\n" + "\n".join(f"• {n}" for n in names) + "\nEinen früheren Stand holst du zurück, indem du ihn nennst." if names else "Noch kein Plan gespeichert.")
        return FinReply("Befehle: /plan (Ergebnis), /plan neu, /plan pdf, /plan grafik, /plan genauer, /plan varianten, "
                        "/plan löschen. Fragen kannst du auch einfach so stellen.")

    # ---------------- Datenaufnahme ----------------
    def start(self, conv) -> FinReply:
        scope = conv.scope
        plan = new_plan()
        got = self.store.get(scope)
        if got and got[1].get("status") == "done":  # bis der neue fertig ist, bleibt der bisherige erhalten
            self.store.save(scope, *got, name=BEFORE)
        self.store.save(scope, plan, {"status": "intake", "defaults": []})
        st = {"current": I.QUICK[0], "queue": I.QUICK[1:], "ctx": {}, "hist": [], "defaults": [], "phase": "quick"}
        plan["profil"] = {}
        self.store.set_flow(scope, "intake", st)
        intro = ("Gern. Ich rechne dein Finanzleben Jahr für Jahr bis 100 durch: Arbeit, Ausgaben, Erspartes, Rente und, "
                 "wenn du willst, Immobilien. Dafür stelle ich dir kurze Fragen, eine nach der anderen. Grob schätzen reicht. "
                 "Zinsen, Inflation, Steuern und Rentenwerte setze ich selbst nach aktuellem Stand. "
                 "„weiß nicht“, „zurück“, „pause“ und „abbrechen“ gehen jederzeit.\n"
                 "Deine Angaben bleiben nur bei dir gespeichert. " + DISCLAIMER)
        return FinReply(intro + "\n\n" + self._ask(scope, st, plan))

    def _ask(self, scope, st, plan=None) -> str:
        plan = plan or self.store.get(scope)[0]
        n = len(st["hist"]) + 1
        total = n + len([x for x in st["queue"] if not x.startswith("__") and I.QUESTIONS[x].ask_if(plan, st["ctx"])])
        if st.get("confirm"):
            return st["confirm"]["text"] + " (ja/nein)"
        quick = st["phase"] == "quick"
        return I.question_text(st["current"], plan, st["ctx"], n if quick else None,
                               total if quick and n >= 3 else None)

    def _intake(self, conv, text: str, fl: dict) -> FinReply:
        scope = conv.scope
        st = fl["state"]
        got = self.store.get(scope)
        if not got:
            self.store.clear_flow(scope)
            return self.start(conv)
        plan, meta = got
        from ..agent.intent import meaning
        art, wert = meaning(self.app, self._ask(scope, st, plan), text, MEANINGS, BUTTONS)
        if art == "anderes":
            self.store.set_flow(scope, "paused", st)
            return FinReply(None, suffix=PAUSED)
        if art == "abbrechen":
            self.store.clear_flow(scope)
            alt = self.store.get(scope, BEFORE)
            if meta.get("status") != "done":
                self.store.delete(scope, MAIN)
                if alt:
                    self.store.save(scope, *alt)
                    self.store.delete(scope, BEFORE)
            return FinReply("Abgebrochen. Deine Angaben aus dieser Runde habe ich verworfen." + (" Dein bisheriger Plan gilt weiter." if alt else ""))
        if art == "pause":
            self.store.set_flow(scope, "paused", st)
            return FinReply("Pausiert. Mit „weiter mit dem Plan“ oder /plan geht es bei dieser Frage weiter.")
        if art == "zurueck":
            if not st["hist"]:
                return FinReply("Das ist schon die erste Frage.\n\n" + self._ask(scope, st, plan))
            prev = st["hist"].pop()
            plan, st["ctx"], st["queue"], st["current"] = prev["plan"], prev["ctx"], prev["queue"], prev["qid"]
            st["defaults"] = prev["defaults"]
            st.pop("confirm", None)
            self.store.save(scope, plan, meta)
            self.store.set_flow(scope, "intake", st)
            return FinReply("Okay, noch einmal:\n\n" + self._ask(scope, st, plan))

        qid = st["current"]
        q = I.QUESTIONS[qid]
        note = ""
        if st.get("confirm"):
            yn = parse.yesno(text) if parse.yesno(text) is not None else parse.yesno(wert)
            pending = st.pop("confirm")
            if yn is True:
                value = pending["value"]
            elif yn is False:
                self.store.set_flow(scope, "intake", st)
                return FinReply("Dann bitte die richtige Zahl.\n\n" + self._ask(scope, st, plan))
            else:
                return self._answer(conv, plan, meta, st, qid, q, text, wert)
        elif art == "weiss_nicht":
            if qid in I.NEEDED:
                return FinReply("Ohne diese Angabe kann ich nicht sinnvoll rechnen. Eine grobe Schätzung reicht völlig.\n\n"
                                + self._ask(scope, st, plan))
            value = q.default(plan, st["ctx"])
            note = q.default_text(plan, st["ctx"], value)
            if note and qid not in NO_DEFAULT_NOTE:
                st["defaults"].append(f"{LABELS.get(qid, qid)}: {note}")
        else:
            return self._answer(conv, plan, meta, st, qid, q, text, wert)
        return self._commit(scope, plan, meta, st, qid, value, note)

    def _answer(self, conv, plan, meta, st, qid, q, text, wert="") -> FinReply:
        scope = conv.scope
        # genau eine Zahl im Text: wörtlich nehmen; sonst („so zweieinhalb“, „2 bis 3, eher 3“) die Fassung des Modells zuerst
        tries = [text, wert] if len(parse.numbers(text)) == 1 else [wert, text]
        answers = [q.parse(t, plan, st["ctx"]) for t in tries if t]
        ans = next((a for a in answers if not a.error), answers[-1])
        if ans.error:
            self.store.set_flow(scope, "intake", st)
            return FinReply(ans.error + "\n\n" + self._ask(scope, st, plan))
        warn = ans.ask or I.plausibility(qid, plan, ans.value, st["ctx"])
        if warn:
            st["confirm"] = {"value": ans.value, "text": warn}
            self.store.set_flow(scope, "intake", st)
            return FinReply(warn + " (ja/nein)")
        return self._commit(scope, plan, meta, st, qid, ans.value, ans.note)

    def _commit(self, scope, plan, meta, st, qid, value, note) -> FinReply:
        st["hist"].append({"qid": qid, "plan": copy.deepcopy(plan), "ctx": copy.deepcopy(st["ctx"]),
                           "queue": list(st["queue"]), "defaults": list(st["defaults"])})
        st["hist"] = st["hist"][-30:]
        I.QUESTIONS[qid].apply(plan, value, st["ctx"])
        extra = I.next_ids(qid, value, plan, st["ctx"])
        queue = list(st["queue"])
        for d in [x for x in extra if x.startswith("__")]:
            if d == "__skip_o_miete" and "o_miete" in queue:
                queue.remove("o_miete")
            if d == "__swap_o_ek_o_rest" and "o_ek" in queue:
                queue[queue.index("o_ek")] = "o_rest"
        queue = [x for x in extra if not x.startswith("__")] + queue
        while queue and not I.QUESTIONS[queue[0]].ask_if(plan, st["ctx"]):
            queue.pop(0)
        self.store.save(scope, plan, meta)
        if not queue:
            return self._finish(scope, plan, meta, st, note)
        st["current"], st["queue"] = queue[0], queue[1:]
        self.store.set_flow(scope, "intake", st)
        return FinReply((note + "\n\n" if note else "") + self._ask(scope, st, plan))

    def _finish(self, scope, plan, meta, st, note="") -> FinReply:
        if st.get("phase") == "quick":
            I.set_public(plan)
        I.derive(plan)
        defaults = list(dict.fromkeys((meta.get("defaults") or []) + st["defaults"]))
        if I.prof(plan).get("anlage") == "konto" and plan["depot0"] > 0:
            defaults = list(dict.fromkeys([*defaults, "Depot: Neues Geld bleibt bei dir auf dem Konto, deshalb rechne ich auch dein bestehendes Depot vorsichtig mit Tagesgeldzins."]))
        s = summary(plan, defaults)
        text = result_text(s, plan.get("name", MAIN))
        meta = {"status": "done", "defaults": defaults, "result": s, "text": text}
        self.store.save(scope, plan, meta)
        self.store.delete(scope, BEFORE)
        self.store.set_flow(scope, "qa", {"qa": []})
        files = []
        try:
            files.append(("lebensplan.png", chart_png(s), "image/png"))
        except Exception as exc:  # Grafik ist Zugabe – Ergebnis kommt immer
            log.warning("Grafik fehlgeschlagen: %s", exc)
        return FinReply((note + "\n\n" if note else "") + text, files)

    def _deep(self, conv) -> FinReply:
        scope = conv.scope
        got = self.store.get(scope)
        if not got or got[1].get("status") != "done":
            return self.start(conv)
        st = {"current": I.DEEP[0], "queue": I.DEEP[1:], "ctx": {}, "hist": [], "defaults": [], "phase": "deep"}
        self.store.set_flow(scope, "intake", st)
        return FinReply("Gut, ein paar Details, die das Ergebnis genauer machen. „weiß nicht“ behält den bisherigen Wert.\n\n"
                        + self._ask(scope, st, got[0]))

    # ---------------- Ergebnis-Dateien ----------------
    def _result(self, scope):
        got = self.store.get(scope)
        if not got or got[1].get("status") != "done":
            return None
        if (got[1].get("result") or {}).get("form") != I.FORM:  # von einer früheren Version gerechnet: neu rechnen statt über fehlende Werte zu stolpern
            return got[0], self.recompute(scope, *got)
        return got

    def _pdf(self, scope) -> FinReply:
        got = self._result(scope)
        if not got:
            return FinReply("Es gibt noch keinen fertigen Plan. „/plan“ startet die Fragen.")
        return FinReply("Hier ist dein Bericht als PDF, eine Seite mit den wichtigsten Ergebnissen.",
                        [("lebensplan.pdf", report_pdf(got[1]["result"], got[0].get("name", MAIN)), "application/pdf")])

    def _png(self, scope) -> FinReply:
        got = self._result(scope)
        if not got:
            return FinReply("Es gibt noch keinen fertigen Plan. „/plan“ startet die Fragen.")
        return FinReply("Dein Vermögensverlauf als Grafik.", [("lebensplan.png", chart_png(got[1]["result"]), "image/png")])

    # ---------------- Folgefragen ----------------
    def qa(self, conv, text: str) -> FinReply:
        scope = conv.scope
        got = self._result(scope)
        if not got:
            return self.start(conv)
        plan, meta = got
        fl = self.store.flow(scope)
        st = fl["state"] if fl and fl["mode"] == "qa" else {"qa": []}
        from .advisor import Advisor
        out = Advisor(self, conv, plan, meta, st).answer(text)
        st.setdefault("qa", []).append({"q": text[:300], "a": (out.text or "")[:600]})
        st["qa"] = st["qa"][-6:]
        self.store.set_flow(scope, "qa", st)
        return out

    def _adopt(self, scope, plan, meta, st) -> FinReply:
        var = st.pop("variant")
        stamp = datetime.now(BERLIN).strftime("%d.%m.%Y %H:%M")
        self.store.save(scope, plan, meta, name=f"Vorheriger Plan {stamp}")
        meta = self.recompute(scope, var["plan"], meta)
        s, text = meta["result"], meta["text"]
        return FinReply(f"Übernommen: {var['label']}. Der alte Stand ist als Variante gesichert.\n\n" + text,
                        [("lebensplan.png", chart_png(s), "image/png")])

    def recompute(self, scope, plan, meta) -> dict:
        I.derive(plan)
        s = summary(plan, meta.get("defaults"))
        meta = {**meta, "status": "done", "result": s, "text": result_text(s, plan.get("name", MAIN))}
        self.store.save(scope, plan, meta)
        return meta


def compare_text(label: str, base: dict, var: dict) -> str:
    """Vergleich zweier Ergebnisse in Alltagssprache."""
    def fin(s):
        return f"reicht bis {s['endalter']}" if s["finanziert"] else f"Lücke ab {s['lueckeAlter']}"
    lines = [f"{label}:",
             f"• Vermögen bei Rentenbeginn ({var['rentenalter']}): {eur(var['vermoegenBeiRente'])} "
             f"(bisher {eur(base['vermoegenBeiRente'])} mit {base['rentenalter']})",
             f"• Rente: etwa {eur_m(var['renteMonat'])} im Monat ab {var['bezugsalter']} (bisher {eur_m(base['renteMonat'])} ab {base['bezugsalter']})",
             f"• Geld {fin(var)} (bisher: {fin(base)})",
             f"• Am Ende: {eur(var['endvermoegen'])} (bisher {eur(base['endvermoegen'])})"]
    if var["sparMonatStart"] != base["sparMonatStart"]:
        lines.append(f"• Sparrate heute: {eur_m(var['sparMonatStart'])} im Monat (bisher {eur_m(base['sparMonatStart'])})")
    lines.append("Sag Bescheid, wenn das dein Plan werden soll.")
    return "\n".join(lines)


def pct_s(x):
    return pct(x, 1)
