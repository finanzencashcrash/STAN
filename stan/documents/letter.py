"""Briefe: woran man einen erkennt, was darin nichts zu suchen hat, und Satzfehler im Fließtext.

Gilt für jeden Brief, egal ob ihn ein Ablauf, ein Auftrag oder das Gespräch geschrieben hat. Was eindeutig falsch ist (unsichtbare Trennzeichen, am Zeilenende
zerrissene Wörter, fehlendes Leerzeichen nach dem Punkt), berichtigt das Programm. Was hinter der Unterschrift steht, bekäme der Empfänger zu lesen: Es bleibt draußen
und wird gemeldet. Was man beurteilen muss, wird nur genannt.
"""

from __future__ import annotations

import re

OPENING = re.compile(r"^\W*(sehr geehrte[rsn]?|guten (tag|morgen)|hallo|liebe[rs]?|dear)\b[^\n]{0,110}$", re.I)
CLOSING = re.compile(r"^\W*(mit (freundlich|best|herzlich|vielen)\w*|(freundlich|viele|best|schön|herzlich)\w*)\s+(gr(ü|ue)(ß|ss)\w*|empfehlung\w*)|^\W*(kind|best) regards", re.I)
PROSE = 160  # ab so vielen Zeichen ist ein Absatz Fließtext
_ALSO = r"(?:und|oder|bzw|beziehungsweise|bis|sowie|wie|als|noch|statt|aber|denn)\b"
_WEB = re.compile(r"https?://|www\.|@|`")


def is_prose(text: str) -> bool:
    return len(text) >= PROSE and bool(re.search(r"[.!?]", text))


