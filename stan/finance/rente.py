"""Rentenschätzung aus dem Gehalt – für alle, die ihre Renteninformation nicht zur Hand haben.

Grob, aber nachvollziehbar: Netto -> Brutto (Steuerklasse I, vereinfacht), Entgeltpunkte pro Jahr, Rentenniveau
beim Rentenbeginn, Abschläge/Zuschläge, dann Netto-Rente nach Kranken-/Pflegeversicherung und Steuer.
Alles in heutigem Geld. Die Renteninformation der DRV ist immer genauer – liegt sie vor, wird sie verwendet.
"""

from __future__ import annotations

from . import assumptions as A


def _marginal(x: float) -> float:
    if x <= A.GRUNDFREIBETRAG:
        return 0.0
    if x <= A.ZONE2_ENDE:
        return 0.14 + (0.2397 - 0.14) * (x - A.GRUNDFREIBETRAG) / (A.ZONE2_ENDE - A.GRUNDFREIBETRAG)
    if x <= A.SPITZE_AB:
        return 0.2397 + (0.42 - 0.2397) * (x - A.ZONE2_ENDE) / (A.SPITZE_AB - A.ZONE2_ENDE)
    return 0.42 if x <= A.REICH_AB else 0.45


def einkommensteuer(zve: float) -> float:
    """Tarif 2026 vereinfacht: Grenzsteuersatz linear zwischen den Eckwerten, numerisch integriert."""
    if zve <= A.GRUNDFREIBETRAG:
        return 0.0
    steps, tax, x = 200, 0.0, A.GRUNDFREIBETRAG
    top = min(zve, A.SPITZE_AB)
    h = (top - x) / steps
    for i in range(steps):
        tax += _marginal(x + (i + 0.5) * h) * h
    if zve > A.SPITZE_AB:
        tax += 0.42 * (min(zve, A.REICH_AB) - A.SPITZE_AB) + 0.45 * max(0.0, zve - A.REICH_AB)
    soli = min(0.055 * tax, 0.119 * max(0.0, tax - A.SOLI_FREIGRENZE))
    return tax + soli


def netto_aus_brutto(brutto: float, beamter: bool = False) -> float:
    if beamter:
        pkv = A.PKV_BEAMTE_MONAT * 12
        zve = max(0.0, brutto - A.WERBUNGSKOSTEN - 36 - pkv * 0.8)
        return brutto - einkommensteuer(zve) - pkv
    rv = min(brutto, A.BBG_RV) * A.RV_AN
    av = min(brutto, A.BBG_RV) * A.AV_AN
    kv = min(brutto, A.BBG_KV) * A.KV_AN
    pv = min(brutto, A.BBG_KV) * A.PV_AN
    zve = max(0.0, brutto - A.WERBUNGSKOSTEN - 36 - rv - kv - pv)
    return brutto - rv - av - kv - pv - einkommensteuer(zve)


def brutto_aus_netto(netto_jahr: float, beamter: bool = False) -> float:
    lo, hi = netto_jahr, netto_jahr * 3 + 50000
    for _ in range(60):
        mid = (lo + hi) / 2
        if netto_aus_brutto(mid, beamter) < netto_jahr:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def netto_rente(brutto_jahr: float, beginn_jahr: int) -> float:
    kvpv = brutto_jahr * (A.KV_RENTNER + A.PV_RENTNER)
    anteil = min(1.0, A.BESTEUERUNGSANTEIL_2026 + 0.005 * max(0, beginn_jahr - 2026))
    zve = max(0.0, brutto_jahr * anteil - 102 - 36 - kvpv)
    return brutto_jahr - kvpv - einkommensteuer(zve)


def rentenbezug(aufhoeren: int, beginn: int, art: str = "angestellt") -> int:
    """Ab welchem Alter die Rente gezahlt wird. Aufhören kann man früher, Geld gibt es frühestens mit 63 und nur mit 35 Jahren, sonst mit 67."""
    if aufhoeren >= A.REGELALTER:
        return aufhoeren
    jahre = aufhoeren - beginn + min(A.SCHULZEIT_MAX, max(0, beginn - 17))
    return max(A.RENTE_FRUEHESTENS, aufhoeren) if art == "beamter" or jahre >= A.WARTEZEIT_JAHRE else A.REGELALTER


def _faktor(bezug: int) -> float:
    monate = (bezug - A.REGELALTER) * 12
    return 1 + monate * (A.ZUSCHLAG_MONAT if monate > 0 else A.ABSCHLAG_MONAT)


def anteil(aufhoeren: int, beginn: int, art: str = "angestellt") -> float:
    """Wie viel von der vollen Rente mit 67 übrig bleibt: weniger Beitragsjahre und Abschlag (später: mehr und Zuschlag)."""
    voll = max(1, A.REGELALTER - beginn)
    return max(0.0, (aufhoeren - beginn) / voll) * _faktor(rentenbezug(aufhoeren, beginn, art))


