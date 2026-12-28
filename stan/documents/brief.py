"""Ein Brief aus festen Bausteinen: zerlegen, zusammensetzen, setzen und das fertige Blatt prüfen.

Wie ein Brief aussieht, ist keine Frage an das Modell. Es schreibt Empfänger, Betreff, Anrede und Absätze, alles andere macht das Programm: Absender und Aufteilung stammen
aus dem eigenen Brief des Owners (Home), das PDF entsteht immer auf demselben Weg, und danach wird das Blatt gemessen. Passt etwas nicht, versucht es eine einfachere Fassung
derselben Gestaltung. Heraus kommt entweder ein sauber gesetzter Brief oder die Liste dessen, was am Text noch falsch ist.

- split    Text, wie ihn ein Modell liefert oder ein altes PDF hergibt -> Brief
- compose  Brief -> Text in der immer gleichen Reihenfolge
- wrong    was am Text so nicht rausgehen darf
Das Messen und Ausweichen auf eine einfachere Fassung (typeset, sheet) gilt für jedes PDF, nicht nur für Briefe.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field

from .letter import CLOSING, OPENING, _pieces, is_prose, tidy, without_remarks

log = logging.getLogger("stan.documents")
GREETING, REGARDS = "Sehr geehrte Damen und Herren,", "Mit freundlichen Grüßen"
LABEL = re.compile(r"^(absender|empf(?:ä|ae)nger|an|von|datum|ort, datum|betreff|betr\.?)\s*:\s*", re.I)
TOPIC = re.compile(r"\b(\w*bewerbung|kündigung|widerspruch|einspruch|antrag|anfrage|angebot|rechnung|mahnung|beschwerde|reklamation|einladung|bitte um|application)\b", re.I)
POSTAL = re.compile(r"\b(?:D-?)?\d{5}\b")
# Nach dem Komma der Anrede geht es klein weiter, außer mit einem Hauptwort. Diese Wörter sind nie eines
SMALL = set("mit als die der das den dem ich in auf nach seit durch für im bei beim aus von vom hiermit gerne gern wenn was wer ein eine einen einer wie da weil dass vor zum zur an am um während diese dieser "
            "dieses meine mein meinen mich mir wir es über unter nachdem seitdem bereits schon aktuell derzeit zurzeit besonders vielen anbei hier ob zu zwischen neben nicht nur sowohl".split())


@dataclass
class Brief:
    absender: list[str] = field(default_factory=list)
    empfaenger: list[str] = field(default_factory=list)
    betreff: str = ""
    anrede: str = GREETING
    text: list[str] = field(default_factory=list)  # Absätze, Aufzählungen als Zeilen mit „- “
    gruss: str = REGARDS
    name: str = ""
    anlagen: str = ""
    ort: str = ""
    datum: str = ""
    daneben: str = ""  # stand dabei, gehört aber nicht in den Brief


@dataclass
class Home:
    """Der eigene Brief als Vorbild: Absender, Ort, Reihenfolge im Kopf und Gestaltung."""
    absender: list[str] = field(default_factory=list)
    ort: str = ""
    folge: tuple = ("empfaenger", "datum", "betreff")
    css: str = ""
    doc: str = ""
    titel: str = ""

    @property
    def name(self) -> str:
        return self.absender[0] if self.absender else ""


def bare(line: str) -> str:
    """Eine Zeile ohne die Zeichen für fett, kursiv und Überschrift."""
    line = re.sub(r"^\s*(#{1,4}\s+|>\s*)", "", line.strip())
    return re.sub(r"(\*\*|__|`)", "", re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\1", line)).strip()


def _loud(line: str) -> bool:
    return bool(re.match(r"\s*#{1,4}\s", line) or re.fullmatch(r"\s*(\*\*|__).+\1\s*", line))


def home(lines: list[str], css: str = "", doc: str = "", titel: str = "") -> Home:
    """Aus den Zeilen des eigenen Briefs ablesen, wie der Kopf aufgebaut ist."""
    from .look import DATE
    lines = [bare(x) for x in lines]
    head = lines[:next((n for n, x in enumerate(lines) if OPENING.match(x)), 0)]
    reach = [n for n, x in enumerate(head) if re.search(r"@|www\.|\+?\d[\d /()-]{7,}", x) and not DATE.search(x)]
    sender = [x for x in head[:reach[-1] + 1] if x] if reach and reach[-1] < 7 else []
    rest = [x for x in head[len(sender):] if x]
    day = next((n for n, x in enumerate(rest) if DATE.search(x) and len(x) < 60), None)
    place = re.match(r"(.{2,40}?),\s*(?:den\s+)?\d", rest[day]) if day is not None else None
    subject = next((n for n in range(len(rest) - 1, -1, -1) if n != day), None)
    order = ("empfaenger", "datum", "betreff")
    if day is not None and subject is not None:
        order = ("empfaenger", "betreff", "datum") if day > subject else ("datum", "empfaenger", "betreff") if day == 0 else order
    return Home(sender, place[1] if place else "", order, css, doc, titel)


# ---------------- Zerlegen ----------------
def split(text: str, mine: Home | None = None) -> Brief | None:
    """Den Brief in seine Teile zerlegen, egal wie unordentlich er ankommt. None: Das ist kein einzelner Brief."""
    text = unicodedata.normalize("NFC", (text or "").replace("\r\n", "\n").replace("\u00ad", ""))
    text = re.sub(r"(?m)^\s*(```\w*|([-*_]\s*){3,})\s*$", "", text)
    text, dropped = without_remarks(text)
    lines = text.split("\n")
    opens = [n for n, x in enumerate(lines) if OPENING.match(bare(x))]
    if not opens:
        return None
    if any(is_prose(bare(x)) for x in lines[opens[0]:opens[-1]]) or any(is_prose(bare(x)) for x in lines[:opens[0]]) and len(opens) == 1 and not _chat(lines[:opens[0]]):
        return None  # mehrere Briefe, oder ein längerer Text, in dem jemand gegrüßt wird
    start = opens[-1]
    ends = [n for n, x in enumerate(lines) if n > start and CLOSING.match(bare(x))]
    if not ends and not (re.match(r"\W*sehr geehrte", lines[start], re.I) and any(x.strip() for x in lines[:start])):
        return None  # ohne Gruß ist es nur dann ein Brief, wenn Kopf und förmliche Anrede da sind
    end = ends[0] if ends else len(lines)
    if any(is_prose(bare(x)) for x in lines[end + 1:]) and any(OPENING.match(bare(x)) for x in lines[end + 1:]):
        return None
    b = Brief(anrede=_greeting(bare(lines[start])), gruss=bare(lines[end]).rstrip(" ,.") if ends else REGARDS, daneben=dropped)
    _head(b, lines[:start], mine)
    _body(b, lines[start + 1:end])
    _tail(b, lines[end + 1:])
    if not b.text:
        return None
    b.name = (mine.name if mine and mine.name and _same_person(b, mine) else b.name) or (b.absender[0] if b.absender else "")
    return b


def _chat(lines: list[str]) -> bool:
    """Vorrede an den Owner statt an den Empfänger: „Hier ist dein Anschreiben: …“."""
    long = [bare(x) for x in lines if is_prose(bare(x))]
    return len(long) == 1 and bool(re.search(r"\b(anschreiben|entwurf|brief|bewerbung)\b", long[0], re.I)) and long[0] == next((bare(x) for x in lines if x.strip()), "")


def _greeting(line: str) -> str:
    line = line.rstrip(" .:;")
    if re.fullmatch(r"sehr geehrte(r)?\s+(frau|herr)?\s*,?", line, re.I) or re.search(r"\[|\bXX+|…|\.\.\.|\bN\.? ?N\b", line):
        return GREETING  # zu wem, weiß niemand
    return line if line.endswith((",", "!")) else line + ","


def _head(b: Brief, lines: list[str], mine: Home | None) -> None:
    from .look import DATE
    rows, block = [], 0  # (Zeile, hervorgehoben, Block)
    for x in lines:
        if not x.strip():
            block += 1
        elif t := bare(x):
            rows += [(p.strip(), _loud(x), block) for p in ([t] if len(t) < 160 else [])]
            b.daneben = "\n".join(y for y in (b.daneben, t) if y) if len(t) >= 160 else b.daneben
    left = []
    for t, loud, k in rows:
        m = LABEL.match(t)
        kind, t = (m[1].lower() if m else ""), t[m.end():].strip() if m else t
        if not t:
            continue
        if kind.startswith("betr"):
            b.betreff = t
        elif len(t) < 60 and DATE.search(t) and "@" not in t and not TOPIC.search(t):
            b.datum = b.datum or DATE.search(t)[0]
            place = re.match(r"(.{2,40}?),?\s+(?:den\s+)?\d{1,2}\.", t)
            b.ort = b.ort or (place[1].strip(" ,") if place else "")
        else:
            left.append((t, loud, k))
    left = _sender(b, left, mine)
    if not b.betreff:
        left = _subject(b, left)
    b.betreff = re.sub(r"\s+", " ", b.betreff).strip(" .,;")
    talk = [t for t, _, _ in left if t.endswith((":", "!")) or len(t) > 100]
    b.empfaenger = list(dict.fromkeys(t.rstrip(" ,;") for t, _, _ in left if t not in talk))
    b.daneben = "\n".join(x for x in (b.daneben, *talk) if x)
    if len(b.empfaenger) == 1 and POSTAL.search(b.empfaenger[0]):  # Anschrift in einer Zeile
        b.empfaenger = [x.strip() for x in re.split(r",\s+|\s[|•·]\s", b.empfaenger[0]) if x.strip()]


def _sender(b: Brief, rows: list, mine: Home | None) -> list:
    """Die Zeilen des Absenders herausnehmen. Übrig bleiben Empfänger und Betreff."""
    known = "".join(p for x in mine.absender for p in _pieces(x)) if mine and mine.absender else ""
    if known:
        got = [n for n, (t, _, _) in enumerate(rows) if (p := _pieces(t)) and all(x in known for x in p)]
        other = [n for n, (t, _, k) in enumerate(rows) if "@" in t and n not in got and any(rows[g][2] == k for g in got)]
        if not other or any("@" in rows[g][0] for g in got):  # sonst stehen dort bewusst andere Absenderdaten
            b.absender = list(mine.absender)
            return [r for n, r in enumerate(rows) if n not in got]
    reach = [n for n, (t, _, _) in enumerate(rows[:8]) if re.search(r"@|\+?\d[\d /()-]{7,}", t)]
    if not rows:
        return rows
    # ohne Mail oder Telefon ist der erste Block der Absender, aber nur, wenn danach noch jemand kommt
    top = reach[-1] + 1 if reach and rows[0][2] <= rows[reach[-1]][2] else sum(r[2] == rows[0][2] for r in rows) if len({r[2] for r in rows if not r[1]}) > 1 else 0
    b.absender = [t for t, _, _ in rows[:top]]
    return rows[top:]


def _subject(b: Brief, rows: list) -> list:
    """Der Betreff: was so hervorgehoben ist oder so heißt, sonst der letzte Block vor der Anrede."""
    if not rows:
        return rows
    named = [n for n, (t, loud, _) in enumerate(rows) if TOPIC.search(t) and "@" not in t and not POSTAL.search(t) and (loud or not re.search(r"\babteilung|\bbüro", t, re.I))]
    pick = named[-1:] or [n for n, r in enumerate(rows) if r[1]][-1:]
    if not pick and rows[-1][2] != rows[0][2] and not POSTAL.search(rows[-1][0]):
        pick = [len(rows) - 1]
    if not pick:
        return rows
    at = pick[0]
    block = [n for n, r in enumerate(rows) if r[2] == rows[at][2] and r[1] == rows[at][1] and n >= at] if at else [at]
    block = [n for n in block if not POSTAL.search(rows[n][0])][:3]
    b.betreff = " ".join(rows[n][0] for n in block)
    return [r for n, r in enumerate(rows) if n not in block]


def _body(b: Brief, lines: list[str]) -> None:
    from .make import blocks
    for kind, val in blocks("\n".join(lines)):
        if kind in ("ul", "ol"):
            b.text.append("\n".join(f"- {x}" for x in val))
        elif kind == "p":
            for part in _paragraphs(tidy(val)):
                if part == part.strip("*") or not _loud(part) or is_prose(part):
                    b.text.append(part)
                elif not b.betreff:
                    b.betreff = bare(part)
                else:
                    b.daneben = "\n".join(x for x in (b.daneben, bare(part)) if x)
        elif kind[0] == "h" and not b.betreff:
            b.betreff = bare(val)
        elif kind[0] == "h":
            b.daneben = "\n".join(x for x in (b.daneben, bare(val)) if x)  # Zwischenüberschriften gehören nicht in einen Brief
        elif kind == "table":
            b.text.append("\n".join("| " + " | ".join(r) + " |" for r in val))
    seen, out = set(), []
    for x in b.text:  # derselbe Absatz zweimal
        if (key := re.sub(r"\W+", "", x).lower()) not in seen:
            out.append(x)
            seen.add(key)
    if out and (m := re.match(r"([A-ZÄÖÜ][a-zäöüß]+)\b", out[0])) and m[1].lower() in SMALL and b.anrede.endswith(","):
        out[0] = out[0][0].lower() + out[0][1:]
    b.text = out


def _paragraphs(val: str) -> list[str]:
    """Fließtext, dessen Absätze nur durch einen Zeilenumbruch getrennt sind."""
    lines = [x.strip() for x in val.split("\n") if x.strip()]
    if len(lines) > 1 and all(is_prose(x) for x in lines):
        return lines
    return [" ".join(lines) if is_prose(" ".join(lines)) else "\n".join(lines)]


def _tail(b: Brief, lines: list[str]) -> None:
    rows, more = [bare(x) if not re.match(r"\s*[-*•]\s", x) else x.strip() for x in lines], []
    for n, x in enumerate(rows):
        if not x:
            continue
        if re.match(r"(anlagen?\b|p\.?\s?s\b)", x, re.I):
            more = [y for y in rows[n:] if y]
            break
        if not b.name and len(x) < 60 and not re.search(r":\s*$|[.!?]$|\d", x):
            b.name = x
        elif _pieces(x) != _pieces(b.name):
            b.daneben = "\n".join(y for y in (b.daneben, x) if y)
    b.anlagen = "\n".join(more)


def _same_person(b: Brief, mine: Home) -> bool:
    """Schreibt hier dieselbe Person wie im eigenen Brief? Ohne Angabe: ja."""
    given = b.absender[0] if b.absender else b.name
    words = {w for w in re.findall(r"\w{2,}", given.lower())}
    return not given or not mine.name or bool(words & {w for w in re.findall(r"\w{2,}", mine.name.lower())})


# ---------------- Zusammensetzen ----------------
def compose(b: Brief, mine: Home | None, today: str, fixed: bool = False) -> str:
    """Immer derselbe Aufbau, im Kopf in der Reihenfolge des eigenen Briefs. today: das Datum, ausgeschrieben. fixed: Das Datum im Brief gilt, auch wenn es alt ist."""
    place = b.ort or (mine.ort if mine else "") or _town(b.absender)
    head = {"empfaenger": "\n".join(b.empfaenger), "datum": f"{place + ', ' if place else ''}{today}", "betreff": f"**{b.betreff}**" if b.betreff else ""}
    if fixed or _recent(b.datum):  # vordatiert oder von dieser Woche ist Absicht, ein altes Datum stammt aus einer Vorlage
        head["datum"] = f"{place + ', ' if place else ''}{b.datum}"
    parts = ["\n".join(b.absender), *(head[k] for k in (mine.folge if mine else Home().folge)), b.anrede, *b.text, b.gruss or REGARDS, b.name, b.anlagen]
    return "\n\n".join(x for x in parts if x.strip())


def _recent(given: str) -> bool:
    """Liegt das Datum in der Zukunft oder höchstens eine Woche zurück?"""
    from datetime import date, datetime, timedelta
    from ..util import BERLIN
    names = ("jan", "feb", "mär", "apr", "mai", "jun", "jul", "aug", "sep", "okt", "nov", "dez")
    m = re.match(r"(\d{1,2})\.\s?(?:(\d{1,2})\.|([a-zä]+))\s?(\d{4})$", given.lower())
    try:
        return bool(m) and date(int(m[4]), int(m[2]) if m[2] else names.index(m[3][:3]) + 1, int(m[1])) >= datetime.now(BERLIN).date() - timedelta(days=7)
    except ValueError:
        return False


def _town(sender: list[str]) -> str:
    return next((m[1].strip() for x in sender if (m := re.search(r"\b\d{5}\s+([A-ZÄÖÜ][\w .-]+?)\s*(?:[|•·,]|$)", x))), "")


# ---------------- Prüfen: der Text ----------------
LEFTOVER = re.compile(r"\[[^\]\n]{1,80}\](?!\()|<[A-Za-zÄÖÜäöü/][^>\n@]{0,60}>|\{[^}\n]{1,60}\}|\bX{3,}\b|_{4,}|\bschritt ?\d+\.\w+|\bENT\d+\b|\bTODO\b|\bFEHLT\b|\b(?:Skill|Humanizer|Qualitäts)-?Check\b|\bTT\.MM(?:\.JJ(?:JJ)?)?|\*\*|^#+ |```|(?:^|\s)-{3,}(?=\s|$)", re.M)
MACHINE = re.compile(r"\bals (?:ki(?:-\w+)?|sprachmodell|künstliche intelligenz)\b|\bhier (?:ist|kommt) (?:dein|das|der|ihr|die|eine?)e? (?:\w+ )?(?:anschreiben|entwurf|brief|text|mail|e-mail|nachricht|antwort|fassung|version)\b", re.I)


def leftovers(text: str) -> list[str]:
    """Was in keinem fertigen Text stehen darf, egal in welcher Art Datei."""
    out = [f"Platzhalter oder Vermerk „{m.strip()}“" for m in dict.fromkeys(LEFTOVER.findall(text))]
    if m := MACHINE.search(text):
        out.append(f"Bemerkung an den Owner im Text: „{m[0]}“")
    return out


def wrong(b: Brief) -> list[str]:
    """Was so sicher nicht rausgehen darf. Nur Eindeutiges: Was hier steht, hält den Brief auf."""
    out = leftovers("\n".join([*b.empfaenger, b.betreff, b.anrede, *b.text, b.name]))
    if any(x.startswith("| ") for x in b.text):
        out.append("eine Tabelle im Brieftext")
    return out + [f"Absatz {n} hört mitten im Satz auf: „…{x[-50:]}“" for n, x in enumerate(b.text, 1) if is_prose(x) and re.search(r"[\w,;-]$", x)]


def missing(b: Brief) -> list[str]:
    """Was meistens dazugehört oder zusammenpasst, aber mit Absicht anders sein kann. Das beurteilt das Modell."""
    out = [f"{what} fehlt" for what, there in (("der Empfänger", b.empfaenger), ("der Betreff", b.betreff), ("der Name darunter", b.name)) if not there]
    person = re.search(r"\b(?:Frau|Herrn?)\s+(?:Dr\.\s+|Prof\.\s+)*([A-ZÄÖÜ][\w-]+)\s*,?$", b.anrede)
    named = [x for x in b.empfaenger if re.search(r"\b(?:Frau|Herrn?)\s", x)]
    if person and named and not any(person[1] in x for x in named):
        out.append(f"die Anrede nennt {person[1]}, der Empfänger ist {named[0]}")
    return out


# ---------------- Setzen und das Blatt prüfen ----------------
def _plain_look(css: str) -> str:
    """Von der Gestaltung nur Ränder und Schrift, der Rest wie in einem gewöhnlichen Brief."""
    from .look import page_margins, rules
    from .make import LETTER
    body = rules(css).get("body", {})
    if not body:
        return LETTER
    top, right, bottom, left = page_margins(css)
    base = "; ".join(f"{k}: {v}" for k, v in body.items() if k in ("font-family", "font-size", "color"))
    return re.sub(r"(?m)^(@page|body) .*\n", "", LETTER) + f"@page {{margin: {top:.0f}pt {right:.0f}pt {bottom:.0f}pt {left:.0f}pt}}\nbody {{{base}; line-height: 1.3}}\n"


def looks(css: str, letter: bool = True) -> list[str]:
    """Die Gestaltung, erst ganz wie gewünscht, dann immer einfacher. Die letzte geht immer."""
    from .make import LETTER
    flat = re.sub(r"\n?@page\s*\{\s*background[^}]*\}", "", css)
    other = re.sub(r"(font-family\s*:\s*)[\"'][^\"']+[\"']\s*,\s*", r"\1", css)  # liegt es an der Schrift, bleibt alles andere, wie es ist
    return list(dict.fromkeys([css, other, flat, *([_plain_look(flat), LETTER] if letter else [""])]))


def typeset(text: str, css: str, pics=None, letter: bool = False) -> tuple[bytes, str, dict]:
    """(PDF, Gestaltung, Befund): die erste Fassung, die beim Nachmessen in Ordnung ist. Sonst die beste, und der Befund nennt, was daran nicht stimmt."""
    from .make import to_pdf
    best = why = None
    for look in looks(css, letter):
        try:
            data = to_pdf(text, look, pics)
            found = sheet(data, text, look, letter)
        except (ValueError, OSError):
            raise
        except Exception as exc:  # eine kaputte Gestaltung hält keine Datei auf
            log.info("Gestaltung ließ sich nicht setzen: %s", exc)
            why = exc
            continue
        if not found["satz"] and (found["seiten"] == 1 or not letter):
            return data, look, found
        if best is None or (len(found["satz"]), found["seiten"]) < (len(best[2]["satz"]), best[2]["seiten"]):
            best = data, look, found
    if best is None:
        raise why  # keine Gestaltung half: Es liegt am Inhalt, etwa an einem Bild, das es nicht gibt
    return best


def sheet(data: bytes, text: str, css: str = "", letter: bool = False) -> dict:
    """Das fertige Blatt ausmessen: Schrift einheitlich und lesbar, alles im Rand, nichts übereinander, kein Wort verloren."""
    import pymupdf
    from .look import _face, _lines, rules
    from .make import _plain, blocks
    doc, bad = pymupdf.open("pdf", data), []
    lines = [ln for no in range(len(doc)) for ln in _lines(doc[no], no)]
    spans = [s for ln in lines for s in ln["spans"]]

    def letters(s: str) -> str:
        return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", s))
    there = letters("".join(s["text"] for s in spans))
    want = [w for _, v in blocks(text) for x in ([v] if isinstance(v, str) else [c for r in v for c in (r if isinstance(r, list) else [r])]) for w in re.findall(r"\w{3,}", _plain(str(x)))]
    lost = [w for w in want if letters(w) not in there]
    if len(lost) > (0 if letter else len(want) // 100):
        bad.append(f"auf dem Blatt fehlt Text: {', '.join(lost[:3])}")
    faces = {re.sub(r"(regular|bold|italic|oblique|roman|\s)+", "", _face(s["font"]).lower() or s["font"].lower()) for s in spans if re.search(r"[a-zäöüß]{2}", s["text"], re.I)}
    wanted = {v["font-family"] for v in rules(css).values() if v.get("font-family")}
    if len(faces) > max(1, len(wanted)):
        bad.append(f"mehrere Schriften: {', '.join(sorted(faces))}")
    sizes = sorted(s["size"] for s in spans if len(s["text"]) > 40)
    if sizes and not (9.4 if letter else 7.9) <= sizes[len(sizes) // 2] <= 14.1:
        bad.append(f"Schriftgröße {sizes[len(sizes) // 2]:.1f}")
    if any(min(c >> 16 & 255, c >> 8 & 255, c & 255) > 200 for c in {s["color"] for s in spans if s["text"].strip()}) and not any(d.get("fill") for p in doc for d in p.get_drawings()):
        bad.append("Text ist zu hell zum Lesen")
    for no in range(len(doc)):
        page, here = doc[no].rect, sorted((ln["box"] for ln in lines if ln["page"] == no), key=lambda x: (x[1], x[0]))
        if any(x[0] < 12 or x[1] < 5 or x[2] > page.width - 12 or x[3] > page.height - 8 for x in here):
            bad.append("Text läuft aus dem Rand")
        for a, c in zip(here, here[1:]):
            high, wide = min(a[3], c[3]) - max(a[1], c[1]), min(a[2], c[2]) - max(a[0], c[0])
            if wide > 5 and high > 0.45 * min(a[3] - a[1], c[3] - c[1]):
                bad.append("Zeilen liegen übereinander")
                break
        if letter and any(c[1] - a[3] > 170 for a, c in zip(here, here[1:])):
            bad.append("ein großes Loch mitten auf dem Blatt")
    over = sum(len(s["text"]) for ln in lines if ln["page"] > 0 for s in ln["spans"])
    return {"satz": list(dict.fromkeys(bad)), "seiten": len(doc), "zuviel": over}
