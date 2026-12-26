"""Microsoft-Dateien, die sonst kein Programm hier öffnet: Outlook-Mails (.msg) und OneNote-Abschnitte (.one). Nur Standardbibliothek.

Eine .msg-Datei ist ein kleines Dateisystem (MS-CFB) mit einem Eintrag je Eigenschaft; der Name nennt Nummer und Typ (MS-OXMSG), etwa __substg1.0_0037001F für den
Betreff. Von OneNote lesen wir nur die Textstücke, nicht die Anordnung auf der Seite.
"""

from __future__ import annotations

import codecs
import re
import struct
from datetime import datetime, timedelta, timezone

from .parsers import Parsed, ParseError, Segment, parse_html

END = 0xFFFFFFFA  # ab hier sind Sektornummern Markierungen
NAME, ATTACH, PERSON = "__substg1.0_", "__attach_version1.0_", "__recip_version1.0_"


# ---------------- Das Dateisystem in der Datei ----------------
def streams(data: bytes) -> dict[str, bytes]:
    """Alle Inhalte nach Pfad. Beschädigte Ketten enden, wo sie abreißen."""
    if len(data) < 1024 or data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ParseError("Keine Office-Datei")
    size = 1 << min(struct.unpack_from("<H", data, 30)[0], 16)
    first, _, cutoff, mini_at, _, more = struct.unpack_from("<6I", data, 48)
    room = 8 * len(data) + (1 << 20)  # viele Einträge dürfen nicht dieselben Daten vervielfachen

    def numbers(raw: bytes) -> tuple[int, ...]:
        return struct.unpack(f"<{len(raw) // 4}I", raw[:len(raw) // 4 * 4])

    def sector(i: int) -> bytes:
        return data[(i + 1) * size:(i + 2) * size]

    def chain(i: int, table, read) -> bytes:
        nonlocal room
        out, seen = [], set()
        while i < END and i < len(table) and i not in seen:
            seen.add(i)
            out.append(read(i))
            room -= len(out[-1])
            if room < 0:
                raise ParseError("Die Datei ist beschädigt")
            i = table[i]
        return b"".join(out)

    where, seen = list(struct.unpack_from("<109I", data, 76)), set()
    while more < END and more not in seen and len(part := numbers(sector(more))) == size // 4:
        seen.add(more)
        where += part[:-1]
        more = part[-1]
    fat = [n for i in where if i < END for n in numbers(sector(i))]
    folder = chain(first, fat, sector)
    entries = [folder[i:i + 128] for i in range(0, len(folder) - 127, 128)]
    if not entries:
        raise ParseError("Die Datei ist beschädigt")
    small = chain(struct.unpack_from("<I", entries[0], 116)[0], fat, sector)
    minifat = numbers(chain(mini_at, fat, sector))
    out: dict[str, bytes] = {}
    todo, seen = [(struct.unpack_from("<I", entries[0], 76)[0], "")], set()
    while todo:
        i, path = todo.pop()
        if i >= len(entries) or i in seen:
            continue
        seen.add(i)
        e = entries[i]
        name = path + e[:max(0, min(64, struct.unpack_from("<H", e, 64)[0]) - 2)].decode("utf-16-le", "replace")
        left, right, child = struct.unpack_from("<III", e, 68)
        todo += [(left, path), (right, path)]
        if e[66] == 1:
            todo.append((child, name + "/"))
        elif e[66] == 2:
            start, length = struct.unpack_from("<II", e, 116)
            out[name] = (chain(start, minifat, lambda k: small[k * 64:k * 64 + 64]) if length < cutoff else chain(start, fat, sector))[:length]
    return out


def _known(page: str) -> bool:
    try:
        return bool(codecs.lookup(page))
    except LookupError:
        return False


# ---------------- Outlook ----------------
class _Message:
    """Eine Mail in der Datei. Angehängte Mails stecken als eigener Ordner darin und sehen genauso aus."""

    def __init__(self, all_: dict[str, bytes], at: str = ""):
        self.all, self.at = all_, at
        page = self.number(0x3FFD)
        self.page = f"cp{page}" if page and _known(f"cp{page}") else "cp1252"
        self.inside = sorted({m[0] for n in all_ if (m := re.match(rf"{re.escape(at)}(?:{ATTACH}|{PERSON})[^/]*/", n))})

    def raw(self, tag: str, at: str | None = None) -> bytes:
        return self.all.get(f"{self.at if at is None else at}{NAME}{tag}0102", b"")

    def text(self, tag: str, at: str | None = None) -> str:
        base = f"{self.at if at is None else at}{NAME}{tag}"
        if (u := self.all.get(base + "001F")) is not None:
            return u.decode("utf-16-le", "replace").rstrip("\0")
        return self.all.get(base + "001E", b"").decode(self.page, "replace").rstrip("\0")

    def number(self, tag: int, at: str | None = None) -> int | None:
        """Feste Werte (Zahlen, Zeiten) stehen gesammelt in einem Eintrag, davor je nach Ebene ein Kopf."""
        base = self.at if at is None else at
        block = self.all.get(f"{base}__properties_version1.0", b"")
        for i in range(8 if at is not None else 24 if self.at else 32, len(block) - 15, 16):
            if struct.unpack_from("<H", block, i + 2)[0] == tag:
                return struct.unpack_from("<Q", block, i + 8)[0]
        return None

    def when(self) -> str:
        from ..util import BERLIN
        for tag in (0x0039, 0x0E06, 0x3007):  # abgeschickt, angekommen, angelegt
            if (t := self.number(tag)) and t < 1 << 60:
                return (datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=t // 10)).astimezone(BERLIN).strftime("%d.%m.%Y %H:%M")
        return ""

    def people(self, kind: int) -> str:
        out = []
        for at in self.inside:
            if PERSON in at[len(self.at):] and (self.number(0x0C15, at) or 1) & 3 == kind:
                name, mail = self.text("3001", at), self.text("39FE", at) or self.text("3003", at)
                out.append(f"{name} <{mail}>" if mail and mail != name and "@" in mail else name or mail)
        return ", ".join(out) or self.text({1: "0E04", 2: "0E03"}[kind])

    def sender(self) -> str:
        name = self.text("0C1A") or self.text("0042")
        mail = next((x for x in map(self.text, ("5D01", "5D02", "0C1F", "0065")) if "@" in x), "")
        return f"{name} <{mail}>" if mail and mail != name else name or mail

    def body(self) -> str:
        if text := self.text("1000").strip():
            return text
        if page := self.raw("1013") or self.text("1013").encode():
            return "\n".join(s.text for s in parse_html(page, "mail.html").segments)
        return rtf_text(unpack_rtf(self.raw("1009")))

    def attached(self) -> tuple[list[tuple[str, bytes]], list["_Message"]]:
        files, mails = [], []
        for at in self.inside:
            if ATTACH not in at[len(self.at):]:
                continue
            if any(n.startswith(f"{at}{NAME}3701000D/") for n in self.all):
                mails.append(_Message(self.all, f"{at}{NAME}3701000D/"))
            elif raw := self.raw("3701", at):
                files.append((self.text("3707", at) or self.text("3704", at) or self.text("3001", at) or "Anhang", raw))
        return files, mails


def parse_msg(data: bytes, filename: str) -> Parsed:
    from .more import _inside
    p = Parsed("mail", "stan-msg", "1")
    todo = [_Message(streams(data))]
    while todo and len(p.segments) < 200:
        m = todo.pop(0)
        files, mails = m.attached()
        title = m.text("0037")
        names = [n for n, _ in files] + [x.text("0037") or "Mail" for x in mails]
        head = [f"{k}: {v}" for k, v in (("Von", m.sender()), ("An", m.people(1)), ("Kopie", m.people(2)), ("Datum", m.when()), ("Betreff", title), ("Anhänge", ", ".join(names))) if v]
        text = m.body().strip()
        if not head and not text:
            continue
        p.title_hint = p.title_hint or title or None
        p.segments.append(Segment(f"section:Mail#{len(p.segments) + 1}", "\n".join(head) + "\n\n" + text, title or "Mail"))
        _inside(p, files)
        todo += mails
    if not p.segments:
        raise ParseError("In dieser Outlook-Datei steht kein Text")
    return p


# ---------------- RTF ----------------
RTF_START = (b"{\\rtf1\\ansi\\mac\\deff0\\deftab720{\\fonttbl;}{\\f0\\fnil \\froman \\fswiss \\fmodern \\fscript \\fdecor MS Sans SerifSymbolArialTimes New RomanCourier"
             b"{\\colortbl\\red0\\green0\\blue0\r\n\\par \\pard\\plain\\f0\\fs20\\b\\i\\u\\tab\\tx")


def unpack_rtf(raw: bytes) -> bytes:
    """Outlook speichert formatierten Text gepackt (MS-OXRTFCP): je acht Zeichen ein Steuerbyte, sonst Verweise auf die letzten 4096 Zeichen."""
    if raw[8:12] == b"MELA":
        return raw[16:]
    if raw[8:12] != b"LZFu":
        return b""
    ring, at, out, i = bytearray(RTF_START.ljust(4096, b"\0")), len(RTF_START), bytearray(), 16
    while i < len(raw):
        control = raw[i]
        i += 1
        for bit in range(8):
            if control >> bit & 1:
                if i + 1 >= len(raw):
                    return bytes(out)
                ref = raw[i] << 8 | raw[i + 1]
                i += 2
                if ref >> 4 == at:
                    return bytes(out)
                part = [(ref >> 4) + k for k in range((ref & 15) + 2)]
            elif i < len(raw):
                part, i = [None], i + 1
            else:
                return bytes(out)
            for k in part:
                c = raw[i - 1] if k is None else ring[k & 4095]
                out.append(c)
                ring[at] = c
                at = at + 1 & 4095
    return bytes(out)


RTF_TOKEN = re.compile(rb"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\(.)|([{}])|[\r\n]+|([^\\{}\r\n]+)", re.S)
RTF_SILENT = {b"fonttbl", b"colortbl", b"stylesheet", b"info", b"pict", b"object", b"themedata", b"colorschememapping", b"latentstyles", b"datastore", b"listtable", b"listoverridetable",
              b"generator", b"xmlnstbl", b"rsidtbl", b"htmltag", b"mmathPr", b"filetbl", b"revtbl"}
RTF_SIGNS = {b"par": "\n", b"line": "\n", b"row": "\n", b"sect": "\n", b"page": "\n", b"cell": " | ", b"tab": "\t", b"emdash": "—", b"endash": "–", b"bullet": "•", b"lquote": "‘",
             b"rquote": "’", b"ldblquote": "“", b"rdblquote": "”"}


RTF_FONTS = {128: "cp932", 129: "cp949", 134: "gbk", 136: "big5", 161: "cp1253", 162: "cp1254", 177: "cp1255", 178: "cp1256", 186: "cp1257", 204: "cp1251", 222: "cp874", 238: "cp1250"}


class _Rtf:
    """Ein Durchgang durch eine RTF-Datei. Zeichen kommen byteweise, deshalb wird erst übersetzt, wenn ein Stück zu Ende ist."""

    def __init__(self, data: bytes):
        self.data, self.out, self.bytes = data, [], bytearray()
        self.fonts = {int(f): RTF_FONTS[int(c)] for f, c in re.findall(rb"\\f(\d+)(?:\\(?!f\d)[a-z]+-?\d* ?)*?\\fcharset(\d+)", data[:200_000]) if int(c) in RTF_FONTS}
        self.base = self.page = "cp1252"
        self.quiet, self.after, self.skip, self.stack = False, 1, 0, []  # after: so viele Ersatzzeichen folgen auf ein \\u, skip: so viele davon stehen noch aus

    def add(self, text: str = "") -> None:
        if self.bytes:
            self.out.append(self.bytes.decode(self.page, "replace"))
            self.bytes.clear()
        if text and not self.quiet:
            self.out.append(text)

    def word(self, name: bytes, arg: int | None) -> None:
        if name in RTF_SILENT:
            self.quiet = True
        elif name == b"uc":
            self.after = 1 if arg is None else arg
        elif name == b"ansicpg" and _known(f"cp{arg}"):
            self.base = self.page = f"cp{arg}"
        elif name in (b"f", b"plain"):
            self.page = self.fonts.get(arg, self.base) if name == b"f" else self.base
        elif name == b"u" and arg is not None:
            self.add(chr(arg % 65536))
            self.skip = self.after
        elif name in RTF_SIGNS:
            self.add(RTF_SIGNS[name])

    def text(self) -> str:
        at = 0
        while at < len(self.data):
            m = RTF_TOKEN.match(self.data, at)
            at = m.end() if m else at + 1
            if not m:
                continue
            name, arg, code, sign, brace, plain = m.groups()
            raw = bytes.fromhex(code.decode()) if code else {b"~": b" ", b"_": b"-", b"-": b"", b"*": b""}.get(sign, sign) if sign else plain
            if raw is not None:
                self.quiet = self.quiet or sign == b"*"
                if not self.quiet:
                    self.bytes += raw[self.skip:]
                    self.skip = max(0, self.skip - len(raw))
                continue
            self.add()
            self.skip = 0 if brace else self.skip
            if brace == b"{":
                self.stack.append((self.quiet, self.after, self.page))
            elif brace:
                self.quiet, self.after, self.page = self.stack.pop() if self.stack else (False, 1, self.base)
            elif name == b"bin":
                at += max(0, int(arg or 0))
            elif name:
                self.word(name, int(arg) if arg else None)
        self.add()
        text = "".join(self.out).encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return re.sub(r"\n{3,}", "\n\n", text).strip()


def rtf_text(data: bytes) -> str:
    """Nur der Text, ohne Gestaltung."""
    return _Rtf(data).text()


# ---------------- OneNote ----------------
ONENOTE = bytes.fromhex("e4525c7b8cd8a74daeb15378d02996d3")
# Textfelder aus MS-ONE: Text einer Zeile (Unicode, sonst ANSI), Seitentitel, Beschreibung eines Bildes, Name einer eingefügten Datei
SAID = {0x1C001C22: "utf-16-le", 0x1C003498: "cp1252", 0x1C001CF3: "utf-16-le", 0x1C001E58: "utf-16-le", 0x1C001D9C: "utf-16-le"}
FIXED = {1: 0, 2: 0, 3: 1, 4: 2, 5: 4, 6: 8, 8: 0, 9: 4, 10: 0, 11: 4, 12: 0, 13: 4}  # Typ einer Eigenschaft -> Länge ihres Werts


def _properties(data: bytes, at: int, found: list[tuple[int, str]], depth: int = 0) -> int:
    """Ein Satz Eigenschaften (MS-ONESTORE 2.6.7): Anzahl, dann alle Kennungen, dann alle Werte. Gibt das Ende zurück, wirft ValueError, wenn hier keiner steht."""
    count = struct.unpack_from("<H", data, at)[0]
    if not 0 < count < 200 or depth > 6 or at + 2 + 4 * count > len(data):
        raise ValueError
    ids = struct.unpack_from(f"<{count}I", data, at + 2)
    at += 2 + 4 * count
    for i in ids:
        kind = i >> 26 & 31
        if kind == 7:
            n = struct.unpack_from("<I", data, at)[0]
            if at + 4 + n > len(data):
                raise ValueError
            if code := SAID.get(i & 0x7FFFFFFF):
                found.append((at, data[at + 4:at + 4 + n].decode(code, "replace")))
            at += 4 + n
        elif kind == 16:
            n = struct.unpack_from("<I", data, at)[0]
            at += 8 if n else 4
            for _ in range(min(n, 1000)):
                at = _properties(data, at, found, depth + 1)
        elif kind == 17:
            at = _properties(data, at, found, depth + 1)
        elif kind in FIXED:
            at += FIXED[kind]
        else:
            raise ValueError
    return at


def parse_onenote(data: bytes, filename: str) -> Parsed:
    """Frühere Fassungen einer Zeile bleiben in der Datei stehen, Doppeltes fällt hier weg."""
    found: list[tuple[int, str]] = []
    for code in SAID:
        for m in re.finditer(re.escape(struct.pack("<I", code)), data):
            for k in range(60):  # die Kennung steht irgendwo in ihrer Liste, davor deren Anzahl
                at = m.start() - 4 * k - 2
                if at < 0 or k and not 0 < data[at + 5] >> 2 & 31 < 18:
                    break
                if k < struct.unpack_from("<H", data, at)[0] < 200:
                    got: list[tuple[int, str]] = []
                    try:
                        _properties(data, at, got)
                    except (ValueError, struct.error):
                        continue
                    found += got
                    break
    lines = list(dict.fromkeys(t for _, x in sorted(set(found)) if (t := x.replace("\0", "").replace("\x0b", "\n").strip()) and "\ufffd" not in t))
    lines = [t for t in lines if len(t) < 8 or not any(o != t and o.startswith(t) for o in lines)]  # Zwischenstände beim Tippen
    if not lines:
        raise ParseError("In diesem OneNote-Abschnitt steht kein lesbarer Text")
    from .parsers import _split_markdown
    p = Parsed("onenote", "stan-onenote", "1", _split_markdown("\n".join(lines)))
    p.warnings.append("OneNote: nur der Text, die Reihenfolge kann von der Seite abweichen. Genauer geht es als PDF exportiert")
    return p
