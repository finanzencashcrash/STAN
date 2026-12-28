"""Zahlenprüfung: Sprachmodelle „rechnen“ gern im Kopf und liegen daneben. Eine Dezimalzahl in Antwort, Datei oder Mail muss
deshalb in dem vorkommen, was das Modell gesehen hat (Nachricht, Dokument, Rechenergebnis), gerundet zählt auch."""

from __future__ import annotations

import re

from ..flaws import proven

TOKEN = re.compile(r"(?<![\w.,:/@-])\d+(?:[.,]\d+)*(?![\w:/@-]|[.,]\d)")
NOT_A_VALUE = re.compile(r"\[[^\]]{1,80}\]|https?://\S+|\b\d{1,2}\.\d{1,2}\.(\d{2,4})?|\b\d{1,2}[.:]\d{2} ?Uhr")


def _values(tok: str) -> list[tuple[float, int]]:
    """Lesarten einer Zahl als (Wert, Nachkommastellen): 1.200 kann 1200 oder 1,2 sein."""
    seps = [c for c in tok if c in ".,"]
    if not seps:
        return [(float(tok), 0)]
    head, tail = re.split(r"[.,](?=[^.,]*$)", tok)
    whole = re.sub(r"[.,]", "", head)
    dec = (float(f"{whole}.{tail}"), len(tail))
    if len(tail) == 3 and len(set(seps)) == 1:
        thousand = (float(whole + tail), 0)
        return [thousand] if len(seps) > 1 else [dec, thousand]
    return [dec]


def unsupported(text: str, seen: str, long_ints: bool = False) -> list[str]:
    """Dezimalzahlen aus text, die sich in seen nicht finden (auch nicht gerundet oder als Prozentwert).
    long_ints: auch ganze Zahlen ab vier Stellen (Referenznummern, Beträge, Jahre)."""
    known, toks, out = None, dict.fromkeys(TOKEN.findall(NOT_A_VALUE.sub(" ", text or ""))), []
    for tok in toks:
        if not re.search(r"[.,]", tok) and not (long_ints and len(tok) >= 4):
            continue
        if known is None:  # was der Text selbst nachweislich richtig ausrechnet, ist belegt
            known = [v for t in TOKEN.findall(seen or "") for v, _ in _values(t)] + proven(text)
        if not any(abs(k * f - v) <= 0.5 * 10 ** -d + 1e-9 for v, d in _values(tok) for k in known for f in (1, 100)):
            out.append(tok)
    return out


FORMAL = re.compile(r"[\wäöüß,;)–-][ \t]+(?:Sie|Ihnen|Ihr|Ihre[mnrs]?)\b")
FORMAL_HINT = ("Darin steht „Sie/Ihnen/Ihr“. Ist damit der Owner gemeint, schreib ihn mit „du“ an und gib die ganze Antwort noch einmal. "
               "Ist es ein Text an andere, bleibt die Anrede dort, wie sie ist: dann wie_zuvor.")


def formal(text: str) -> bool:
    """Großes „Sie“ mitten im Satz, außerhalb von Zitaten: Anrede. Am Satzanfang ist es mehrdeutig und zählt nicht."""
    return bool(FORMAL.search(re.sub(r"„[^“”\"]*[“”\"]", " ", text or "")))


def new_words(text: str, known: str) -> list[str]:
    """Hauptwörter und Namen aus text, für die es in known kein verwandtes Wort gibt (Klausur, wo nur von einem Treffen die Rede ist)."""
    have = set(re.findall(r"[a-zäöüß]{4,}", known.lower()))
    out = []
    for m in re.finditer(r"(?<![.!?] )(?<!^)\b[A-ZÄÖÜ][a-zäöüß]{4,}", text):
        w = m[0].lower()
        if not any(w[:5] == h[:5] or w in h or (len(h) > 4 and h in w) for h in have):
            out.append(m[0])
    return list(dict.fromkeys(out))
