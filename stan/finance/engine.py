"""Lebensfinanzplanung – Rechenkern.

1:1-Übernahme aus Life (github finanzencashcrash/lifee, src/engine.ts + src/analysis.ts), dort wiederum aus
„Lebenserwartungsbilder.xlsx“. Alle Hauptbeträge real (heutige Kaufkraft), Nominalwerte nur zum Vergleich.
Abgesichert durch tests/test_finance_engine.py gegen die Excel-Werte. Reine Funktionen, kein Zustand.

Ein Plan ist ein dict (JSON-fähig, Schlüssel wie in Life). Das Sprachmodell rechnet hier nie selbst.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from functools import lru_cache

import numpy as np

NUTZUNG = ("Vermietet", "Selbstnutzung", "Leer")
MIETMODI = ("€/Monat", "€/m²/Monat", "% Kaufpreis p.a.")
INSTMODI = ("€/m²/Jahr", "% Kaufpreis p.a.")


def _jsround(x: float) -> int:
    return int(math.floor(x + 0.5))


def num(v, d: float = 0.0) -> float:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else d


def pmt(rate: float, n: float, pv: float) -> float:
    return pv / n if rate == 0 else (pv * rate) / (1 - (1 + rate) ** (-n))


# ---------------- Standardwerte (= Excel-Ausgangsstand) ----------------
def default_prop(i: int) -> dict:
    base = [
        {"aktiv": True, "kaufjahr": 2035, "preis": 400000, "flaeche": 150, "mietwert": 11.66666666666667, "nichtUml": 100},
        {"aktiv": False, "kaufjahr": 2040, "preis": 210000, "flaeche": 60, "mietwert": 13.125, "nichtUml": 75},
        {"aktiv": False, "kaufjahr": 2045, "preis": 210000, "flaeche": 60, "mietwert": 13.125, "nichtUml": 75},
        {"aktiv": False, "kaufjahr": 2050, "preis": 245000, "flaeche": 70, "mietwert": 13.125, "nichtUml": 90},
        {"aktiv": False, "kaufjahr": 2055, "preis": 245000, "flaeche": 70, "mietwert": 13.125, "nichtUml": 90},
    ][i]
    o = {"name": f"Objekt {i + 1}", "nutzung": "Vermietet", "mietModus": "€/m²/Monat", "leerstand": 0.05,
         "instandPct": 0.01, "wertwachstum": 0.03, "ekPct": 0.2, "sollzins": 0.0425, "tilgung": 0.02,
         "zinsbindung": 10, "refiZins": 0.055, "laufzeit": 30, "nkPct": 0.085, "lage": "", "instandEurM2": 35,
         "instandModus": "€/m²/Jahr"}
    o.update(base)
    return o


def default_plan() -> dict:
    return {
        "version": 1, "name": "Mein Lebensplan",
        "startjahr": 2030, "startalter": 25, "endalter": 100, "rentenalter": 67,
        "netto": 3000, "gehaltswachstum": 0.0375, "zusatzEinkommen": 0,
        "nettorente": 1800, "rentenwachstum": 0.02,
        "fixkosten": 800, "variableKosten": 150, "kostenwachstum": 0.02,
        "miete": 520, "mietwachstum": 0.02,
        "bank0": 0, "notgroschen0": 0, "notgroschenZiel": 6, "depot0": 0,
        "depotRendite": 0.025, "bankzins": 0.02,
        "inflation": 0.025, "diskont": 0.025,
        "bankMin": 2500,
        "objekte": [default_prop(i) for i in range(5)],
        "zusatzAusgaben": [], "ereignisse": [], "ovEinkommen": [], "ovLebenskosten": [],
        "szenarien": [
            {"name": "Kein Kauf", "kaufjahr": 0, "ekPct": 1, "tilgung": 0},
            {"name": "Kauf spät", "kaufjahr": 2045, "ekPct": None, "tilgung": None},
            {"name": "Kauf Basis", "kaufjahr": None, "ekPct": None, "tilgung": None},
            {"name": "Kauf früh", "kaufjahr": 2030, "ekPct": None, "tilgung": None},
            {"name": "Hebel hoch", "kaufjahr": None, "ekPct": 0.1, "tilgung": None},
            {"name": "Tilgung hoch", "kaufjahr": None, "ekPct": 0.3, "tilgung": 0.04},
        ],
        "renditeBand": [0.02, 0.03, 0.04, 0.05, 0.06],
    }


def irr(flows: list[float]) -> float | None:
    """Excel-IRR: Newton ab 10 %, sonst Bisektion. None, wenn keine Lösung."""
    def npv(r):
        return sum(f / (1 + r) ** i for i, f in enumerate(flows))
    if len(flows) < 2 or not (any(f > 0 for f in flows) and any(f < 0 for f in flows)):
        return None
    r = 0.1
    for _ in range(60):
        f = d = 0.0
        try:
            for k, fl in enumerate(flows):
                p = (1 + r) ** k
                f += fl / p
                d -= (k * fl) / (p * (1 + r))
        except OverflowError:
            break
        if not math.isfinite(f) or d == 0:
            break
        nr = r - f / d
        if not math.isfinite(nr) or nr <= -0.999:
            break
        if abs(nr - r) < 1e-12:
            return nr
        r = nr
    lo, hi = -0.95, 1.0
    flo, fhi = npv(lo), npv(hi)
    if flo * fhi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        fm = npv(mid)
        if flo * fm <= 0:
            hi, fhi = mid, fm
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


def miet_monat(o: dict) -> float:
    if o["mietModus"] == "€/Monat":
        return o["mietwert"]
    if o["mietModus"] == "€/m²/Monat":
        return o["flaeche"] * o["mietwert"]
    return (o["preis"] * o["mietwert"]) / 12


def objekt_kennzahlen(o: dict) -> dict:
    nebenkosten = o["preis"] * o["nkPct"]
    bedarf = o["preis"] + nebenkosten
    ek = bedarf * o["ekPct"]
    kredit = max(0.0, bedarf - ek)
    monatsmiete = miet_monat(o)
    jb = monatsmiete * 12
    return {
        "nebenkosten": nebenkosten, "kaufmittelbedarf": bedarf, "eigenkapital": ek, "kredit": kredit,
        "monatsmiete": monatsmiete, "jahresmieteBrutto": jb, "jahresmieteNetto": jb * (1 - o["leerstand"]),
        "startschuldendienst": kredit * (o["sollzins"] + o["tilgung"]),
        "eigentuemerkosten": (o["flaeche"] * o["instandEurM2"] if o["instandModus"] == "€/m²/Jahr"
                              else o["preis"] * o["instandPct"]) + o["nichtUml"] * 12,
        "preisProM2": o["preis"] / o["flaeche"] if o["flaeche"] else 0,
        "bruttomietrendite": jb / o["preis"] if o["preis"] else 0,
    }


def n_years(P: dict) -> int:
    return max(1, _jsround(P["endalter"] - P["startalter"]) + 1)


def am_kauftag(o: dict, P: dict) -> dict:
    """Preis und Miete eines geplanten Kaufs sind in heutigem Geld gefragt (preisHeute). Bis zum Kauf steigen sie mit, sonst
    würde jedes Haus allein durch Warten billiger. Ohne preisHeute gilt wie in der Excel der Preis im Kaufjahr."""
    dt = o["kaufjahr"] - P["startjahr"]
    if not o.get("preisHeute") or dt <= 0:
        return o
    return dict(o, preisHeute=False, preis=o["preis"] * (1 + o["wertwachstum"]) ** dt,
                mietwert=o["mietwert"] * (1 if o["mietModus"].startswith("%") else (1 + P["mietwachstum"]) ** dt),
                nichtUml=o["nichtUml"] * (1 + P["kostenwachstum"]) ** dt, instandEurM2=o["instandEurM2"] * (1 + P["kostenwachstum"]) ** dt)


# ---------------- Kernrechnung (Blatt 02_Zeitachse) ----------------
# Alles unterhalb ist auf ein Jahr t bezogen und in heutigem Geld (geteilt durch defl), wenn nicht anders gesagt. Die Reihenfolge der Rechenschritte entspricht der
# Excel-Vorlage; ein Test vergleicht jede Zelle.
def compute(plan: dict, depot_rendite: float | None = None, depot_renditen: list[float] | None = None,
            objekte: list[dict] | None = None, with_irr: bool = False) -> list[dict]:
    """Eine Zeile je Lebensjahr. with_irr rechnet die Lebensrendite je Jahr dazu (teuer, nur für den Vergleich mit der Excel)."""
    P = plan
    vor = {"immoWert": 0.0, "vermoegen": P["depot0"] + P["bank0"], "depotEnde": P["depot0"], "bankEnde": P["bank0"], "luecke": 0.0}  # der Stand vor dem ersten Jahr
    zahlungen, rows = [-(P["depot0"] + P["bank0"])], []
    for j in _jahre(P, objekte):
        t, gespart = j["t"], j["sparbeitrag"]
        rendite = depot_renditen[t] if depot_renditen is not None and t < len(depot_renditen) and depot_renditen[t] is not None else depot_rendite if depot_rendite is not None else P["depotRendite"]
        geld = _depot_und_bank(P, vor["depotEnde"], vor["bankEnde"], rendite, j["gesamtCashflow"])
        luecke = vor["luecke"] + geld["ungedeckt"]
        vermoegen = geld["depotEnde"] + geld["bankEnde"] + j["immoEK"]
        ertrag = vermoegen - vor["vermoegen"] - gespart - geld["ungedeckt"]
        rows.append({
            **j, **geld, "vermoegen": vermoegen, "barwert": vermoegen / _disc(P, t), "vermoegenNominal": vermoegen * (1 + P["inflation"]) ** t, "luecke": luecke,
            "immoZuwachs": j["immoWert"] - vor["immoWert"] - j["immoNeu"], "startvermoegen": vor["vermoegen"], "vermoegensertrag": ertrag,
            "jahresrendite": None if luecke > 0 or vor["vermoegen"] + gespart / 2 <= 0 else ertrag / (vor["vermoegen"] + gespart / 2),
            "irr": irr(zahlungen + [-gespart + vermoegen]) if luecke <= 0 and with_irr else None,
            "bruecke": vermoegen - vor["vermoegen"] - gespart - ertrag - geld["ungedeckt"],
            "status": "nicht finanziert" if luecke > 0 else "gedeckt, Bankminimum unterschritten" if geld["fehlbetragBank"] > 0 else "gedeckt",
        })
        zahlungen.append(-gespart)
        vor = rows[-1]
    return rows


def _jahre(P: dict, objekte: list[dict] | None = None) -> Iterator[dict]:
    """Je Jahr alles, was nicht von der Börse abhängt: Einkommen, Ausgaben, Immobilien, Kredite."""
    objs = [am_kauftag(o, P) for o in (objekte if objekte is not None else P["objekte"])]
    kredite = [{"AX": 0.0, "AW": 0.0} for _ in objs]
    for t in range(n_years(P)):
        y, alter, defl = P["startjahr"] + t, P["startalter"] + t, (1 + P["inflation"]) ** t
        aktiv = [bool(o["aktiv"]) and y >= o["kaufjahr"] for o in objs]
        einkommen, erwerb = _einkommen(P, t, defl)
        lebenskosten = _ueberschrieben(P, "ovLebenskosten", t, ((P["fixkosten"] + P["variableKosten"]) * 12 * (1 + P["kostenwachstum"]) ** t) / defl)
        selbst = any(a and o["nutzung"] == "Selbstnutzung" for a, o in zip(aktiv, objs))
        miete = 0.0 if selbst else (P["miete"] * 12 * (1 + P["mietwachstum"]) ** t) / defl
        einnahmen, kosten, kauf, wert, neu = _immobilien(P, objs, aktiv, y, defl)
        kredite = [_kreditjahr(o, k, a, y) for o, k, a in zip(objs, kredite, aktiv)]
        dienst, zins = sum(k["AW"] for k in kredite) / defl, sum(k["AV"] for k in kredite) / defl
        restschuld = [k["AX"] / defl for k in kredite]
        extra = _zusatzausgaben(P, t, y)
        laufend = einkommen + einnahmen - lebenskosten - miete - kosten - dienst - extra
        wohnkosten = miete + kosten + dienst - einnahmen
        yield {
            "t": t, "jahr": y, "alter": alter, "phase": "Erwerb" if erwerb else "Ruhestand", "einkommen": einkommen, "rente": einkommen if alter == P["rentenalter"] else None,
            "lebenskosten": lebenskosten, "persMiete": miete, "zusatzAusgaben": extra, "sparbeitrag": einkommen - lebenskosten - miete - extra, "bankMin": P["bankMin"],
            "mieteinnahmen": einnahmen, "eigentuemerkosten": kosten, "schuldendienst": dienst, "kreditzins": zins, "tilgung": dienst - zins,
            "opCashflow": laufend, "kaufmittel": kauf, "gesamtCashflow": laufend - kauf, "wohnkosten": wohnkosten, "wohnkostenquote": 0 if einkommen == 0 else wohnkosten / einkommen,
            "immoWert": wert, "immoNeu": neu, "restschuld": restschuld, "schulden": sum(restschuld), "immoEK": wert - sum(restschuld),
            "kauf": [i for i, o in enumerate(objs) if aktiv[i] and y == o["kaufjahr"]], "kredit": kredite,
        }


def _haelt(P: dict, fluesse: list[float]) -> bool:
    """Bleibt bei diesen Geldflüssen nie etwas ungedeckt?"""
    depot, bank = P["depot0"], P["bank0"]
    for fluss in fluesse:
        geld = _depot_und_bank(P, depot, bank, P["depotRendite"], fluss)
        if geld["ungedeckt"] > 0:
            return False
        depot, bank = geld["depotEnde"], geld["bankEnde"]
    return True


def _verlaeufe(P: dict, renditen: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Dieselbe Rechnung für viele Börsenverläufe auf einmal: Vermögen je Verlauf und Jahr, und ob es bis zum Ende gereicht hat.
    renditen: eine Zeile je Verlauf. Die Reihenfolge der Rechenschritte ist die von _depot_und_bank, die Ergebnisse sind auf die letzte Stelle gleich."""
    depot, bank = np.full(len(renditen), float(P["depot0"])), np.full(len(renditen), float(P["bank0"]))
    reicht, vermoegen = np.ones(len(renditen), bool), np.empty(renditen.shape)
    zinssatz, minimum = (1 + P["bankzins"]) / (1 + P["inflation"]) - 1, P["bankMin"]
    for j in _jahre(P):
        t = j["t"]
        ertrag, konto = depot * renditen[:, t], bank + bank * zinssatz + j["gesamtCashflow"]
        da = np.maximum(0.0, depot + ertrag)
        um = np.where(konto >= minimum, konto - minimum, -np.minimum(da, minimum - konto))
        reicht &= -konto - da <= 0
        depot, bank = np.maximum(0.0, depot + ertrag + um), np.maximum(0.0, konto - um)
        vermoegen[:, t] = depot + bank + j["immoEK"]
    return vermoegen, reicht


