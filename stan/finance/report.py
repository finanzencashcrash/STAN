"""Ergebnis eines Lebensplans: Kennzahlen, Klartext, Grafik (PNG) und Ein-Seiten-Bericht (PDF).

Alle Zahlen kommen aus engine.py. Keine Einzeljahre im Bericht – nur das, was für Entscheidungen zählt.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from . import engine as E
from .fmt import eur, eur_m, pct, short
from .intake import effective

DISCLAIMER = "Rechenmodell zur Orientierung, keine Anlage- oder Steuerberatung. Alle Beträge in heutiger Kaufkraft."


def summary(plan: dict, defaults: list[str] | None = None) -> dict:
    """Die wichtigsten Kennzahlen (JSON-fähig, gespeichert als Ergebnis)."""
    P = effective(plan)
    rows = E.compute(P)
    a = E.analyse(P, rows)
    ra = E.rente_analyse(P, rows)
    if plan.get("profil"):
        from .advisor import rentenbeginn
        fr = rentenbeginn(plan)[0]
    else:
        fr = E.rentenbeginn_sweep(P)["fruehester"]
    sp = E.rendite_spanne(P, pfade=200)
    bei_t = next((r["t"] for r in rows if r["alter"] == P["rentenalter"]), len(rows) - 1)
    out = {
        "alter": P["startalter"], "rentenalter": P["rentenalter"], "endalter": P["endalter"], "startjahr": P["startjahr"],
        "vermoegenBeiRente": a["vermoegenBeiRente"], "endvermoegen": a["endvermoegenReal"],
        "finanziert": a["finanziert"], "lueckeAlter": a["lueckeJahr"]["alter"] if a["lueckeJahr"] else None,
        "lueckeSumme": rows[-1]["luecke"],
        "ersatzquote": a["ersatzquote"], "renteMonat": a["rente"]["jahresRenteReal"] / 12,
        "rentenCashflowMonat": a["rente"]["cashflow"] / 12,
        "sparMonatStart": rows[0]["sparbeitrag"] / 12, "sparquoteStart": a["sparquoteStart"],
        "zusatzRenteMonat": ra["sichereZusatzrenteMonat"],
        "depotErschoepftAlter": ra["depotErschoepft"]["alter"] if ra["depotErschoepft"] else None,
        "fruehesterRentenbeginn": fr,
        "meilensteine": a["meilensteine"],
        "peakAlter": a["peak"]["alter"], "peak": a["peak"]["vermoegen"],
        "spanne": {"p10Rente": sp["p10"][bei_t], "p50Rente": sp["p50"][bei_t], "p90Rente": sp["p90"][bei_t],
                   "p10Ende": sp["endP10"], "p90Ende": sp["endP90"], "erfolg": sp["erfolg"]},
        "fiAlter": a["fiJahr"]["alter"] if a["fiJahr"] else None,
        "objekte": [], "kaufVsMiete": None, "defaults": defaults or [],
        "annahmen": {"depotRendite": P["depotRendite"], "inflation": P["inflation"],
                     "gehaltswachstum": P["gehaltswachstum"], "bankMin": P["bankMin"]},
        "serie": [_flows(r) for r in rows],
        "renteErklaerung": (plan.get("profil") or {}).get("rente_erklaerung", ""),
        "entnahmeMonat": plan.get("entnahmeMonat") or 0,
        "uebergang": _uebergang(rows, P),
        "events": _events(P, rows),
        "spanneSerie": {"p10": sp["p10"], "p90": sp["p90"]},
    }
    for i, o in enumerate(P["objekte"]):
        if not o["aktiv"]:
            continue
        k = E.objekt_kennzahlen(o)
        frei = next((r["alter"] for r in rows if r["jahr"] > o["kaufjahr"] and r["restschuld"][i] <= 0.5), None)
        out["objekte"].append({"nr": i + 1, "kaufjahr": o["kaufjahr"], "preis": o["preis"], "nutzung": o["nutzung"],
                               "bestand": bool(o.get("bestand")), "kredit": k["kredit"],
                               "rateMonat": k["startschuldendienst"] / 12, "schuldenfreiAlter": frei})
    o1 = P["objekte"][0]
    if o1["aktiv"] and not o1.get("bestand"):
        sz = E.szenarien(P)
        basis = next(s for s in sz if s["name"] == "Kauf Basis")
        out["kaufVsMiete"] = {"delta": basis["delta"], "tragfaehig": not basis["nichtFinanziert"],
                              "bestes": E.kaufjahr_sweep(P)["bestes"]}
    return out


def _flows(r: dict) -> dict:
    """Woher kommt das Geld in diesem Jahr (alles real, €/Jahr)?"""
    aus = r["lebenskosten"] + r["persMiete"] + r["eigentuemerkosten"] + r["schuldendienst"] + r["zusatzAusgaben"]
    zufluss = r["einkommen"] + r["mieteinnahmen"]
    luecke = max(0.0, aus - zufluss)
    depot = min(luecke, r["depotZuBank"]) if luecke > 0 else 0.0
    return {"alter": r["alter"], "bank": r["bankEnde"], "depot": r["depotEnde"], "immo": r["immoEK"],
            "luecke": r["ungedeckt"] > 0,
            "arbeit": r["einkommen"] if r["phase"] == "Erwerb" else 0.0,
            "rente": r["einkommen"] if r["phase"] == "Ruhestand" else 0.0,
            "mieten": r["mieteinnahmen"], "ausDepot": depot, "ausKonto": max(0.0, luecke - depot),
            "ausgaben": aus}


def _uebergang(rows, P) -> dict | None:
    r = next((x for x in rows if x["alter"] == P["rentenalter"]), None)
    if not r:
        return None
    f = _flows(r)
    return {"ausgabenMonat": f["ausgaben"] / 12, "renteMonat": f["rente"] / 12, "mietenMonat": f["mieten"] / 12,
            "ausVermoegenMonat": (f["ausDepot"] + f["ausKonto"]) / 12}


def _events(P, rows) -> list[dict]:
    ev = []
    for i, o in enumerate(P["objekte"]):
        if o["aktiv"] and not o.get("bestand"):
            ev.append({"alter": P["startalter"] + o["kaufjahr"] - P["startjahr"], "text": f"Kauf {i + 1}"})
        if o["aktiv"]:
            fr = next((r["alter"] for r in rows if r["jahr"] > o["kaufjahr"] and r["restschuld"][i] <= 0.5), None)
            if fr:
                ev.append({"alter": fr, "text": "schuldenfrei"})
    leer = next((r for i, r in enumerate(rows) if i and r["depotEnde"] <= 0 < rows[i - 1]["depotEnde"]
                 and r["alter"] >= P["rentenalter"]), None)
    if leer:
        ev.append({"alter": leer["alter"], "text": "Depot leer"})
    return ev


def result_text(s: dict, name: str = "") -> str:
    """Klartext, auch für Menschen ohne Finanzwissen."""
    L = [f"Dein Lebensplan{f' ({name})' if name and name != 'Mein Lebensplan' else ''}, in heutigem Geld gerechnet:"]
    L.append(f"• Mit {s['rentenalter']} hast du voraussichtlich {eur(s['vermoegenBeiRente'])} Vermögen.")
    if s["finanziert"]:
        L.append(f"• Das Geld reicht bis {s['endalter']}. Am Ende bleiben etwa {eur(s['endvermoegen'])}.")
    else:
        L.append(f"• Achtung: Ab etwa {s['lueckeAlter']} reicht das Geld nicht mehr. Bis {s['endalter']} fehlen insgesamt "
                 f"etwa {eur(s['lueckeSumme'])}.")
    L.append(f"• Deine Rente von etwa {eur_m(s['renteMonat'])} im Monat ersetzt rund {pct(s['ersatzquote'])} deines "
             f"letzten Nettos.")
    u = s.get("uebergang")
    if u and s["rentenalter"] > s["alter"]:
        teil = f"Ab {s['rentenalter']} endet dein Arbeitseinkommen. Du brauchst dann etwa {eur_m(u['ausgabenMonat'])} im Monat"
        quellen = [f"Rente {eur_m(u['renteMonat'])}"]
        if u["mietenMonat"] > 1:
            quellen.append(f"Mieteinnahmen {eur_m(u['mietenMonat'])}")
        if u["ausVermoegenMonat"] > 1:
            quellen.append(f"aus deinem Ersparten {eur_m(u['ausVermoegenMonat'])}")
        L.append(f"• {teil}: " + ", ".join(quellen) + ".")
    elif u:
        L.append(f"• Du brauchst etwa {eur_m(u['ausgabenMonat'])} im Monat. Die Rente deckt {eur_m(u['renteMonat'])}"
                 + (f", {eur_m(u['ausVermoegenMonat'])} kommen aus dem Ersparten." if u["ausVermoegenMonat"] > 1 else "."))
    leer = next((e for e in s.get("events", []) if e["text"] == "Depot leer"), None)
    if leer:
        L.append(f"• Dein Depot ist mit etwa {leer['alter']} aufgebraucht" + (", danach reicht das Konto." if s["finanziert"] else "."))
    if s.get("entnahmeMonat"):
        L.append(f"• Wie gewünscht gibst du im Ruhestand zusätzlich etwa {eur_m(s['entnahmeMonat'])} im Monat aus deinem Ersparten "
                 f"aus. Das ist so bemessen, dass es auch bei schlechter Börse in 85 von 100 Fällen bis {s['endalter']} reicht. "
                 f"Läuft es normal, bleibt am Ende eine Reserve übrig, und du kannst später mehr ausgeben.")
    if s["sparMonatStart"] > 0:
        L.append(f"• Heute legst du etwa {eur_m(s['sparMonatStart'])} im Monat zurück, also {pct(s['sparquoteStart'])} "
                 f"deines Nettos.")
    else:
        L.append(f"• Heute gibst du etwa {eur_m(-s['sparMonatStart'])} im Monat mehr aus, als reinkommt.")
    if s["finanziert"] and s["zusatzRenteMonat"] > 0 and not s.get("entnahmeMonat"):
        L.append(f"• In der Rente könntest du zusätzlich etwa {eur_m(s['zusatzRenteMonat'])} im Monat ausgeben, und es "
                 f"reicht trotzdem bis {s['endalter']}.")
    if s["fruehesterRentenbeginn"] and s["fruehesterRentenbeginn"] < s["rentenalter"]:
        L.append(f"• Frühester Rentenbeginn, bei dem das Geld reicht: mit {s['fruehesterRentenbeginn']} "
                 f"(mit Abschlägen auf die Rente).")
    for o in s["objekte"]:
        art = "Bestand" if o["bestand"] else f"Kauf {o['kaufjahr']}"
        frei = f", schuldenfrei mit etwa {o['schuldenfreiAlter']}" if o["schuldenfreiAlter"] else ""
        L.append(f"• Immobilie {o['nr']} ({art}, {eur(o['preis'])}, {o['nutzung'].lower()}): Rate anfangs etwa "
                 f"{eur_m(o['rateMonat'])} im Monat{frei}.")
    kv = s["kaufVsMiete"]
    if kv:
        if not kv["tragfaehig"]:
            L.append("• Kauf gegen Miete: Mit diesem Kauf reicht das Geld nicht. Weiter mieten wäre tragfähiger.")
        else:
            L.append(f"• Kauf gegen Miete: Der Kauf bringt dir bis {s['endalter']} etwa {eur(abs(kv['delta']))} "
                     f"{'mehr' if kv['delta'] >= 0 else 'weniger'} als weiter zu mieten.")
    ms = [m for m in s["meilensteine"] if m["wert"] in (100000, 500000, 1000000)]
    if ms:
        L.append("• Meilensteine: " + ", ".join(f"{eur(m['wert'])} mit {m['alter']}" for m in ms) + ".")
    sp = s["spanne"]
    L.append(f"• Börse schwankt: Bei Rentenbeginn liegt dein Vermögen in 8 von 10 Fällen zwischen {eur(sp['p10Rente'])} "
             f"und {eur(sp['p90Rente'])}. Das Geld reicht in {pct(sp['erfolg'])} der Fälle.")
    an = s["annahmen"]
    from . import assumptions as AS
    if s.get("renteErklaerung"):
        L.append(f"\nSo ist deine Rente gerechnet: {s['renteErklaerung']}")
    L.append(f"{'' if s.get('renteErklaerung') else chr(10)}Annahmen (Stand {AS.STAND}): Rendite {pct(an['depotRendite'], 1)} pro Jahr "
             f"nach Steuern und Inflation, Inflation {pct(an['inflation'], 1)}, Einkommen +{pct(an['gehaltswachstum'], 1)} pro Jahr, "
             f"Bauzins {pct(AS.BAUZINS_10J, 1)}, Notgroschen {eur(an['bankMin'])}.")
    if s["defaults"]:
        L.append("Richtwerte statt deiner Angaben: " + "; ".join(s["defaults"]))
    L.append("\nFrag einfach weiter, zum Beispiel: „Was, wenn ich mit 63 in Rente gehe?“, „Was, wenn ich 300 € mehr spare?“, "
             "„Wie viel brauche ich für 500.000 € mit 50?“, „Lohnt sich die Wohnung?“. „PDF“ schickt dir den Bericht, "
             "„genauer“ fragt weitere Details ab.")
    L.append(DISCLAIMER)
    return "\n".join(L)


# ---------------- Grafik / PDF (PyMuPDF) ----------------
COL = {"bank": (0.18, 0.77, 0.71), "depot": (0.23, 0.53, 1.0), "immo": (0.91, 0.77, 0.42), "red": (0.9, 0.3, 0.3),
       "arbeit": (0.62, 0.62, 0.66), "rente": (0.67, 0.47, 0.95), "mieten": (0.91, 0.77, 0.42)}
FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
         "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf", "/usr/share/fonts/TTF/DejaVuSans.ttf"]


def _font():
    return next((f for f in FONTS if Path(f).exists()), None)


class _Pen:
    def __init__(self, page):
        self.page = page
        self.ff = _font()
        if self.ff:
            page.insert_font(fontname="stan", fontfile=self.ff)

    def text(self, xy, s, size=10, color=(0, 0, 0)):
        if not self.ff:
            s = s.replace("€", "EUR").replace("–", "-").replace("•", "-")
        self.page.insert_text(xy, s, fontsize=size, fontname="stan" if self.ff else "helv", color=color)


def _chart(page, pen, rect, s: dict, dark: bool):
    import pymupdf
    fg = (1, 1, 1) if dark else (0, 0, 0)
    grid = (0.25, 0.25, 0.25) if dark else (0.85, 0.85, 0.85)
    x0, y0, x1, y1 = rect
    ser = s["serie"]
    tops = [max(0, d["bank"]) + max(0, d["depot"]) + max(0, d["immo"]) for d in ser]
    hi = max(max(tops) * 1.15, 1)  # Spanne darf die Balken nicht stauchen, Linien werden oben abgeschnitten
    lo = min([min(0, d["immo"]) for d in ser] + [0])
    span = hi - lo or 1
    def Y(v):
        return y1 - (v - lo) / span * (y1 - y0)
    # Achsenlinien
    import math
    step = 10 ** math.floor(math.log10(span / 4)) if span > 0 else 1
    for m in (1, 2, 2.5, 5, 10):
        if span / (step * m) <= 6:
            step *= m
            break
    v = math.ceil(lo / step) * step
    while v <= hi:
        page.draw_line((x0, Y(v)), (x1, Y(v)), color=grid, width=0.5)
        pen.text((x0 - 46, Y(v) + 3), short(v), 8, fg)
        v += step
    n = len(ser)
    bw = (x1 - x0) / n
    for i, d in enumerate(ser):
        bx = x0 + i * bw
        base = 0.0
        for key in ("bank", "depot", "immo"):
            val = d[key]
            if val > 0:
                page.draw_rect(pymupdf.Rect(bx + bw * 0.1, Y(base + val), bx + bw * 0.9, Y(base)), color=None, fill=COL[key])
                base += val
            elif val < 0:
                page.draw_rect(pymupdf.Rect(bx + bw * 0.1, Y(0), bx + bw * 0.9, Y(val)), color=None, fill=COL["immo"])
        if d["luecke"]:
            page.draw_rect(pymupdf.Rect(bx, y1 + 2, bx + bw, y1 + 6), color=None, fill=COL["red"])
        if d["alter"] % 10 == 0:
            pen.text((bx - 4, y1 + 16), str(d["alter"]), 8, fg)
    # Spanne 10–90 % als Linien
    for key in ("p10", "p90"):
        pts = [(x0 + (i + 0.5) * bw, Y(min(v, hi))) for i, v in enumerate(s["spanneSerie"][key])]
        top = Y(hi) + 0.5
        for a, b in zip(pts, pts[1:]):
            if a[1] > top or b[1] > top:  # oberhalb der Skala nicht zeichnen
                page.draw_line(a, b, color=fg, width=0.6, dashes="[2 2] 0")
    ri = next((i for i, d in enumerate(ser) if d["alter"] == s["rentenalter"]), None)
    if ri is not None:
        xr = x0 + ri * bw
        page.draw_line((xr, y0), (xr, y1), color=COL["red"], width=1)
        pen.text((xr + 3, y0 + 10), f"Rente mit {s['rentenalter']}", 8, COL["red"])
    for k, e in enumerate(s.get("events", [])):
        ei = next((i for i, d in enumerate(ser) if d["alter"] == e["alter"]), None)
        if ei is None:
            continue
        xe = x0 + (ei + 0.5) * bw
        ye = y0 + 24 + (k % 3) * 12
        page.draw_line((xe, ye + 2), (xe, y1), color=fg, width=0.3, dashes="[1 2] 0")
        pen.text((xe + 2, ye), f"{e['text']} ({e['alter']})", 7, fg)
    lx = x0
    for key, lab in (("bank", "Konto"), ("depot", "Depot"), ("immo", "Immobilie (Wert minus Kredit)")):
        page.draw_rect(pymupdf.Rect(lx, y0 - 16, lx + 9, y0 - 7), color=None, fill=COL[key])
        pen.text((lx + 13, y0 - 8), lab, 8, fg)
        lx += 70 if key != "immo" else 0
    pen.text((x1 - 175, y0 - 8), "- - Spanne bei Börsenschwankung", 8, fg)


def _flow_chart(page, pen, rect, s: dict, dark: bool):
    """Woher kommt dein Geld: Arbeit, Rente, Mieten, Entnahme aus Depot/Konto – gegen die Ausgaben (Linie)."""
    import math
    import pymupdf
    fg = (1, 1, 1) if dark else (0, 0, 0)
    grid = (0.25, 0.25, 0.25) if dark else (0.85, 0.85, 0.85)
    x0, y0, x1, y1 = rect
    ser = s["serie"]
    keys = [("arbeit", "Arbeit"), ("rente", "Rente"), ("mieten", "Mieteinnahmen"), ("ausDepot", "aus dem Depot"),
            ("ausKonto", "vom Konto")]
    colors = {"arbeit": COL["arbeit"], "rente": COL["rente"], "mieten": COL["mieten"], "ausDepot": COL["depot"],
              "ausKonto": COL["bank"]}
    hi = max(max(sum(d[k] for k, _ in keys) for d in ser), max(d["ausgaben"] for d in ser), 1) / 12 * 1.1
    def Y(v):
        return y1 - v / hi * (y1 - y0)
    step = 10 ** math.floor(math.log10(hi / 4))
    for m in (1, 2, 2.5, 5, 10):
        if hi / (step * m) <= 5:
            step *= m
            break
    v = 0.0
    while v <= hi:
        page.draw_line((x0, Y(v)), (x1, Y(v)), color=grid, width=0.5)
        pen.text((x0 - 46, Y(v) + 3), short(v) + " €", 8, fg)
        v += step
    n = len(ser)
    bw = (x1 - x0) / n
    for i, d in enumerate(ser):
        bx, base = x0 + i * bw, 0.0
        for k, _ in keys:
            val = d[k] / 12
            if val > 0:
                page.draw_rect(pymupdf.Rect(bx + bw * 0.1, Y(base + val), bx + bw * 0.9, Y(base)), color=None, fill=colors[k])
                base += val
        if d["alter"] % 10 == 0:
            pen.text((bx - 4, y1 + 16), str(d["alter"]), 8, fg)
    pts = [(x0 + (i + 0.5) * bw, Y(d["ausgaben"] / 12)) for i, d in enumerate(ser)]
    for a, b in zip(pts, pts[1:]):
        page.draw_line(a, b, color=COL["red"], width=1.4)
    ri = next((i for i, d in enumerate(ser) if d["alter"] == s["rentenalter"]), None)
    if ri is not None and s["rentenalter"] > s["alter"]:
        xr = x0 + ri * bw
        page.draw_line((xr, y0), (xr, y1), color=COL["red"], width=0.6, dashes="[3 2] 0")
    lx = x0
    for k, lab in keys:
        page.draw_rect(pymupdf.Rect(lx, y0 - 16, lx + 9, y0 - 7), color=None, fill=colors[k])
        pen.text((lx + 13, y0 - 8), lab, 8, fg)
        lx += 13 + len(lab) * 5 + 16
    page.draw_line((lx, y0 - 11), (lx + 14, y0 - 11), color=COL["red"], width=1.4)
    pen.text((lx + 18, y0 - 8), "Ausgaben", 8, fg)


def chart_png(s: dict) -> bytes:
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page(width=900, height=900)
    page.draw_rect(page.rect, color=None, fill=(0, 0, 0))
    pen = _Pen(page)
    pen.text((30, 34), "Dein Vermögen über das Leben (heutiges Geld)", 16, (1, 1, 1))
    end = "Geld reicht bis " + str(s["endalter"]) if s["finanziert"] else f"Lücke ab {s['lueckeAlter']}"
    pen.text((30, 54), f"Mit {s['rentenalter']}: {eur(s['vermoegenBeiRente'])}   ·   {end}", 11, (0.8, 0.8, 0.8))
    _chart(page, pen, (80, 95, 870, 450), s, dark=True)
    pen.text((30, 520), "Woher kommt dein Geld? (pro Monat, heutiges Geld)", 14, (1, 1, 1))
    pen.text((30, 538), "Balken über der roten Linie werden gespart, darunter fehlt Geld.", 9, (0.7, 0.7, 0.7))
    _flow_chart(page, pen, (80, 575, 870, 860), s, dark=True)
    pen.text((30, 885), "Alter", 8, (0.6, 0.6, 0.6))
    png = page.get_pixmap(dpi=144).tobytes("png")
    doc.close()
    return png


def report_pdf(s: dict, name: str) -> bytes:
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    pen = _Pen(page)
    pen.text((40, 52), name or "Lebensplan", 18)
    pen.text((40, 70), f"Stand {date.today().strftime('%d.%m.%Y')} · STAN · {DISCLAIMER}", 7, (0.4, 0.4, 0.4))
    kv = [("Vermögen mit " + str(s["rentenalter"]), eur(s["vermoegenBeiRente"])),
          ("Vermögen mit " + str(s["endalter"]), eur(s["endvermoegen"]) if s["finanziert"] else f"Lücke ab {s['lueckeAlter']}"),
          ("Rente im Monat", f"{eur_m(s['renteMonat'])} ({pct(s['ersatzquote'])} vom letzten Netto)"),
          ("Sparrate heute", f"{eur_m(s['sparMonatStart'])} / Monat ({pct(s['sparquoteStart'])})"),
          (("Aus dem Ersparten im Ruhestand", f"{eur_m(s['entnahmeMonat'])} / Monat zusätzlich") if s.get("entnahmeMonat") else
           ("Zusätzlich in der Rente möglich", f"{eur_m(max(0, s['zusatzRenteMonat']))} / Monat" if s["finanziert"] else "–")),
          ("Frühester Rentenbeginn", f"mit {s['fruehesterRentenbeginn']}" if s["fruehesterRentenbeginn"] else "–"),
          ("Spanne bei Rentenbeginn", f"{eur(s['spanne']['p10Rente'])} bis {eur(s['spanne']['p90Rente'])}"),
          ("Geld reicht in", f"{pct(s['spanne']['erfolg'])} der Börsenverläufe")]
    y = 100
    for i, (k, v) in enumerate(kv):
        x = 40 if i % 2 == 0 else 310
        pen.text((x, y), k, 8, (0.4, 0.4, 0.4))
        pen.text((x, y + 13), v, 11)
        if i % 2 == 1:
            y += 34
    _chart(page, pen, (90, y + 30, 560, y + 230), s, dark=False)
    pen.text((40, y + 270), "Woher kommt dein Geld? (pro Monat)", 10)
    _flow_chart(page, pen, (90, y + 300, 560, y + 440), s, dark=False)
    y += 480
    for o in s["objekte"]:
        frei = f", schuldenfrei mit {o['schuldenfreiAlter']}" if o["schuldenfreiAlter"] else ""
        pen.text((40, y), f"Immobilie {o['nr']}: {'Bestand' if o['bestand'] else 'Kauf ' + str(o['kaufjahr'])}, "
                          f"{eur(o['preis'])}, {o['nutzung']}, Rate {eur_m(o['rateMonat'])}/Monat{frei}", 9)
        y += 14
    if s["kaufVsMiete"]:
        k = s["kaufVsMiete"]
        txt = ("Kauf gegen Miete: nicht tragfähig" if not k["tragfaehig"] else
               f"Kauf gegen Miete: {'+' if k['delta'] >= 0 else '–'}{eur(abs(k['delta']))} bis {s['endalter']}")
        if k.get("bestes"):
            txt += f" · rechnerisch bestes Kaufjahr {k['bestes']['jahr']}"
        pen.text((40, y), txt, 9)
        y += 14
    ms = s["meilensteine"]
    if ms:
        pen.text((40, y + 6), "Meilensteine: " + ", ".join(f"{short(m['wert'])} € mit {m['alter']}" for m in ms), 9)
        y += 20
    an = s["annahmen"]
    from . import assumptions as AS
    lines = [f"Annahmen (Stand {AS.STAND}): Rendite {pct(an['depotRendite'], 1)} real nach Steuern, Inflation {pct(an['inflation'], 1)}, "
             f"Einkommen +{pct(an['gehaltswachstum'], 1)} p.a., Bauzins {pct(AS.BAUZINS_10J, 1)}, Notgroschen {eur(an['bankMin'])}."]
    if s.get("renteErklaerung"):
        lines.append(s["renteErklaerung"])
    if s["defaults"]:
        lines.append("Richtwerte: " + "; ".join(s["defaults"]))
    yy = y + 10
    for ln in lines:
        while ln:
            pen.text((40, yy), ln[:125], 7, (0.3, 0.3, 0.3))
            ln, yy = ln[125:], yy + 11
    data = doc.tobytes()
    doc.close()
    return data
