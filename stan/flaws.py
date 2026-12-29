"""Was an einem Text nachweislich falsch ist, ohne dass ihn jemand liest: Kauderwelsch, Endlosschleifen, falsche Wochentage, Rechenfehler, Doppeltes, Halbes.

Nur Nachrechenbares. Ob ein Text gut ist, den Auftrag trifft und an den Richtigen geht, beurteilt das Modell (services/quality.py). Alles hier kostet Millisekunden
und läuft deshalb bei jeder Ausgabe mit: garbled schon beim Schreiben (llm/client.py), measured vor dem Abschicken.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from itertools import product

from .util import BERLIN

log = logging.getLogger("stan.flaws")

# ---------------- Kaputt geschrieben ----------------
MARKS = re.compile(r"<\|[a-z_]{2,20}\|>|</?(?:think|tool_call|tool_response)>|\[/?INST\]")  # Steuerzeichen des Modells
FOREIGN = re.compile("[\u0400-\u04ff\u0590-\u06ff\u0900-\u0dff\u0e00-\u0e7f\u1100-\u11ff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+")
MOJIBAKE = re.compile("Ã[¤¶¼„–œŸ©¨]|â€[œž“”™\u009c\u009d\u0093]|\ufffd")
STUTTER = re.compile(r"\b(\w{2,})(?:[ ,]+\1\b){5,}")


def _units(text: str) -> list[str]:
    return [" ".join(x.split()) for x in re.split(r"\n+|(?<=[.!?…])\s+", text) if re.search(r"[^\W\d_]{2}", x)]


def _period(s: str, times: int) -> str:
    """Zeichengenau dasselbe Stück, times-mal hintereinander am Ende. Findet auch Schleifen ohne Satzzeichen, etwa mitten in einem Datensatz."""
    key, end = s[-24:], len(s) - 1
    for _ in range(4):
        at = s.rfind(key, 0, end)
        if at < 0:
            return ""
        p = len(s) - len(key) - at
        if p * times > len(s):
            return ""
        block = s[-p:]
        if p >= 4 and p * times >= 160 and s.endswith(block * times) and re.search(r"[^\W\d_]{3}", block):
            return " ".join(block.split())[:80]
        end = at + len(key) - 1
    return ""


def once(text: str) -> str:
    """Eine Schleife am Ende zusammengestrichen: Das Wiederholte bleibt einmal stehen."""
    for p in range(4, min(2000, len(text) // 3)):
        block = text[-p:]
        if text.endswith(block * 3):
            while text.endswith(block * 2):
                text = text[:-p]
            return text
    xs, seen = [], {}
    for x in text.splitlines():
        key = " ".join(x.split())
        seen[key] = seen.get(key, 0) + 1
        if len(key) < 12 or seen[key] <= 1:
            xs.append(x)
    return "\n".join(xs)


def looping(text: str, times: int = 4) -> str:
    """Schreibt es am Ende immer wieder dasselbe? Leer oder das, was sich wiederholt. Für den Text, wie er gerade wächst: Nur das Ende zählt."""
    tail = text[-6000:]
    if again := _period(tail, times + 1):
        return again
    if m := STUTTER.search(tail):
        return m[0][:80]
    xs = _units(tail)
    if len(xs) > 1 and not re.search(r"[.!?…]\s*$|\n\s*$", tail):
        xs = xs[:-1]  # wird gerade erst geschrieben
    for k in range(1, 9):
        if len(xs) >= k * times and len("".join(xs[-k:])) >= 12:
            block = xs[-k:]
            if all(xs[-k * (n + 1):len(xs) - k * n] == block for n in range(1, times)):
                return " ".join(block)[:80]
    return ""


def garbled(text: str, seen: str = "", share: float = 0.1) -> str:
    """Technisch misslungen, leer = in Ordnung. seen: was dem Modell vorlag. Was dort schon so stand, hat es nur wiedergegeben. share: ab welchem Anteil fremder Schrift es wohl Absicht ist."""
    if m := MARKS.search(text):
        return f"Steuerzeichen „{m[0]}“" if m[0] not in seen else ""
    if (m := MOJIBAKE.search(text)) and m[0] not in seen:
        return f"kaputte Umlaute „{m[0]}“"
    if again := looping(text):
        return f"dreht sich im Kreis: „{again}“"
    if FOREIGN.search(text):
        letters = len(re.findall(r"[^\W\d_]", text))
        for line in text.splitlines():  # ein fremdes Wort mitten in einem lateinischen Satz ist ein Ausrutscher, eine Übersetzung steht für sich
            for m in FOREIGN.finditer(line):
                if m[0] not in seen and len(m[0]) <= 6 and len("".join(FOREIGN.findall(text))) < share * letters and re.search(r"[a-zäöüß]{3}", line):
                    return f"fremde Schriftzeichen „{m[0]}“"
    return ""


def strays(text: str, seen: str = "") -> list[str]:
    """Die Sätze, in denen einzelne fremde Schriftzeichen oder kaputte Umlaute stehen, wörtlich."""
    return [x for x in re.split(r"\n+|(?<=[.!?…])\s+", text) if any(m[0] not in seen for rx in (FOREIGN, MOJIBAKE) for m in rx.finditer(x))]


def not_text(text: str) -> str:
    """Ein Text war gefragt, gekommen ist nichts oder ein Datensatz. Leer = in Ordnung."""
    text = re.sub(r"^```\w*\n?|```$", "", text.strip()).strip()
    if not text or text in ("null", "None", "undefined"):
        return "leere Antwort"
    if not re.match(r'\{\s*("|\}|$)|\[\s*([{"\[\]]|$)', text):
        return ""
    try:
        return "Datensatz statt Text" if json.loads(text) else "leere Antwort"
    except ValueError:
        return "abgebrochener Datensatz" if re.match(r'\{\s*"\w+"\s*:', text) and not text.endswith("}") else ""


def fits(d, schema: dict) -> str:
    """Hat der Datensatz die verlangte Form? Leer = ja, sonst was fehlt. Die Grammatik des Modellservers sorgt schon dafür; hier fällt auf, wenn sie einmal nicht greift."""
    if options := schema.get("oneOf") or schema.get("anyOf"):
        meant = [s for s in options if isinstance(d, dict) and all(d.get(k) == p["const"] for k, p in (s.get("properties") or {}).items() if "const" in p)]
        found = [fits(d, s) for s in meant or options]
        return "" if "" in found else found[0]
    if "const" in schema and d != schema["const"]:
        return f"{d!r} statt {schema['const']!r}"
    if "enum" in schema and d not in schema["enum"]:
        return f"{str(d)[:40]!r} steht nicht zur Wahl"
    kind = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float)}.get(schema.get("type")) if isinstance(schema.get("type"), str) else None
    if kind and (not isinstance(d, kind) or isinstance(d, bool) and kind is not bool):
        return f"{str(d)[:40]!r} ist kein {schema['type']}"
    if isinstance(d, dict):
        if missing := [k for k in schema.get("required") or [] if k not in d]:
            return f"{missing[0]} fehlt"
        return next((f"{k}: {why}" for k, s in (schema.get("properties") or {}).items() if k in d and (why := fits(d[k], s))), "")
    if isinstance(d, list) and isinstance(schema.get("items"), dict):
        return next((why for x in d if (why := fits(x, schema["items"]))), "")
    return ""


def strings(d) -> list[str]:
    """Alle Texte in einem Datensatz."""
    if isinstance(d, str):
        return [d]
    return [x for v in (d.values() if isinstance(d, dict) else d if isinstance(d, list) else ()) for x in strings(v)]


def texts(d, schema: dict) -> list[tuple[str, int]]:
    """Alle Felder mit freiem Text und wie lang sie sein dürfen. Auswahlfelder, Kennungen und Datumsangaben prüft schon das Schema."""
    if isinstance(d, dict):
        return [x for k, v in d.items() for x in texts(v, (schema.get("properties") or {}).get(k) or {})]
    if isinstance(d, list):
        return [x for v in d for x in texts(v, schema.get("items") or {})]
    return [(d, schema.get("maxLength") or 0)] if isinstance(d, str) and d.strip() and not {"enum", "const", "pattern"} & schema.keys() else []


def without_marks(text: str) -> str:
    """Letzte Rettung, wenn auch der dritte Anlauf Steuerzeichen enthält: Alles dahinter gehört nicht mehr zur Antwort."""
    if m := re.search(r"<\|(?:im_end|endoftext|im_start|eot_id|end_of_text)\|>", text):
        text = text[:m.start()]
    return MARKS.sub("", text).strip()


# ---------------- Nachrechnen ----------------
DAYS = ("montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag")
_DAY = {d: i for i, d in enumerate(DAYS)} | {d[:2]: i for i, d in enumerate(DAYS)} | {"sonnabend": 5} \
    | {d: i for i, d in enumerate(("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))}
_MONTH = {m: i for i, m in enumerate(("januar", "februar", "märz", "april", "mai", "juni", "juli", "august", "september", "oktober", "november", "dezember"), 1)} \
    | {m: i for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"), 1)} \
    | {"jan": 1, "feb": 2, "mär": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9, "okt": 10, "nov": 11, "dez": 12}
_WD = "|".join(sorted((k for k in _DAY if len(k) > 2), key=len, reverse=True)) + r"|(?-i:Mo|Di|Mi|Do|Fr|Sa|So)\b"
_MO = "|".join(sorted(_MONTH, key=len, reverse=True))
_DATE = rf"(?P<d>\d{{1,2}})\.\s?(?:(?P<m>\d{{1,2}})\.(?:\s?(?P<y>\d{{4}}|\d{{2}})\b)?|(?P<mo>{_MO})\b\.?(?:\s(?P<y2>\d{{4}})\b)?)"
_ENGLISH = rf"(?:(?P<ed>\d{{1,2}})(?:st|nd|rd|th)?\s(?P<em>{_MO})|(?P<em2>{_MO})\s(?P<ed2>\d{{1,2}})(?:st|nd|rd|th)?),?\s(?P<ey>\d{{4}})\b"
BEFORE = re.compile(rf"\b(?P<w>{_WD})\.?[\s,|(*]{{1,5}}(?:(?:de[nmr]|the|am)\s)?(?:{_DATE}|{_ENGLISH})", re.I)
BEHIND = re.compile(rf"\b{_DATE}\s?(?:[(|]\s?|,?\s(?:einem|ein|der|dem|also)\s|,\s)(?P<w>{_WD})(?!\.?[\s,|(]*(?:de[nmr]\s)?\d)", re.I)
SPAN = re.compile(rf"\b(?P<a>\d{{1,2}})\.\s?(?:(?P<am>\d{{1,2}})\.|(?P<amo>{_MO})\b\.?)?(?:\s?\d{{4}})?\s*(?:bis(?:\s(?:zum|einschließlich))?|[-–])\s*{_DATE}(?:,?\s?(?:also|das sind|sind das|sind es|das macht|macht das|insgesamt|=|\()\s?)+(?P<n>\d{{1,3}})\s(?P<u>Tage|Nächte|Wochen)", re.I)


def _on(m: re.Match, today: date) -> list[date]:
    """Der gemeinte Tag. Ohne Jahr: der nächstliegende."""
    g = m.groupdict()
    d, mo, y = int(g["d"] or g.get("ed") or g.get("ed2")), g["m"] or g["mo"] or g.get("em") or g.get("em2"), g["y"] or g["y2"] or g.get("ey")
    mo = int(mo) if mo.isdigit() else _MONTH[mo.lower()]
    years = [int(y) + (2000 if len(y) == 2 else 0)] if y else [today.year - 1, today.year, today.year + 1]
    out = []
    for yy in years:
        try:
            out.append(date(yy, mo, d))
        except ValueError:
            continue
    return out if y else sorted(out, key=lambda x: abs((x - today).days))[:1]


def wrong_days(text: str, seen: str = "", today: date | None = None) -> list[str]:
    """Wochentage, die nicht zum Datum passen. Steht es so in der Quelle, ist es nicht das Versehen des Modells."""
    today, out = today or datetime.now(BERLIN).date(), []
    for rx in (BEFORE, BEHIND):
        for m in rx.finditer(text):
            on, said = _on(m, today), _DAY[m["w"].lower().rstrip(".")]
            if m[0] in seen or "|" in m[0] and rx is BEFORE and re.search(r"\d\.?\s*\|\s*$", text[:m.start()]):  # Tabelle mit Datum vor dem Tag: Er gehört zur Zelle davor
                continue
            if not on:
                out.append(f"„{m[0]}“: dieses Datum gibt es nicht")
            elif on[0].weekday() != said:
                out.append(f"„{m[0]}“: der {on[0]:%d.%m.%Y} ist ein {DAYS[on[0].weekday()].capitalize()}")
    for m in SPAN.finditer(text):
        end, mo = _on(m, today), m["am"] or m["amo"]
        try:
            a = end[0].replace(day=int(m["a"]), **({"month": int(mo) if mo.isdigit() else _MONTH[mo.lower()]} if mo else {}))
        except (IndexError, ValueError):
            continue
        n = ((end[0] - a).days + 366) % 366 if end[0] < a else (end[0] - a).days
        said, unit = int(m["n"]), m["u"].lower()
        if m[0] not in seen and not (abs(said * 7 - n) <= 6 if unit == "wochen" else said in (n, n + 1)):
            out.append(f"„{m[0]}“: das sind {n // 7 or 1} Wochen" if unit == "wochen" else f"„{m[0]}“: das sind {n + 1} Tage, {n} Nächte")
    return list(dict.fromkeys(out))


_NUM = r"(?<![\w.,])[-−]?\d+(?:[.,]\d+)*"
_UNIT = r"(?:\s?(?:€|EUR|Euro|[kKM]?[gmlWh]{1,3}|Stück|Stunden|Std\.?|Tage|Wochen|Monate|Jahre|Personen|Seiten|Punkte|Minuten|min|h|x)(?![\w/]))?"
_THING = rf"(?:{_UNIT}(?:\s[^\W\d_]{{2,20}}\.?){{1,2}}|{_UNIT})"  # „3 Nächte“, „4,99 € Versand“
_SIGN = r"(?:\s?(?:[x×*·÷+]|\b(?:mal|plus|minus|zu je|je)\b|à)|\s[-–−/:])\s?"
SUM = re.compile(rf"({_NUM}{_THING}(?:{_SIGN}\d+(?:[.,]\d+)*{_THING}){{1,12}})\s?(=|≈|\b(?:ergibt|ergeben|macht|machen|sind|ist)\b)\s?(?:ca\.?\s|rund\s|etwa\s)?({_NUM})(?!\s?%|[\w/]|[.,]\d)", re.I)
_IS = r"\s?(?:=|≈|sind|ist|macht|ergibt|ergeben|entspricht|are|is)\s?(?:das\s)?(?:ca\.?\s|rund\s|etwa\s)?"
SHARE = re.compile(rf"({_NUM})\s?(?:%|Prozent)(?:\s[^\W\d_]{{2,20}})?\s(?:von|of|aus|auf)\s({_NUM})\s?(?:€|EUR|Euro)?{_IS}({_NUM})(?!\s?%|[\w/]|[.,]\d)", re.I)
RAISED = re.compile(rf"({_NUM})\s?(?:€|EUR|Euro)?\s(plus|\+|zzgl\.?|zuzüglich|minus|[-–−]|abzüglich|abzgl\.?)\s({_NUM})\s?(?:%|Prozent)(?:\s[^\W\d_]{{2,20}}\.?)?{_IS}({_NUM})(?!\s?%|[\w/]|[.,]\d)", re.I)
_OPS = {"mal": "*", "je": "*", "zu je": "*", "à": "*", "plus": "+", "minus": "-", "x": "*", "×": "*", "*": "*", "·": "*", "÷": "/", ":": "/", "/": "/", "+": "+", "-": "-", "–": "-", "−": "-"}


PLAIN = re.compile(rf"{_NUM}{_UNIT}(?:{_SIGN}\d+(?:[.,]\d+)*{_UNIT})+", re.I)


def _amount(tok: str) -> float:
    """Ein Geldbetrag ist eindeutig: „1.000 €“ sind tausend, „1.234,56“ und „1,234.56“ dasselbe. Das letzte Zeichen trennt die Cents ab, wenn keine drei Ziffern folgen."""
    sign, tok = -1 if tok[0] in "-−" else 1, tok.lstrip("-−")
    whole, _, cents = re.match(r"(.*?)(?:([.,])(\d{1,2}|\d{4,}))?$", tok).groups("")
    return sign * float(f"{re.sub(r'[.,]', '', whole) or 0}.{cents or 0}")


def _reads(tok: str) -> list[float]:
    """„1.250“ kann 1250 oder 1,25 sein."""
    from .agent.numbers import _values
    sign = -1 if tok[0] in "-−" else 1
    return [sign * v for v, _ in _values(tok.lstrip("-−"))]


def wrong_sums(text: str, seen: str = "") -> list[str]:
    """Rechnungen, die dastehen und nicht aufgehen: „12 × 3,50 € = 45 €“."""
    out = []
    for m in SUM.finditer(text):
        if m[0] in seen or "%" in m[0]:
            continue
        toks = re.findall(r"\d+(?:[.,]\d+)*|(?<=\s)[-–−/:](?=\s)|\b(?:mal|plus|minus|zu je|je)\b|à|[x×*·÷+](?=\s?\d)", m[1], re.I)
        nums, ops = toks[::2], toks[1::2]
        if len(nums) != len(ops) + 1 or not all(t[0].isdigit() for t in nums) or any(o.lower() not in _OPS for o in ops) or m[2] not in "=≈" and (set(ops) & set("-–−/:") or not PLAIN.fullmatch(m[1])):  # „10 - 12 ist frei“ ist keine Rechnung
            continue
        want, best = _reads(m[3]), None
        first = [_reads(n) for n in nums]
        if m[1][0] in "-−":
            first[0] = [-v for v in first[0]]
        for pick in (0, -1):  # alle Zahlen gleich gelesen: Punkt als Komma oder als Tausenderpunkt
            try:
                got = _calc([v[pick] for v in first], [_OPS[o.lower()] for o in ops])
            except ZeroDivisionError:
                continue
            for w in want:
                off = abs(got - w)
                best = min(best or (off, got, w), (off, got, w))
        if best and best[0] > max(0.011, abs(best[1]) * (0.05 if m[2] == "≈" or re.search(r"ca\.|rund|etwa", m[0]) else 0.006)):
            out.append(f"„{' '.join(m[0].split())}“: richtig ist {_shown(best[1])}")
    for m in (*SHARE.finditer(text), *RAISED.finditer(text)):
        base, rate, want = (_amount(m[2]), _amount(m[1]), _amount(m[3])) if m.re is SHARE else (_amount(m[1]), _amount(m[3]), _amount(m[4]))
        part = base * rate / 100
        fits = (part, base - part, base + part) if m.re is SHARE else (base + part,) if m[2].lower()[0] in "pz+" else (base - part,)
        if m[0] not in seen and not any(abs(x - want) <= max(0.011, abs(x) * (0.05 if re.search(r"ca\.|rund|etwa|≈", m[0]) else 0.006)) for x in fits):
            out.append(f"„{' '.join(m[0].split())}“: richtig ist {_shown(fits[0])}")
    return list(dict.fromkeys(out))


def _shown(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00")


def _calc(nums: list[float], ops: list[str]) -> float:
    nums, ops = list(nums), list(ops)
    for level in ("*/", "+-"):
        i = 0
        while i < len(ops):
            if ops[i] in level:
                a, b = nums[i], nums.pop(i + 1)
                nums[i] = {"*": lambda: a * b, "/": lambda: a / b, "+": lambda: a + b, "-": lambda: a - b}[ops.pop(i)]()
            else:
                i += 1
    return nums[0]


TOTAL = re.compile(r"^\W*(?i:summe|gesamt(?:summe|betrag|kosten|preis)?|insgesamt|total|zusammen)(?:\s[A-ZÄÖÜ][^\W\d_]+)?\W*$")


def tables(text: str) -> list[list[list[str]]]:
    """Die Tabellen eines Textes: je Tabelle Zeilen mit Zellen."""
    out, now = [], []
    for line in [*text.splitlines(), ""]:
        if line.strip().startswith("|") and line.count("|") > 2:
            now.append([c.strip(" *`") for c in line.strip().strip("|").split("|")])
        elif now:
            out.append([r for r in now if not all(re.fullmatch(r":?-*:?", c) for c in r)])
            now = []
    return out


def proven(text: str) -> list[float]:
    """Ergebnisse, die im Text selbst richtig ausgerechnet dastehen: Sie brauchen keine Quelle mehr, nur ihre Zutaten."""
    out = []
    for m in SUM.finditer(text):
        if "%" not in m[0] and not wrong_sums(m[0]):
            out += _reads(m[3])
    for t in tables(text):
        if len(t) > 3 and t[-1] and TOTAL.match(t[-1][0]) and not wrong_totals("\n".join("| " + " | ".join(r) + " |" for r in t)):
            out += [v for x in t[-1][1:] if (m := re.match(_NUM, x)) for v in _reads(m[0])]
    return out


def _products(rows: list[list[str]], c: int, vals: list[float], pick: int) -> list[float]:
    """Die Spalte mal jede andere Zahlenspalte, aufsummiert: der Gesamtpreis unter lauter Einzelpreisen."""
    out = []
    for k in range(1, min(map(len, rows))):
        other = [re.match(_NUM, r[k]) for r in rows]
        if k != c and all(other):
            out.append(sum(v * _reads(m[0])[pick] for v, m in zip(vals, other)))
    return out


def wrong_totals(text: str) -> list[str]:
    """Summenzeilen, die nicht zur Spalte passen. Nur einfache Tabellen: ohne Zwischensummen und nur Spalten, die lauter Zahlen enthalten."""
    out = []
    for t in tables(text):
        at = [i for i, r in enumerate(t) if r and TOTAL.match(r[0])]
        if at != [len(t) - 1] or len(t) < 4:
            continue
        head, rows, last = t[0], t[1:-1], t[-1]
        for c in range(1, len(last)):
            cells = [r[c] if c < len(r) else "" for r in rows]
            if not re.fullmatch(rf"{_NUM}\s?(?:€|EUR|Euro|h|kg|km|ECTS|Std\.?)?", last[c]) or not all(re.fullmatch(rf"{_NUM}\s?(?:€|EUR|Euro|h|kg|km|ECTS|Std\.?)?", x) for x in cells):
                continue
            best = None
            for pick in (0, -1):
                vals, want = [_reads(re.match(_NUM, x)[0])[pick] for x in cells], _reads(re.match(_NUM, last[c])[0])[pick]
                # Durchschnitt, Höchstwert oder letzter Stand sind in so einer Zeile auch üblich, und Preis mal Menge
                tidy = (sum(vals), sum(vals) / len(vals), max(vals), min(vals), vals[-1], *_products(rows, c, vals, pick))
                if any(abs(want - g) <= 0.0051 * len(vals) + abs(g) * 0.002 for g in tidy):
                    best = None
                    break
                best = f"Spalte „{head[c] if c < len(head) else c + 1}“: in der Zeile „{last[0]}“ steht {last[c]}, die Werte darüber ergeben {sum(vals):.2f}".replace(".", ",").removesuffix(",00")
            if best:
                out.append(best)
    return out


ENTRY = re.compile(rf"^\s*(?:[-*•]\s+|\d+[.)]\s+)?\**(?P<l>[^:|\n]{{2,60}}?)\**:\**\s*\**(?P<v>{_NUM})\s?(?:€|EUR|Euro|h|kg|km|ECTS|Std\.?|Stück|Personen)?\**\s*(?:\([^)\n]*\))?\.?$")
PART_OF = re.compile(r"\b(?:davon|darin|inkl|inklusive|enthalten)\b", re.I)


def wrong_lists(text: str, seen: str = "") -> list[str]:
    """Aufstellungen ohne Tabelle: „Miete: 620,00 €“, „Wagen: 89,50 €“, „Summe: 719,50 €“. Abzüge zählen mit, Prozente machen es zu unsicher."""
    out, items = [], []
    for line in text.splitlines():
        m = ENTRY.match(line)
        if m and TOTAL.match(m["l"]):
            if 2 <= len(items) <= 10 and line not in seen:
                ways, g = [[v, -v, *([0] if PART_OF.search(name) else [])] for name, v in items], _amount(m["v"])
                if not any(abs(sum(w) - g) <= 0.0051 * len(items) + abs(g) * 0.002 for w in product(*ways)):
                    out.append(f"„{line.strip()}“: die Posten darüber ergeben {_shown(sum(v for _, v in items))}")
            items = []
        elif m:
            items.append((m["l"], _amount(m["v"])))
        elif line.strip():
            items = []
    return out


_MONEY = rf"({_NUM})\s?(?:€|EUR\b|Euro\b)"
ALTOGETHER = re.compile(rf"\b(?:zusammen|insgesamt|gesamt|summe|total|macht|macht das|ergibt|ergibt das)\b\W{{0,3}}(?:(?:sind das|also|dann|von)\s)?{_MONEY}|{_MONEY}\s(?:zusammen|insgesamt)\b", re.I)


COUNT = {w: n for n, w in enumerate("ein zwei drei vier fünf sechs sieben acht neun zehn elf zwölf".split(), 1)} | {"eine": 1, "einen": 1}


def wrong_words(text: str, seen: str = "") -> list[str]:
    """Summen im Satz: „Miete 620 €, Wagen 89,50 €, zusammen 719,50 €“. Nur, wenn sich das Ergebnis aus keiner Verbindung der Beträge in diesem Satz ergibt, oder im Satz davor, wenn er mit der Summe beginnt."""
    out, before = [], ""
    for line in re.split(r"\n+|(?<=[a-zäöüß€)][.!?])\s+", text):
        now, before = before, line
        if line in seen or "%" in line or line.lstrip().startswith("|") or not (m := ALTOGETHER.search(line)) or re.search(r"\b(?:ca|rund|etwa|knapp|gut|über|fast)\b", line):
            continue
        rest = line[:m.start()] + " " + line[m.end():]
        if m.start() < 3 and not re.search(_MONEY, rest) and "%" not in now:
            rest = now
        money, each = [_amount(x[1]) for x in re.finditer(_MONEY, rest)], re.search(r"\b(?:je|jeweils|pro|à|mal|für jede\w*)\b", rest)
        counts = [int(x) if x.isdigit() else COUNT[x.lower()] for x in re.findall(rf"(?<![\w.,:])(?:\d{{1,3}}|(?i:{'|'.join(COUNT)}))(?![\w.,:]|\s?(?:€|EUR|Euro))", rest)][:4] if each else []
        if len(money) > 5 or len(money) < 2 and not (money and counts):
            continue
        ways, g = [[0, v, -v, *(n * v for n in dict.fromkeys(counts))] for v in money], _amount(m[1] or m[2])
        if not any(any(w) and abs(sum(w) - g) <= 0.011 + abs(g) * 0.002 for w in product(*ways)):
            out.append(f"„{' '.join(m[0].split())}“ ergibt sich nicht aus den Beträgen davor")
    return out


# ---------------- Doppeltes und Halbes ----------------
TWICE = re.compile(r"\b(und|oder|aber|nicht|mit|für|von|auf|bei|bis|im|in|zum|zur|ich|wir|ist|wird|haben|ein|eine|einen|einer|dass|weil|wenn|Euro|Uhr|the|and|of|with|for|[^\W\d_]{2,} [^\W\d_]{2,})[ \t]+\1\b")
ENTITY = re.compile(r"&(?:[aouAOU]uml|szlig|nbsp|amp|lt|gt|quot|euro|ndash|mdash|#\d{2,5});")
def doubled(text: str) -> list[str]:
    """Derselbe Absatz steht zweimal da."""
    seen, out, last = set(), [], ""
    for x in (" ".join(p.split()) for p in re.split(r"\n\s*\n", re.sub(r"(?s)```.*?```", "\n", text))):
        said = [y for y in re.split(r"(?<=[a-zäöüß)][.!?])\s+", x) if len(y) > 20 and not y.startswith("|")]
        out += [f"derselbe Satz zweimal: „{a[:70]}“" for a, b in zip(said, said[1:]) if a == b]
        key = re.sub(r"\W+", "", x).lower()
        if key == last and len(x.split()) > 3 and not x.startswith("|"):
            out.append(f"doppelt: „{x[:70]}“")
        last = key
        if len(key) < 70 or x.startswith("|") or len(re.findall(r"[^\W\d_]{3,}", x)) < 10:
            continue
        if key in seen:
            out.append(f"doppelt: „{x[:70]}…“")
        seen.add(key)
    return list(dict.fromkeys(out))


def slips(text: str, seen: str = "") -> list[str]:
    """Kleine Ausrutscher beim Schreiben: Wort doppelt, Zeichen aus Webseiten, Zeilenumbrüche als Text. Programmtext zählt nicht."""
    plain = re.sub(r"(?s)```.*?```|`[^`\n]*`", " ", text)
    out = [f"doppeltes Wort „{m[0]}“" for m in TWICE.finditer(plain) if m[0] not in seen]
    out += [f"„{m[0]}“ steht als Zeichenfolge im Text" for m in ENTITY.finditer(plain) if m[0] not in seen]
    if plain.count("\\n") > 1 and "\\n" not in seen:
        out.append("„\\n“ steht als Text da, gemeint sind Zeilenumbrüche")
    return list(dict.fromkeys(out))


def hollow(text: str) -> list[str]:
    """Überschriften, unter denen nichts steht."""
    out, last = [], None
    for line in [*re.sub(r"(?s)```.*?```", "Programmtext", text).splitlines(), "# ENDE"]:
        if m := re.match(r"(#{1,6})\s+(.+)", line):
            if last and len(m[1]) <= len(last[0]):
                out.append(f"unter der Überschrift „{last[1].strip()[:60]}“ steht nichts")
            last = m.groups()
        elif line.strip():
            last = None
    return out


# „ich trage ihn ein“, „ruf mich an“: Solche Wörter schließen einen Satz ab und zählen nicht
OPEN_END = re.compile(r"(?:[,;(–-]|\b(?:und|oder|der|die|das|den|dem|des|eine|einen|einer|für|von|zum|zur|im|in|als|dass|weil|sowie|bzw|the|and|of|to|with|for))\s*$")
NO_PROSE = re.compile(r"\s*(?:\||#|```|>|[-*•–] |\d+[.)] )")


def cut_off(text: str) -> str:
    """Hört der Text oder ein Absatz darin mitten im Satz auf? Vor einer Aufzählung oder Tabelle darf der Satz offen sein, eine Anrede endet mit Komma."""
    parts = [x for x in re.split(r"\n\s*\n", re.sub(r"(?s)```.*?```", "```", text)) if x.strip()]
    for n, x in enumerate(parts):
        last = x.strip().splitlines()[-1].strip()
        if NO_PROSE.match(last) or not OPEN_END.search(last) or n + 1 < len(parts) and (NO_PROSE.match(parts[n + 1]) or len(last) < 40 or len(last.split()) < 7 or last.endswith(",") and len(parts[n + 1].split()) < 6) or len(last) <= 25:
            continue
        return f"hört mitten im Satz auf: „…{last[-50:]}“"
    return ""


def measured(text: str, seen: str = "", today: date | None = None, document: bool = False) -> list[str]:
    """Alles Nachrechenbare auf einmal, in Sätzen, mit denen sich der Fehler beheben lässt. document: Eine Datei hat Aufbau, dort zählt auch, was fehlt."""
    checks = [lambda: garbled(text, seen, 0.4 if document else 0.1), lambda: wrong_days(text, seen, today), lambda: wrong_sums(text, seen), lambda: wrong_totals(text), lambda: wrong_lists(text, seen),
              lambda: wrong_words(text, seen), lambda: doubled(text), lambda: slips(text, seen), *([lambda: hollow(text)] if document else []), lambda: cut_off(text)]
    return [y for check in checks for y in guarded(check)]


def guarded(check) -> list[str]:
    """Eine Prüfung, die selbst stolpert, darf nie die Ausgabe aufhalten, die sie prüft."""
    try:
        got = check()
    except Exception:
        log.exception("Prüfung ausgefallen")
        return []
    return [got] if isinstance(got, str) and got else list(got or [])


# Welche Art Mangel das ist: So zählt das Controlling gleiche zusammen und sagt sie dem Modell beim nächsten Mal vorher
SORTS = (("steht in keiner Quelle", "Zahlen, Adressen oder Links, die in keiner Quelle stehen"), ("dieses Datum gibt es nicht", "ein Datum, das es nicht gibt"), (r": der [\d.]+ ist ein ", "falscher Wochentag zum Datum"),
         (r"das sind \d+ ", "falsche Dauer zwischen zwei Daten"), ("richtig ist|die Posten darüber ergeben|ergibt sich nicht aus", "Summen und Rechnungen, die nicht aufgehen"), ("^Platzhalter", "Platzhalter, die noch jemand ausfüllen müsste"),
         ("^doppelt|im Kreis", "derselbe Satz zweimal"), ("steht nichts$", "eine Überschrift ohne Text darunter"), ("mitten im Satz", "zu lang für den Platz, der Text bricht mitten im Satz ab"), ("auf Englisch", "englische Sätze im deutschen Text"),
         ("Kennung|gibt es nicht$", "Kennungen, die es nicht gibt oder die der Empfänger nicht kennt"), ("Betreff|Anrede|nach dem Gruß|Bemerkung an den Owner", "Bemerkungen, die nicht zum Text gehören"),
         ("Schriftzeichen|Umlaute|Steuerzeichen", "kaputte Zeichen"))


def kind_of(flaw: str) -> str:
    return next((label for rx, label in SORTS if re.search(rx, flaw)), None) or clip_words(flaw)


def clip_words(flaw: str) -> str:
    return " ".join(re.sub(r"[„\"'].*?[“\"']|\d+", "", flaw).split())[:70].strip(" :,;.") or "Sonstiges"
