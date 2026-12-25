"""Öffentliche Rechengrößen – recherchiert, nicht erfragt. Stand: 22.12.2026.

Wer etwas davon nicht kennt, soll es auch nicht beantworten müssen. Bei neuen Werten (Rentenanpassung im Juli,
Steuerwerte im Januar, Zinsen) hier aktualisieren. Quellen jeweils am Wert.
"""

STAND = "Dezember 2026"

# Zinsen und Märkte
BAUZINS_10J = 0.040        # Sollzins 10 J. Zinsbindung, Marktdurchschnitt Dez. 2026 ca. 4,0–4,3 % (Commerzbank, von Poll, Interhyp-Vergleiche)
ANSCHLUSSZINS = 0.045      # vorsichtig: Prognosen 4,0–4,5 % (Wüstenrot), danach unbekannt
TILGUNG = 0.02             # übliche Anfangstilgung
TAGESGELD = 0.0225         # Durchschnitt aller Tagesgeldangebote 1.12.2026: 2,24 % (tagesgeldvergleich.net)
INFLATION = 0.025          # langfristig; Bundesbank Dez. 2026: 2,7 % (2026), 3,2 % (2027), 2,6 % (2028), 2,1 % (2029)
RENDITE = {                # real, nach Steuern und Kosten
    "aktien": 0.035,       # Welt-Aktien-ETF: Schätzungen 2,8–3,8 % real netto (Zendepot), brutto real 5–6 %
    "gemischt": 0.02,      # etwa halb Aktien, halb Zinsanlagen
    "konto": round((1 + TAGESGELD) / (1 + INFLATION) - 1, 4),
}
SCHWANKUNG = {"aktien": 0.15, "gemischt": 0.08, "konto": 0.0}  # Auf und Ab pro Jahr; Tagesgeld schwankt nicht wie die Börse
LOHNENTWICKLUNG = 0.03     # nominal, langfristige Annahme (Rentenwert folgt den Löhnen)

# Gesetzliche Rente (DRV)
RENTENWERT = 42.52         # € je Entgeltpunkt ab 1.7.2026 (Rentenwertbestimmungsverordnung 2026)
DURCHSCHNITTSENTGELT = 51944.0   # vorläufig 2026
BBG_RV = 101400.0          # Beitragsbemessungsgrenze RV/AV 2026, jährlich
REGELALTER = 67            # für Jahrgänge ab 1964
ABSCHLAG_MONAT = 0.003     # 0,3 % je Monat früher
ZUSCHLAG_MONAT = 0.005     # 0,5 % je Monat später
RENTE_FRUEHESTENS = 63     # vorgezogene Altersrente bzw. Antragsaltersgrenze bei Beamten; vorher gibt es keine Rente (DRV)
WARTEZEIT_JAHRE = 35       # Versicherungsjahre für die Rente ab 63, sonst erst mit REGELALTER
SCHULZEIT_MAX = 8          # Schule/Studium ab 17 zählt für die 35 Jahre mit, höchstens acht Jahre
RENTENNIVEAU = [(2031, 0.48), (2035, 0.468), (2040, 0.464)]  # Haltelinie bis 2031, danach Rentenversicherungsbericht 2026

# Beamtenversorgung
PENSION_SATZ_JAHR = 0.0179375
PENSION_MAX = 0.7175
PENSION_ABSCHLAG_JAHR = 0.036
PENSION_ABSCHLAG_MAX = 0.144
PKV_BEAMTE_MONAT = 250.0   # grob: Restkosten nach Beihilfe, Annahme

# Sozialversicherung 2026 (Arbeitnehmeranteile)
RV_AN, AV_AN = 0.093, 0.013
KV_AN = 0.073 + 0.0145     # allgemeiner Satz halb + halber Ø-Zusatzbeitrag (2,9 %)
PV_AN = 0.024              # 1,8 % + 0,6 Kinderlosenzuschlag (vorsichtig)
BBG_KV = 69750.0
KV_SELBST_MONAT = 280.0    # Mindestbeitrag freiwillig Versicherter ohne Einkommen: 1.318,33 € × (16,9 % KV + 4,2 % PV) = 278 € (BMG 2026)
KV_RENTNER = 0.073 + 0.0145
PV_RENTNER = 0.042         # Rentner tragen die PV allein (kinderlos 4,2 %)