def _ueberschrieben(P: dict, feld: str, t: int, sonst: float) -> float:
    """Ein von Hand eingetragener Jahreswert geht vor."""
    werte = P.get(feld) or []
    wert = werte[t] if t < len(werte) else None
    return wert if isinstance(wert, (int, float)) and math.isfinite(wert) else sonst


def _einkommen(P: dict, t: int, defl: float) -> tuple[float, bool]:
    """Gehalt bis zum letzten Arbeitstag, danach die Rente, sobald sie gezahlt wird. Dazu, ob noch gearbeitet wird."""
    alter = P["startalter"] + t
    erwerb = alter < P["rentenalter"]
    if erwerb:
        betrag = P["netto"] * 12 * (1 + P["gehaltswachstum"]) ** t + P["zusatzEinkommen"]
    elif alter >= (P.get("bezugsalter") or 0):  # die Rente kann später anfangen als der Ruhestand
        betrag = (P["nettorente"] * 12 * (1 + P["inflation"]) ** (P["rentenalter"] - P["startalter"])
                  * (1 + P["rentenwachstum"]) ** max(0, alter - P["rentenalter"]))
    else:
        betrag = 0.0
    return _ueberschrieben(P, "ovEinkommen", t, betrag / defl), erwerb


def _immobilien(P: dict, objs: list[dict], aktiv: list[bool], y: int, defl: float) -> tuple[float, float, float, float, float]:
    """Alle Immobilien eines Jahres: Mieteinnahmen, Kosten, eingesetztes Eigenkapital, Wert und Wert der neu gekauften."""
    einnahmen = kosten = kauf = gesamt = neu = 0.0
    for o, a in zip(objs, aktiv):
        if not a:
            continue
        dt = y - o["kaufjahr"]
        teurer, wert = (1 + P["kostenwachstum"]) ** dt, o["preis"] * (1 + o["wertwachstum"]) ** dt
        if o["nutzung"] == "Vermietet":
            einnahmen += (miet_monat(o) * 12 * (1 + P["mietwachstum"]) ** dt * (1 - o["leerstand"])) / defl
        kosten += (o["nichtUml"] * 12 * teurer + (o["flaeche"] * o["instandEurM2"] * teurer if o["instandModus"] == "€/m²/Jahr" else wert * o["instandPct"])) / defl
        gesamt += wert / defl
        if dt == 0:
            kauf += (o["preis"] * (1 + o["nkPct"]) * o["ekPct"]) / defl
            neu += o["preis"] / defl
    return einnahmen, kosten, kauf, gesamt, neu