def schaetzung(*, art: str, netto_monat: float, alter: int, startjahr: int, rentenalter: int,
               arbeitsbeginn: int | None = None, gehaltswachstum: float = 0.03, inflation: float = A.INFLATION,
               renteninfo_brutto: float | None = None) -> dict:
    """Netto-Rente im Monat (heutiges Geld) + Erklärung. art: angestellt | beamter | selbststaendig | rente."""
    ab = arbeitsbeginn if arbeitsbeginn is not None else min(alter, 27 if art == "beamter" else 20)
    bezug = rentenbezug(rentenalter, ab, art)
    beginn = startjahr + max(0, bezug - alter)
    warten = "" if bezug <= rentenalter else (f" Gezahlt wird sie erst ab {bezug}. Bis dahin lebst du vom Ersparten und zahlst die Krankenversicherung "
                                              f"selbst (mindestens etwa {A.KV_SELBST_MONAT:.0f} € im Monat, eingerechnet).")
    if art == "beamter":
        b = brutto_aus_netto(netto_monat * 12, beamter=True)
        jahre = max(0, rentenalter - ab)
        real = (1 + gehaltswachstum) / (1 + inflation) - 1
        letzte = b * (1 + real) ** max(0, rentenalter - alter)
        satz = min(A.PENSION_MAX, A.PENSION_SATZ_JAHR * jahre)
        absch = min(A.PENSION_ABSCHLAG_MAX, A.PENSION_ABSCHLAG_JAHR * max(0, A.REGELALTER - bezug))
        pens = letzte * satz * (1 - absch)
        pkv = A.PKV_BEAMTE_MONAT * 12
        netto = pens - einkommensteuer(max(0.0, pens - 102 - 36 - pkv * 0.8)) - pkv
        return {"monat": max(0.0, netto / 12), "brutto_monat": pens / 12, "bezug": bezug,
                "erklaerung": (f"Pension geschätzt: {jahre} Dienstjahre × 1,79 % = {satz * 100:.1f} % der letzten Bezüge"
                               + (f", Abschlag {absch * 100:.1f} %" if absch else "")).replace(".", ",")
                              + ", nach Steuer und Krankenversicherung." + warten}
    if renteninfo_brutto:
        # Die Renteninformation rechnet mit Beiträgen bis 67. Wer früher aufhört, dem fehlen diese Jahre.
        brutto_67 = renteninfo_brutto * 12 * max(0.0, (rentenalter - ab) / max(1, A.REGELALTER - ab))
        erkl = "Aus deiner Renteninformation" + (f", ohne die Beitragsjahre ab {rentenalter}" if rentenalter < A.REGELALTER else "")
    elif art == "selbststaendig":
        return {"monat": 0.0, "brutto_monat": 0.0, "bezug": rentenalter,
                "erklaerung": "Ohne Einzahlung in die gesetzliche Rente rechne ich mit 0 €; Vorsorge kommt aus dem Ersparten. "
                              f"Für die Krankenversicherung im Ruhestand rechne ich mindestens {A.KV_SELBST_MONAT:.0f} € im Monat ein."}
    else:
        brutto = brutto_aus_netto(netto_monat * 12)
        ep_jahr = min(brutto, A.BBG_RV) / A.DURCHSCHNITTSENTGELT
        vergangen = max(0, alter - ab) * ep_jahr          # Annahme: früher ähnlich verdient
        # Löhne allgemein steigen um denselben Betrag stärker als die Preise, egal welche Inflation angenommen wird
        lohn = (1 + A.LOHNENTWICKLUNG) / (1 + A.INFLATION) * (1 + inflation)
        rel = (1 + gehaltswachstum) / lohn
        cap = A.BBG_RV / A.DURCHSCHNITTSENTGELT
        kuenftig = sum(min(cap, ep_jahr * rel ** k) for k in range(max(0, rentenalter - alter)))
        ep = vergangen + kuenftig
        brutto_67 = ep * A.RENTENWERT * 12
        erkl = (f"Aus deinem Gehalt (ca. {round(brutto / 12, -1):,.0f} € brutto) ergeben sich bis zur Rente ".replace(",", ".")
                + f"{ep:.1f} Entgeltpunkte".replace(".", ","))
    faktor = _faktor(bezug)
    niveau = A.rentenniveau(beginn) / 0.48
    brutto_jahr = brutto_67 * faktor * niveau
    netto = netto_rente(brutto_jahr, beginn)
    teile = [erkl]
    if niveau < 0.999:
        teile.append(f"Rentenniveau bei Rentenbeginn {beginn}: {A.rentenniveau(beginn) * 100:.1f} % statt heute 48 %".replace(".", ","))
    if bezug != A.REGELALTER:
        teile.append(f"{'Zuschlag' if faktor > 1 else 'Abschlag'} {abs(faktor - 1) * 100:.1f} % für Rente mit {bezug}".replace(".", ","))
    teile.append("nach Kranken-/Pflegeversicherung und Steuer")
    return {"monat": max(0.0, netto / 12), "brutto_monat": brutto_jahr / 12, "bezug": bezug, "erklaerung": ", ".join(teile) + "." + warten}
