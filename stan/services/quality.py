"""Die Qualitätsinstanz: Hier muss alles durch, was STAN aus der Hand gibt, ob Antwort, Datei, Mail, Nachricht oder Bericht.

Niemand muss daran denken: Jeder Datensatz des Modells kommt schon geprüft aus dem Client (record), und freien Text gibt es nur über write. Wer selbst prüft, sagt es dazu, und
stan/doors.py passt auf, dass kein Weg daran vorbeiführt, auch keiner, den STAN sich selbst baut.

Drei Stufen, damit es nicht spürbar Zeit kostet:
1. Nachrechnen (faults): Wochentage, Summen, Platzhalter, Doppeltes, Kauderwelsch, Zahlen und Adressen ohne Quelle. Kostet Millisekunden, läuft bei jeder Ausgabe.
2. Berichtigen (mend): Ist etwas gefunden, nennt das Modell nur die Stellen, die sich ändern, und das Programm setzt sie ein. Das dauert Sekunden statt eines ganzen
   zweiten Durchgangs, und der Rest bleibt Buchstabe für Buchstabe stehen.
3. Der eine Blick am Schluss (look): Ist etwas entstanden, das jemand bekommt, liest das Modell das ganze Ergebnis einmal gegen den Auftrag. Einmal je Auftrag, nicht je Teilschritt.
   Das Gespräch steht dafür noch im Zwischenspeicher, gelesen wird nur die Frage: ein bis zwei Sekunden, wenn nichts zu beanstanden ist.
"""

from __future__ import annotations

import json
import logging
import re

from ..agent.numbers import unsupported
from ..documents.brief import MACHINE, leftovers
from ..flaws import cut_off, fits, garbled, guarded, measured, texts
from ..llm.client import LLMBadOutput, LLMError
from ..agent.steps import variant
from ..util import MAIL, clip, mail_in
from .control import quiet, way

log = logging.getLogger("stan.quality")

FAULTS = variant({"maengel": {"type": "array", "maxItems": 8, "items": variant({"stelle": {"type": "string", "maxLength": 200}, "was": {"type": "string", "maxLength": 300}, "schwer": {"type": "boolean"}})}})
LOOK = ("[Interner Hinweis: die Endkontrolle] Gleich geht raus: {what}. Lies es noch einmal wie jemand, der es bekommt, gegen den Auftrag und das, was du gelesen hast. Fehlt etwas ausdrücklich Verlangtes, "
        "steht etwas Falsches oder nicht Belegtes darin, geht es an den Falschen? Nenn nur echte Mängel, stelle wörtlich abgeschrieben (leer, wenn etwas fehlt). schwer = so darf es niemand bekommen. "
        "Nichts zu beanstanden: leere Liste.")
CHANGES = variant({"aenderungen": {"type": "array", "maxItems": 20, "items": variant({"alt": {"type": "string", "minLength": 1, "maxLength": 2000}, "neu": {"type": "string", "maxLength": 2000}})}})
MEND = ("[Interner Hinweis: die Endkontrolle] So kann das noch nicht raus:\n{bad}\nGib nur die Stellen, die sich ändern: alt wörtlich und eindeutig abgeschrieben, neu, was dort stehen soll (leer = streichen). "
        "Alles Übrige bleibt, wie es ist. Ist es ausdrücklich so gewollt, etwa ein Zitat: leere Liste.")
# Lücken, die jemand noch füllen müsste. Eckige Klammern allein sagen nichts: [ ] ist ein Kästchen, [2] eine Quelle
GAP = re.compile(r"\[[^\]\n]{0,60}\b(?:einsetzen|einfügen|eintragen|ergänzen|ausfüllen|platzhalter|insert)\b[^\]\n]{0,30}\](?!\()|"
                 r"\[\s*(?:(?:dein|ihr|mein|your)e?[rnm]?\s+[^\]\n:]{2,40}|(?:vor|nach|firmen)?(?:name|datum|adresse|anschrift|ort|firma|betrag|telefonnummer|uhrzeit)(?:\s+(?:des|der|von|vom)\s+[^\]\n:]{2,40})?)\s*\](?!\()|"
                 r"\([^()\n]{2,40}\b(?:einsetzen|einfügen|eintragen|ergänzen|ausfüllen)\)|<(?-i:[A-ZÄÖÜ][A-ZÄÖÜ_ ]{2,30})>|\{\{[^}\n]{1,40}\}\}|\bX{3,}\b|\bLorem ipsum\b", re.I)