# Einkommensteuer 2026 (vereinfacht über den Grenzsteuersatz)
GRUNDFREIBETRAG = 12348.0
ZONE2_ENDE = 17799.0       # Annahme (2025: 17.443)
SPITZE_AB = 69879.0
REICH_AB = 277826.0
WERBUNGSKOSTEN = 1230.0
SOLI_FREIGRENZE = 20350.0
BESTEUERUNGSANTEIL_2026 = 0.84   # +0,5 Prozentpunkte je späterem Rentenbeginn, 100 % ab 2058

# Kaufnebenkosten: Grunderwerbsteuer je Land + Notar/Grundbuch ca. 2 % + Makler (Käuferanteil meist 3,57 %)
GRUNDERWERBSTEUER = {
    "baden-württemberg": 0.05, "bayern": 0.035, "berlin": 0.06, "brandenburg": 0.065, "bremen": 0.055,
    "hamburg": 0.055, "hessen": 0.06, "mecklenburg-vorpommern": 0.06, "niedersachsen": 0.05,
    "nordrhein-westfalen": 0.065, "rheinland-pfalz": 0.05, "saarland": 0.065, "sachsen": 0.055,
    "sachsen-anhalt": 0.05, "schleswig-holstein": 0.065, "thüringen": 0.05,
}
NOTAR = 0.02
MAKLER = 0.0357
STAEDTE = {  # häufige Städte -> Land (für „Kiel“, „München“ …)
    "kiel": "schleswig-holstein", "lübeck": "schleswig-holstein", "flensburg": "schleswig-holstein",
    "neumünster": "schleswig-holstein", "hamburg": "hamburg", "berlin": "berlin", "münchen": "bayern",
    "nürnberg": "bayern", "augsburg": "bayern", "köln": "nordrhein-westfalen", "düsseldorf": "nordrhein-westfalen",
    "dortmund": "nordrhein-westfalen", "essen": "nordrhein-westfalen", "bonn": "nordrhein-westfalen",
    "münster": "nordrhein-westfalen", "frankfurt": "hessen", "wiesbaden": "hessen", "stuttgart": "baden-württemberg",
    "karlsruhe": "baden-württemberg", "freiburg": "baden-württemberg", "heidelberg": "baden-württemberg",
    "mannheim": "baden-württemberg", "hannover": "niedersachsen", "braunschweig": "niedersachsen",
    "oldenburg": "niedersachsen", "osnabrück": "niedersachsen", "göttingen": "niedersachsen", "bremen": "bremen",
    "leipzig": "sachsen", "dresden": "sachsen", "chemnitz": "sachsen", "rostock": "mecklenburg-vorpommern",
    "schwerin": "mecklenburg-vorpommern", "potsdam": "brandenburg", "magdeburg": "sachsen-anhalt", "halle": "sachsen-anhalt",
    "erfurt": "thüringen", "jena": "thüringen", "mainz": "rheinland-pfalz", "trier": "rheinland-pfalz",
    "saarbrücken": "saarland",
}
KUERZEL = {"bw": "baden-württemberg", "by": "bayern", "be": "berlin", "bb": "brandenburg", "hb": "bremen",
           "hh": "hamburg", "he": "hessen", "mv": "mecklenburg-vorpommern", "ni": "niedersachsen",
           "nrw": "nordrhein-westfalen", "nw": "nordrhein-westfalen", "rp": "rheinland-pfalz", "sl": "saarland",
           "sn": "sachsen", "st": "sachsen-anhalt", "sh": "schleswig-holstein", "th": "thüringen"}


def nebenkosten(land: str | None) -> float:
    g = GRUNDERWERBSTEUER.get(land or "", 0.055)
    return round(g + NOTAR + MAKLER, 4)


def land_aus(text: str) -> str | None:
    low = text.lower().strip()
    for land in GRUNDERWERBSTEUER:
        if land in low or land.replace("ü", "ue") in low:
            return land
    for stadt, land in STAEDTE.items():
        if stadt in low or stadt.replace("ü", "ue").replace("ö", "oe") in low:
            return land
    for k, land in KUERZEL.items():
        if __import__("re").search(rf"\b{k}\b", low):
            return land
    if "nordrhein" in low or "westfalen" in low:
        return "nordrhein-westfalen"
    return None


def rentenniveau(jahr: int) -> float:
    """Sicherungsniveau im Jahr des Rentenbeginns; nach 2040 konstant (keine amtliche Prognose)."""
    pts = [(2026, 0.48)] + RENTENNIVEAU
    if jahr <= pts[0][0]:
        return pts[0][1]
    for (y0, v0), (y1, v1) in zip(pts, pts[1:]):
        if jahr <= y1:
            return v0 + (v1 - v0) * (jahr - y0) / (y1 - y0)
    return pts[-1][1]
