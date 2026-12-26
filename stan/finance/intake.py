"""Datenaufnahme im Gespräch: eine Frage pro Nachricht, alltagsnah, „weiß nicht“ ist erlaubt.

Gefragt wird nur, was die Person wissen kann (Alter, Netto, Ausgaben, Wohnen, Erspartes, Pläne). Öffentliche
Größen (Bauzinsen, Inflation, Renditen, Rentenwert, Steuern, Grunderwerbsteuer) setzt STAN selbst
(assumptions.py). Fachliche Stellgrößen werden über Alltagsfragen ermittelt, z. B. Gehaltssteigerung über
„Wie sieht deine berufliche Zukunft aus?“ mit Beispielbeträgen statt „wie viel Prozent“.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Callable

from . import assumptions as A
from . import parse
from .fmt import eur, pct


@dataclass
class Answer:
    value: object = None
    error: str | None = None
    ask: str | None = None    # verstanden, aber lieber kurz bestätigen lassen
    note: str = ""            # was verstanden wurde, steht über der nächsten Frage


@dataclass
class Q:
    id: str
    text: Callable[[dict, dict], str]
    why: str
    parse: Callable[[str, dict, dict], Answer]
    apply: Callable[[dict, object, dict], None]
    default: Callable[[dict, dict], object]
    default_text: Callable[[dict, dict, object], str]
    ask_if: Callable[[dict, dict], bool]
    hint: bool = True   # „Weißt du es nicht …“ anhängen


def prof(plan: dict) -> dict:
    return plan.setdefault("profil", {})


def _obj(plan: dict, ctx: dict) -> dict:
    return plan["objekte"][ctx.get("obj", 0)]


def einkommen(plan) -> float:
    """Was heute im Monat reinkommt: Netto oder, wenn schon im Ruhestand, die Rente."""
    pr = prof(plan)
    return (pr.get("rente_fix") if pr.get("art") == "rente" else pr.get("netto")) or (0 if pr.get("art") == "rente" else plan["netto"])


def art(plan) -> str:
    return prof(plan).get("art", "angestellt")


def _choice(options: list[tuple[str, str]], fallback=None):
    """options: (wert, regex). Nummern 1..n gehen immer."""
    def f(t, plan, ctx):
        m = re.match(r"^\s*(\d)\b", t)
        if m and 1 <= int(m.group(1)) <= len(options):
            return Answer(options[int(m.group(1)) - 1][0])
        for val, rx in options:
            if re.search(rx, t, re.I):
                return Answer(val)
        if fallback:
            return fallback(t, plan, ctx)
        return Answer(error="Antworte am einfachsten mit der Nummer, zum Beispiel „1“.")
    return f


# ---------------- Parser ----------------
def p_age(t, plan, ctx):
    v = parse.integer(t)
    if v is None:
        return Answer(error="Ich brauche dein Alter als Zahl, zum Beispiel „29“.")
    if not 14 <= v <= 95:
        return Answer(error="Das Alter sollte zwischen 14 und 95 liegen.")
    return Answer(v)


def p_money_month(t, plan, ctx):
    v = parse.money_month(t)
    if v is None:
        return Answer(error="Schreib mir bitte einen Betrag, zum Beispiel „2.800“ oder „2,8k“.")
    if v < 0 or v > 200000:
        return Answer(error="Der Betrag wirkt unplausibel. Bitte als Monatsbetrag in Euro.")
    return Answer(v)


def p_netto(t, plan, ctx):
    """Gefragt ist netto. Schreibt jemand „42k brutto“, wird umgerechnet und nachgefragt, statt brutto als netto zu nehmen."""
    a = p_money_month(t, plan, ctx)
    if a.error or not a.value or not re.search(r"brutto", t, re.I) or re.search(r"netto", t, re.I):
        return a
    from .rente import netto_aus_brutto, netto_rente
    n = netto_rente(a.value * 12, plan["startjahr"]) if art(plan) == "rente" else netto_aus_brutto(a.value * 12, art(plan) == "beamter")
    n = round(n / 12 / 10) * 10
    return Answer(n, ask=f"{eur(a.value)} brutto sind etwa {eur(n)} netto" + ("" if art(plan) == "rente" else " (Steuerklasse I)") + ". Soll ich damit rechnen?")


def p_konto(t, plan, ctx):
    v = parse.money(t)
    return Answer(v) if v is not None and -100000 <= v < 0 else p_money(t, plan, ctx)  # überzogen geht auch


def p_ereignis(t, plan, ctx):
    """„30.000 2030 Auto“, „mit 35 Weltreise für 15.000“, „+50.000 2040 Erbe“."""
    if parse.NO.match(t):
        return Answer(None)
    hilf = Answer(error="Bitte Betrag und Jahr, zum Beispiel „30.000 2030 Auto“, oder „nein“.")
    kommend = [int(x) for x in re.findall(r"(?<![\d.,])2[01]\d\d(?![.,]?\d)", t) if plan["startjahr"] <= int(x) < plan["startjahr"] + 90]  # „2000 2030 Urlaub“: 2000 ist der Betrag
    jahr = kommend[-1] if kommend else parse.year(t, plan["startjahr"], plan["startalter"])
    if not jahr:
        return hilf
    rest = re.sub(r"\b(in|mit)\s+\d{1,2}(\s+jahr\w*)?\b(?!\s*(k|tsd|tausend|mio|€|euro))", " ", t, flags=re.I)
    rest = re.sub(rf"(?<![\d.,])((im\s+)?jahr\s+)?{jahr}(?![\d.,]*\d)", " ", rest, count=1, flags=re.I)
    ns = parse.numbers(rest)
    if not ns or not max(ns):
        return hilf
    plus = bool(re.search(r"\+\s*\d", t))
    text = " ".join(w for w in re.findall(r"[A-Za-zÄÖÜäöüß-]{3,}", rest) if w.lower() not in ("euro", "eur", "tsd", "tausend", "mio", "für", "fuer", "jahr", "jahren", "eine", "einen", "ein", "das", "die", "der"))
    v = {"betrag": -max(ns) if plus else max(ns), "jahr": max(jahr, plan["startjahr"]), "label": (text or ("Einnahme" if plus else "Ausgabe"))[:60]}
    return Answer(v, note=f"Notiert: {'Einnahme' if plus else 'Ausgabe'} {eur(abs(v['betrag']))} im Jahr {v['jahr']}" + (f" ({text})." if text else "."))


def p_money(t, plan, ctx):
    v = parse.money(t)
    if v is None:
        return Answer(error="Schreib mir bitte einen Betrag, zum Beispiel „12.000“ oder „12k“, oder „0“.")
    if v < 0 or v > 1e9:
        return Answer(error="Der Betrag wirkt unplausibel.")
    return Answer(v)


def p_yesno(t, plan, ctx):
    v = parse.yesno(t)
    return Answer(error="Bitte mit „ja“ oder „nein“ antworten.") if v is None else Answer(v)


def p_year(t, plan, ctx):
    v = parse.year(t, plan["startjahr"], plan["startalter"])
    if v is None:
        return Answer(error="Bitte ein Jahr, zum Beispiel „2030“ oder „in 3 Jahren“.")
    return Answer(max(v, plan["startjahr"]))


def p_pct(lo, hi):
    def f(t, plan, ctx):
        v = parse.percent(t)
        if v is None:
            return Answer(error="Bitte als Prozent, zum Beispiel „2,5 %“.")
        if not lo <= v <= hi:
            return Answer(error=f"Bitte zwischen {pct(lo, 1)} und {pct(hi, 1)}.")
        return Answer(v)
    return f


def p_age_range(lo, hi, msg):
    def f(t, plan, ctx):
        v = parse.integer(t)
        if v is None:
            return Answer(error=msg)
        if not lo <= v <= hi:
            return Answer(error=f"Bitte ein Alter zwischen {lo} und {hi}.")
        return Answer(v)
    return f


# ---------------- Karriere: Beispielbeträge statt Prozent ----------------
KARRIERE = [("flach", 0.0, "eher gleichbleibend: Gehalt steigt etwa mit den Preisen"),
            ("normal", 0.01, "normale Entwicklung: ab und zu eine Gehaltserhöhung"),
            ("steil", 0.025, "es geht noch deutlich nach oben: Beförderung, Berufseinstieg, Weiterbildung")]


def _basis(plan) -> float:
    pr = prof(plan)
    return pr.get("studium_netto") or pr.get("netto") or plan["netto"]


def t_karriere(plan, ctx):
    b = _basis(plan)
    lines = [f"{i + 1}) {lab} – in 10 Jahren etwa {eur(round(b * (1 + r) ** 10 / 50) * 50)} netto"
             for i, (_, r, lab) in enumerate(KARRIERE)]
    return ("Wie sieht deine berufliche Zukunft aus?\n" + "\n".join(lines)
            + "\nOder schreib direkt, was du in 10 Jahren ungefähr netto verdienen willst (in heutigem Geld).")


def p_karriere(t, plan, ctx):
    m = re.match(r"^\s*([123])\s*\)?\s*$", t)
    if m:
        return Answer(KARRIERE[int(m.group(1)) - 1][1])
    for k, r, _ in KARRIERE:
        if re.search({"flach": r"gleich|konstant|wenig|kaum|stagn", "normal": r"normal|üblich|durchschnitt|bisschen|etwas",
                      "steil": r"deutlich|steil|nach oben|beförder|karriere|viel mehr|aufstieg"}[k], t, re.I):
            return Answer(r)
    v = parse.money_month(t)
    if re.search(r"brutto", t, re.I) and v:
        v = p_netto(t, plan, ctx).value
    if v is not None and v > 300:
        r = (v / max(1.0, _basis(plan))) ** 0.1 - 1
        return Answer(max(-0.02, min(0.06, r)))
    return Answer(error="Antworte mit 1, 2 oder 3, oder mit einem Betrag.")


# ---------------- Anwenden ----------------
def a_alter(plan, v, ctx):
    plan["startalter"] = v
    plan["endalter"] = max(100, v + 5)


def a_prof(key):
    def f(plan, v, ctx):
        prof(plan)[key] = v
    return f


def a_netto(plan, v, ctx):
    prof(plan)["netto"] = v
    plan["netto"] = v


def a_wohnen(plan, v, ctx):
    prof(plan)["wohnen"] = v
    if v != "miete":
        plan["miete"] = 0
    if v == "eigentum":
        ctx["obj"] = 0
        o = plan["objekte"][0]
        o.update(aktiv=True, bestand=True, nutzung="Selbstnutzung", mietwert=0, kaufjahr=plan["startjahr"],
                 mietModus="€/Monat", instandModus="% Kaufpreis p.a.", instandPct=0.015, name="Eigenes Zuhause")


def a_anlage(plan, v, ctx):
    prof(plan)["anlage"] = v
    plan["depotRendite"] = A.RENDITE[v]


def a_rest(plan, v, ctx):
    o = plan["objekte"][ctx.get("obj", 0)]
    o["ekPct"] = max(0.0, min(1.0, 1 - v / o["preis"])) if o["preis"] else 1.0
    ctx["rest"] = v


def a_rate(plan, v, ctx):
    ctx["rate"] = v
    _tilgung_aus_rate(plan, ctx)


def _tilgung_aus_rate(plan, ctx):
    o = plan["objekte"][ctx.get("obj", 0)]
    rest, rate = ctx.get("rest") or 0, ctx.get("rate")
    if rest > 0 and rate:
        o["tilgung"] = max(0.005, rate * 12 / rest - o["sollzins"])


def a_bzins(plan, v, ctx):
    plan["objekte"][0].update(sollzins=v, refiZins=max(v, A.ANSCHLUSSZINS))
    _tilgung_aus_rate(plan, ctx)


def a_obj_kaufjahr(plan, v, ctx):
    o = _obj(plan, ctx)
    o.update(aktiv=True, bestand=False, preisHeute=True, kaufjahr=v, mietModus="€/Monat", instandModus="% Kaufpreis p.a.",
             instandPct=0.015, name=f"Objekt {ctx.get('obj', 0) + 1}", sollzins=A.BAUZINS_10J,
             refiZins=A.ANSCHLUSSZINS, tilgung=A.TILGUNG, zinsbindung=10, laufzeit=35)


def a_obj_set(key):
    def f(plan, v, ctx):
        _obj(plan, ctx)[key] = v
    return f


def a_obj_ort(plan, v, ctx):
    o = _obj(plan, ctx)
    o["lage"] = v or ""
    o["nkPct"] = A.nebenkosten(v)


def a_obj_nutzung(plan, v, ctx):
    o = _obj(plan, ctx)
    o["nutzung"] = v
    if v == "Selbstnutzung":
        o["mietwert"] = 0


def a_obj_ek(plan, v, ctx):
    _obj(plan, ctx)["ekPct"] = v


def a_flag(key):
    def f(plan, v, ctx):
        ctx[key] = v
    return f


def p_ek(t, plan, ctx):
    o = _obj(plan, ctx)
    bedarf = o["preis"] * (1 + o["nkPct"])
    if "%" in t or "prozent" in t.lower():
        v = parse.percent(t)
        return Answer(error="Bitte als Betrag oder Prozent.") if v is None else Answer(min(1.0, v))
    v = parse.money(t)
    if v is None:
        return Answer(error="Bitte als Betrag („60.000“) oder Prozent („20 %“).")
    if v <= 100 and bedarf > 10000:
        return Answer(min(1.0, v / 100))
    return Answer(min(1.0, v / bedarf))


# ---------------- Fragen ----------------
QUESTIONS: dict[str, Q] = {}
ALWAYS = (lambda p, c: True)


def q(id, text, why, parse_fn, apply_fn, default=lambda p, c: None, default_text=lambda p, c, v: "",
      ask_if=ALWAYS, hint=True):
    QUESTIONS[id] = Q(id, text if callable(text) else (lambda p, c, t=text: t), why, parse_fn, apply_fn,
                      default, default_text, ask_if, hint)


def _working(p, c):
    return art(p) != "rente"


q("alter", "Wie alt bist du?", "Ab heute rechne ich jedes Jahr bis 100 durch.", p_age, a_alter, hint=False)
q("beruf", "Was machst du gerade?\n1) angestellt\n2) verbeamtet\n3) selbstständig\n4) in Ausbildung oder Studium\n5) schon in Rente",
  "Davon hängt ab, wie ich deine spätere Rente berechne.",
  _choice([("angestellt", r"angestellt|arbeitnehmer|festanstellung|job"), ("beamter", r"beamt|verbeamt"),
           ("selbststaendig", r"selbst|freiberuf|unternehm|gewerbe"), ("studium", r"studi|ausbild|azubi|schul|lehre"),
           ("rente", r"rente|pension|ruhestand")]),
  a_prof("art"), lambda p, c: "angestellt", lambda p, c, v: "Ich gehe von einer Anstellung aus.", hint=False)
q("netto", lambda p, c: ("Wie viel Geld hast du im Moment im Monat zur Verfügung? Nebenjob, BAföG, Unterstützung zusammen."
                         if art(p) == "studium" else "Was kommt bei dir im Monat netto aufs Konto?"),
  "Netto heißt nach Steuern und Sozialabgaben, also was wirklich ankommt. Jahresbeträge gehen auch („42k im Jahr“).",
  p_netto, a_netto, ask_if=_working, hint=False)
q("studium_ende", "Ab wann ungefähr arbeitest du voll? Ein Jahr oder „in 2 Jahren“.",
  "Bis dahin rechne ich mit deinem jetzigen Geld, danach mit dem Einstiegsgehalt.",
  p_year, a_prof("studium_ende"), lambda p, c: p["startjahr"] + 3, lambda p, c, v: f"Ich nehme {v} an.",
  ask_if=lambda p, c: art(p) == "studium")
q("studium_netto", "Was wirst du dann ungefähr netto verdienen? Eine grobe Schätzung reicht, etwa das übliche Einstiegsgehalt in deinem Bereich.",
  "Netto im Monat, in heutigem Geld.", p_netto, a_prof("studium_netto"),
  lambda p, c: 2300, lambda p, c, v: "Ich nehme 2.300 € netto an (typischer Berufseinstieg).",
  ask_if=lambda p, c: art(p) == "studium")
q("karriere", t_karriere, "Damit schätze ich, wie sich dein Einkommen entwickelt.", p_karriere, a_prof("karriere"),
  lambda p, c: 0.01, lambda p, c, v: "Ich rechne mit einer normalen Entwicklung.", ask_if=_working)
q("kosten", "Was gibst du im Monat ungefähr aus, ohne Miete oder Wohnkosten?",
  "Alles zusammen: Lebensmittel, Versicherungen, Handy, Auto, Freizeit, Abos. Grob reicht.",
  p_money_month, lambda p, v, c: (p.update(fixkosten=v, variableKosten=0), prof(p).update(kosten_jetzt=v)),
  lambda p, c: round(einkommen(p) * 0.45 / 50) * 50,
  lambda p, c, v: f"Ich nehme {eur(v)} an (etwa 45 % vom Netto).")
q("wohnen", "Wie wohnst du?\n1) zur Miete\n2) in meiner eigenen Wohnung oder meinem Haus\n3) mietfrei, zum Beispiel bei den Eltern",
  "Wohnen ist meist der größte Posten.",
  _choice([("miete", r"miete|mieter"), ("eigentum", r"eigen|gekauft|besitz|haus|wohnung gehört"),
           ("frei", r"frei|eltern|kostenlos|umsonst")]),
  a_wohnen, lambda p, c: "miete", lambda p, c, v: "Ich gehe von einer Mietwohnung aus.", hint=False)
q("miete", "Wie hoch ist deine Warmmiete im Monat, also inklusive Nebenkosten?", "Die Miete läuft auch im Ruhestand weiter.",
  p_money_month, lambda p, v, c: p.update(miete=v),
  lambda p, c: round(einkommen(p) * 0.3 / 50) * 50,
  lambda p, c, v: f"Ich nehme {eur(v)} an (etwa 30 % vom Netto).",
  ask_if=lambda p, c: prof(p).get("wohnen", "miete") == "miete")
q("studium_kosten", "Und wenn du dann voll arbeitest: Was wirst du im Monat ungefähr insgesamt ausgeben, mit Miete?",
  "Die meisten leben dann etwas teurer als im Studium. Mit den heutigen Ausgaben käme ein viel zu schönes Ergebnis heraus.",
  p_money_month, a_prof("kosten_spaeter"), lambda p, c: round((prof(p).get("studium_netto") or 2300) * 0.75 / 50) * 50,
  lambda p, c, v: f"Ich nehme {eur(v)} an (etwa drei Viertel vom Einstiegsgehalt).", ask_if=lambda p, c: art(p) == "studium")
q("b_wert", "Was ist deine Wohnung oder dein Haus heute ungefähr wert?",
  "Ein Blick auf vergleichbare Angebote in der Gegend reicht.", p_money,
  lambda p, v, c: p["objekte"][0].update(preis=v), ask_if=lambda p, c: prof(p).get("wohnen") == "eigentum", hint=False)
q("b_rest", "Wie viel Kredit ist darauf noch offen? Abbezahlt: „0“.",
  "Die Restschuld steht im Jahreskontoauszug deines Darlehens.", p_money, a_rest,
  ask_if=lambda p, c: prof(p).get("wohnen") == "eigentum", hint=False)
q("b_rate", "Wie hoch ist deine monatliche Kreditrate?", "Steht im Darlehensvertrag oder auf dem Kontoauszug.",
  p_money_month, a_rate, lambda p, c: None, lambda p, c, v: "Ich rechne mit einer üblichen Rate (2 % Tilgung).",
  ask_if=lambda p, c: prof(p).get("wohnen") == "eigentum" and (c.get("rest") or 0) > 0)
q("b_zins", "Und welchen Zins zahlst du dafür?", "Steht als Sollzins im Vertrag.", p_pct(0, 0.12),
  a_bzins, lambda p, c: 0.03, lambda p, c, v: "Ich nehme 3 % an.",
  ask_if=lambda p, c: prof(p).get("wohnen") == "eigentum" and (c.get("rest") or 0) > 0)
q("bank", "Wie viel Geld hast du heute auf Konten, also Girokonto und Tagesgeld zusammen?",
  "Ein grober Betrag genügt.", p_konto, lambda p, v, c: p.update(bank0=v), lambda p, c: 0,
  lambda p, c, v: "Ich rechne mit 0 €.")
q("depot", "Und wie viel steckt schon in Aktien, ETFs oder Fonds? Sonst „0“.",
  "Das ist dein Depot.", p_money, lambda p, v, c: p.update(depot0=v), lambda p, c: 0,
  lambda p, c, v: "Ich rechne mit 0 €.")
q("anlage", "Was passiert mit Geld, das am Monatsende übrig bleibt?\n1) ETF-Sparplan oder Aktien\n2) gemischt, zum Beispiel Fonds, Bausparvertrag, Versicherung\n3) es bleibt auf dem Konto oder Tagesgeld",
  "Angelegtes Geld wächst über Jahrzehnte deutlich stärker als Geld auf dem Konto. Ich rechne mit vorsichtigen Erfahrungswerten.",
  _choice([("aktien", r"etf|aktie|sparplan|depot|msci|welt"), ("gemischt", r"gemischt|fonds|bauspar|versicher|mix"),
           ("konto", r"konto|tagesgeld|festgeld|spar(buch|konto)|bank|bleibt")]),
  a_anlage, lambda p, c: "konto", lambda p, c, v: "Ich gehe davon aus, dass es auf dem Konto bleibt.", hint=False)
q("rentenalter", "Ab welchem Alter möchtest du aufhören zu arbeiten?",
  "Regulär ist für die meisten 67. Früher aufhören geht. Die gesetzliche Rente gibt es aber frühestens ab 63 und mit Abschlägen.",
  p_age_range(30, 80, "Bitte ein Alter als Zahl, zum Beispiel „67“."),
  lambda p, v, c: p.update(rentenalter=max(v, p["startalter"])), lambda p, c: 67, lambda p, c, v: "Ich nehme 67 an.",
  ask_if=_working)
q("rente_jetzt", "Wie viel Rente bekommst du im Monat, netto?", "Also was nach Kranken- und Pflegeversicherung ankommt.",
  p_netto, lambda p, v, c: (prof(p).update(rente_fix=v), p.update(rentenalter=p["startalter"])),
  ask_if=lambda p, c: art(p) == "rente", hint=False)
q("renteninfo", lambda p, c: ("Zahlst du in die gesetzliche Rentenversicherung ein? Dann schreib den Betrag „Höhe Ihrer künftigen "
                              "Regelaltersrente“ aus deiner Renteninformation, sonst „0“."
                              if art(p) == "selbststaendig" else
                              "Hast du deine Renteninformation von der Rentenversicherung zur Hand? Dann schreib mir den Betrag bei "
                              "„Höhe Ihrer künftigen Regelaltersrente“. Sonst „weiß nicht“, dann rechne ich sie aus deinem Gehalt aus."),
  "Die Renteninformation kommt jedes Jahr per Post, ab 27 Jahren.",
  lambda t, p, c: Answer(0.0) if parse.ZERO.match(t) or parse.NO.match(t) else p_money_month(t, p, c),
  a_prof("renteninfo"), lambda p, c: None,
  lambda p, c, v: "Ich schätze deine Rente aus dem Gehalt.",
  ask_if=lambda p, c: art(p) in ("angestellt", "selbststaendig", "studium") and p["startalter"] >= 27, hint=False)
q("arbeitsbeginn", lambda p, c: ("Seit welchem Alter bist du verbeamtet?" if art(p) == "beamter" else
                                 "Mit wie viel Jahren hast du angefangen zu arbeiten? Ausbildung zählt mit."),
  "Jedes Jahr mit Beiträgen erhöht deine Rente.",
  p_age_range(14, 70, "Bitte ein Alter als Zahl, zum Beispiel „19“."), a_prof("arbeitsbeginn"),
  lambda p, c: min(p["startalter"], 27 if art(p) == "beamter" else 20),
  lambda p, c, v: f"Ich nehme {v} an.",
  ask_if=lambda p, c: art(p) in ("angestellt", "beamter") and not prof(p).get("renteninfo"))
q("ruhestand", "Und im Ruhestand: Was soll mit deinem Ersparten passieren?\n1) möglichst erhalten bleiben, zum Beispiel zum Vererben\n2) nach und nach ausgeben, damit ich mir mehr gönnen kann",
  "Bei 2 rechne ich aus, wie viel du zusätzlich ausgeben kannst, ohne dass das Geld vor 100 ausgeht.",
  _choice([("erhalten", r"erhalt|vererb|behalt|sicher|bleib"), ("ausgeben", r"ausgeb|aufbrauch|gönn|verbrauch|leben|genieß")]),
  a_prof("ruhestand"), lambda p, c: "erhalten", lambda p, c, v: "Ich rechne so, dass dein Erspartes erhalten bleibt.",
  hint=False)
q("immo", lambda p, c: ("Planst du, noch eine Immobilie zu kaufen? (ja/nein)" if prof(p).get("wohnen") == "eigentum"
                        else "Planst du, eine Immobilie zu kaufen? (ja/nein)"),
  "Dann rechne ich Kredit, Kosten und den Vergleich mit Weiter-Mieten mit.",
  p_yesno, a_flag("immo"), lambda p, c: False, lambda p, c, v: "Ich rechne ohne weiteren Kauf.", hint=False)

# Kauf (Objekt ctx["obj"])
q("o_kaufjahr", "Wann ungefähr willst du kaufen? Ein Jahr oder „in 5 Jahren“.",
  "Bis dahin sparst du Eigenkapital an.", p_year, a_obj_kaufjahr, lambda p, c: p["startjahr"] + 5,
  lambda p, c, v: f"Ich nehme {v} an.")
q("o_preis", "Was soll sie ungefähr kosten?", "Der Kaufpreis ohne Nebenkosten.",
  lambda t, p, c: (lambda a: a if a.error else Answer(error="Ein Kaufpreis unter 10.000 € wirkt unplausibel.")
                   if a.value < 10000 else a)(p_money(t, p, c)), a_obj_set("preis"), hint=False)
q("o_ort", "In welchem Bundesland oder welcher Stadt?",
  "Die Grunderwerbsteuer ist je Land verschieden (3,5 bis 6,5 %). Notar, Grundbuch und Makler rechne ich üblich dazu.",
  lambda t, p, c: (lambda land: Answer(land) if land else Answer(error="Das kenne ich nicht. Bitte das Bundesland, zum Beispiel „Schleswig-Holstein“."))(A.land_aus(t)),
  a_obj_ort, lambda p, c: None, lambda p, c, v: "Ich rechne mit durchschnittlichen Kaufnebenkosten.")
q("o_nutzung", "Willst du selbst darin wohnen oder sie vermieten?",
  "Selbst wohnen ersetzt deine Miete. Vermieten bringt Mieteinnahmen.",
  _choice([("Selbstnutzung", r"^(?!.*(vermiet|kapital|anlage|invest)).*(selbst|eigen|wohn|einzieh|\bich\b)"), ("Vermietet", r"vermiet|kapital|anlage|invest")]),
  a_obj_nutzung, lambda p, c: "Selbstnutzung", lambda p, c, v: "Ich nehme an, dass du selbst darin wohnst.")
q("o_miete", "Wie viel Kaltmiete bekommst du dafür im Monat ungefähr?",
  "Vergleichbare Anzeigen in der Gegend sind ein guter Anhaltspunkt.",
  p_money_month, lambda p, v, c: _obj(p, c).update(mietwert=v, mietModus="€/Monat"),
  lambda p, c: round(_obj(p, c)["preis"] * 0.04 / 12 / 10) * 10,
  lambda p, c, v: f"Richtwert: {eur(v)} (etwa 4 % vom Kaufpreis im Jahr).",
  ask_if=lambda p, c: _obj(p, c).get("nutzung") == "Vermietet")
q("o_ek", "Wie viel eigenes Geld steckst du in den Kauf? Als Betrag oder in Prozent.",
  "Banken wollen meist mindestens die Nebenkosten aus eigener Tasche, besser 20 %. Den Kredit rechne ich mit dem aktuellen "
  f"Bauzins ({pct(A.BAUZINS_10J, 1)}, Stand {A.STAND}).",
  p_ek, a_obj_ek, lambda p, c: 0.2, lambda p, c, v: "Ich nehme 20 % an.")
q("o_weitere", "Planst du noch eine weitere Immobilie? (ja/nein)", "Bis zu fünf sind möglich.",
  p_yesno, a_flag("weitere"), lambda p, c: False, hint=False)

# Vertiefung (optional nach dem Ergebnis)
q("d_zusatz", "Hast du neben dem Gehalt noch Einnahmen im Jahr, zum Beispiel Nebenjob oder Bonus? Sonst „0“.",
  "Zählt bis zur Rente.", p_money, lambda p, v, c: p.update(zusatzEinkommen=v), lambda p, c: 0,
  lambda p, c, v: "Ich rechne ohne.")
q("d_notgroschen", "Wie viel Puffer soll immer auf dem Konto bleiben?",
  "Alles darüber rechne ich so, wie du es anlegst. Üblich sind drei bis sechs Monatsausgaben.",
  p_money, lambda p, v, c: (p.update(bankMin=v), prof(p).update(bankmin_set=True)),
  lambda p, c: p["bankMin"], lambda p, c, v: f"Ich bleibe bei {eur(v)}.")
q("d_ereignis", lambda p, c: ("Noch etwas? Betrag und Jahr, sonst „nein“." if c.get("more") else
                               "Planst du größere einmalige Ausgaben? Schreib Betrag und Jahr, zum Beispiel „30.000 2030 Auto“. "
                               "Erwartest du Geld, etwa ein Erbe, dann mit Plus: „+50.000 2040 Erbe“. Sonst „nein“."),
  "Hochzeit, Auto, Weltreise, Kinder: Ich rechne es im jeweiligen Jahr ein, in heutigem Geld.",
  p_ereignis, lambda p, v, c: (p.setdefault("ereignisse", []).append(v), c.update(more=True)) if v else c.update(more=False),
  hint=False)

QUICK = ["alter", "beruf", "rente_jetzt", "netto", "studium_ende", "studium_netto", "karriere", "kosten", "wohnen", "miete", "studium_kosten",
         "b_wert", "b_rest", "b_rate", "b_zins", "bank", "depot", "anlage", "rentenalter", "renteninfo",
         "arbeitsbeginn", "ruhestand", "immo"]
PROPERTY = ["o_kaufjahr", "o_preis", "o_ort", "o_nutzung", "o_miete", "o_ek", "o_weitere"]
DEEP = ["d_zusatz", "d_notgroschen", "d_ereignis"]
NEEDED = {"alter", "netto", "o_preis", "b_wert", "b_rest", "rente_jetzt"}


def plausibility(qid: str, plan: dict, v, ctx: dict | None = None) -> str | None:
    netto = max(prof(plan).get("studium_netto") or 0, einkommen(plan))
    ctx, was = ctx or {}, "deiner Rente" if art(plan) == "rente" else "deinem Netto"
    if qid == "b_rest" and v > plan["objekte"][0]["preis"]:
        return f"Der Kredit ({eur(v)}) ist höher als der Wert ({eur(plan['objekte'][0]['preis'])}). Stimmt das?"
    if qid == "b_zins" and ctx.get("rest") and ctx.get("rate") and ctx["rate"] * 12 <= ctx["rest"] * v:
        return f"Mit {eur(ctx['rate'])} im Monat würdest du bei {pct(v, 1)} nicht einmal die Zinsen bezahlen. Stimmt der Zins?"
    if qid == "studium_kosten" and netto and v > netto * 1.05:
        return f"Das ({eur(v)}) wäre mehr als dein Einstiegsgehalt ({eur(netto)}). Stimmt das?"
    if qid == "netto" and art(plan) != "studium" and 0 < v < 400:
        return f"Nur {eur(v)} netto im Monat? Stimmt das?"
    if qid == "kosten" and netto and v > netto * 1.05:
        return f"Deine Ausgaben ({eur(v)}) liegen über {was} ({eur(netto)}). Stimmt das?"
    if qid == "miete" and netto and v + plan["fixkosten"] > netto * 1.05:
        return f"Ausgaben und Miete ({eur(v + plan['fixkosten'])}) liegen über {was} ({eur(netto)}). Stimmt das?"
    if qid == "renteninfo" and netto and v > netto * 1.5:
        return f"Eine Rente von {eur(v)} brutto liegt deutlich über deinem Netto ({eur(netto)}). Stimmt das?"
    return None


def next_ids(qid: str, value, plan: dict, ctx: dict) -> list[str]:
    if qid == "immo" and value:
        ctx["obj"] = 1 if prof(plan).get("wohnen") == "eigentum" else 0
        return PROPERTY
    if qid == "o_weitere" and value and ctx.get("obj", 0) < 4:
        ctx["obj"] = ctx.get("obj", 0) + 1
        return PROPERTY
    if qid == "d_ereignis" and ctx.get("more"):
        return ["d_ereignis"]
    return []


def question_text(qid: str, plan: dict, ctx: dict, n: int | None = None, total: int | None = None) -> str:
    qq = QUESTIONS[qid]
    head = f"({n}/{total}) " if n and total else (f"({n}) " if n else "")
    hint = " Weißt du es nicht, schreib „weiß nicht“." if qq.hint and qid not in NEEDED else ""
    return f"{head}{qq.text(plan, ctx)}\n{qq.why}{hint}"


# ---------------- Ableitungen (öffentliche Werte, Rente, Entnahme) ----------------
ENTNAHME_SICHERHEIT = 0.85


def set_inflation(plan: dict, neu: float) -> None:
    """Andere Inflation heißt: Auch Ausgaben, Miete, Renten und Hauspreise steigen entsprechend. Ohne das machte Inflation reicher."""
    f = (1 + neu) / (1 + plan["inflation"])
    for k in ("kostenwachstum", "mietwachstum", "rentenwachstum"):
        plan[k] = (1 + plan[k]) * f - 1
    for o in plan["objekte"]:
        o["wertwachstum"] = (1 + o["wertwachstum"]) * f - 1
    plan["inflation"] = plan["diskont"] = neu


def schwankung(plan: dict) -> float:
    """Wie stark das Ersparte pro Jahr schwankt. Geld auf dem Tagesgeldkonto fällt nicht mit der Börse."""
    pr = prof(plan)
    if pr.get("rendite_fix") or pr.get("anlage") not in A.SCHWANKUNG:
        return 0.15 if plan["depotRendite"] > 0.025 else 0.08 if plan["depotRendite"] > 0.005 else 0.0
    return A.SCHWANKUNG[pr["anlage"]]


def set_public(plan: dict) -> None:
    """Einmalig beim Abschluss: öffentliche Größen statt Nutzerfragen."""
    set_inflation(plan, A.INFLATION)
    plan["bankzins"] = A.TAGESGELD
    plan["rentenwachstum"] = A.INFLATION   # Rente hält real etwa ihren Wert (Anpassung folgt Löhnen, Niveau sinkt)
    plan["kostenwachstum"] = plan["mietwachstum"] = A.INFLATION  # Lebenshaltung und Miete real gleichbleibend
    pr = prof(plan)
    if not pr.get("bankmin_set"):
        plan["bankMin"] = max(2500, round((plan["fixkosten"] + plan["variableKosten"] + plan["miete"]) * 3 / 500) * 500)
    for o in plan["objekte"]:
        if o.get("aktiv") and not o.get("bestand"):
            o.setdefault("sollzins", A.BAUZINS_10J)


FORM = 2  # Aufbau eines gespeicherten Plans. Hochzählen, wenn sich ändert, was summary() liefert oder derive() setzt.


def upgrade(plan: dict) -> dict:
    """Ein Plan aus einer früheren Version bekommt, was seither dazugekommen ist, statt mit KeyError zu enden."""
    from . import engine as E
    for k, v in E.default_plan().items():
        if k != "objekte":
            plan.setdefault(k, v)
    objs = plan.setdefault("objekte", [])
    for i in range(5):
        if i >= len(objs):
            objs.append({"aktiv": False})
        for k, v in E.default_prop(i).items():
            objs[i].setdefault(k, v)
    pr = prof(plan)
    if plan.get("form", 1) < 2:
        if pr.get("rente_fix") is not None:
            pr.setdefault("rente_fix_alter", plan["rentenalter"])
        infl = plan["inflation"]
        if abs(infl - A.INFLATION) > 1e-9 and abs(plan["kostenwachstum"] - A.INFLATION) < 1e-9:  # früher stieg nur die Inflation, nicht die Preise
            plan["inflation"] = A.INFLATION
            set_inflation(plan, infl)
        if pr:
            for o in objs:
                if o["aktiv"] and not o.get("bestand"):
                    o.setdefault("preisHeute", True)
    plan["form"] = FORM
    return plan


def kauf_index(plan: dict) -> int | None:
    """Der erste geplante Kauf. Was einem schon gehört, ist keine Kaufentscheidung mehr."""
    return next((i for i, o in enumerate(plan["objekte"]) if o["aktiv"] and not o.get("bestand")), None)


def derive(plan: dict) -> None:
    """Abgeleitete Größen neu berechnen: Einkommensverlauf, Rente, Entnahme im Ruhestand. Idempotent."""
    pr = prof(plan)
    if pr.get("anlage") == "konto" and not pr.get("rendite_fix"):
        plan["depotRendite"] = (1 + plan["bankzins"]) / (1 + plan["inflation"]) - 1
    _kaeufe(plan)
    plan["gehaltswachstum"] = (1 + plan["inflation"]) * (1 + pr.get("karriere", 0.01)) - 1
    plan["bezugsalter"] = plan["rentenalter"]
    _einkommen(plan, pr)
    _rente(plan, pr)
    # Entnahme: Erspartes im Ruhestand nach und nach ausgeben (mit 10 % Puffer)
    plan["entnahmeMonat"] = 0
    if pr.get("ruhestand") == "ausgeben":
        plan["entnahmeMonat"] = sichere_entnahme(plan)


def _kaeufe(plan: dict) -> None:
    from . import engine as E
    for o in plan["objekte"]:
        if o["aktiv"] and not o.get("bestand") and o["kaufjahr"] < plan["startjahr"]:
            o["bestand"] = True  # Kauf liegt zurück: gehört jetzt dazu (sonst stünde das Haus ohne Kredit im Plan)
    if (ki := kauf_index(plan)) is not None:
        last, kj = plan["startjahr"] + E.n_years(plan) - 1, plan["objekte"][ki]["kaufjahr"]
        for sz in plan["szenarien"]:
            if sz["name"] in ("Kauf spät", "Kauf früh"):
                sz["kaufjahr"] = min(kj + 10, last) if sz["name"] == "Kauf spät" else plan["startjahr"]


def _bis_einstieg(plan: dict, pr: dict) -> int | None:
    """Jahre bis zum Ende des Studiums. None: studiert nicht oder das Ende steht nicht fest."""
    return max(0, pr["studium_ende"] - plan["startjahr"]) if pr.get("art") == "studium" and pr.get("studium_ende") else None


def _einkommen(plan: dict, pr: dict) -> None:
    from . import engine as E
    plan["ovEinkommen"], plan["ovLebenskosten"] = [], []
    tj = _bis_einstieg(plan, pr)
    if tj is not None:
        jahre = min(E.n_years(plan), tj)
        plan["netto"] = (pr.get("studium_netto") or 2300) / (1 + pr.get("karriere", 0.01)) ** tj  # damit beim Einstieg real genau das Einstiegsgehalt ankommt
        plan["ovEinkommen"] = [(pr.get("netto") or 0) * 12] * jahre
        if pr.get("kosten_spaeter") is not None:  # heute wie angegeben, danach das Leben mit Gehalt
            plan["fixkosten"], plan["variableKosten"] = max(0, pr["kosten_spaeter"] - plan["miete"]), 0
            plan["ovLebenskosten"] = [(pr.get("kosten_jetzt") or 0) * 12] * jahre
    elif pr.get("art") != "rente":
        plan["netto"] = pr.get("netto", plan["netto"])


def _rente(plan: dict, pr: dict) -> None:
    a = pr.get("art", "angestellt")
    beginn = pr.get("arbeitsbeginn")
    if beginn is None:
        beginn = min(plan["startalter"], 27 if a == "beamter" else 20)
    if a == "rente":
        plan["rentenalter"], plan["nettorente"] = plan["startalter"], pr.get("rente_fix", plan["nettorente"])
        pr["rente_erklaerung"] = "Rente wie angegeben."
    elif pr.get("rente_fix") is not None:
        _rente_angegeben(plan, pr, a, beginn)
    else:
        _rente_geschaetzt(plan, pr, a, beginn)


def _rente_angegeben(plan: dict, pr: dict, a: str, beginn: int) -> None:
    from .rente import anteil, rentenbezug
    basis, ra = pr.setdefault("rente_fix_alter", plan["rentenalter"]), plan["rentenalter"]  # der Betrag galt für dieses Rentenalter
    voll = anteil(basis, beginn, a)
    plan["nettorente"] = round(pr["rente_fix"] * (anteil(ra, beginn, a) / voll if voll and ra != basis else 1))
    plan["bezugsalter"] = rentenbezug(ra, beginn, a)
    pr["rente_erklaerung"] = ("Rente wie angegeben" + (f", umgerechnet von {basis} auf {ra} (Beitragsjahre und Abschläge)." if ra != basis else ".")
                              + (f" Gezahlt wird sie erst ab {plan['bezugsalter']}, bis dahin rechne ich die Krankenversicherung "
                                 f"(mindestens etwa {eur(A.KV_SELBST_MONAT)} im Monat) mit ein." if plan["bezugsalter"] > ra else ""))


def _rente_geschaetzt(plan: dict, pr: dict, a: str, beginn: int) -> None:
    from .rente import schaetzung
    beginn = plan["startalter"] + tj if (tj := _bis_einstieg(plan, pr)) is not None else beginn
    alter = beginn if a == "studium" else plan["startalter"]
    s = schaetzung(art=a if a == "beamter" else "selbststaendig" if a == "selbststaendig" else "angestellt",
                   netto_monat=(pr.get("studium_netto") if a == "studium" else pr.get("netto") or plan["netto"]) or 0, alter=alter,
                   startjahr=plan["startjahr"] + (alter - plan["startalter"]), rentenalter=plan["rentenalter"], arbeitsbeginn=beginn,
                   gehaltswachstum=plan["gehaltswachstum"], inflation=plan["inflation"], renteninfo_brutto=pr.get("renteninfo") or None)
    plan["nettorente"], plan["bezugsalter"], pr["rente_erklaerung"] = round(s["monat"]), s["bezug"], s["erklaerung"]


def spanne(P: dict, vol: float, pfade: int) -> dict:
    """Zufallsverläufe. Ohne Schwankung (Tagesgeld) sind alle gleich, da genügt einer."""
    from . import engine as E
    return E.rendite_spanne(P, vol=vol, pfade=pfade if vol else 1)


def sicher(plan: dict) -> bool:
    """Reicht das Geld in mindestens 85 % der Börsenverläufe? Schlechte Jahre direkt nach Rentenbeginn wiegen schwerer als gute
    später. Mit der Durchschnittsrendite allein gerechnet ginge es in fast jedem zweiten Fall schief."""
    return spanne(effective(plan), schwankung(plan), 120)["erfolg"] >= ENTNAHME_SICHERHEIT


def sichere_entnahme(plan: dict) -> int:
    """Größter Betrag, der sich im Ruhestand zusätzlich im Monat ausgeben lässt, ohne dass das Geld zu oft ausgeht."""
    from . import engine as E
    q2 = {**plan, "entnahmeMonat": 0}
    lo, hi = 0.0, E.zusatzbudget_rente(effective(q2)) or 0
    if hi <= 0 or not sicher(q2):
        return 0
    for _ in range(11):
        mid = (lo + hi) / 2
        if sicher({**q2, "entnahmeMonat": mid}):
            lo = mid
        else:
            hi = mid
    return int(lo // 10 * 10)


def effective(plan: dict) -> dict:
    """Plan fürs Modell: Bestandsimmobilien (Kauf im Startjahr ohne Nebenkosten, Eigenkapital schon vorhanden),
    die geplante Entnahme im Ruhestand und die Krankenversicherung, solange keine Rente kommt, als zusätzliche Ausgaben."""
    from . import engine as E
    q2 = copy.deepcopy(plan)
    for o in q2["objekte"]:
        if o.get("aktiv") and o.get("bestand"):
            o["kaufjahr"], o["nkPct"] = q2["startjahr"], 0.0
            q2["bank0"] = q2["bank0"] + o["preis"] * o["ekPct"]
    em, ra = q2.get("entnahmeMonat") or 0, q2["rentenalter"]
    bezug = q2.get("bezugsalter") or ra
    ohne = prof(q2).get("art", "rente") != "rente" and (bezug > ra or q2["nettorente"] <= 0)
    if em or ohne:
        z = q2.get("zusatzAusgaben") or []
        def extra(age):
            return 0 if age < ra else 12 * (em + (A.KV_SELBST_MONAT if ohne and (age < bezug or q2["nettorente"] <= 0) else 0))
        q2["zusatzAusgaben"] = [E.num(z[t] if t < len(z) else None, 0) + extra(q2["startalter"] + t) for t in range(E.n_years(q2))]
    return q2
