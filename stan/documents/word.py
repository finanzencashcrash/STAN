"""Word-Dateien (.docx) lesen: Text, Überschriften, Tabellen und was am Rand steht (Fußnoten, Kommentare, nachverfolgte Änderungen)."""

from __future__ import annotations

import itertools
import re
from xml.etree import ElementTree as ET

from ..util import clip
from .parsers import Parsed, Table, _safe_zip, _split_markdown

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"  # dasselbe Textfeld noch einmal für alte Programme
GONE = {f"{W}del", f"{W}moveFrom"}
MAX_ROWS = 300


def live(node):
    """Alle Elemente der Reihe nach, ohne Ersatzfassungen für alte Programme und ohne den Inhalt von Gelöschtem."""
    todo = [node]
    while todo:
        n = todo.pop()
        yield n
        if n.tag not in GONE:
            todo += [c for c in reversed(n) if c.tag != FALLBACK]


def plain(node) -> str:
    return " ".join("".join(t.text or "" for t in p.iter(f"{W}t")).strip() for p in node.iter(f"{W}p")).strip()


def _span(cell) -> int:
    """Über so viele Spalten geht eine verbundene Zelle."""
    n = cell.find(f"{W}tcPr/{W}gridSpan")
    n = n.get(f"{W}val", "") if n is not None else ""
    return min(int(n), 60) if n.isdecimal() and int(n) else 1