def _kreditjahr(o: dict, vor: dict, aktiv: bool, y: int) -> dict:
    """Ein Jahr Kredit, nicht inflationsbereinigt: AT Schuld am Anfang, AU Zinssatz, AV Zinsen, AW Rate, AX Schuld am Ende."""
    jahr, darlehen = y - o["kaufjahr"], o["preis"] * (1 + o["nkPct"]) * (1 - o["ekPct"])
    schuld = (darlehen if jahr == 0 else vor["AX"]) if aktiv else 0.0
    satz = o["sollzins"] if jahr < o["zinsbindung"] else o["refiZins"]
    zinsen = schuld * satz
    if schuld == 0:
        rate = 0.0
    elif jahr >= o["laufzeit"] - 1:  # letztes Jahr: der ganze Rest
        rate = schuld + zinsen
    elif jahr < o["zinsbindung"]:
        rate = min(schuld + zinsen, darlehen * (o["sollzins"] + o["tilgung"]))
    elif jahr == o["zinsbindung"]:  # Anschlussfinanzierung: gleichmäßig über die restlichen Jahre
        rest = o["laufzeit"] - o["zinsbindung"]
        rate = min(schuld + zinsen, schuld / rest if satz == 0 else pmt(satz, rest, schuld))
    else:
        rate = min(schuld + zinsen, vor["AW"])
    return {"AT": schuld, "AU": satz, "AV": zinsen, "AW": rate, "AX": max(0.0, schuld + zinsen - rate)}


