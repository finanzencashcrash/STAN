"""Lebensfinanzplanung – Rechenkern.

1:1-Übernahme aus Life (github finanzencashcrash/lifee, src/engine.ts + src/analysis.ts), dort wiederum aus
„Lebenserwartungsbilder.xlsx“. Alle Hauptbeträge real (heutige Kaufkraft), Nominalwerte nur zum Vergleich.
Abgesichert durch tests/test_finance_engine.py gegen die Excel-Werte. Reine Funktionen, kein Zustand.

Ein Plan ist ein dict (JSON-fähig, Schlüssel wie in Life). Das Sprachmodell rechnet hier nie selbst.
"""

from __future__ import annotations

import copy
import math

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
def compute(plan: dict, depot_rendite: float | None = None, depot_renditen: list[float] | None = None,
            objekte: list[dict] | None = None, with_irr: bool = True) -> list[dict]:
    """with_irr=False spart die Lebensrendite je Jahr (teuer) – für Analysen mit vielen Durchläufen."""
    P = plan
    dr = depot_rendite if depot_rendite is not None else P["depotRendite"]
    objs = [am_kauftag(o, P) for o in (objekte if objekte is not None else P["objekte"])]
    bezug = P.get("bezugsalter") or 0  # ab wann die Rente gezahlt wird, wenn das später ist als der letzte Arbeitstag
    n = n_years(P)
    infl = P["inflation"]
    rows: list[dict] = []
    credit = [{"AX": 0.0, "AW": 0.0} for _ in objs]
    prevU = prevW = prevP = prevR = 0.0
    cumS = 0.0
    irr_base = [-(P["depot0"] + P["bank0"])]
    zus = P.get("zusatzAusgaben") or []
    ovE_l = P.get("ovEinkommen") or []
    ovL_l = P.get("ovLebenskosten") or []
    ereig = P.get("ereignisse") or []

    for t in range(n):
        y = P["startjahr"] + t
        age = P["startalter"] + t
        defl = (1 + infl) ** t
        aktiv = [bool(o["aktiv"]) and y >= o["kaufjahr"] for o in objs]

        erwerb = age < P["rentenalter"]
        if erwerb:
            D = P["netto"] * 12 * (1 + P["gehaltswachstum"]) ** t + P["zusatzEinkommen"]
        else:
            D = (P["nettorente"] * 12 * (1 + infl) ** (P["rentenalter"] - P["startalter"])
                 * (1 + P["rentenwachstum"]) ** max(0, age - P["rentenalter"])) if age >= bezug else 0.0
        D /= defl
        ovE = ovE_l[t] if t < len(ovE_l) else None
        if isinstance(ovE, (int, float)) and math.isfinite(ovE):
            D = ovE
        E = ((P["fixkosten"] + P["variableKosten"]) * 12 * (1 + P["kostenwachstum"]) ** t) / defl
        ovL = ovL_l[t] if t < len(ovL_l) else None
        if isinstance(ovL, (int, float)) and math.isfinite(ovL):
            E = ovL
        selbst = any(aktiv[i] and o["nutzung"] == "Selbstnutzung" for i, o in enumerate(objs))
        F = 0.0 if selbst else (P["miete"] * 12 * (1 + P["mietwachstum"]) ** t) / defl

        G = H = K = U = Uk = 0.0
        for i, o in enumerate(objs):
            if not aktiv[i]:
                continue
            dt = y - o["kaufjahr"]
            if o["nutzung"] == "Vermietet":
                G += (miet_monat(o) * 12 * (1 + P["mietwachstum"]) ** dt * (1 - o["leerstand"])) / defl
            H += (o["nichtUml"] * 12 * (1 + P["kostenwachstum"]) ** dt +
                  (o["flaeche"] * o["instandEurM2"] * (1 + P["kostenwachstum"]) ** dt
                   if o["instandModus"] == "€/m²/Jahr"
                   else o["preis"] * (1 + o["wertwachstum"]) ** dt * o["instandPct"])) / defl
            U += (o["preis"] * (1 + o["wertwachstum"]) ** dt) / defl
            if y == o["kaufjahr"]:
                K += (o["preis"] * (1 + o["nkPct"]) * o["ekPct"]) / defl
                Uk += o["preis"] / defl

        cr = []
        for i, o in enumerate(objs):
            c = credit[i]
            AT = (o["preis"] * (1 + o["nkPct"]) * (1 - o["ekPct"]) if y == o["kaufjahr"] else c["AX"]) if aktiv[i] else 0.0
            AU = o["sollzins"] if y < o["kaufjahr"] + o["zinsbindung"] else o["refiZins"]
            AV = AT * AU
            if AT == 0:
                AW = 0.0
            elif y >= o["kaufjahr"] + o["laufzeit"] - 1:
                AW = AT + AV
            else:
                if y < o["kaufjahr"] + o["zinsbindung"]:
                    cap = o["preis"] * (1 + o["nkPct"]) * (1 - o["ekPct"]) * (o["sollzins"] + o["tilgung"])
                elif y == o["kaufjahr"] + o["zinsbindung"]:
                    rest = max(1, o["laufzeit"] - o["zinsbindung"])
                    cap = ((AT / rest if AU == 0 else pmt(AU, rest, AT))
                           if o["laufzeit"] > o["zinsbindung"] else AT + AV)
                else:
                    cap = c["AW"]
                AW = min(AT + AV, cap)
            AX = max(0.0, AT + AV - AW)
            c["AX"], c["AW"] = AX, AW
            cr.append({"AT": AT, "AU": AU, "AV": AV, "AW": AW, "AX": AX})
        I = sum(c["AW"] for c in cr) / defl
        AI = sum(c["AV"] for c in cr) / defl
        restschuld = [c["AX"] / defl for c in cr]
        T = sum(restschuld)

        BZ = num(zus[t] if t < len(zus) else None, 0) + sum(
            num(e.get("betrag")) for e in ereig if e["jahr"] <= y <= (e.get("endjahr") if e.get("endjahr") is not None else e["jahr"]))
        J = D + G - E - F - H - I - BZ
        L = J - K

        M = P["depot0"] if t == 0 else prevP
        rate = depot_renditen[t] if depot_renditen is not None and t < len(depot_renditen) and depot_renditen[t] is not None else dr
        N = M * rate
        Q = P["bank0"] if t == 0 else prevR
        AR = Q * ((1 + P["bankzins"]) / (1 + infl) - 1)
        BV = Q + AR + L
        Z = P["bankMin"]
        O = BV - Z if BV >= Z else -min(max(0.0, M + N), Z - BV)
        Pd = max(0.0, M + N + O)
        R = max(0.0, BV - O)
        S = max(0.0, -BV - max(0.0, M + N))
        cumS += S
        V = U - T
        W = Pd + R + V
        Y = W / ((1 + P["diskont"]) / (1 + infl)) ** t
        AB = F + H + I - G
        AC = 0 if D == 0 else AB / D
        AK = U - prevU - Uk
        AL = P["depot0"] + P["bank0"] if t == 0 else prevW
        AO = D - E - F - BZ
        AM = W - AL - AO - S
        AN = None if (cumS > 0 or AL + AO / 2 <= 0) else AM / (AL + AO / 2)
        AP = W * defl
        AS = None
        if cumS <= 0 and with_irr:
            AS = irr(irr_base + [-AO + W])
        irr_base.append(-AO)

        rows.append({
            "t": t, "jahr": y, "alter": age, "phase": "Erwerb" if erwerb else "Ruhestand",
            "einkommen": D, "lebenskosten": E, "persMiete": F, "mieteinnahmen": G, "eigentuemerkosten": H,
            "schuldendienst": I, "opCashflow": J, "kaufmittel": K, "gesamtCashflow": L,
            "depotAnfang": M, "depotErtrag": N, "depotFluss": O, "depotEnde": Pd,
            "bankAnfang": Q, "bankEnde": R, "ungedeckt": S, "schulden": T, "immoWert": U, "immoEK": V,
            "vermoegen": W, "barwert": Y, "bankMin": Z, "rente": D if age == P["rentenalter"] else None,
            "wohnkosten": AB, "wohnkostenquote": AC, "restschuld": restschuld, "kreditzins": AI, "tilgung": I - AI,
            "immoZuwachs": AK, "startvermoegen": AL, "vermoegensertrag": AM, "jahresrendite": AN, "sparbeitrag": AO,
            "vermoegenNominal": AP, "luecke": cumS, "bankzinsReal": AR, "irr": AS,
            "bankZuDepot": max(0.0, O), "depotZuBank": max(0.0, -O), "bankVorUmbuchung": BV,
            "fehlbetragBank": max(0.0, Z - R), "bruecke": W - AL - AO - AM - S, "zusatzAusgaben": BZ,
            "status": "nicht finanziert" if cumS > 0 else ("gedeckt, Bankminimum unterschritten" if max(0.0, Z - R) > 0 else "gedeckt"),
            "kauf": [i for i, o in enumerate(objs) if aktiv[i] and y == o["kaufjahr"]],
            "kredit": cr,
        })
        prevU, prevW, prevP, prevR = U, W, Pd, R
    return rows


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
        "lebensIRR": last["irr"],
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


