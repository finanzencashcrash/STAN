"""Weitere Dateiformate: Mail (.eml, .mbox), Kalender (.ics), Kontakte (.vcf), E-Book (.epub) und Archive (.zip, .tar, .gz, .7z, .rar …). Dazu das Verzeichnis aller Leser."""

from __future__ import annotations

import email
import gzip
import io
import posixpath
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import zlib
from datetime import datetime
from email import policy
from pathlib import Path
from urllib.parse import unquote

from . import store
from .outlook import parse_msg, parse_onenote
from .parsers import MAX_ZIP_EXPANSION, Parsed, ParseError, Segment, _safe_zip, parse, parse_html, sniff_kind
from .word import parse_docx

MAX_MEMBERS = 300
MAX_MAILS = 20_000
NOT_INSIDE = ("image", "audio", "archive", "ole", "binary")  # in einem Archiv nur nennen: Schrifterkennung und Abschrift dauern je Datei Minuten


# ---------------- Mail ----------------
def parse_mail(data: bytes, filename: str) -> Parsed:
    m = email.message_from_bytes(data, policy=policy.default)
    p = Parsed("mail", "stan-mail", "1")

    def head(name: str) -> str:
        try:
            return str(m.get(name) or "").strip()
        except Exception:  # kaputte Kopfzeile: roh ist besser als gar nicht
            return str(dict(m.raw_items()).get(name, "")).strip()
    lines = [f"{label}: {v}" for label, name in (("Von", "From"), ("An", "To"), ("Kopie", "Cc"), ("Datum", "Date"), ("Betreff", "Subject")) if (v := head(name))]
    p.title_hint = head("Subject") or None
    body, attached = [], []
    for part in m.walk():
        if part.is_multipart():
            continue
        name, kind, raw = part.get_filename(), part.get_content_type(), part.get_payload(decode=True) or b""
        if name or not kind.startswith("text/"):
            attached.append((name or kind, raw))
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            text = raw.decode(charset, "replace")
        except LookupError:
            text = raw.decode("utf-8", "replace")
        body.append((kind, text))
    plain = [t for k, t in body if k != "text/html"]
    text = "\n".join(plain) if plain else "\n".join(s.text for _, t in body for s in parse_html(t.encode(), "mail.html").segments)
    if attached:
        lines.append("Anhänge: " + ", ".join(n for n, _ in attached))
    p.segments.append(Segment("section:Mail#1", "\n".join(lines) + "\n\n" + text.strip(), p.title_hint or "Mail"))
    _inside(p, attached)
    return p


def parse_mbox(data: bytes, filename: str) -> Parsed:
    """Ein ganzes Postfach in einer Datei, etwa aus dem Export von Google oder Thunderbird."""
    mails = [m for m in re.split(rb"(?:\A|\r?\n\r?\n)From [^\n]*\n", data) if m.strip()]
    if not data.startswith(b"From ") or not mails:
        raise ParseError("Kein lesbares Postfach")
    p = Parsed("mbox", "stan-mbox", "1")
    for i, raw in enumerate(mails[:MAX_MAILS], 1):
        one = parse_mail(raw, filename)
        for s in one.segments:
            p.segments.append(Segment(f"mail:{i}|{s.locator}", s.text, s.heading))
        p.tables += one.tables
        p.warnings += one.warnings
    if len(mails) > MAX_MAILS:
        p.warnings.append(f"Nur die ersten {MAX_MAILS} von {len(mails)} Mails gelesen")
    return p


# ---------------- Kalender und Kontakte ----------------
def _cards(text: str, kind: str):
    """Einträge aus iCalendar und vCard als Paare (Name, Zusätze, Wert). Umbrochene Zeilen beginnen mit einem Leerzeichen."""
    entry = None
    for line in re.sub(r"\r?\n[ \t]", "", text).splitlines():
        name, _, value = line.partition(":")
        name, *extra = name.upper().split(";")
        name = name.rsplit(".", 1)[-1]  # „item1.TEL“
        if name == "BEGIN" and value.strip().upper() == kind:
            entry = []
        elif name == "END" and value.strip().upper() == kind:
            if entry:
                yield entry
            entry = None
        elif entry is not None and value.strip():
            entry.append((name, extra, re.sub(r"\\([,;\\])", r"\1", value.replace("\\n", "\n").replace("\\N", "\n")).strip()))
    if entry:  # abgeschnitten: das Gelesene zählt trotzdem
        yield entry


def _when(value: str) -> str:
    from ..util import BERLIN
    for form in ("%Y%m%dT%H%M%SZ", "%Y%m%dT%H%M%S", "%Y%m%d"):
        try:
            t = datetime.strptime(value, form)
        except ValueError:
            continue
        if form.endswith("Z"):
            from datetime import timezone
            t = t.replace(tzinfo=timezone.utc).astimezone(BERLIN)
        return t.strftime("%d.%m.%Y" if form == "%Y%m%d" else "%d.%m.%Y %H:%M")
    return value