def _zusatzausgaben(P: dict, t: int, y: int) -> float:
    zus = P.get("zusatzAusgaben") or []
    return num(zus[t] if t < len(zus) else None, 0) + sum(num(e.get("betrag")) for e in P.get("ereignisse") or []
                                                          if e["jahr"] <= y <= (e.get("endjahr") if e.get("endjahr") is not None else e["jahr"]))


def _depot_und_bank(P: dict, depot: float, bank: float, rendite: float, fluss: float) -> dict:
    """Der Überschuss über dem Notgroschen geht ins Depot. Fehlt auf dem Konto etwas, kommt es aus dem Depot, solange dort etwas ist."""
    ertrag, zins = depot * rendite, bank * ((1 + P["bankzins"]) / (1 + P["inflation"]) - 1)
    konto, minimum = bank + zins + fluss, P["bankMin"]
    um = konto - minimum if konto >= minimum else -min(max(0.0, depot + ertrag), minimum - konto)
    bank_ende = max(0.0, konto - um)
    return {"depotAnfang": depot, "depotErtrag": ertrag, "depotFluss": um, "depotEnde": max(0.0, depot + ertrag + um), "bankAnfang": bank, "bankEnde": bank_ende,
            "ungedeckt": max(0.0, -konto - max(0.0, depot + ertrag)), "bankzinsReal": zins, "bankZuDepot": max(0.0, um), "depotZuBank": max(0.0, -um), "bankVorUmbuchung": konto,
            "fehlbetragBank": max(0.0, minimum - bank_ende)}


