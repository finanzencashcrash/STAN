"""Aus einer beschädigten Office-Datei (abgebrochener Download, kaputter Stick) holen, was noch lesbar ist.

Das Inhaltsverzeichnis eines ZIP steht am Ende und fehlt bei einer abgeschnittenen Datei als Erstes; die Teile davor sind meist heil. Hier werden sie der
Reihe nach gesucht und jedes so weit entpackt, wie es geht.
"""

from __future__ import annotations

import re
import struct
import zlib

LIMIT = 60 * 1024 * 1024  # je Teil


def parts(data: bytes) -> dict[str, bytes]:
    """Alle auffindbaren Teile einer ZIP-Datei, ohne ihr Inhaltsverzeichnis zu brauchen."""
    out: dict[str, bytes] = {}
    starts = [m.start() for m in re.finditer(rb"PK\x03\x04", data)]
    for at, following in zip(starts, [*starts[1:], len(data)]):
        head = data[at:at + 30]
        if len(head) < 30:
            break
        method, size = struct.unpack("<H", head[8:10])[0], struct.unpack("<I", head[18:22])[0]
        n, extra = struct.unpack("<HH", head[26:30])
        name = data[at + 30:at + 30 + n].decode("utf-8", "replace")
        begin = at + 30 + n + extra
        raw = data[begin:begin + size if 0 < size <= len(data) - begin else following]
        if method == 8:
            raw = _inflate(raw)
        elif method:
            continue
        if raw and len(raw) > len(out.get(name, b"")):
            out[name] = raw
    return out


def _inflate(raw: bytes) -> bytes:
    d, got = zlib.decompressobj(-15), bytearray()
    try:
        for i in range(0, len(raw), 512):  # stückweise: Bis zur schadhaften Stelle bleibt alles erhalten
            got += d.decompress(raw[i:i + 512])
            if d.eof or len(got) > LIMIT:
                break
    except zlib.error:
        pass
    return bytes(got)


def _texts(xml: bytes, paragraph: str, run: str) -> list[str]:
    """Absätze aus XML, das nicht mehr wohlgeformt sein muss."""
    import html
    text = xml.decode("utf-8", "replace")
    out = []
    for block in re.split(rf"</(?:\w+:)?{paragraph}>", text):
        line = "".join(html.unescape(t) for t in re.findall(rf"<(?:\w+:)?{run}(?:\s[^<>]*)?>([^<]*)", block))
        if line.strip():
            out.append(line.strip())
    return out


def office(data: bytes, kind: str) -> list[tuple[str, str]]:
    """(Stelle, Text) aus Word, PowerPoint oder Excel. Leer, wenn nichts mehr zu holen ist."""
    got = parts(data)
    if kind == "docx":
        lines = [x for n in sorted(got) if re.match(r"word/(document|header\d*|footnotes)\.xml$", n) for x in _texts(got[n], "p", "t")]
        return [("section:Anfang#1", "\n".join(lines))] if lines else []
    if kind == "pptx":
        slides = sorted((int(m[1]), n) for n in got if (m := re.match(r"ppt/slides/slide(\d+)\.xml$", n)))
        return [(f"slide:{i}", "\n".join(t)) for i, n in slides if (t := _texts(got[n], "p", "t"))]
    if kind == "xlsx":
        shared = _texts(got.get("xl/sharedStrings.xml", b""), "si", "t")
        out = []
        for n in sorted(x for x in got if x.startswith("xl/worksheets/sheet")):
            rows = []
            for row in re.split(r"</(?:\w+:)?row>", got[n].decode("utf-8", "replace")):
                cells = []
                for attrs, inner in re.findall(r"<(?:\w+:)?c\b([^<>]*)>(.*?)</(?:\w+:)?c>", row, re.S):
                    v = re.search(r"<(?:\w+:)?(?:v|t)(?:\s[^<>]*)?>([^<]*)", inner)
                    if v:
                        i = v[1]
                        cells.append(shared[int(i)] if 't="s"' in attrs and i.isdigit() and int(i) < len(shared) else i)
                if cells:
                    rows.append(" | ".join(cells))
            if rows:
                out.append((f"sheet:{n.rsplit('/', 1)[-1][:-4]}!A1", "\n".join(rows)))
        return out
    return []