class _Word:
    def __init__(self, z):
        self.z, self.names = z, set(z.namelist())
        self.p = Parsed("docx", "stan-docx", "2")
        self.lines: list[str] = []
        self.aside: list[str] = []  # Randbemerkungen zum Absatz, der gerade gelesen wird
        self.changed: list[tuple[str, str, str]] = []  # nachverfolgte Änderungen darin
        self.open: dict[str, list[str]] = {}  # Kommentare, deren markierte Stelle noch läuft
        self.notes = {kind: {n.get(f"{W}id"): plain(n) for n in self._root(f"word/{part}.xml", kind) if n.get(f"{W}type") in (None, "normal")}
                      for part, kind in (("footnotes", "footnote"), ("endnotes", "endnote"))}
        self.comments = {c.get(f"{W}id"): (c.get(f"{W}author") or "", plain(c)) for c in self._root("word/comments.xml", "comment")}

    def _root(self, name: str, tag: str) -> list:
        return list(ET.fromstring(self.z.read(name)).iter(W + tag)) if name in self.names else []

    # ---------- Absätze ----------
    def para(self, node) -> str:
        """Text eines Absatzes mit Zeilenumbrüchen und Tabulatoren. Was daneben steht, landet in aside."""
        out: list[str] = []
        for t in live(node):
            tag, said = t.tag.removeprefix(W), ""
            if tag == "t":
                said = t.text or ""
            elif tag in ("br", "cr"):
                said = "\n"
            elif tag == "tab" and not t.attrib:
                said = "\t"
            else:
                self._mark(tag, t)
            if said:
                out.append(said)
                for spot in self.open.values():
                    spot.append(said)
        return "".join(out).strip()

    def _mark(self, tag: str, t) -> None:
        nr = t.get(f"{W}id")
        if tag in ("footnoteReference", "endnoteReference"):
            if note := self.notes[tag.removesuffix("Reference")].get(nr):
                self.aside.append(f"[Fußnote {nr}: {note}]")
        elif tag == "commentRangeStart":
            self.open[nr] = []
        elif tag == "commentReference":
            who, what = self.comments.get(nr, ("", ""))
            spot = " ".join("".join(self.open.pop(nr, [])).split())
            if what:
                self.aside.append(f"[Kommentar{f' von {who}' if who else ''}{f' zu „{spot[:200]}“' if spot else ''}: {what}]")
        elif tag in ("ins", "del", "moveFrom"):
            text = "".join(x.text or "" for x in t.iter() if x.tag in (f"{W}t", f"{W}delText")).strip()
            if text:
                self.changed.append((t.get(f"{W}author") or "", "gelöscht" if t.tag in GONE else "eingefügt", text))

    # ---------- Aufbau ----------
    def flat(self, nodes):
        """Inhaltssteuerelemente (Vorlagen) auspacken."""
        for n in nodes:
            if n.tag == f"{W}sdt":
                inner = n.find(f"{W}sdtContent")
                yield from self.flat(inner if inner is not None else [])
            else:
                yield n

    def block(self, el) -> None:
        if el.tag == f"{W}p":
            style = el.find(f"{W}pPr/{W}pStyle")
            m = re.match(r"(?i)(heading|überschrift|title)\s*(\d?)", style.get(f"{W}val", "") if style is not None else "")
            text = self.para(el)
            if m and text:
                self.p.title_hint = self.p.title_hint or text
                text = f"{'#' * min(int(m.group(2) or 1), 6)} {text}"
            self.lines.append(text)
        elif el.tag == f"{W}tbl":
            self.table(el)
        elif el.tag == f"{W}altChunk":
            self.lines.append(f"\0{el.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')}")
        for (who, how), parts in itertools.groupby(self.changed, key=lambda c: c[:2]):
            self.aside.append(f"[Nachverfolgte Änderung{who and f' von {who}'}: {how} „{clip(' '.join(c[2] for c in parts), 300)}“]")
        self.lines += self.aside
        self.aside, self.changed = [], []

    def table(self, el) -> None:
        no = len(self.p.tables) + 1
        rows = [[c for tc in tr.findall(f"{W}tc") for c in ("\n".join(x for x in (self.para(q) for q in tc.iter(f"{W}p")) if x), *[""] * (_span(tc) - 1))] for tr in el.iter(f"{W}tr")]
        if len(rows) > 1:
            self.p.tables.append(Table(f"Tabelle {no}", rows[0], rows[1:], f"table:{no}"))
        for r in rows[:MAX_ROWS]:  # Inhalt auch als Text: Lebensläufe und Briefe sind oft mit Tabellen gesetzt
            if line := " | ".join(c.replace("\n", "; ") for c in r if c):
                self.lines.append(line)
        if len(rows) > MAX_ROWS:
            self.lines.append(f"(… und {len(rows) - MAX_ROWS} weitere Zeilen, vollständig in Tabelle {no})")
        self.lines.append("")

    def margin(self, what: str) -> list[str]:
        """Kopf- oder Fußzeilen: Kontaktdaten und Bankverbindung stehen oft nur dort. Seitenzahlen sind keine Angabe."""
        found = [self.para(q) for n in sorted(x for x in self.names if re.match(rf"word/{what}\d*\.xml$", x))[:3] for q in ET.fromstring(self.z.read(n)).iter(f"{W}p")]
        return [t for t in dict.fromkeys(found) if len(re.sub(r"(?i)seite|page|von|of|[\W\d_]", "", t)) > 2]

    def read(self) -> Parsed:
        body = ET.fromstring(self.z.read("word/document.xml")).find(f"{W}body")
        for el in self.flat(body if body is not None else []):
            self.block(el)
        if head := self.margin("header"):
            self.lines[:0] = [*head, ""]
        if foot := self.margin("footer"):
            self.lines += ["", *foot]
        self.p.segments = _split_markdown("\n".join(self.lines if not any(x.startswith("\0") for x in self.lines) else self.chunks()))
        return self.p

    def chunks(self) -> list[str]:
        """Als ganze Datei eingefügte Abschnitte (altChunk) an ihrer Stelle einsetzen."""
        from .parsers import ParseError, parse
        rels = "word/_rels/document.xml.rels"
        where = {r.get("Id"): "word/" + (r.get("Target") or "").removeprefix("/word/") for r in ET.fromstring(self.z.read(rels))} if rels in self.names else {}
        out = []
        for line in self.lines:
            name = where.get(line[1:]) if line.startswith("\0") else None
            if name in self.names:
                try:
                    out += [s.text for s in parse(self.z.read(name), name).segments]
                except ParseError:
                    pass
            elif not line.startswith("\0"):
                out.append(line)
        return out


def parse_docx(data: bytes, filename: str) -> Parsed:
    return _Word(_safe_zip(data)).read()
