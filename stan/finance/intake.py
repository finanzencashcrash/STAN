"""Datenaufnahme im Gespräch: eine Frage pro Nachricht, verständlich, „weiß nicht“ ist erlaubt.

Jede Frage kennt ihren Standardwert. Wer etwas nicht weiß, bekommt einen vorsichtigen Richtwert, und das
Ergebnis nennt später alle Richtwerte, die eingeflossen sind. Fragen lassen sich überspringen („weiß nicht“),
zurücknehmen („zurück“) und unterbrechen („pause“).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from . import parse
from .fmt import eur, pct


@dataclass
class Answer:
    value: object = None
    error: str | None = None      # Antwort nicht verstanden -> gleiche Frage, Hinweis
    confirm: str | None = None    # unplausibel -> Rückfrage „stimmt das?“


@dataclass
class Q:
    id: str
    text: Callable[[dict, dict], str]
    why: str
    parse: Callable[[str, dict, dict], Answer]
    apply: Callable[[dict, object, dict], None]
    default: Callable[[dict, dict], object]
    default_text: Callable[[dict, dict, object], str]


def _obj(plan: dict, ctx: dict) -> dict:
    return plan["objekte"][ctx.get("obj", 0)]


def _ausgaben(plan):
    return plan["fixkosten"] + plan["variableKosten"] + plan["miete"]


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
        return Answer(error="Schreib mir bitte einen Betrag, zum Beispiel „2.800“ oder „2,8k“. Weißt du es nicht, schreib „weiß nicht“.")
    if v < 0 or v > 200000:
        return Answer(error="Der Betrag wirkt unplausibel. Bitte als Monatsbetrag in Euro.")
    return Answer(v)


def p_money(t, plan, ctx):
    v = parse.money(t)
    if v is None:
        return Answer(error="Schreib mir bitte einen Betrag, zum Beispiel „12.000“ oder „12k“, oder „0“.")
    if v < 0 or v > 1e9:
        return Answer(error="Der Betrag wirkt unplausibel.")
    return Answer(v)


def p_pct(lo, hi):
    def f(t, plan, ctx):
        v = parse.percent(t)
        if v is None:
            return Answer(error="Bitte als Prozent, zum Beispiel „3,5 %“.")
        if not lo <= v <= hi:
            return Answer(error=f"Bitte zwischen {pct(lo, 1)} und {pct(hi, 1)}.")
        return Answer(v)
    return f


def p_yesno(t, plan, ctx):
    v = parse.yesno(t)
    return Answer(error="Bitte mit „ja“ oder „nein“ antworten.") if v is None else Answer(v)


# ---------------- Anwenden ----------------
def a_set(key):
    def f(plan, v, ctx):
        plan[key] = v
    return f


def a_alter(plan, v, ctx):
    plan["startalter"] = v
    plan["endalter"] = max(100, v + 5)
    if plan["rentenalter"] < v:
        plan["rentenalter"] = v


def a_kosten(plan, v, ctx):
    plan["fixkosten"], plan["variableKosten"] = v, 0


def a_anlage(plan, v, ctx):
    # Nicht angelegt: Überschuss bleibt praktisch auf dem Konto -> Rendite wie Bankzins, real
    if v is False:
        plan["depotRendite"] = round((1 + plan["bankzins"]) / (1 + plan["inflation"]) - 1, 6)
    ctx["anlage"] = v


def a_rentenalter(plan, v, ctx):
    plan["rentenalter"] = max(v, plan["startalter"])


def a_immo(plan, v, ctx):
    ctx["immo"] = v


def a_obj_set(key):
    def f(plan, v, ctx):
        _obj(plan, ctx)[key] = v
    return f


def a_obj_kaufjahr(plan, v, ctx):
    o = _obj(plan, ctx)
    bestand = isinstance(v, tuple)
    if bestand:
        v = v[0]
    ctx["bestand"] = bestand
    o.update(aktiv=True, kaufjahr=v, bestand=bestand, mietModus="€/Monat", instandModus="% Kaufpreis p.a.", instandPct=0.015,
             name=f"Objekt {ctx.get('obj', 0) + 1}")


def a_obj_nutzung(plan, v, ctx):
    _obj(plan, ctx)["nutzung"] = v
    if v == "Selbstnutzung":
        _obj(plan, ctx)["mietwert"] = 0


def a_obj_ek(plan, v, ctx):
    _obj(plan, ctx)["ekPct"] = v


def a_weitere(plan, v, ctx):
    ctx["weitere"] = v


# ---------------- Fragen ----------------
QUESTIONS: dict[str, Q] = {}


def q(id, text, why, parse_fn, apply_fn, default, default_text):
    QUESTIONS[id] = Q(id, text if callable(text) else (lambda p, c, t=text: t), why, parse_fn, apply_fn, default, default_text)


q("alter", "Wie alt bist du?", "Ab heute rechne ich jedes Jahr bis 100 durch.",
  p_age, a_alter, lambda p, c: None, lambda p, c, v: "")
q("netto", "Was kommt bei dir im Monat netto aufs Konto?",
  "Netto heißt nach Steuern und Sozialabgaben, also das, was wirklich ankommt. Jahresbeträge gehen auch („42k im Jahr“).",
  p_money_month, a_set("netto"), lambda p, c: None, lambda p, c, v: "")


def _kosten_default(p, c):
    return round(p["netto"] * 0.45 / 50) * 50


q("kosten", "Was gibst du im Monat ungefähr aus, ohne Miete?",
  "Alles zusammen: Lebensmittel, Versicherungen, Handy, Auto, Freizeit, Abos. Grob reicht.",
  p_money_month, a_kosten, _kosten_default,
  lambda p, c, v: f"Ich nehme {eur(v)} an (etwa 45 % vom Netto).")
q("miete", "Wie viel Miete zahlst du im Monat, inklusive Nebenkosten? Wohnst du mietfrei, schreib „0“.",
  "Die Miete ist später der Vergleich, falls du kaufen willst.",
  p_money_month, a_set("miete"), lambda p, c: round(p["netto"] * 0.3 / 50) * 50,
  lambda p, c, v: f"Ich nehme {eur(v)} an (etwa 30 % vom Netto).")
q("bank", "Wie viel Geld hast du heute auf Konten, also Girokonto und Tagesgeld zusammen?",
  "Ein grober Betrag genügt.", p_money, a_set("bank0"), lambda p, c: 0, lambda p, c, v: "Ich rechne mit 0 €.")
q("depot", "Und wie viel steckt schon in Aktien, ETFs oder Fonds? Sonst „0“.",
  "Das ist dein Depot. Es wächst über die Jahre mit der Rendite.", p_money, a_set("depot0"),
  lambda p, c: 0, lambda p, c, v: "Ich rechne mit 0 €.")
q("anlage", "Legst du übriges Geld an, zum Beispiel per ETF-Sparplan? Oder bleibt es eher auf dem Konto?",
  "Das ändert viel: Angelegtes Geld wächst über Jahrzehnte deutlich stärker als Geld auf dem Konto.",
  lambda t, p, c: (Answer(True) if re.search(r"\b(anleg|etf|sparplan|depot|aktie|fonds|investier)", t, re.I)
                   else Answer(False) if re.search(r"\b(konto|tagesgeld|spar(buch|konto)|bank|bleibt)", t, re.I)
                   else p_yesno(t, p, c)),
  a_anlage, lambda p, c: True,
  lambda p, c, v: "Ich gehe davon aus, dass du übriges Geld anlegst.")


def _rente_default(p, c):
    return round(p["netto"] * 0.5 / 50) * 50


q("rente", "Was erwartest du später ungefähr als Rente im Monat, netto und in heutigem Geld?",
  "Den Wert findest du in deiner jährlichen Renteninformation („Höhe Ihrer künftigen Regelaltersrente“, "
  "davon gehen noch etwa 10–15 % Abgaben ab). Weißt du es nicht, nehme ich einen Richtwert.",
  p_money_month, a_set("nettorente"), _rente_default,
  lambda p, c, v: f"Richtwert: {eur(v)} (etwa die Hälfte deines heutigen Nettos). Genauer wird es mit deiner Renteninformation.")
q("rentenalter", "Mit wie viel Jahren möchtest du in Rente gehen?",
  "Die Regelaltersgrenze liegt für die meisten bei 67.",
  lambda t, p, c: (lambda v: Answer(error="Bitte ein Alter als Zahl, zum Beispiel „67“.") if v is None else
                   Answer(error="Das Rentenalter sollte zwischen 50 und 80 liegen.") if not 50 <= v <= 80 else Answer(v))(parse.integer(t)),
  a_rentenalter, lambda p, c: 67, lambda p, c, v: "Ich nehme 67 an.")
q("immo", "Planst du, eine Immobilie zu kaufen, oder hast du schon eine? (ja/nein)",
  "Dann rechne ich Kredit, Kosten und den Vergleich mit Weiter-Mieten mit.",
  p_yesno, a_immo, lambda p, c: False, lambda p, c, v: "Ich rechne ohne Immobilie.")

# Immobilie (für Objekt ctx["obj"])
q("o_kaufjahr", lambda p, c: ("Wann ungefähr willst du kaufen? Ein Jahr oder „in 5 Jahren“. Schon gekauft? Dann „schon gekauft“."
                              if c.get("obj", 0) == 0 else "In welchem Jahr ungefähr kaufst du diese Immobilie?"),
  "Bis dahin wohnst du zur Miete oder sparst Eigenkapital an.",
  lambda t, p, c: (Answer((p["startjahr"], "bestand")) if re.search(r"schon|bereits|hab\w* (eine|ein|sie|es)|besitze|gehört mir", t, re.I)
                   else (lambda v: Answer(error="Bitte ein Jahr, zum Beispiel „2030“ oder „in 5 Jahren“.") if v is None else
                         Answer((p["startjahr"], "bestand")) if v < p["startjahr"] else Answer(v))(parse.year(t, p["startjahr"], p["startalter"]))),
  a_obj_kaufjahr, lambda p, c: p["startjahr"] + 5, lambda p, c, v: f"Ich nehme {v} an.")
q("o_preis", lambda p, c: "Was ist sie heute ungefähr wert?" if c.get("bestand") else "Was soll sie ungefähr kosten?",
  "Der Kaufpreis ohne Nebenkosten. Grunderwerbsteuer, Notar und Makler rechne ich mit etwa 8,5 % dazu.",
  lambda t, p, c: (lambda a: a if a.error else Answer(error="Ein Kaufpreis unter 10.000 € wirkt unplausibel.")
                   if a.value < 10000 else a)(p_money(t, p, c)),
  a_obj_set("preis"), lambda p, c: None, lambda p, c, v: "")
q("o_nutzung", "Willst du selbst darin wohnen oder sie vermieten?",
  "Selbst wohnen ersetzt deine Miete. Vermieten bringt Mieteinnahmen.",
  lambda t, p, c: (Answer("Selbstnutzung") if re.search(r"selbst|eigen|wohn|einzieh|ich", t, re.I)
                   else Answer("Vermietet") if re.search(r"vermiet|kapital|anlage|invest", t, re.I)
                   else Answer(error="Bitte „selbst wohnen“ oder „vermieten“.")),
  a_obj_nutzung, lambda p, c: "Selbstnutzung", lambda p, c, v: "Ich nehme an, dass du selbst darin wohnst.")
q("o_miete", "Wie viel Kaltmiete bekommst du dafür im Monat ungefähr?",
  "Für den Anfang reicht eine Schätzung aus vergleichbaren Anzeigen.",
  p_money_month, lambda p, v, c: _obj(p, c).update(mietwert=v, mietModus="€/Monat"),
  lambda p, c: round(_obj(p, c)["preis"] * 0.04 / 12 / 10) * 10,
  lambda p, c, v: f"Richtwert: {eur(v)} (etwa 4 % vom Kaufpreis im Jahr).")


def p_rest(t, plan, ctx):
    a = p_money(t, plan, ctx)
    if a.error:
        return a
    preis = _obj(plan, ctx)["preis"]
    return Answer(max(0.0, min(1.0, 1 - a.value / preis))) if preis else Answer(1.0)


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


q("o_ek", "Wie viel Eigenkapital bringst du ein? Als Betrag oder in Prozent.",
  "Eigenkapital ist Erspartes, das du in den Kauf steckst. Banken wollen meist mindestens die Nebenkosten, besser 20 %.",
  p_ek, a_obj_ek, lambda p, c: 0.2, lambda p, c, v: "Ich nehme 20 % an.")
q("o_rest", "Wie viel Kredit ist darauf noch offen? Abbezahlt: „0“.",
  "Die Restschuld steht im Jahreskontoauszug deines Darlehens.",
  p_rest, a_obj_ek, lambda p, c: None, lambda p, c, v: "")
q("o_zins", "Mit welchem Kreditzins rechnest du? Sonst schreib „weiß nicht“.",
  "Steht im Angebot der Bank als Sollzins. Nach 10 Jahren rechne ich vorsichtig mit 5,5 % weiter.",
  p_pct(0, 0.15), a_obj_set("sollzins"), lambda p, c: 0.0425, lambda p, c, v: f"Ich nehme {pct(v, 2)} an.")
q("o_weitere", "Planst du noch eine weitere Immobilie? (ja/nein)", "Bis zu fünf Objekte sind möglich.",
  p_yesno, a_weitere, lambda p, c: False, lambda p, c, v: "")

# Vertiefung (optional nach dem Ergebnis)
q("d_gehalt", "Wie stark steigt dein Gehalt ungefähr pro Jahr? Mit Inflation gerechnet.",
  "Ich nehme sonst 3,75 % an: etwa Inflation plus etwas Karriere.", p_pct(-0.05, 0.15), a_set("gehaltswachstum"),
  lambda p, c: 0.0375, lambda p, c, v: "Ich bleibe bei 3,75 %.")
q("d_zusatz", "Hast du Nebeneinkünfte im Jahr, zum Beispiel Nebenjob oder Bonus? Sonst „0“.",
  "Zählt bis zur Rente.", p_money, a_set("zusatzEinkommen"), lambda p, c: 0, lambda p, c, v: "Ich rechne ohne.")
q("d_rendite", "Welche Rendite traust du deinem Depot zu, nach Steuern und Inflation?",
  "Ich nehme sonst vorsichtig 2,5 % an. Ein breiter Welt-ETF lag langfristig deutlich darüber, aber nicht jedes Jahr.",
  p_pct(-0.05, 0.12), a_set("depotRendite"), lambda p, c: 0.025, lambda p, c, v: "Ich bleibe bei 2,5 %.")
q("d_inflation", "Mit welcher Inflation soll ich rechnen?", "Ich nehme sonst 2,5 % an.",
  p_pct(0, 0.15), lambda p, v, c: p.update(inflation=v, diskont=v), lambda p, c: 0.025, lambda p, c, v: "Ich bleibe bei 2,5 %.")
q("d_notgroschen", "Wie viel soll immer auf dem Konto bleiben, als Notgroschen?",
  "Alles darüber lege ich im Modell an. Üblich sind drei bis sechs Monatsausgaben.",
  p_money, a_set("bankMin"), lambda p, c: max(2500, round(_ausgaben(p) * 3 / 500) * 500),
  lambda p, c, v: f"Ich nehme {eur(v)} an (etwa drei Monatsausgaben).")
q("d_ereignis", "Planst du größere einmalige Ausgaben? Schreib Betrag und Jahr, zum Beispiel „30.000 2030 Auto“. Sonst „nein“.",
  "Hochzeit, Auto, Weltreise, Kinder: Ich ziehe es im jeweiligen Jahr ab, in heutigem Geld.",
  lambda t, p, c: (Answer(None) if parse.NO.match(t) else
                   (lambda ns, y: Answer({"betrag": ns[0], "jahr": y}) if ns and y and ns[0] != y else
                    Answer(error="Bitte Betrag und Jahr, zum Beispiel „30.000 2030 Auto“, oder „nein“."))
                   ([n for n in parse.numbers(t) if not 1990 <= n <= 2150], parse.year(t, p["startjahr"], p["startalter"]))),
  lambda p, v, c: (p.setdefault("ereignisse", []).append({**v, "label": "Ausgabe"}), c.update(more=True)) if v else c.update(more=False),
  lambda p, c: None, lambda p, c, v: "")

QUICK = ["alter", "netto", "kosten", "miete", "bank", "depot", "anlage", "rente", "rentenalter", "immo"]
PROPERTY = ["o_kaufjahr", "o_preis", "o_nutzung", "o_miete", "o_ek", "o_zins", "o_weitere"]
DEEP = ["d_gehalt", "d_zusatz", "d_rendite", "d_inflation", "d_notgroschen", "d_ereignis"]
NEEDED = {"alter", "netto", "o_preis", "o_rest"}  # ohne diese Werte geht es nicht – kein Standardwert


def effective(plan: dict) -> dict:
    """Bestandsimmobilien fürs Modell: Kauf im Startjahr ohne Nebenkosten; das „Eigenkapital“ (= heutiger Wert minus
    Restschuld) gibt es schon, deshalb wird es dem Startguthaben gutgeschrieben, damit es nicht doppelt abfließt."""
    import copy
    q2 = copy.deepcopy(plan)
    for o in q2["objekte"]:
        if o.get("aktiv") and o.get("bestand"):
            o["kaufjahr"], o["nkPct"] = q2["startjahr"], 0.0
            q2["bank0"] = q2["bank0"] + o["preis"] * o["ekPct"]
    return q2


def plausibility(qid: str, plan: dict, v) -> str | None:
    if qid == "netto" and 0 < v < 400:
        return f"Nur {eur(v)} netto im Monat? Stimmt das?"
    if qid == "kosten" and plan["netto"] and v > plan["netto"] * 1.05:
        return f"Deine Ausgaben ({eur(v)}) liegen über deinem Netto ({eur(plan['netto'])}). Stimmt das?"
    if qid == "miete" and plan["netto"] and v + plan["fixkosten"] > plan["netto"] * 1.05:
        return f"Ausgaben und Miete ({eur(v + plan['fixkosten'])}) liegen über deinem Netto ({eur(plan['netto'])}). Stimmt das?"
    if qid == "rente" and plan["netto"] and v > plan["netto"] * 1.2:
        return f"Eine Rente von {eur(v)} liegt über deinem heutigen Netto ({eur(plan['netto'])}). Stimmt das?"
    if qid == "o_kaufjahr" and v < plan["startjahr"]:
        return None
    return None


def next_ids(qid: str, value, plan: dict, ctx: dict) -> list[str]:
    """Welche Fragen nach dieser Antwort zusätzlich drankommen (vorn in die Warteschlange)."""
    if qid == "immo" and value:
        ctx["obj"] = 0
        return PROPERTY
    if qid == "o_nutzung" and value == "Selbstnutzung":
        return ["__skip_o_miete"]
    if qid == "o_kaufjahr" and isinstance(value, tuple):
        return ["__swap_o_ek_o_rest"]
    if qid == "o_weitere" and value and ctx.get("obj", 0) < 4:
        ctx["obj"] = ctx.get("obj", 0) + 1
        return PROPERTY
    if qid == "d_ereignis" and ctx.get("more"):
        return ["d_ereignis"]
    return []


def question_text(qid: str, plan: dict, ctx: dict, n: int | None = None, total: int | None = None) -> str:
    qq = QUESTIONS[qid]
    head = f"({n}/{total}) " if n and total else ""
    hint = "" if qid in NEEDED else " Weißt du es nicht, schreib „weiß nicht“."
    return f"{head}{qq.text(plan, ctx)}\n{qq.why}{hint if qid not in ('immo', 'o_weitere', 'd_ereignis', 'anlage') else ''}"
