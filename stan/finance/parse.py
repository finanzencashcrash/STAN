"""Alltagszahlen verstehen: „2.800“, „2,8k“, „36k im Jahr“, „3,5 %“, „in 5 Jahren“, „weiß nicht“."""

from __future__ import annotations

import re

DONT_KNOW = re.compile(r"\b(wei(ß|ss) (ich )?nicht|wei(ß|ss) nicht|keine ahnung|k\.?\s?a\.?|egal|standard|"
                       r"überspring\w*|skip|unklar|kein plan|mir egal|schätz\w*|nimm (einen|den) (standard|richtwert)\w*)\b|^\s*\?+\s*$", re.I)
YES = re.compile(r"^\s*(ja|jo|jep|jup|yes|klar|genau|stimmt|richtig|passt|korrekt|j|y|auf jeden fall|sicher|gerne?)\b", re.I)
NO = re.compile(r"^\s*(nein|nee|ne|nö|no|n|nicht|keine?n?|nix|nichts|null|gar nicht|eher nicht)\b", re.I)
ZERO = re.compile(r"^\s*(0(?![.,]\d)|null|nix|nichts|keine?n?|gar nichts?|nada)\b", re.I)
_NUM = r"(\d{1,3}(?:[.\s]\d{3})+(?:,\d+)?|\d+(?:[.,]\d+)?)"
MULT = {"k": 1e3, "tsd": 1e3, "tausend": 1e3, "t": 1e3, "mio": 1e6, "million": 1e6, "millionen": 1e6, "m": 1e6,
        "mrd": 1e9}


def _to_float(s: str) -> float:
    s = s.replace(" ", "")
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", s):  # 2.800 / 1.234,56
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d+,\d+", s):  # 2,8
        s = s.replace(",", ".")
    elif re.fullmatch(r"\d+\.\d{3}", s):  # 2.800 ohne Zusatz = Tausendertrenner
        s = s.replace(".", "")
    return float(s)


def numbers(text: str) -> list[float]:
    out = []
    for m in re.finditer(_NUM + r"\s*(k|tsd\.?|tausend|t\b|mio\.?|millionen|million|m\b|mrd\.?)?", text.lower()):
        v = _to_float(m.group(1))
        suf = (m.group(2) or "").rstrip(".")
        out.append(v * MULT.get(suf, 1))
    return out


def money(text: str) -> float | None:
    """Ein Geldbetrag (erste Zahl). „0“, „nichts“ = 0."""
    if ZERO.match(text):
        return 0.0
    ns = numbers(text)
    return ns[0] if ns else None


def money_month(text: str) -> float | None:
    """Monatsbetrag; „36k im Jahr“, „jährlich“, „p.a.“ werden durch 12 geteilt."""
    v = money(text)
    if v is None:
        return None
    if re.search(r"\b(im jahr|pro jahr|jährlich|jaehrlich|p\.?\s?a\.?|jahresgehalt|/\s?jahr|per anno|brutto im jahr)\b", text, re.I):
        v /= 12
    return v


def percent(text: str) -> float | None:
    """„3,5 %“, „3.5“, „0,035“ -> 0.035. Zahlen über 1 gelten als Prozent."""
    if ZERO.match(text):
        return 0.0
    ns = numbers(text)
    if not ns:
        return None
    v = ns[0]
    if "%" in text or "prozent" in text.lower() or v > 1:
        v /= 100
    return v


def integer(text: str) -> int | None:
    ns = numbers(text)
    return int(round(ns[0])) if ns else None


def year(text: str, this_year: int, age_now: int | None = None) -> int | None:
    low = text.lower()
    if re.search(r"\b(jetzt|sofort|dieses jahr|heuer|gleich|schon gekauft|habe? (schon )?eine?)\b", low):
        return this_year
    if re.search(r"\bnächstes jahr\b", low):
        return this_year + 1
    m = re.search(r"\bin (\d{1,2}) jahr", low)
    if m:
        return this_year + int(m.group(1))
    m = re.search(r"\bmit (\d{2})\b", low)
    if m and age_now is not None:
        return this_year + max(0, int(m.group(1)) - age_now)
    m = re.search(r"\b(19|20)\d{2}\b", low)
    if m:
        return int(m.group(0))
    return None


def yesno(text: str) -> bool | None:
    if YES.match(text):
        return True
    if NO.match(text):
        return False
    return None


def dont_know(text: str) -> bool:
    return bool(DONT_KNOW.search(text))