def tidy(text: str) -> str:
    """Satzfehler im Fließtext, die nie gewollt sind. Anschriften, Listen und Tabellen bleiben, wie sie sind."""
    return "\n\n".join(_tidy_part(p) for p in re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n")))


def _tidy_part(p: str) -> str:
    lines = p.split("\n")
    if not is_prose(p) or any(re.match(r"\s*([-*•|#>]|\d+[.)]\s)", x) for x in lines) or "```" in p:
        return p
    p = re.sub(rf"(?<=[a-zäöüß])-\n[ \t]*(?!{_ALSO})(?=[a-zäöüß])", "", p)
    if len(lines) > 1 and min(len(x.strip()) for x in lines[:-1]) >= 40:  # umbrochen wie auf der Schreibmaschine: Umbrechen ist Sache des Satzes
        p = re.sub(r"[ \t]*\n[ \t]*", " ", p)
    p = re.sub(rf"(?<=[a-zäöüß]{{2}})- (?!{_ALSO})(?=[a-zäöüß]{{2}})", "", p)
    # fehlendes Leerzeichen nach dem Satzzeichen, nicht in Adressen und Abkürzungen
    p = " ".join(w if _WEB.search(w) else re.sub(r"(?<=[a-zäöüß]{2}[.!?])(?=[A-ZÄÖÜ][a-zäöüß])|(?<=[a-zäöüß]{2}[,;])(?=[A-Za-zÄÖÜäöüß]{2})", " ", w) for w in p.split(" "))
    return re.sub(r"(?<=\S) {2,}(?=\S)", " ", p)


def parts(text: str) -> tuple[list, int, int] | None:
    """(Absätze, Nummer der Anrede, Nummer des Grußes), wenn der Text ein einzelner Brief ist."""
    from .make import blocks
    got = blocks(text)
    flat = [v if isinstance(v, str) else "" for _, v in got]
    opens = [n for n, v in enumerate(flat) if OPENING.match(v.split("\n")[0])]
    ends = [n for n, v in enumerate(flat) if CLOSING.match(v)]
    if len(opens) != 1 or len(ends) != 1 or not opens[0] < ends[0] or opens[0] > 9 or any(is_prose(v) for v in flat[:opens[0]]):
        return None
    return got, opens[0], ends[0]


def _pieces(line: str) -> list[str]:
    """Die Angaben einer Absenderzeile, ohne „Tel.:“ und Zeichensetzung."""
    return [re.sub(r"[^\w@+]", "", re.sub(r"^\W*(tel\w*|mobil|handy|e-?mail|mail)\b\.?:?", "", x.strip(), flags=re.I)).lower() for x in re.split(r"\s[|•·]\s|,\s|\s{2,}", line) if x.strip()]


def complete(text: str, own: str, today: str) -> str:
    """Der Briefkopf nach dem eigenen Brief des Owners (own, reiner Text): Absender wie dort, das Datum in seiner eigenen Zeile, kein „Betreff:“ vor dem Betreff.
    Nennt der neue Brief andere Absenderdaten, bleibt sein Absender. today: das heutige Datum ausgeschrieben."""
    from .look import DATE
    lines, mine = text.strip().split("\n"), [x.strip() for x in own.strip().split("\n")]
    start = next((n for n, x in enumerate(lines) if OPENING.match(x.strip())), None)
    if not parts(text) or start is None:
        return text
    mine = mine[:next((n for n, x in enumerate(mine) if OPENING.match(x)), 0)]
    reach = [n for n, x in enumerate(mine) if re.search(r"@|www\.|\+?\d[\d /()-]{7,}", x)]
    sender, head = [x for x in mine[:max(reach) + 1] if x] if reach else [], lines[:start]
    if sender and max(reach) < 7:
        known = "".join(p for x in sender for p in _pieces(x))
        n = last = 0
        while n < len(head) and (not (p := _pieces(re.sub(r"[*#_]", "", head[n]))) or all(x in known for x in p)):
            n += 1
            last = n if p else last
        rest = "\n".join(head[last:])
        if not re.search(r"@", rest):  # sonst stehen dort andere Absenderdaten
            head = [sender[0], *sender[1:], "", *head[last:]]
    out = []
    for x in head:
        bare = re.sub(r"[*_]", "", x).strip()
        if x.strip() and len(bare) < 60 and DATE.search(bare) and not re.search(r"@", x):
            out += ["", bare, ""]
        else:
            out.append(re.sub(r"^(\W*)(betreff|betr\.)\s*:\s*", r"\1", x, flags=re.I))
    if not any(DATE.search(x) for x in out):
        place = next((m[1] for x in mine if (m := re.match(r"(.{2,40}?),\s*(?:den\s+)?\d{1,2}\.", x)) and DATE.search(x)), "")
        filled = [n for n, x in enumerate(out) if x.strip()]
        k = next((n for n in range(filled[-1], -1, -1) if not out[n].strip()), 0) if filled else 0  # vor den Betreff
        k = len(out) if k <= len(sender) else k  # es gibt nur den Absender
        out[k:k] = ["", f"{place + ', ' if place else ''}{today}", ""]
    rest = "\n".join(lines[start:]).rstrip()
    if sender and CLOSING.match(rest.split("\n")[-1].strip()):
        rest += f"\n\n{sender[0]}"
    return "\n".join(out).strip() + "\n\n" + rest


def gaps(text: str) -> list[str]:
    """Was im Kopf eines Briefs fehlt."""
    from .look import roles
    from .make import _plain, _whole_bold, blocks
    have = roles([(_plain(v), k[0] == "h" or _whole_bold(v)) for k, v in blocks(text) if isinstance(v, str)])
    return [f"{name} fehlt" for role, name in (("empfaenger", "Empfänger"), ("betreff", "Betreff")) if role not in have]


def without_remarks(text: str) -> tuple[str, str]:
    """(Brief, was weggelassen wurde). Nach Gruß, Name und Anlagen ist ein Brief zu Ende: Prüfvermerke dahinter sind für den Schreibenden."""
    if not (found := parts(text)):
        return text, ""
    got, _, end = found
    enclosure = False
    named = "\n" in got[end][1].strip()  # der Name steht schon unter dem Gruß
    for n in range(end + 1, len(got)):
        kind, val = got[n]
        flat = val if isinstance(val, str) else ""
        if re.match(r"\W*(anlage|p\.?\s?s\b)", flat, re.I):
            enclosure = True
        elif kind in ("ul", "ol") and enclosure or kind == "img":
            continue
        elif kind == "p" and not named and len(flat) < 90:
            named = True
        elif kind == "p" and len(flat) < 90 and not re.search(r"\*\*|__|:\s*$", flat) and not re.search(r":\s", flat):
            continue  # Zeile unter dem Namen
        else:
            return _cut(text, got, n)
    return text, ""


def _cut(text: str, got: list, n: int) -> tuple[str, str]:
    """Den Text vor dem Absatz n abschneiden, gesucht hinter dem Gruß."""
    first = got[n][1]
    key = (first if isinstance(first, str) else str(first[0] if isinstance(first[0], str) else first[0][0])).split("\n")[0]
    start = max((m.start() for m in CLOSING_LINE.finditer(text)), default=0)
    at = text.find(key, start)
    if at < 0:
        return text, ""
    at = text.rfind("\n", 0, at) + 1
    head = re.sub(r"(\n\s*([-*_]\s*){3,})+\s*$", "", text[:at].rstrip())
    return head.rstrip() + "\n", text[at:].strip()


CLOSING_LINE = re.compile(r"(?im)^\W*(mit (freundlich|best|herzlich|vielen)\w*|(freundlich|viele|best|schön|herzlich)\w*)\s+(gr(ü|ue)(ß|ss)|empfehlung)|^\W*(kind|best) regards")


def faults(text: str, known: str = "", foreign: list[str] = ()) -> list[str]:
    """Was der Empfänger nicht sehen soll und nur mit Verstand zu beheben ist. known: Texte, aus denen Schreibweisen stammen dürfen. foreign: Namen interner Regeln."""
    if not (found := parts(text)):
        return []
    got, start, end = found
    body = "\n".join(v for _, v in got[start:end] if isinstance(v, str))
    out = [f"Platzhalter oder Vermerk {m}" for m in dict.fromkeys(re.findall(r"\[[^\]\n]{1,80}\](?!\()|<[a-zäöü][^>\n]{1,60}>|\bX{3,}\b", text))]
    out += [f"zusammengeklebtes Wort „{w}“" for w in dict.fromkeys(re.findall(r"\b[A-Za-zÄÖÜäöüß]*[a-zäöüß]{2}[A-ZÄÖÜ][a-zäöüß]{2,}\b", body)) if w.lower() not in known.lower()]
    out += [f"interner Name „{n}“" for n in foreign if re.search(rf"\b{re.escape(n)}", text, re.I) and n.lower() not in known.lower()]
    out += [f"Überschrift im Brieftext „{v[:60]}“" for k, v in got[start + 1:end] if k[0] == "h"]
    return out