def _disc(plan, t):
    return ((1 + plan["diskont"]) / (1 + plan["inflation"])) ** t


# ---------------- Kennzahlen / Meilensteine ----------------
def analyse(plan: dict, rows: list[dict]) -> dict:
    last = rows[-1]
    bei = next((r for r in rows if r["alter"] == plan["rentenalter"]), last)
    vor = next((r for r in rows if r["alter"] == plan["rentenalter"] - 1), None)
    ersatz = bei["einkommen"] / vor["einkommen"] if vor and vor["einkommen"] else 0
    ges_rente = bei["lebenskosten"] + bei["wohnkosten"] + bei["zusatzAusgaben"]
    aktive = [o for o in plan["objekte"] if o["aktiv"]]
    peak = max(rows, key=lambda r: r["vermoegen"])  # erster bei Gleichstand wie JS reduce mit >
    for r in rows:
        if r["vermoegen"] == peak["vermoegen"]:
            peak = r
            break
    schuldenfrei = None
    if any(r["schulden"] > 0 for r in rows):
        idx = next(i for i, r in enumerate(rows) if r["schulden"] > 0)
        schuldenfrei = next((r for r in rows[idx:] if r["schulden"] == 0), None)
    luecke_jahr = next((r for r in rows if r["ungedeckt"] > 0), None)
    meilensteine = []
    for m in (100000, 250000, 500000, 1000000, 2000000, 5000000):
        r = next((x for x in rows if x["vermoegen"] >= m), None)
        if r:
            meilensteine.append({"wert": m, "jahr": r["jahr"], "alter": r["alter"]})
    o1 = plan["objekte"][0]
    wk = next((x for x in rows if x["jahr"] == o1["kaufjahr"]), None)
    fi = next((r for r in rows if r["depotEnde"] > 0 and r["depotEnde"] * plan["depotRendite"]
               >= r["lebenskosten"] + r["persMiete"] + r["zusatzAusgaben"]), None)
    return {
        "vermoegenBeiRente": bei["vermoegen"], "endvermoegenReal": last["vermoegen"],
        "endvermoegenNominal": last["vermoegenNominal"],
        "minOpCashflow": min(r["opCashflow"] for r in rows), "minBank": min(r["bankEnde"] for r in rows),
        "maxUngedeckt": max(r["ungedeckt"] for r in rows), "schuldenEnde": last["schulden"], "immoEKEnde": last["immoEK"],
        "aktiveObjekte": len(aktive), "vermieteteObjekte": sum(1 for o in aktive if o["nutzung"] == "Vermietet"),
        "maxMieteinnahmen": max(r["mieteinnahmen"] for r in rows), "persMieteStart": rows[0]["persMiete"],
        "wohnkostenKaufjahr1": wk["wohnkosten"] if wk else None,
        "ersatzquote": ersatz,
        "rente": {"alter": plan["rentenalter"], "nettorenteHeute": plan["nettorente"],
                  "nettorenteBeiBeginn": plan["nettorente"] * (1 + plan["inflation"]) ** (plan["rentenalter"] - plan["startalter"]),
                  "jahresRenteReal": bei["einkommen"], "startEinkommen": plan["netto"], "ersatzquote": ersatz,
                  "gesamtausgaben": ges_rente, "cashflow": bei["einkommen"] - ges_rente},
        "barwertWohnkosten": sum(r["wohnkosten"] / _disc(plan, r["t"]) for r in rows),
        "finanziert": last["luecke"] <= 0,
        "lueckeJahr": luecke_jahr, "peak": peak, "kauf": [r for r in rows if r["kauf"]],
        "schuldenfrei": schuldenfrei, "meilensteine": meilensteine, "bei": bei,
        "summeSparbeitraege": sum(max(0.0, r["sparbeitrag"]) for r in rows),
        "summeVermoegensertrag": sum(r["vermoegensertrag"] for r in rows),
        "sparquoteStart": rows[0]["sparbeitrag"] / rows[0]["einkommen"] if rows[0]["einkommen"] > 0 else 0,
        "fiJahr": fi,
    }