def parse_calendar(data: bytes, filename: str) -> Parsed:
    from .parsers import _decode
    p = Parsed("calendar", "stan-ics", "1")
    label = {"DTSTART": "Beginn", "DTEND": "Ende", "LOCATION": "Ort", "RRULE": "Wiederholung", "DESCRIPTION": "Beschreibung", "ORGANIZER": "Von"}
    for i, entry in enumerate(_cards(_decode(data), "VEVENT"), 1):
        got = {n: v for n, _, v in reversed(entry)}
        title = got.get("SUMMARY", "Ohne Titel")
        lines = [title, *(f"{word}: {_when(got[k]) if k.startswith('DT') else got[k]}" for k, word in label.items() if got.get(k))]
        p.segments.append(Segment(f"termin:{i}", "\n".join(lines), title[:80]))
    if not p.segments:
        raise ParseError("In dieser Kalenderdatei steht kein Termin")
    p.title_hint = p.segments[0].heading if len(p.segments) == 1 else f"{len(p.segments)} Termine"
    return p


def parse_contacts(data: bytes, filename: str) -> Parsed:
    from .parsers import _decode
    p = Parsed("contacts", "stan-vcf", "1")
    label = {"ORG": "Firma", "TITLE": "Aufgabe", "TEL": "Telefon", "EMAIL": "Mail", "ADR": "Adresse", "BDAY": "Geburtstag", "URL": "Webseite", "NOTE": "Notiz"}
    for i, entry in enumerate(_cards(_decode(data), "VCARD"), 1):
        got = {n: v for n, _, v in reversed(entry)}
        name = got.get("FN") or " ".join(x for x in reversed(got.get("N", "").split(";")) if x) or "Ohne Namen"
        lines = [name, *(f"{label[n]}: {', '.join(x for x in v.split(';') if x.strip())}" for n, _, v in entry if n in label)]
        p.segments.append(Segment(f"kontakt:{i}", "\n".join(lines), name[:80]))
    if not p.segments:
        raise ParseError("In dieser Kontaktdatei steht kein Kontakt")
    p.title_hint = p.segments[0].heading if len(p.segments) == 1 else f"{len(p.segments)} Kontakte"
    return p


# ---------------- E-Book ----------------
def parse_epub(data: bytes, filename: str) -> Parsed:
    from lxml import etree
    z = _safe_zip(data)
    strict = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
    names = z.namelist()
    book = next((n for n in names if n.endswith(".opf")), None)
    order: list[str] = []
    p = Parsed("epub", "stan-epub", "1")
    if book and (root := etree.fromstring(z.read(book), strict)) is not None:
        def every(tag):
            return (e for e in root.iter() if isinstance(e.tag, str) and etree.QName(e).localname == tag)
        files = {e.get("id"): posixpath.normpath(posixpath.join(posixpath.dirname(book), unquote(e.get("href") or ""))) for e in every("item")}
        order = [files[e.get("idref")] for e in every("itemref") if files.get(e.get("idref")) in names]
        p.title_hint = next((e.text.strip() for e in every("title") if e.text), None)
    for i, n in enumerate(order or [n for n in names if n.lower().endswith((".xhtml", ".html", ".htm"))], 1):
        for s in parse_html(z.read(n), n).segments:
            p.segments.append(Segment(f"chapter:{i}#{len(p.segments) + 1}", s.text, s.heading or f"Kapitel {i}"))
    if not p.segments:
        raise ParseError("In diesem E-Book steht kein lesbarer Text (kopiergeschützt oder leer)")
    return p


# ---------------- Archive ----------------
def _members(data: bytes, filename: str) -> list[tuple[str, bytes]]:
    if data[:2] == b"PK":
        try:
            z = _safe_zip(data)
        except zipfile.BadZipFile:  # abgeschnitten: was sich vorne noch findet
            from .rescue import parts
            if got := parts(data):
                return list(got.items())[:MAX_MEMBERS]
            raise
        infos = [i for i in z.infolist() if not i.is_dir()]
        if any(i.flag_bits & 1 for i in infos):
            raise ParseError("Das Archiv ist mit einem Passwort geschützt")
        try:
            files = [(i.filename, _entry(z, i)) for i in infos[:MAX_MEMBERS]]
        except NotImplementedError:  # eine Packart, die Python nicht kennt
            return _unpacked(data, filename)
        try:  # libarchive nimmt es mit den Prüfsummen weniger genau
            return files if all(raw != LOST for _, raw in files) else _unpacked(data, filename)
        except ParseError:
            return files
    room = MAX_ZIP_EXPANSION
    try:
        out = []
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            for i in t:
                if i.isfile() and len(out) < MAX_MEMBERS:
                    room -= i.size
                    if room < 0:
                        raise ParseError("Archiv expandiert zu stark (Zip-Bomb-Schutz)")
                    out.append((i.name, t.extractfile(i).read()))
        return out
    except tarfile.TarError:
        pass
    if data[:2] != b"\x1f\x8b":
        return _unpacked(data, filename)
    with gzip.open(io.BytesIO(data)) as f:
        raw = f.read(room + 1)
    if len(raw) > room:
        raise ParseError("Archiv expandiert zu stark (Zip-Bomb-Schutz)")
    return [(Path(filename).stem or "inhalt", raw)]


