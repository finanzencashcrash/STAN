"""Ein Buch in Lerneinheiten zerlegen: jede behandelt einen abgeschlossenen Abschnitt des Buchs, nicht eine Zahl von Seiten.

Die Überschriften aus dem Inhaltsverzeichnis werden im Text gesucht und der Text dort getrennt. Zu lange Abschnitte werden an ihren Unterüberschriften geteilt,
sehr kurze mit dem nächsten zusammengelegt. Abgedruckte Inhaltsverzeichnisse und Kopfzeilen fallen weg.
"""

from __future__ import annotations

import collections
import re

MAX_CHARS, SMALL = 7000, 900
MARK = re.compile(r"^\[([a-z_]+:[^\]\n]+)\]$", re.M)  # Fundstelle vor jedem Stück Text einer Einheit


def _find(title: str, text: str) -> re.Match | None:
    """Eine Überschrift als eigene Zeile(n), auch wenn sie im Buch umgebrochen ist."""
    words = [re.escape(w) for w in title.split()]
    return re.search(r"(?m)^[ \t]*" + r"\s+".join(words) + r"[ \t]*$", text, re.I) if words else None


def _key(line: str, locator: str) -> str:
    """Eine Zeile ohne die eigene Seitenzahl: „Seite 5 von 336“ und „Seite 6 von 336“ sind dieselbe Kopfzeile."""
    n = locator.removeprefix("page:")
    return re.sub(rf"(?<!\d){n}(?!\d)", "#", line.strip(), count=1) if n.isdigit() else line.strip()


def _running(segs: list[dict]) -> set[str]:
    """Kopf- und Fußzeilen: Zeilen am Rand, die (bis auf die Seitenzahl) auf den meisten Seiten stehen."""
    seen = collections.Counter(k for s in segs for k in {_key(x, s["locator"]) for x in (*s["text"].strip().split("\n")[:3], *s["text"].strip().split("\n")[-3:])} if k)
    return {k for k, n in seen.items() if len(segs) >= 6 and n > len(segs) * 0.5}


def _is_listing(text: str, titles: list[str]) -> bool:
    """Eine Seite, die nur Überschriften aufzählt, ist ein Inhaltsverzeichnis."""
    lines = [" ".join(re.sub(r"[.\s…]{3,}.*$", "", x).split()).lower() for x in text.split("\n")]
    lines = [x for x in lines if len(x) > 2]
    known = {" ".join(re.sub(r"[.…]{3,}.*$", "", t).split()).lower() for t in titles}
    return len(lines) >= 5 and sum(x in known or bool(re.match(r"\d+(\.\d+)+\.?\s", x)) for x in lines) > 0.5 * len(lines)


def leaves(segs: list[dict], toc: list[tuple[int, str, int]]) -> list[dict]:
    """Der Text des Buchs in der Reihenfolge, je Überschrift ein Stück: chapter, section, sub, locator, text."""
    levels = sorted({x[0] for x in toc})
    top = next((lv for lv in levels if sum(x[0] <= lv for x in toc) >= 4), levels[-1] if levels else 0)
    margin, at = _running(segs), collections.defaultdict(list)
    for x in toc:
        at[x[2]].append(x)
    out, now = [], {"chapter": "", "section": "", "sub": ""}
    for s in segs:
        text = "\n".join(x for x in s["text"].split("\n") if _key(x, s["locator"]) not in margin).strip()
        m = re.fullmatch(r"page:(\d+)", s["locator"])
        if not toc or not m:
            head = str(s.get("heading") or "")
            now = {"chapter": "", "section": head if head != "OCR" else "", "sub": ""}
            out.append({**now, "locator": s["locator"], "text": text})
            continue
        if _is_listing(text, [x[1] for x in toc]):
            continue
        pos = 0
        for level, title, _ in at[int(m[1])]:
            hit = _find(title, text[pos:])
            cut = pos + hit.start() if hit else pos
            if text[pos:cut].strip():
                out.append({**now, "locator": s["locator"], "text": text[pos:cut].strip()})
            pos = cut
            if level <= top:
                now = {"chapter": title, "section": title, "sub": ""}
            elif level == top + 1:
                now = {**now, "section": title, "sub": ""}
            else:
                now = {**now, "sub": title}
        if text[pos:].strip():
            out.append({**now, "locator": s["locator"], "text": text[pos:].strip()})
    return out


def _pieces(x: dict) -> list[dict]:
    out, text = [], x["text"]
    while len(text) > MAX_CHARS:
        cut = max(text.rfind("\n", 0, MAX_CHARS), text.rfind(". ", 0, MAX_CHARS) + 1, MAX_CHARS // 2)
        out.append({**x, "text": text[:cut]})
        text = text[cut:].strip()
    return out + ([{**x, "text": text}] if text else [])


def _size(items: list[dict]) -> int:
    return sum(len(x["text"]) for x in items)


def _split(items: list[dict]) -> list[list[dict]]:
    """Einen langen Abschnitt in etwa gleich große Teile, möglichst an einer Unterüberschrift."""
    items = [p for x in items for p in _pieces(x)]
    target, out, cur = _size(items) / max(1, -(-_size(items) // MAX_CHARS)), [], []
    for x in items:
        new = bool(cur) and x["sub"] != cur[-1]["sub"]
        if cur and (_size(cur) + len(x["text"]) > MAX_CHARS or new and _size(cur) + len(x["text"]) / 2 > target):
            out.append(cur)
            cur = []
        cur.append(x)
    if out and _size(cur) < SMALL:  # ein kurzer Rest bleibt beim Teil davor
        out[-1] += cur
        cur = []
    return out + ([cur] if cur else [])


def units(segs: list[dict], toc: list[tuple[int, str, int]]) -> list[dict]:
    """Die Einheiten: chapter, title, locators, source (Text mit der Fundstelle vor jedem Stück)."""
    groups: list[list[dict]] = []
    for x in leaves(segs, toc):
        last = groups[-1] if groups else None
        same = last and x["chapter"] == last[-1]["chapter"]
        if same and (x["section"] == last[-1]["section"] or _size(last) < SMALL):
            last.append(x)
        else:
            groups.append([x])
    for i in range(len(groups) - 1, 0, -1):  # ein kurzer Rest am Kapitelende gehört zum Abschnitt davor
        if _size(groups[i]) < SMALL and groups[i][0]["chapter"] == groups[i - 1][-1]["chapter"]:
            groups[i - 1] += groups.pop(i)
    out: list[dict] = []
    for g in groups:
        parts = _split(g)
        for n, p in enumerate(parts, 1):
            size = collections.Counter()
            for x in p:
                size[x["section"] or x["chapter"]] += len(x["text"])
            title = size.most_common(1)[0][0]
            if len(parts) > 1:
                sub = next((x["sub"] for x in p if x["sub"] and x["sub"] not in {y["sub"] for q in parts[:n - 1] for y in q}), "")
                title = f"{title}, {'ab ' + sub if sub else f'Teil {n}'}".strip(", ")
            text = "\n\n".join(f"[{x['locator']}]\n{x['text']}" for x in p)
            out.append({"chapter": p[0]["chapter"], "title": title or ("Einleitung" if toc else f"Teil {len(out) + 1}"), "locators": list(dict.fromkeys(x["locator"] for x in p)), "source": text})
    return out


def split_source(source: str) -> list[dict]:
    """Zurück in Stücke mit Fundstelle."""
    parts = MARK.split(source)
    return [{"locator": loc, "text": text.strip()} for loc, text in zip(parts[1::2], parts[2::2]) if text.strip()]