# ---------------- Szenarien (Kauf Objekt 1 vs. Miete) ----------------
def szenario_objekte(plan: dict, sz: dict, i: int = 0) -> list[dict]:
    """Objekt i nach Szenario, andere geplante Käufe außen vor. Was einem schon gehört (bestand), bleibt immer dabei."""
    o1 = plan["objekte"][i]
    kj = o1["kaufjahr"] if sz.get("kaufjahr") is None else sz["kaufjahr"]
    o = dict(o1, aktiv=kj != 0, kaufjahr=kj,
             ekPct=o1["ekPct"] if sz.get("ekPct") is None else sz["ekPct"],
             tilgung=o1["tilgung"] if sz.get("tilgung") is None else sz["tilgung"])
    return [o if k == i else dict(x, aktiv=bool(x["aktiv"] and x.get("bestand"))) for k, x in enumerate(plan["objekte"])]


def szenarien(plan: dict, i: int = 0) -> list[dict]:
    out = []
    o1 = plan["objekte"][i]
    for sz in plan["szenarien"]:
        objs = szenario_objekte(plan, sz, i)
        rows = compute(plan, objekte=objs)
        last = rows[-1]
        a = objs[i]["aktiv"]
        out.append({"name": sz["name"], "kaufjahr": objs[i]["kaufjahr"] if a else 0, "preis": o1["preis"] if a else 0,
                    "ekPct": objs[i]["ekPct"] if a else 1, "zins": o1["sollzins"] if a else 0,
                    "tilgung": objs[i]["tilgung"] if a else 0,
                    "rendite": objekt_kennzahlen(o1)["bruttomietrendite"] if a else 0,
                    "endReal": last["vermoegen"], "barwert": last["barwert"],
                    "wohnBarwert": sum(r["wohnkosten"] / _disc(plan, r["t"]) for r in rows),
                    "nichtFinanziert": last["luecke"] > 0})
    ref = out[0]["endReal"]
    for k, s in enumerate(out):
        s["delta"] = s["endReal"] - ref
        s["einordnung"] = ("nicht finanziert" if s["nichtFinanziert"] else "Mietreferenz" if k == 0
                           else "höheres reales Endvermögen" if s["delta"] > 0 else "niedrigeres reales Endvermögen")
        s["tragfaehig"] = "nein – ungedeckter Mittelbedarf" if s["nichtFinanziert"] else "ja – unter Modellannahmen"
    return out


