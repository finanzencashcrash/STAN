"""Lebensfinanzplanung im Gespräch: Datenaufnahme, Ergebnis, Folgefragen – getrennt je Person.

Datenschutz: Pläne liegen nur im FinanceStore (eigene Datei). Diese Gespräche landen NICHT im Chatverlauf,
nicht im Gedächtnis und nicht in der Suche. Jede Person (Scope) sieht nur ihren eigenen Plan.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..util import BERLIN, utcnow
from . import engine as E
from . import intake as I
from . import parse
from .fmt import eur, eur_m, pct
from .report import DISCLAIMER, chart_png, report_pdf, result_text, summary
from .store import MAIN, FinanceStore

log = logging.getLogger("stan.finance")

CMD = re.compile(r"^[/!](plan|finanzplan|lebensplan)\b\s*(.*)$", re.I | re.S)
APPROVAL = re.compile(r"^(ok|ja|freigeben|nein|ablehnen)\s+[A-Z2-9]{5}\s*$", re.I)
TRIGGER = re.compile(
    r"\b(lebens(finanz)?plan\w*|finanzplan\w*|lebensfinanz\w*|lebenserwartungsbild\w*|vermögensplan\w*|"
    r"altersvorsorge|rentenlücke|ruhestandsplan\w*|finanzielle zukunft|"
    r"(reicht|langt)\b.{0,20}\b(mein|das|unser)\b.{0,10}\bgeld|"
    r"wie viel\b.{0,25}\b(vermögen|geld|rente)\b.{0,30}\b(rente|ruhestand|alter|später)|"
    r"wann\b.{0,25}\b(in rente|in den ruhestand|aufhören zu arbeiten|nicht mehr arbeiten)|"
    r"(früh\w*|vorzeitig)\b.{0,20}\b(in rente|in den ruhestand)|"
    r"(kaufen|kauf)\b.{0,15}\b(oder|vs\.?|gegen)\b.{0,15}\bmiet\w*|miet\w*\b.{0,15}\b(oder|vs\.?|gegen)\b.{0,15}\bkauf\w*|"
    r"lohnt sich\b.{0,30}\b(wohnung|immobilie|haus|eigentumswohnung|hauskauf|wohnungskauf)|"
    r"(rechne|berechne|plan)\w*\b.{0,25}\b(meine?n? )?(finanzen|rente|altersvorsorge|vermögen|ruhestand))", re.I)
# in kurzen Nachrichten an beliebiger Stelle („Junge stop“, „… abbrechen“)
EXIT = re.compile(r"^(?=.{0,80}$).*?\b(abbrechen|abbruch|stopp?|aufhören|beenden|cancel|vergiss es)\b", re.I)
PAUSE = re.compile(r"^\s*(pause|später|spaeter|unterbrech\w*|mach (ich )?später weiter)\b", re.I)
BACK = re.compile(r"^\s*(zurück|zurueck|eine frage zurück|vorherige frage|korrigier\w*)\b", re.I)
RESUME = re.compile(r"^\s*(weiter|weitermachen|fortsetzen|mach weiter|plan weiter|weiter mit (dem )?plan)\W*$", re.I)
CLOSE = re.compile(r"^\s*(danke|dankeschön|vielen dank|passt|fertig|alles klar|super|top|gut so|reicht)\W*$", re.I)
QA_MINUTES = 45
FIN_CLASSES = {"general", "calc", "planning", "table", "knowledge", "chat"}
# Eindeutig anderes Anliegen mitten in der Datenaufnahme (dann pausieren statt „9“ als Netto zu lesen)
STRONG = {"reminder", "mail", "calendar", "weather", "news", "web", "research", "history", "skill", "quiz", "learning",
          "message", "documents", "trading", "identity", "memory"}
FIN_WORDS = re.compile(r"\b(rente|vermögen|sparen|spare|gehalt|netto|kredit|immobilie|wohnung|kauf|miete|depot|etf|"
                       r"börse|rendite|inflation|ausgaben|plan|pdf|bericht|grafik|ergebnis|genauer|übernehm|speicher|"
                       r"konto|tagesgeld|euro|€)\w*", re.I)
LABELS = {"kosten": "Ausgaben", "miete": "Miete", "bank": "Konto", "depot": "Depot", "anlage": "Anlage",
          "rente": "Rente", "rentenalter": "Rentenalter", "immo": "Immobilie", "o_kaufjahr": "Kaufjahr",
          "o_nutzung": "Nutzung", "o_miete": "Mieteinnahme", "o_ek": "Eigenkapital", "o_zins": "Kreditzins",
          "d_gehalt": "Gehaltssteigerung", "d_zusatz": "Nebeneinkünfte", "d_rendite": "Rendite",
          "d_inflation": "Inflation", "d_notgroschen": "Notgroschen", "karriere": "Einkommensentwicklung",
          "beruf": "Beruf", "wohnen": "Wohnen", "b_rate": "Kreditrate", "b_zins": "Kreditzins", "ruhestand": "Ruhestand",
          "studium_ende": "Berufseinstieg", "studium_netto": "Einstiegsgehalt", "arbeitsbeginn": "Arbeitsbeginn",
          "o_ort": "Kaufnebenkosten", "rentenalter": "Rentenalter"}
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
        if text.startswith(("/", "!")) or APPROVAL.match(text):
            return None
        fl = self.store.flow(scope)
        mode = fl["mode"] if fl else None
        if mode == "intake":
            return self._intake(conv, text, fl)
        if mode == "paused" and RESUME.match(text):
            fl["mode"] = "intake"
            self.store.set_flow(scope, "intake", fl["state"])
            return FinReply("Weiter geht's.\n\n" + self._ask(scope, fl["state"]))
        if mode == "qa" and self._fresh(fl):
            if CLOSE.match(text):
                self.store.clear_flow(scope)
                return FinReply("Gern. Dein Plan bleibt gespeichert, „/plan“ zeigt ihn jederzeit wieder.")
            if not self._other_topic(conv, text):
                return self.qa(conv, text)
        # lange Texte (Anzeigen, Mails) enthalten oft „Altersvorsorge“ – das ist kein Auftrag
        if len(text) <= 300 and TRIGGER.search(text):
            got = self.store.get(scope)
            if got and got[1].get("status") == "done":
                return self.qa(conv, text)
            if got and got[1].get("status") == "intake" and fl:
                self.store.set_flow(scope, "intake", fl["state"])
                return FinReply("Wir waren mitten in deinem Lebensplan. Ich mache bei der letzten Frage weiter.\n\n"
                                + self._ask(scope, fl["state"]))
            return self.start(conv)
        return None

    def _fresh(self, fl) -> bool:
        try:
            t = datetime.fromisoformat(fl["updated_at"])
        except Exception:
            return False
        return utcnow() - t < timedelta(minutes=QA_MINUTES)

    def _other_topic(self, conv, text: str) -> bool:
        if TRIGGER.search(text) or FIN_WORDS.search(text):
            return False
        from ..agent.router import route
        r = route(text, features=self.app.agent.features(conv))
        return r.task_class not in FIN_CLASSES or r.command is not None

    # ---------------- Befehle ----------------
    def command(self, conv, arg: str) -> FinReply:
        scope = conv.scope
        a = arg.lower()
        got = self.store.get(scope)
        if a in ("", "ergebnis", "zeigen", "anzeigen"):
            if got and got[1].get("status") == "done":
                self.store.set_flow(scope, "qa", {"qa": []})
                return FinReply(got[1].get("text") or result_text(got[1]["result"]))
            fl = self.store.flow(scope)
            if fl and fl["mode"] in ("intake", "paused"):
                self.store.set_flow(scope, "intake", fl["state"])
                return FinReply("Dein Plan ist noch nicht fertig. Weiter bei der letzten Frage:\n\n" + self._ask(scope, fl["state"]))
            return self.start(conv)
        if a in ("neu", "neustart", "von vorn", "von vorne"):
            if got and got[1].get("status") == "done":
                stamp = datetime.now(BERLIN).strftime("%d.%m.%Y %H:%M")
                self.store.save(scope, got[0], got[1], name=f"Vorheriger Plan {stamp}")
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
            return FinReply("Gespeicherte Pläne:\n" + "\n".join(f"• {n}" for n in names) if names else "Noch kein Plan gespeichert.")
        return FinReply("Befehle: /plan (Ergebnis), /plan neu, /plan pdf, /plan grafik, /plan genauer, /plan varianten, "
                        "/plan löschen. Fragen kannst du auch einfach so stellen.")

    # ---------------- Datenaufnahme ----------------
    def start(self, conv) -> FinReply:
        scope = conv.scope
        plan = new_plan()
        self.store.save(scope, plan, {"status": "intake", "defaults": []})
        st = {"current": I.QUICK[0], "queue": I.QUICK[1:], "ctx": {}, "hist": [], "defaults": [], "phase": "quick"}
        plan["profil"] = {}
        self.store.set_flow(scope, "intake", st)
        intro = ("Gern. Ich rechne dein Finanzleben Jahr für Jahr bis 100 durch: Arbeit, Ausgaben, Erspartes, Rente und, "
                 "wenn du willst, Immobilien. Dafür stelle ich dir kurze Fragen, eine nach der anderen. Grob schätzen reicht. "
                 "Zinsen, Inflation, Steuern und Rentenwerte setze ich selbst nach aktuellem Stand. "
                 "„weiß nicht“, „zurück“ und „pause“ gehen jederzeit.\n"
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
        if EXIT.search(text):
            self.store.clear_flow(scope)
            if meta.get("status") != "done":
                self.store.delete(scope, MAIN)
            return FinReply("Abgebrochen. Deine Angaben aus dieser Runde habe ich verworfen.")
        if PAUSE.match(text):
            self.store.set_flow(scope, "paused", st)
            return FinReply("Pausiert. Mit „weiter“ oder „/plan“ geht es bei dieser Frage weiter.")
        if BACK.match(text):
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
            yn = parse.yesno(text)
            pending = st.pop("confirm")
            if yn is True:
                value = pending["value"]
            elif yn is False:
                self.store.set_flow(scope, "intake", st)
                return FinReply("Dann bitte die richtige Zahl.\n\n" + self._ask(scope, st, plan))
            else:
                return self._answer(conv, plan, meta, st, qid, q, text)
        elif parse.dont_know(text):
            if qid in I.NEEDED:
                return FinReply("Ohne diese Angabe kann ich nicht sinnvoll rechnen. Eine grobe Schätzung reicht völlig.\n\n"
                                + self._ask(scope, st, plan))
            value = q.default(plan, st["ctx"])
            note = q.default_text(plan, st["ctx"], value)
            if note and qid not in NO_DEFAULT_NOTE:
                st["defaults"].append(f"{LABELS.get(qid, qid)}: {note}")
        else:
            return self._answer(conv, plan, meta, st, qid, q, text)
        return self._commit(scope, plan, meta, st, qid, value, note)

    def _strong_other(self, conv, text: str) -> bool:
        if len(text.split()) < 3 or FIN_WORDS.search(text):
            return False
        from ..agent.router import route
        r = route(text, features=self.app.agent.features(conv))
        return r.task_class in STRONG

    def _answer(self, conv, plan, meta, st, qid, q, text) -> FinReply:
        scope = conv.scope
        if self._strong_other(conv, text) or len(text) > 250:
            self.store.set_flow(scope, "paused", st)
            return FinReply(None, suffix="\n\n(Dein Lebensplan ist pausiert. „weiter“ macht bei der letzten Frage weiter.)")
        ans = q.parse(text, plan, st["ctx"])
        if ans.error:
            if not parse.numbers(text) and self._other_topic(conv, text):
                self.store.set_flow(scope, "paused", st)
                return FinReply(None, suffix="\n\n(Dein Lebensplan ist pausiert. „weiter“ macht bei der letzten Frage weiter.)")
            self.store.set_flow(scope, "intake", st)
            return FinReply(ans.error + "\n\n" + self._ask(scope, st, plan))
        warn = I.plausibility(qid, plan, ans.value)
        if warn:
            st["confirm"] = {"value": ans.value, "text": warn}
            self.store.set_flow(scope, "intake", st)
            return FinReply(warn + " (ja/nein)")
        return self._commit(scope, plan, meta, st, qid, ans.value, "")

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
        o1 = plan["objekte"][0]
        if o1["aktiv"]:
            last = plan["startjahr"] + E.n_years(plan) - 1
            for sz in plan["szenarien"]:
                if sz["name"] == "Kauf spät":
                    sz["kaufjahr"] = min(o1["kaufjahr"] + 10, last)
                if sz["name"] == "Kauf früh":
                    sz["kaufjahr"] = plan["startjahr"]
        if st.get("phase") == "quick":
            I.set_public(plan)
        I.derive(plan)
        defaults = list(dict.fromkeys((meta.get("defaults") or []) + st["defaults"]))
        s = summary(plan, defaults)
        text = result_text(s, plan.get("name", MAIN))
        meta = {"status": "done", "defaults": defaults, "result": s, "text": text}
        self.store.save(scope, plan, meta)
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
        low = text.lower()
        out: FinReply | None = None
        if re.search(r"\b(pdf|bericht|report|ausdruck\w*)\b", low):
            out = self._pdf(scope)
        elif re.search(r"\b(grafik|diagramm|chart|schaubild)\b", low):
            out = self._png(scope)
        elif re.search(r"^\s*(genauer|details?|vertief\w*|mehr (fragen|details))\b", low):
            return self._deep(conv)
        elif re.search(r"\b(übernehm\w*|speicher\w*|so machen wir'?s|nimm das)\b", low) and st.get("variant"):
            out = self._adopt(scope, plan, meta, st)
        elif re.search(r"\b(ergebnis|zusammenfassung|übersicht)\b|zeig (mir )?(nochmal )?(mein(en)? )?(plan|ergebnis)", low):
            out = FinReply(meta.get("text") or result_text(meta["result"]))
        else:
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
        new = var["plan"]
        I.derive(new)
        s = summary(new, meta.get("defaults"))
        text = result_text(s, new.get("name", MAIN))
        self.store.save(scope, new, {"status": "done", "defaults": meta.get("defaults", []), "result": s, "text": text})
        return FinReply(f"Übernommen: {var['label']}. Der alte Stand ist als Variante gesichert.\n\n" + text,
                        [("lebensplan.png", chart_png(s), "image/png")])

    def recompute(self, scope, plan, meta) -> dict:
        I.derive(plan)
        s = summary(plan, meta.get("defaults"))
        text = result_text(s, plan.get("name", MAIN))
        self.store.save(scope, plan, {**meta, "status": "done", "result": s, "text": text})
        return s


def compare_text(label: str, base: dict, var: dict) -> str:
    """Vergleich zweier Ergebnisse in Alltagssprache."""
    def fin(s):
        return f"reicht bis {s['endalter']}" if s["finanziert"] else f"Lücke ab {s['lueckeAlter']}"
    lines = [f"{label}:",
             f"• Vermögen bei Rentenbeginn ({var['rentenalter']}): {eur(var['vermoegenBeiRente'])} "
             f"(bisher {eur(base['vermoegenBeiRente'])} mit {base['rentenalter']})",
             f"• Rente: etwa {eur_m(var['renteMonat'])} im Monat (bisher {eur_m(base['renteMonat'])})",
             f"• Geld {fin(var)} (bisher: {fin(base)})",
             f"• Am Ende: {eur(var['endvermoegen'])} (bisher {eur(base['endvermoegen'])})"]
    if var["sparMonatStart"] != base["sparMonatStart"]:
        lines.append(f"• Sparrate heute: {eur_m(var['sparMonatStart'])} im Monat (bisher {eur_m(base['sparMonatStart'])})")
    lines.append("„übernehmen“ macht das zu deinem Plan.")
    return "\n".join(lines)


def pct_s(x):
    return pct(x, 1)