def sensitivitaet(plan: dict) -> dict:
    order = [0, 2, 1, 3, 4, 5]
    head = [plan["szenarien"][i]["name"] for i in order]
    grid = []
    for r in plan["renditeBand"]:
        werte = []
        for i in order:
            rows = compute(plan, objekte=szenario_objekte(plan, plan["szenarien"][i]), depot_rendite=r, with_irr=False)
            werte.append(None if rows[-1]["luecke"] > 0 else rows[-1]["vermoegen"])
        grid.append({"rendite": r, "werte": werte})
    return {"head": head, "grid": grid}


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

    def test_extra(monat):
        z = plan.get("zusatzAusgaben") or []
        extra = [num(z[r["t"]] if r["t"] < len(z) else None, 0) + (monat * 12 if r["alter"] >= plan["rentenalter"] else 0) for r in rows]
        return compute(_with(plan, zusatzAusgaben=extra), with_irr=False)[-1]["luecke"] <= 0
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
        rows = compute(q, with_irr=False)
        bei = next((r for r in rows if r["alter"] == a), rows[-1])
        punkte.append({"alter": a, "finanziert": _financed(rows), "vermoegenBeiRente": bei["vermoegen"],
                       "endvermoegen": rows[-1]["vermoegen"], "rente": q["nettorente"]})
    ok = [x for x in punkte if x["finanziert"]]
    return {"punkte": punkte, "fruehester": ok[0]["alter"] if ok else None}


