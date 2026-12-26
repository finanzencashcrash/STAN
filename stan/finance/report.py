"""Ergebnis eines Lebensplans: Kennzahlen, Klartext, Grafik (PNG) und Ein-Seiten-Bericht (PDF).

Alle Zahlen kommen aus engine.py. Keine Einzeljahre im Bericht – nur das, was für Entscheidungen zählt.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import date
from pathlib import Path

from . import engine as E
from .fmt import eur, eur_m, pct, short
from .intake import FORM, art, effective, kauf_index, schwankung, sichere_entnahme, spanne

DISCLAIMER = "Rechenmodell zur Orientierung, keine Anlage- oder Steuerberatung. Alle Beträge in heutiger Kaufkraft."


def bestes_kaufjahr(plan: dict, i: int) -> tuple[dict | None, float]:
    """Rechnerisch bestes Kaufjahr und Endvermögen ohne Kauf. Käufe im hohen Alter zählen nicht, die finanziert keine Bank."""
    kj = E.kaufjahr_sweep(effective(plan), i)
    grenze = max(plan["rentenalter"], plan["startalter"] + 5)
    ok = [x for x in kj["punkte"] if x["finanziert"] and x["alter"] <= grenze]
    return max(ok, key=lambda x: x["endvermoegen"], default=None), kj["referenz"]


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
    vol = schwankung(plan) if plan.get("profil") else 0.15
    sp = spanne(P, vol, 200)
    im_ruhestand = art(plan) == "rente" and bool(plan.get("profil"))
    bezug = max(P["rentenalter"], P.get("bezugsalter") or 0)
    rb = next((r for r in rows if r["alter"] == bezug), rows[-1])
    vor = next((r for r in rows if r["alter"] == P["rentenalter"] - 1), None)
    bei_t = next((r["t"] for r in rows if r["alter"] == P["rentenalter"]), len(rows) - 1)
    out = {
        "alter": P["startalter"], "rentenalter": P["rentenalter"], "endalter": P["endalter"], "startjahr": P["startjahr"],
        "vermoegenBeiRente": a["vermoegenBeiRente"], "endvermoegen": a["endvermoegenReal"],
        "finanziert": a["finanziert"], "lueckeAlter": a["lueckeJahr"]["alter"] if a["lueckeJahr"] else None,
        "lueckeSumme": rows[-1]["luecke"],
        "form": FORM, "bezugsalter": bezug, "schwankung": vol,
        "topf": "Tagesgeld" if (plan.get("profil") or {}).get("anlage") == "konto" and not plan["depot0"] else "Depot",
        "ersatzquote": rb["einkommen"] / vor["einkommen"] if vor and vor["einkommen"] and not im_ruhestand else None,
        "renteMonat": rb["einkommen"] / 12,
        "rentenCashflowMonat": a["rente"]["cashflow"] / 12,
        "sparMonatStart": rows[0]["sparbeitrag"] / 12, "sparquoteStart": a["sparquoteStart"],
        "zusatzRenteMonat": (0 if plan.get("entnahmeMonat") else sichere_entnahme(plan)) if plan.get("profil") else ra["sichereZusatzrenteMonat"],
        "depotErschoepftAlter": ra["depotErschoepft"]["alter"] if ra["depotErschoepft"] else None,
        "fruehesterRentenbeginn": fr,
        "meilensteine": [m for m in a["meilensteine"] if m["alter"] > P["startalter"]],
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
        "uebergang": _uebergang(rows, P["rentenalter"]), "uebergangRente": _uebergang(rows, bezug) if bezug > P["rentenalter"] else None,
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
    ki = kauf_index(P)
    if ki is not None:
        sz = E.szenarien(P, ki)
        basis = next(s for s in sz if s["name"] == "Kauf Basis")
        out["kaufVsMiete"] = {"nr": ki + 1, "ohne": "weiter zu mieten" if P["miete"] and P["objekte"][ki]["nutzung"] == "Selbstnutzung" else "nicht zu kaufen",
                              "delta": basis["delta"], "tragfaehig": not basis["nichtFinanziert"],
                              "bestes": bestes_kaufjahr(plan, ki)[0]}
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


def _uebergang(rows, alter: int) -> dict | None:
    r = next((x for x in rows if x["alter"] == alter), None)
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
        ev.append({"alter": leer["alter"], "text": "Erspartes leer"})
    return ev


def result_text(s: dict, name: str = "") -> str:
    """Klartext, auch für Menschen ohne Finanzwissen: je Frage ein Abschnitt, was nicht zutrifft, fehlt."""
    points = [*_rente(s), *_im_ruhestand(s), *_sparen(s), *_wann_aufhoeren(s), *_immobilien(s), *_chancen(s)]
    return "\n".join([f"Dein Lebensplan{f' ({name})' if name and name != 'Mein Lebensplan' else ''}, in heutigem Geld gerechnet:", *(f"• {x}" for x in points), *_annahmen(s),
                      "\nFrag einfach weiter, zum Beispiel: „Was, wenn ich mit 63 in Rente gehe?“, „Was, wenn ich 300 € mehr spare?“, „Wie viel brauche ich für 500.000 € mit 50?“, "
                      "„Lohnt sich die Wohnung?“. „PDF“ schickt dir den Bericht, „genauer“ fragt weitere Details ab.", DISCLAIMER])


def _sicher(s: dict, sonst: str) -> str:
    return "auch bei schlechter Börse in 85 von 100 Fällen" if s["schwankung"] else sonst


def _rente(s: dict) -> Iterator[str]:
    yield f"Mit {s['rentenalter']} hast du voraussichtlich {eur(s['vermoegenBeiRente'])} Vermögen."
    if s["finanziert"]:
        yield f"Das Geld reicht bis {s['endalter']}. Am Ende bleiben etwa {eur(s['endvermoegen'])}."
    else:
        yield f"Achtung: Ab etwa {s['lueckeAlter']} reicht das Geld nicht mehr. Bis {s['endalter']} fehlen insgesamt etwa {eur(s['lueckeSumme'])}."
    if s["ersatzquote"] and s["renteMonat"] > 0:
        ab = f" ab {s['bezugsalter']}" if s["bezugsalter"] > s["rentenalter"] else ""
        yield f"Deine Rente von etwa {eur_m(s['renteMonat'])} im Monat{ab} ersetzt rund {pct(s['ersatzquote'])} deines letzten Nettos."


def _im_ruhestand(s: dict) -> Iterator[str]:
    """Woraus der Ruhestand bezahlt wird, und wie lange das Ersparte dafür reicht."""
    u = s.get("uebergang")
    if u and s["rentenalter"] > s["alter"]:
        quellen = [f"{was} {eur_m(u[k])}" for was, k in (("Rente", "renteMonat"), ("Mieteinnahmen", "mietenMonat"), ("aus deinem Ersparten", "ausVermoegenMonat")) if u[k] > 1]
        yield (f"Ab {s['rentenalter']} endet dein Arbeitseinkommen. Du brauchst dann etwa {eur_m(u['ausgabenMonat'])} im Monat" + (": " + ", ".join(quellen) if quellen else "") + ".")
        if ur := s.get("uebergangRente"):
            yield (f"Bis {s['bezugsalter']} gibt es noch keine Rente, so lange lebst du vom Ersparten. Danach kommen {eur_m(ur['renteMonat'])} Rente im Monat"
                   + (f" und {eur_m(ur['ausVermoegenMonat'])} aus dem Ersparten." if ur["ausVermoegenMonat"] > 1 else "."))
    elif u:
        yield (f"Du brauchst etwa {eur_m(u['ausgabenMonat'])} im Monat. Die Rente deckt {eur_m(u['renteMonat'])}"
               + (f", {eur_m(u['ausVermoegenMonat'])} kommen aus dem Ersparten." if u["ausVermoegenMonat"] > 1 else "."))
    if leer := next((e for e in s.get("events", []) if e["text"] == "Erspartes leer"), None):
        yield f"Dein {s['topf']} ist mit etwa {leer['alter']} aufgebraucht" + (", danach reicht das Konto." if s["finanziert"] else ".")
    if s.get("entnahmeMonat"):
        yield (f"Wie gewünscht gibst du im Ruhestand zusätzlich etwa {eur_m(s['entnahmeMonat'])} im Monat aus deinem Ersparten aus. Das ist so bemessen, dass es auch bei schlechter Börse in 85 "
               f"von 100 Fällen bis {s['endalter']} reicht. Läuft es normal, bleibt am Ende eine Reserve übrig, und du kannst später mehr ausgeben.")


def _sparen(s: dict) -> Iterator[str]:
    if s["sparMonatStart"] > 0:
        yield f"Heute legst du etwa {eur_m(s['sparMonatStart'])} im Monat zurück, also {pct(s['sparquoteStart'])} deines Nettos."
    else:
        yield f"Heute gibst du etwa {eur_m(-s['sparMonatStart'])} im Monat mehr aus, als reinkommt."
    if s["finanziert"] and s["zusatzRenteMonat"] > 0 and not s.get("entnahmeMonat"):
        yield f"In der Rente könntest du zusätzlich etwa {eur_m(s['zusatzRenteMonat'])} im Monat ausgeben, und es reicht {_sicher(s, 'trotzdem')} bis {s['endalter']}."


def _wann_aufhoeren(s: dict) -> Iterator[str]:
    frueh, geplant = s["fruehesterRentenbeginn"], s["rentenalter"]
    if frueh and frueh < geplant:
        yield f"Aufhören zu arbeiten könntest du frühestens mit {frueh}, dann reicht das Geld {_sicher(s, 'gerade noch')} bis {s['endalter']}."
    elif frueh and frueh > geplant:
        yield (f"Mit {geplant} aufzuhören ist knapp. Sicherer wäre es mit {frueh}, dann reicht das Geld " + ("in 85 von 100 Börsenverläufen " if s["schwankung"] else "") + f"bis {s['endalter']}.")
    if s["finanziert"] and s["spanne"]["erfolg"] < 0.7:
        yield f"Vorsicht: Bei schwankender Börse reicht das Geld nur in {pct(s['spanne']['erfolg'])} der Fälle bis {s['endalter']}. Der Plan ist knapp."


def _immobilien(s: dict) -> Iterator[str]:
    for o in s["objekte"]:
        art = "Bestand" if o["bestand"] else f"Kauf {o['kaufjahr']}"
        frei = f", schuldenfrei mit etwa {o['schuldenfreiAlter']}" if o["schuldenfreiAlter"] else ""
        nutzung = "selbst bewohnt" if o["nutzung"] == "Selbstnutzung" else o["nutzung"].lower()
        yield f"Immobilie {o['nr']} ({art}, {eur(o['preis'])}, {nutzung}): Rate anfangs etwa {eur_m(o['rateMonat'])} im Monat{frei}."
    if not (kv := s["kaufVsMiete"]):
        return
    mieten = "mieten" in kv["ohne"]
    if kv["tragfaehig"]:
        yield (f"{'Kauf gegen Miete' if mieten else 'Lohnt sich der Kauf?'}: Immobilie {kv['nr']} bringt dir bis {s['endalter']} etwa "
               f"{eur(abs(kv['delta']))} {'mehr' if kv['delta'] >= 0 else 'weniger'} als {kv['ohne']}.")
    else:
        yield f"Lohnt sich der Kauf? Mit Immobilie {kv['nr']} reicht das Geld nicht. {'Weiter mieten' if mieten else 'Nicht kaufen'} wäre tragfähiger."


def _chancen(s: dict) -> Iterator[str]:
    if ms := [m for m in s["meilensteine"] if m["wert"] in (100000, 500000, 1000000)]:
        yield "Meilensteine: " + ", ".join(f"{eur(m['wert'])} mit {m['alter']}" for m in ms) + "."
    if s["schwankung"]:
        sp = s["spanne"]
        spanne = (f"Wenn du aufhörst zu arbeiten, liegt dein Vermögen in 8 von 10 Fällen zwischen {eur(sp['p10Rente'])} und {eur(sp['p90Rente'])}. " if s["rentenalter"] > s["alter"] else "")
        yield f"Börse schwankt: {spanne}Das Geld reicht in {pct(sp['erfolg'])} der Fälle."


def _annahmen(s: dict) -> Iterator[str]:
    from . import assumptions as AS
    an = s["annahmen"]
    if s.get("renteErklaerung"):
        yield f"\nSo ist deine Rente gerechnet: {s['renteErklaerung']}"
    yield (f"{'' if s.get('renteErklaerung') else chr(10)}Annahmen (Stand {AS.STAND}): Rendite {pct(an['depotRendite'], 1)} pro Jahr nach Steuern und Inflation, "
           f"Inflation {pct(an['inflation'], 1)}, Einkommen +{pct(an['gehaltswachstum'], 1)} pro Jahr, Bauzins {pct(AS.BAUZINS_10J, 1)}, Notgroschen {eur(an['bankMin'])}.")
    if any(not o["bestand"] for o in s["objekte"]):
        yield "Kaufpreise sind in heutigem Geld. Bis zum Kauf rechne ich mit 3 % Preisanstieg im Jahr."
    if s["defaults"]:
        yield "Richtwerte statt deiner Angaben: " + "; ".join(s["defaults"])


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


    def wrap(self, s, size, width) -> list[str]:
        """Umbruch zwischen Wörtern nach echter Breite."""
        import pymupdf
        font = pymupdf.Font(fontfile=self.ff) if self.ff else pymupdf.Font("helv")
        out, line = [], ""
        for w in s.replace(" €", "\u00a0€").replace(" %", "\u00a0%").split(" "):
            if line and font.text_length(f"{line} {w}", size) > width:
                out.append(line)
                line = w
            else:
                line = f"{line} {w}".strip()
        return [*out, line] if line else out


class Diagramm:
    """Ein Balkendiagramm über die Lebensjahre: Achse, gestapelte Balken, Linien, Beschriftung."""

    def __init__(self, page, pen, rect, serie: list[dict], hi: float, lo: float, dark: bool):
        self.page, self.pen, self.serie, self.hi, self.lo = page, pen, serie, hi, lo
        self.x0, self.y0, self.x1, self.y1 = rect
        self.fg, self.grid = ((1, 1, 1), (0.25, 0.25, 0.25)) if dark else ((0, 0, 0), (0.85, 0.85, 0.85))
        self.breite = (self.x1 - self.x0) / len(serie)

    def y(self, wert: float) -> float:
        return self.y1 - (wert - self.lo) / ((self.hi - self.lo) or 1) * (self.y1 - self.y0)

    def x(self, i: float) -> float:
        return self.x0 + i * self.breite

    def achse(self, linien: int, einheit: str = "") -> None:
        spanne = self.hi - self.lo or 1
        zehner = 10 ** math.floor(math.log10(spanne / 4))
        schritt = next(zehner * m for m in (1, 2, 2.5, 5, 10) if spanne / (zehner * m) <= linien or m == 10)
        wert = math.ceil(self.lo / schritt) * schritt
        while wert <= self.hi:
            self.page.draw_line((self.x0, self.y(wert)), (self.x1, self.y(wert)), color=self.grid, width=0.5)
            self.pen.text((self.x0 - 46, self.y(wert) + 3), short(wert) + einheit, 8, self.fg)
            wert += schritt
        for i, d in enumerate(self.serie):
            if d["alter"] % 10 == 0:
                self.pen.text((self.x(i) - 4, self.y1 + 16), str(d["alter"]), 8, self.fg)

    def feld(self, *ecken: float, farbe) -> None:
        import pymupdf
        self.page.draw_rect(pymupdf.Rect(*ecken), color=None, fill=farbe)

    def balken(self, i: int, werte: list[tuple[float, tuple]]) -> None:
        """Werte übereinander gestapelt, negative hängen unter der Nulllinie."""
        links, rechts, unten = self.x(i) + self.breite * 0.1, self.x(i) + self.breite * 0.9, 0.0
        for wert, farbe in werte:
            if wert > 0:
                self.feld(links, self.y(unten + wert), rechts, self.y(unten), farbe=farbe)
                unten += wert
            elif wert < 0:
                self.feld(links, self.y(0), rechts, self.y(wert), farbe=farbe)

    def linie(self, werte: list[float], **stil) -> None:
        """Oberhalb der Skala wird nicht gezeichnet."""
        punkte = [(self.x(i + 0.5), self.y(min(v, self.hi))) for i, v in enumerate(werte)]
        for a, b in zip(punkte, punkte[1:]):
            if max(a[1], b[1]) > self.y(self.hi) + 0.5:
                self.page.draw_line(a, b, **stil)

    def jahr(self, alter: int) -> int | None:
        return next((i for i, d in enumerate(self.serie) if d["alter"] == alter), None)

    def legende(self, x: float, text: str, farbe) -> None:
        self.feld(x, self.y0 - 16, x + 9, self.y0 - 7, farbe=farbe)
        self.pen.text((x + 13, self.y0 - 8), text, 8, self.fg)


def _chart(page, pen, rect, s: dict, dark: bool):
    """Woraus das Vermögen besteht. Die Spanne bei Börsenschwankung darf die Balken nicht stauchen, sie wird oben abgeschnitten."""
    serie = s["serie"]
    d = Diagramm(page, pen, rect, serie, dark=dark, lo=min([min(0, x["immo"]) for x in serie] + [0]),
                 hi=max(max(sum(max(0, x[k]) for k in ("bank", "depot", "immo")) for x in serie) * 1.15, 1))
    d.achse(6)
    for i, x in enumerate(serie):
        d.balken(i, [(x[k], COL[k] if x[k] > 0 else COL["immo"]) for k in ("bank", "depot", "immo")])
        if x["luecke"]:
            d.feld(d.x(i), d.y1 + 2, d.x(i + 1), d.y1 + 6, farbe=COL["red"])
    for key in ("p10", "p90") if s["schwankung"] else ():
        d.linie(s["spanneSerie"][key], color=d.fg, width=0.6, dashes="[2 2] 0")
    if (ri := d.jahr(s["rentenalter"])) is not None:
        page.draw_line((d.x(ri), d.y0), (d.x(ri), d.y1), color=COL["red"], width=1)
        pen.text((d.x(ri) + 3, d.y0 + 10), f"{'Rente' if s['bezugsalter'] <= s['rentenalter'] else 'Arbeitsende'} mit {s['rentenalter']}", 8, COL["red"])
    for k, e in enumerate(s.get("events", [])):
        if (ei := d.jahr(e["alter"])) is not None:
            x, y = d.x(ei + 0.5), d.y0 + 24 + (k % 3) * 12
            page.draw_line((x, y + 2), (x, d.y1), color=d.fg, width=0.3, dashes="[1 2] 0")
            pen.text((x + 2, y), f"{e['text']} ({e['alter']})", 7, d.fg)
    for k, (key, text) in enumerate((("bank", "Konto"), ("depot", s["topf"]), ("immo", "Immobilie (Wert minus Kredit)"))):
        d.legende(d.x0 + 70 * k, text, COL[key])
    if s["schwankung"]:
        pen.text((d.x1 - 175, d.y0 - 8), "- - Spanne bei Börsenschwankung", 8, d.fg)


def _flow_chart(page, pen, rect, s: dict, dark: bool):
    """Woher kommt dein Geld: Arbeit, Rente, Mieten, Entnahme aus Depot/Konto – gegen die Ausgaben (Linie)."""
    serie = s["serie"]
    quellen = [("arbeit", "Arbeit", COL["arbeit"]), ("rente", "Rente", COL["rente"]), ("mieten", "Mieteinnahmen", COL["mieten"]),
               ("ausDepot", "vom Tagesgeld" if s["topf"] == "Tagesgeld" else "aus dem Depot", COL["depot"]), ("ausKonto", "vom Konto", COL["bank"])]
    d = Diagramm(page, pen, rect, serie, dark=dark, lo=0, hi=max(max(sum(x[k] for k, *_ in quellen) for x in serie), max(x["ausgaben"] for x in serie), 1) / 12 * 1.1)
    d.achse(5, " €")
    for i, x in enumerate(serie):
        d.balken(i, [(max(0, x[k]) / 12, farbe) for k, _, farbe in quellen])
    d.linie([x["ausgaben"] / 12 for x in serie], color=COL["red"], width=1.4)
    if (ri := d.jahr(s["rentenalter"])) is not None and s["rentenalter"] > s["alter"]:
        page.draw_line((d.x(ri), d.y0), (d.x(ri), d.y1), color=COL["red"], width=0.6, dashes="[3 2] 0")
    x = d.x0
    for _, text, farbe in quellen:
        d.legende(x, text, farbe)
        x += 13 + len(text) * 5 + 16
    page.draw_line((x, d.y0 - 11), (x + 14, d.y0 - 11), color=COL["red"], width=1.4)
    pen.text((x + 18, d.y0 - 8), "Ausgaben", 8, d.fg)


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
          ("Rente im Monat" + (f" ab {s['bezugsalter']}" if s["bezugsalter"] > s["rentenalter"] else ""),
           eur_m(s["renteMonat"]) + (f" ({pct(s['ersatzquote'])} vom letzten Netto)" if s["ersatzquote"] else "")),
          ("Sparrate heute", f"{eur_m(s['sparMonatStart'])} / Monat ({pct(s['sparquoteStart'])})"),
          (("Aus dem Ersparten im Ruhestand", f"{eur_m(s['entnahmeMonat'])} / Monat zusätzlich") if s.get("entnahmeMonat") else
           ("Zusätzlich in der Rente möglich", f"{eur_m(max(0, s['zusatzRenteMonat']))} / Monat" if s["finanziert"] else "–")),
          ("Frühestens aufhören", f"mit {s['fruehesterRentenbeginn']}" if s["fruehesterRentenbeginn"] else "–"),
          *([("Spanne bei Rentenbeginn", f"{eur(s['spanne']['p10Rente'])} bis {eur(s['spanne']['p90Rente'])}"),
             ("Geld reicht in", f"{pct(s['spanne']['erfolg'])} der Börsenverläufe")] if s["schwankung"] else [])]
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
        txt = (f"Kauf Immobilie {k['nr']}: nicht tragfähig" if not k["tragfaehig"] else
               f"Kauf Immobilie {k['nr']}: {'+' if k['delta'] >= 0 else '–'}{eur(abs(k['delta']))} bis {s['endalter']} gegenüber {'Miete' if 'mieten' in k['ohne'] else 'keinem Kauf'}")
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
        for part in pen.wrap(ln, 7, 515):
            if yy > 815:  # viele Immobilien oder lange Erklärung: weiter auf der nächsten Seite statt unten herausfallen
                pen = _Pen(doc.new_page(width=595, height=842))
                yy = 50
            pen.text((40, yy), part, 7, (0.3, 0.3, 0.3))
            yy += 11
    data = doc.tobytes()
    doc.close()
    return data
