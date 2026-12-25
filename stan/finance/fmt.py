"""Zahlen für Menschen: 310.000 €, 1,2 Mio. €, 3,5 %."""

from __future__ import annotations


def _de(x: float, d: int = 0) -> str:
    s = f"{x:,.{d}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def eur(x: float | None, exact: bool = False) -> str:
    if x is None:
        return "–"
    a = abs(x)
    if exact or a < 1000:
        return f"{_de(round(x / 10) * 10 if not exact and a >= 100 else x)} €"
    if a >= 1e6:
        return f"{_de(x / 1e6, 1 if a < 1e7 else 0)} Mio. €"
    step = 10 if a < 10000 else 1000  # 1.250 € bleiben 1.250 €, sonst stünde bei Monatsbeträgen etwas anderes da als gerechnet wird
    return f"{_de(round(x / step) * step)} €"


def eur_m(x: float | None) -> str:
    """Monatsbetrag, auf 10 € gerundet."""
    if x is None:
        return "–"
    return f"{_de(round(x / 10) * 10)} €"


def pct(x: float | None, d: int = 0) -> str:
    if x is None:
        return "–"
    return f"{_de(x * 100, d)} %"


def short(x: float) -> str:
    """Achsenbeschriftung: 250k, 1,5 Mio."""
    a = abs(x)
    if a >= 1e6:
        d = 0 if a >= 1e7 or abs(x / 1e6 - round(x / 1e6)) < 1e-9 else 1
        return f"{_de(x / 1e6, d)} Mio"
    if a >= 1e3:
        return f"{_de(x / 1e3)}k"
    return _de(x)