def zusatzbudget_rente(p: dict) -> float | None:
    v = _bisect(lambda x: _financed(compute(_add_extra(p, x * 12, lambda al: al >= p["rentenalter"]), with_irr=False)), 0, 30000)
    return None if math.isnan(v) else v


def kaufjahr_sweep(p: dict, i: int = 0) -> dict:
    def mk(kj):
        return compute(p, objekte=szenario_objekte(p, {"name": "x", "kaufjahr": kj, "ekPct": None, "tilgung": None}, i), with_irr=False)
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
        rows = compute(_add_extra(p, -extra_monat * 12, lambda al: al < alter), with_irr=False)
        return next((r for r in rows if r["alter"] == alter), rows[-1])["vermoegen"]
    rows0 = compute(p, with_irr=False)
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


def _rng(seed: int):
    a = seed & 0xFFFFFFFF

    def imul(x, y):
        return ((x & 0xFFFFFFFF) * (y & 0xFFFFFFFF)) & 0xFFFFFFFF

    def nxt():
        nonlocal a
        a = (a + 0x6D2B79F5) & 0xFFFFFFFF
        t = imul(a ^ (a >> 15), 1 | a)
        t = ((t + imul(t ^ (t >> 7), 61 | t)) & 0xFFFFFFFF) ^ t
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296
    return nxt


def rendite_spanne(p: dict, vol: float = 0.15, pfade: int = 400, seed: int = 7) -> dict:
    """Zufällige reale Depotrenditen, gleiche Plan-Logik je Pfad. Die Eingabe-Rendite gilt als jährliches Wachstum
    (geometrisch): Der Mittelwert der Zufallsjahre liegt um vol²/2 höher, damit der mittlere Verlauf zur Hauptrechnung
    passt (in Life war die Eingabe der arithmetische Mittelwert – der Median lag dadurch spürbar unter der Hauptrechnung)."""
    n = n_years(p)
    rand = _rng(seed)
    mu = p["depotRendite"] + vol * vol / 2

    def gauss():
        return math.sqrt(-2 * math.log(1 - rand())) * math.cos(2 * math.pi * rand())
    allv, ok = [], 0
    for _ in range(pfade):
        rs = [max(-0.6, mu + vol * gauss()) for _ in range(n)]
        rows = compute(p, depot_renditen=rs, with_irr=False)
        allv.append([r["vermoegen"] for r in rows])
        ok += _financed(rows)

    def q(t, f):
        v = sorted(a[t] for a in allv)
        return v[min(len(v) - 1, int(math.floor(f * len(v))))]
    p10 = [q(t, 0.1) for t in range(n)]
    p50 = [q(t, 0.5) for t in range(n)]
    p90 = [q(t, 0.9) for t in range(n)]
    return {"p10": p10, "p50": p50, "p90": p90, "erfolg": ok / pfade, "pfade": pfade,
            "endP10": p10[-1], "endP50": p50[-1], "endP90": p90[-1]}


def what_if(plan: dict, **delta) -> dict:
    q = copy.deepcopy(plan)
    q["netto"] = max(0, plan["netto"] + delta.get("netto", 0))
    q["fixkosten"] = max(0, plan["fixkosten"] + delta.get("fixkosten", 0))
    q["depotRendite"] = plan["depotRendite"] + delta.get("depotRendite", 0)
    q["rentenalter"] = min(plan["endalter"], max(plan["startalter"] + 1, plan["rentenalter"] + delta.get("rentenalter", 0)))
    q["miete"] = max(0, plan["miete"] + delta.get("miete", 0))
    rows = compute(q)
    return {"plan": q, "rows": rows, "a": analyse(q, rows)}