# ---------------- Rente ----------------
def _with(p: dict, **patch) -> dict:
    q = dict(p)
    q.update(patch)
    return q


def _add_extra(p: dict, per_year: float, f) -> dict:
    n = n_years(p)
    z = p.get("zusatzAusgaben") or []
    arr = [num(z[t] if t < len(z) else None, 0) + (per_year if f(p["startalter"] + t) else 0) for t in range(n)]
    return _with(p, zusatzAusgaben=arr)


def _financed(rows):
    return rows[-1]["luecke"] <= 0


def _mehr_im_monat(p: dict):
    """Prüft, ob das Geld auch reicht, wenn im Ruhestand jeden Monat so viel mehr ausgegeben wird. Alles andere bleibt gleich und wird nur einmal gerechnet."""
    jahre = list(_jahre(p))

    def reicht(monat: float) -> bool:
        return _haelt(p, [j["gesamtCashflow"] if j["alter"] < p["rentenalter"] else j["opCashflow"] - monat * 12 - j["kaufmittel"] for j in jahre])
    return reicht


def _bisect(fn, lo, hi, it=40):
    if not fn(lo):
        return math.nan
    if fn(hi):
        return hi
    for _ in range(it):
        m = (lo + hi) / 2
        if fn(m):
            lo = m
        else:
            hi = m
    return lo


def rente_analyse(plan: dict, rows: list[dict] | None = None) -> dict:
    rows = rows or compute(plan)
    rr = [r for r in rows if r["alter"] >= plan["rentenalter"]]
    bei = next((r for r in rows if r["alter"] == plan["rentenalter"]), rows[-1])
    sum_rente = sum(r["einkommen"] + r["mieteinnahmen"] for r in rr)
    sum_aus = sum(r["lebenskosten"] + r["persMiete"] + r["eigentuemerkosten"] + r["schuldendienst"] + r["zusatzAusgaben"] for r in rr)
    erschoepft = next((r for i, r in enumerate(rr) if i > 0 and r["depotEnde"] <= 0 and rr[i - 1]["depotEnde"] > 0), None)

    test_extra = _mehr_im_monat(plan)
    sicher = 0
    if rr:
        base_ok = test_extra(0)
        lo, hi = (0, 50000) if base_ok else (-50000, 0)
        if test_extra(lo):
            for _ in range(30):
                mid = (lo + hi) / 2
                if test_extra(mid):
                    lo = mid
                else:
                    hi = mid
            sicher = math.floor(lo)
        else:
            sicher = -50000
    return {"dauerJahre": len(rr), "summeRenteReal": sum_rente, "summeAusgabenReal": sum_aus,
            "durchschnittCashflowMonat": (sum_rente - sum_aus) / (len(rr) * 12) if rr else 0,
            "depotBeiRente": bei["depotEnde"], "depotEnde": rows[-1]["depotEnde"], "depotErschoepft": erschoepft,
            "sichereZusatzrenteMonat": sicher}


def plan_mit_rentenalter(p: dict, alter: int, abschlag: float = 0.036, zuschlag: float = 0.06) -> dict:
    """Früher: Abschlag je Jahr, später: Zuschlag je Jahr (Annahme aus Life, nicht Teil der Excel)."""
    d = alter - p["rentenalter"]
    f = 1 + d * abschlag if d < 0 else 1 + d * zuschlag
    return _with(p, rentenalter=alter, nettorente=p["nettorente"] * max(0.0, f))