ENGLISH = set("the and you your with for this that will would please have has are was let me know if anything else need can could should our from about not but any more feel free to of in is it on as at be do we my".split())
GERMAN = set("der die das und ist nicht mit für auf ein eine zu den dem im in von sich wir ich sie du es an bei aus wird sind haben noch auch wenn am um bitte gern dir ihnen mir".split())
LINK = re.compile(r"https?://([^\s/)>\]\"“]+)(/[^\s)>\]\"“]{2,})")
NOTHING_SAID = "Das Ergebnis ist leer"


class Quality:
    def __init__(self, app):
        self.app = app

    # ---------------- 0. Aus dem Controlling (control.py): was hier zuletzt schiefging, und was diesmal ----------------
    def told(self, messages: list[dict], schema: dict | None = None) -> list[dict]:
        where = way(schema)
        return quiet(lambda: self.app.control.told(messages, where)) or messages

    def saw(self, schema: dict | None, bad: list[str]) -> None:
        where = way(schema)
        quiet(lambda: self.app.control.saw(where, bad))

    # ---------------- 1. Nachrechnen ----------------
    def faults(self, text: str, seen: str, kind: str = "antwort", scope: str = "owner") -> list[str]:
        return [*self.form(text, seen, kind, scope), *self.sourceless(text, seen)]

    def form(self, text: str, known: str = "", kind: str = "antwort", scope: str = "owner") -> list[str]:
        """Was sich am Text selbst nachweisen lässt. known: alles, was dem Modell vorlag, denn ein Fehler aus einem Zitat ist keiner. kind: antwort, datei, mail oder nachricht."""
        text = text or ""
        if not text.strip():
            return [NOTHING_SAID]
        out = measured(text, known, document=kind != "antwort")
        out += [f"Platzhalter „{m[0]}“" for m in GAP.finditer(text) if m[0] not in known]
        if kind != "antwort":
            out += guarded(lambda: _other_language(text, known))
        if kind in ("mail", "nachricht"):
            out += guarded(lambda: _around(text))
            out += [x for x in leftovers(text) if not any(x.split("„")[-1] in y for y in out)]
        elif kind == "datei" and (m := MACHINE.search(text[:400])):
            out.append(f"Bemerkung an den Owner im Text: „{m[0]}“")
        out += guarded(lambda: self._ids(text, known, scope, kind))
        return list(dict.fromkeys(out))

    @staticmethod
    def sourceless(text: str, seen: str, long_ints: bool = False) -> list[str]:
        """Zahlen, Mailadressen und Links, die nirgends stehen: vermutlich erfunden."""
        return list(dict.fromkeys([*unsupported(text, seen, long_ints=long_ints), *(x for x in MAIL.findall(text) if not mail_in(seen, x)),
                                   *(m[0].rstrip(".,;:") for m in LINK.finditer(text) if (m[1] + m[2]).rstrip(".,;:/") not in seen)]))

    def file(self, scope: str, doc_id: str) -> list[str]:
        """Eine Datei, die STAN gemacht hat, noch einmal ganz: alles, was daran nicht stimmt. unfit davon hält sie auf."""
        from ..documents.ops import text_of, unfit, written_here
        bad = unfit(self.app, scope, doc_id)
        return list(dict.fromkeys([*bad, *(measured(text_of(self.app, doc_id, scope), document=True) if written_here(self.app.documents.manifest(scope, doc_id)) else [])]))

    def _ids(self, text: str, seen: str, scope: str, kind: str) -> list[str]:
        """Kennungen, die es nicht gibt, und solche, mit denen ein Empfänger nichts anfangen kann. Kurze ohne Klammer bleiben außen vor: Vitamin D3 ist kein Dokument."""
        out = []
        for m in re.finditer(r"(\[|\()?\b(D|ENT)(\d{1,6})\b", text):
            ref = m[2] + m[3]
            if not m[1] and int(m[3]) < 10 or ref in seen and kind not in ("mail", "nachricht"):
                continue
            try:
                there = self.app.documents.manifest(scope, ref) if m[2] == "D" else self.app.google.there(ref)
            except (ValueError, OSError):
                there = None
            if not there:
                out.append(f"{ref} gibt es nicht")
            elif kind in ("mail", "nachricht"):
                out.append(f"{ref} ist eine interne Kennung, damit kann der Empfänger nichts anfangen")
        return out

    # ---------------- 2. Berichtigen ----------------
    def mend(self, messages: list[dict], text: str, bad: list[str], check=None, slot: int | None = None, **how) -> str:
        """Die beanstandeten Stellen berichtigen lassen. messages: das Gespräch, an dessen Ende text entstanden ist. check nennt, was an einem Text noch nicht stimmt."""
        talk = messages
        for _ in range(2):
            talk = [*talk, {"role": "user", "content": MEND.format(bad="\n".join(f"- {x}" for x in bad[:10]))}]
            try:
                got = self.app.llm.json(talk, CHANGES, slot=slot, max_tokens=1600, checked="mend rechnet das Ergebnis nach", **how).get("aenderungen") or []
            except LLMBadOutput as exc:
                log.info("Berichtigung kam nicht an: %s", exc)
                return text
            new, lost = changed(text, got)
            log.info("Endkontrolle: %d Mängel, %d Stellen berichtigt", len(bad), len(got) - len(lost))
            left = check(new) if check else []
            if new.strip() and len(left) <= len(bad):
                text = new
            if not got or not left and not lost:
                return text
            bad = [*left, *(f"diese Stelle steht so nicht oder mehrfach im Text: „{clip(x, 120)}“" for x in lost)]
            talk = [*talk, {"role": "assistant", "content": json.dumps({"aenderungen": got}, ensure_ascii=False)}]
        return text

    def fixed(self, messages: list[dict], text: str, kind: str = "antwort", more: str = "", also=None, scope: str = "owner", slot: int | None = None, **how) -> str:
        """Einen fertigen Text nachrechnen und, wenn nötig, berichtigen. messages endet mit der Antwort, aus der er stammt. more: was sonst noch als Beleg gilt. also: eine weitere Prüfung, die einen Grund nennt oder nichts."""
        seen = "\n".join([more, *(m["content"] for m in messages[:-1] if isinstance(m["content"], str))])

        def check(x: str) -> list[str]:
            return [*self.form(x, seen, kind, scope), *(f"steht in keiner Quelle: {y}" for y in self.sourceless(x, seen)), *([y] if also and (y := also(x)) else [])]
        if text:
            self.saw(None, bad := check(text))
        return self.mend(messages, text, bad, check, slot, **how) if text and bad else text

    def write(self, messages: list[dict], kind: str = "antwort", more: str = "", look: str = "", also=None, stop=None, scope: str = "owner", slot: int | None = None, max_tokens: int | None = None, **how) -> str:
        """Freien Text schreiben lassen, geprüft und berichtigt. look: was das ist; dann folgt der Blick am Schluss. stop(text): Das ist gar kein Ergebnis, nichts prüfen."""
        ask = self.app.llm.prose if how.get("priority") == "background" else self.app.llm.chat  # im Gespräch liest der Owner beim Schreiben mit
        how_raw = {**how, "checked": "fixed gleich danach"}
        got = ask(self.told(messages), slot=slot, max_tokens=max_tokens, **how_raw)
        text = (got.text or "").strip()
        if not text or stop and stop(text):
            return text
        if got.finish_reason == "length" and max_tokens:  # abgerissen: Der Rest kommt noch, sonst stünde ein halber Text da
            end = "Der Text riss ab, der Platz war voll. Schreib nur noch das Ende, höchstens zwei Sätze, und knüpf genau dort an."
            text = joined(text, (ask([*messages, {"role": "assistant", "content": got.text}, {"role": "user", "content": end}], slot=slot, max_tokens=300, **how_raw).text or "").strip())
        talk = [*messages, {"role": "assistant", "content": text}]
        text = self.fixed(talk, text, kind, more, also, scope, slot, **how)
        if look and (bad := self.look([*messages, {"role": "assistant", "content": text}], look, slot, **how)):
            text = self.mend([*messages, {"role": "assistant", "content": text}], text, bad, None, slot, **how)
            text = self.fixed([*messages, {"role": "assistant", "content": text}], text, kind, more, also, scope, slot, **how)
        return text

    def json(self, messages: list[dict], schema: dict, slot: int | None = None, own_numbers: bool = False, **how) -> dict:
        """Ein Datensatz mit Texten. Geprüft ist er wie jeder andere; own_numbers: Er darf eigene Zahlen haben, etwa im Rechenbeispiel einer Lektion."""
        d = self.app.llm.json(self.told(messages, schema), schema, slot=slot, checked="record gleich danach", **how)
        how.pop("max_tokens", None)
        return self.record(messages, schema, d, slot, own_numbers, **how)

    def record(self, messages: list[dict], schema: dict, d: dict, slot: int | None = None, own_numbers: bool = False, **how) -> dict:
        """Hier geht jeder Datensatz des Modells durch (LLMClient.json). Jedes Feld mit freiem Text wird nachgerechnet; Berichtigungen landen in dem Feld, in dem die Stelle steht.
        Was danach noch sicher unbrauchbar ist, kommt nicht heraus: Der Aufrufer behandelt es wie jede misslungene Antwort."""
        known = "\n".join(m["content"] for m in messages if isinstance(m["content"], str))

        def check(x: dict) -> list[str]:
            out = []
            for text, room in texts(x, schema):
                bad = [*self.form(text, known, "datei"), *(f"steht in keiner Quelle: {y}" for y in self.sourceless(text, known) if not own_numbers or "@" in y or "://" in y)]
                if room and len(text) >= room - 1 and not re.search(r"[.!?…)“\"\]]\s*$", text):  # der Platz im Feld war zu Ende, nicht der Satz
                    bad.append(f"bricht nach {len(text)} Zeichen mitten im Satz ab, kürzer fassen: „…{text[-60:]}“")
                out += bad
            return list(dict.fromkeys(out))
        talk = messages
        self.saw(schema, first := check(d))
        for _ in range(2):
            if not (bad := check(d) if first is None else first):
                return d
            first = None
            talk = [*talk, {"role": "assistant", "content": json.dumps(d, ensure_ascii=False)}, {"role": "user", "content": MEND.format(bad="\n".join(f"- {x}" for x in bad[:10]))}]
            try:
                got = self.app.llm.json(talk, CHANGES, slot=slot, max_tokens=1600, checked="record rechnet das Ergebnis nach", **how).get("aenderungen") or []
            except LLMBadOutput as exc:
                log.info("Berichtigung kam nicht an: %s", exc)
                break
            new = _within(d, got)
            log.info("Endkontrolle: %d Mängel in einem Datensatz, %d Stellen berichtigt", len(bad), len(got))
            if new == d or fits(new, schema):  # besteht darauf, oder die Änderung passt nicht ins Feld
                break
            d = new
        if left := [x for text, _ in texts(d, schema) for x in hard(text) if text not in known]:
            raise LLMBadOutput(f"unbrauchbar: {'; '.join(left)[:300]}")
        return d

    # ---------------- 3. Der eine Blick am Schluss ----------------
    def look(self, messages: list[dict], what: str, slot: int | None = None, **how) -> list[str]:
        """Die schweren Mängel laut Modell. Geht das gerade nicht, hält es die Arbeit nicht auf."""
        try:
            got = self.app.llm.json([*messages, {"role": "user", "content": LOOK.format(what=what)}], FAULTS, slot=slot, max_tokens=700, checked="nennt nur Stellen, die falsch sind", **how).get("maengel") or []
        except LLMError as exc:
            log.info("Endkontrolle ausgelassen: %s", exc)
            return []
        return [f"„{clip(s, 160)}“: {x['was']}" if (s := str(x.get("stelle") or "").strip(" „“\"")) else x["was"] for x in got if isinstance(x, dict) and x.get("schwer") and str(x.get("was") or "").strip()]