LOST = b"(im Archiv besch\xc3\xa4digt)"


def _entry(z: zipfile.ZipFile, i: zipfile.ZipInfo) -> bytes:
    """Eine beschädigte Datei im Archiv kostet nicht die übrigen."""
    try:
        return z.read(i)
    except (zipfile.BadZipFile, zlib.error, EOFError):
        return LOST


UNPACK = {"fehlt": "Dafür fehlt auf diesem PC libarchive (Paket libarchive13)", "passwort": "Das Archiv ist mit einem Passwort geschützt",
          "zu groß": "Archiv expandiert zu stark (Zip-Bomb-Schutz)", "leer": "Das Archiv ist leer"}


def _unpacked(data: bytes, filename: str) -> list[tuple[str, bytes]]:
    """.7z, .rar, .zst und alles andere, was libarchive kennt. Läuft abgeschirmt in einem eigenen Prozess, siehe unpack.py."""
    from . import office
    with tempfile.TemporaryDirectory(prefix="stan-archiv-") as d:
        Path(d, "datei").write_bytes(data)
        Path(d, "unpack.py").write_bytes(Path(__file__).with_name("unpack.py").read_bytes())
        try:
            # das ursprüngliche Python: Das aus der eigenen Umgebung liegt im Benutzerordner, und der ist im abgeschirmten Prozess leer
            r = subprocess.run([*office.boxed(d, sys.base_prefix), getattr(sys, "_base_executable", "") or sys.executable, "-I", f"{d}/unpack.py", f"{d}/datei", Path(filename).stem or "inhalt", str(MAX_ZIP_EXPANSION), str(MAX_MEMBERS)],
                               capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
        except subprocess.TimeoutExpired:
            raise ParseError("Das Auspacken dauert zu lange") from None
    if r.returncode:
        raise ParseError(UNPACK.get(r.stderr.decode("utf-8", "replace").strip(), "Das Archiv ist beschädigt oder in einem unbekannten Format"))
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
        return [(i.name, t.extractfile(i).read()) for i in t]


def _inside(p: Parsed, files: list[tuple[str, bytes]]) -> None:
    """Jede lesbare Datei im Inneren wie eine einzelne lesen. Was sich nicht lesen lässt, steht nur im Verzeichnis."""
    for name, raw in files:
        try:
            kind = sniff_kind(raw, name)
            if raw in (b"", LOST) or kind in NOT_INSIDE:
                continue
            part = parse(raw, name, kind)
        except ParseError as exc:
            p.warnings.append(f"{name}: {exc}")
            continue
        for s in part.segments:
            p.segments.append(Segment(f"file:{name}|{s.locator}", s.text, s.heading or name))
        for t in part.tables:
            t.name = f"{Path(name).stem} {t.name}" if t.name != Path(name).stem else t.name
            p.tables.append(t)


def parse_archive(data: bytes, filename: str) -> Parsed:
    files = _members(data, filename)
    p = Parsed("archive", "stan-archiv", "1")
    if files and all(raw == LOST for _, raw in files):
        raise ParseError("Das Archiv ist beschädigt: Keine einzige Datei darin lässt sich auspacken")
    listing = "\n".join(f"- {n} (beschädigt)" if raw == LOST else f"- {n} ({len(raw):,} Byte)".replace(",", ".") for n, raw in files)
    p.segments.append(Segment("section:Inhalt#1", f"Archiv mit {len(files)} Dateien:\n{listing}" if files else "Das Archiv ist leer.", "Inhalt"))
    _inside(p, files)
    return p


MORE = {"docx": parse_docx, "mail": parse_mail, "mbox": parse_mbox, "msg": parse_msg, "onenote": parse_onenote, "calendar": parse_calendar, "contacts": parse_contacts, "epub": parse_epub,
        "kindle": store.parse_kindle, "fb2": store.parse_fb2, "xps": store.parse_xps, "sqlite": store.parse_sqlite, "dbf": store.parse_dbf, "archive": parse_archive}