def rentenbeginn_sweep(p: dict, abschlag=0.036, zuschlag=0.06) -> dict:
    punkte = []
    for a in range(int(p["startalter"]) + 1, int(p["endalter"]) + 1):
        q = plan_mit_rentenalter(p, a, abschlag, zuschlag)
        rows = compute(q)
        bei = next((r for r in rows if r["alter"] == a), rows[-1])
        punkte.append({"alter": a, "finanziert": _financed(rows), "vermoegenBeiRente": bei["vermoegen"],
                       "endvermoegen": rows[-1]["vermoegen"], "rente": q["nettorente"]})
    ok = [x for x in punkte if x["finanziert"]]
    return {"punkte": punkte, "fruehester": ok[0]["alter"] if ok else None}


def zusatzbudget_rente(p: dict) -> float | None:
    v = _bisect(_mehr_im_monat(p), 0, 30000)
    return None if math.isnan(v) else v


def kaufjahr_sweep(p: dict, i: int = 0) -> dict:
    def mk(kj):
        return compute(p, objekte=szenario_objekte(p, {"name": "x", "kaufjahr": kj, "ekPct": None, "tilgung": None}, i))
    referenz = mk(0)[-1]["vermoegen"]
    y0 = p["startjahr"]
    punkte = []
    for y in range(y0, y0 + _jsround(p["endalter"] - p["startalter"]) + 1):
        rows = mk(y)
        punkte.append({"jahr": y, "alter": p["startalter"] + (y - y0), "endvermoegen": rows[-1]["vermoegen"],
                       "finanziert": _financed(rows)})
    ok = [x for x in punkte if x["finanziert"]]
    bestes = None
    for x in ok:
        if bestes is None or x["endvermoegen"] > bestes["endvermoegen"]:
            bestes = x
    return {"punkte": punkte, "referenz": referenz, "bestes": bestes}


def ziel_rechner(p: dict, ziel: float, alter: int) -> dict:
    def wert(extra_monat):
        rows = compute(_add_extra(p, -extra_monat * 12, lambda al: al < alter))
        return next((r for r in rows if r["alter"] == alter), rows[-1])["vermoegen"]
    rows0 = compute(p)
    r0 = next((r for r in rows0 if r["alter"] == alter), rows0[-1])
    base = r0["vermoegen"]
    extra: float | None = 0
    if base < ziel:
        hi = 200000
        if wert(hi) < ziel:
            extra = None
        else:
            extra = _bisect(lambda x: wert(x) < ziel, 0, hi) + 0.01
    return {"vermoegenImZielalter": base, "luecke": max(0.0, ziel - base), "extraSparrate": extra,
            "erreicht": base >= ziel, "jahr": r0["jahr"]}


@lru_cache(maxsize=64)
def _zufall(pfade: int, n: int, seed: int) -> np.ndarray:
    """Normalverteilte Zufallszahlen, immer dieselben: Zwei Pläne unterscheiden sich dann nur durch den Plan (mulberry32 wie in Life)."""
    a = seed & 0xFFFFFFFF

    def rand() -> float:
        nonlocal a
        a = (a + 0x6D2B79F5) & 0xFFFFFFFF
        t = ((a ^ (a >> 15)) * (1 | a)) & 0xFFFFFFFF
        t = ((t + ((t ^ (t >> 7)) * (61 | t) & 0xFFFFFFFF)) & 0xFFFFFFFF) ^ t
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296
    return np.array([[math.sqrt(-2 * math.log(1 - rand())) * math.cos(2 * math.pi * rand()) for _ in range(n)] for _ in range(pfade)])


def rendite_spanne(p: dict, vol: float = 0.15, pfade: int = 400, seed: int = 7) -> dict:
    """Zufällige reale Depotrenditen, gleiche Plan-Logik je Pfad. Die Eingabe-Rendite gilt als jährliches Wachstum
    (geometrisch): Der Mittelwert der Zufallsjahre liegt um vol²/2 höher, damit der mittlere Verlauf zur Hauptrechnung
    passt (in Life war die Eingabe der arithmetische Mittelwert – der Median lag dadurch spürbar unter der Hauptrechnung)."""
    renditen = np.maximum(-0.6, p["depotRendite"] + vol * vol / 2 + vol * _zufall(pfade, n_years(p), seed))
    vermoegen, reicht = _verlaeufe(p, renditen)
    geordnet = np.sort(vermoegen, axis=0)
    p10, p50, p90 = (geordnet[min(pfade - 1, int(math.floor(f * pfade)))].tolist() for f in (0.1, 0.5, 0.9))
    return {"p10": p10, "p50": p50, "p90": p90, "erfolg": int(reicht.sum()) / pfade, "pfade": pfade, "endP10": p10[-1], "endP50": p50[-1], "endP90": p90[-1]}