def _around(text: str) -> list[str]:
    """Was vor der Anrede und nach dem Gruß steht, aber nicht in die Mail gehört."""
    from ..documents.letter import CLOSING, OPENING
    lines = [x.strip() for x in text.strip().splitlines()]
    out = [f"der Betreff steht im Text: „{clip(x, 80)}“" for x in lines[:4] if re.match(r"\W*(?:betreff|subject|betr\.)\s*:", x, re.I)]
    start = next((n for n, x in enumerate(lines) if OPENING.match(x)), None)
    if start and not out and (before := " ".join(lines[:start]).strip()):
        out.append(f"vor der Anrede steht noch: „{clip(before, 80)}“")
    end = next((n for n, x in enumerate(lines) if (CLOSING.match(x) or re.match(r"(?:LG|VG|MfG|BG|Grü(?:ße|sse)|Gruß|Liebe Grüße|Bis dann|Bis bald)\b", x)) and len(x) < 60), None)
    if end is not None:
        out += [f"nach dem Gruß steht noch: „{clip(x, 80)}“" for x in lines[end + 1:] if not re.match(r"P\.?\s?S\b", x) and len(x.split()) > 3 and re.search(r"[?!]$|\b(?:ich|dir|dich|du)\b", x)]
    return out


def _other_language(text: str, known: str) -> list[str]:
    """Ein englischer Satz mitten in einem deutschen Text."""
    def score(s: str, words: set[str]) -> int:
        return sum(w in words for w in re.findall(r"[a-zäöüß]+", s.lower()))
    said = [x for x in re.split(r"\n+|(?<=[.!?])\s+", text) if x.strip()]
    english = [x for x in said if score(x, ENGLISH - GERMAN) >= 4 and not score(x, GERMAN - ENGLISH)]
    german = [x for x in said if score(x, GERMAN - ENGLISH) > score(x, ENGLISH - GERMAN)]
    if not german or len(english) > max(1, len(german) // 2):  # ganz oder zur Hälfte englisch ist Absicht
        return []
    return [f"ein Satz auf Englisch: „{clip(x, 100)}“" for x in english if x not in known and not re.search(r"[„“\"»]", x)]


def hard(text: str) -> list[str]:
    """Woran eine fertige Datei sicher scheitert: So etwas geht auch dann nicht raus, wenn das Modell darauf besteht."""
    return [*([x] if (x := garbled(text)) else []), *(f"Platzhalter „{m[0]}“" for m in GAP.finditer(text)), *([f"Bemerkung an den Owner im Text: „{m[0]}“"] if (m := MACHINE.search(text[:400])) else []),
            *([x] if (x := cut_off(text)) else [])]


def changed(text: str, changes: list[dict]) -> tuple[str, list[str]]:
    """Text mit den Änderungen und die Stellen, die es so nicht oder mehrfach gibt. Zeilenumbrüche und mehrere Leerzeichen dürfen anders abgeschrieben sein."""
    lost = []
    for c in changes:
        alt, neu = str(c.get("alt") or "").strip(), str(c.get("neu") or "").strip(" ")
        # nur ganze Wörter: „Projektleitung“ für „Projektmanage“ ergäbe sonst „Projektleitungment“
        spot = re.compile((r"(?<!\w)" if alt[:1].isalnum() else "") + r"\s+".join(map(re.escape, alt.split())) + (r"(?!\w)" if alt[-1:].isalnum() else ""))
        hits = list(spot.finditer(text)) if alt else []
        if len(hits) > 1 and len(alt) >= 40 and not neu.strip():  # Doppeltes streichen: einmal bleibt es stehen
            hits = hits[1:]
        elif len(hits) != 1:
            lost.append(c.get("alt") or "")
            continue
        for hit in reversed(hits):
            before, after = text[:hit.start()], text[hit.end():]
            if neu:  # fällt mit der Stelle ein Komma oder Leerzeichen weg, dürfen die Wörter daneben nicht zusammenkleben
                before += " " if re.search(r"[\w.,;:!?)]$", before) and neu[0].isalnum() else ""
                after = (" " if re.search(r"[\w.,;:!?)]$", neu) and re.match(r"\w", after) else "") + after
            elif re.search(r"[\w.,;:!?)]$", before) and re.match(r"\w", after):
                after = " " + after
            text = before + neu + after
        if not neu.strip():  # eine gestrichene Stelle hinterlässt keine Lücke
            text = re.sub(r"\n{3,}", "\n\n", re.sub(r"(?<=\S) +(?=[.,;:!?](?:\s|$))", "", re.sub(r"(?<=\S) {2,}(?=\S)", " ", text)))
    return text.strip(), lost


def joined(text: str, end: str) -> str:
    """Den nachgereichten Schluss anfügen, ohne dass sich die Nahtstelle wiederholt."""
    for n in range(min(len(text), len(end), 200), 3, -1):
        if text.endswith(end[:n]):
            return text + end[n:]
    return f"{text} {end}".strip() if end else text


def _within(d, changes: list[dict]):
    """Änderungen in alle Texte eines Datensatzes einsetzen."""
    if isinstance(d, str):
        here = [c for c in changes if str(c.get("alt") or "").strip() and " ".join(str(c["alt"]).split()) in " ".join(d.split())]
        return changed(d, here)[0] if here else d
    return {k: _within(v, changes) for k, v in d.items()} if isinstance(d, dict) else [_within(v, changes) for v in d] if isinstance(d, list) else d
