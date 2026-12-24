"""Kleine, abhängigkeitsfreie Helfer: Zeit, IDs, Hashes, atomare Dateiausgabe, YAML."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

BERLIN = ZoneInfo("Europe/Berlin")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def berlin(dt: datetime | None = None) -> str:
    return (dt or utcnow()).astimezone(BERLIN).strftime("%d.%m.%Y %H:%M")


def new_id(prefix: str) -> str:
    return f"{prefix}_{utcnow().strftime('%Y%m%d')}_{secrets.token_hex(4)}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def payload_hash(obj: Any) -> str:
    return sha256_bytes(canonical_json(obj).encode("utf-8"))


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o640) -> None:
    """Schreibt in eine Temp-Datei im selben Verzeichnis und ersetzt atomar."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def atomic_write_text(path: Path, text: str, mode: int = 0o640) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode)


def read_yaml(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return default if data is None else data


def dump_yaml(obj: Any) -> str:
    return yaml.safe_dump(obj, allow_unicode=True, sort_keys=False, width=100)


def write_yaml(path: Path, obj: Any) -> None:
    atomic_write_text(path, dump_yaml(obj))


def split_frontmatter(text: str) -> tuple[dict, str]:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            meta = yaml.safe_load(text[4:end]) or {}
            return meta, text[end + 5 :]
    return {}, text


def join_frontmatter(meta: dict, body: str) -> str:
    return f"---\n{dump_yaml(meta)}---\n{body.lstrip()}"


def approx_tokens(text: str) -> int:
    """Grobe Schätzung (~3,5 Zeichen/Token für Deutsch). Nur für Budgets, nicht für Abrechnung."""
    return max(1, int(len(text) / 3.5))


def truncate_tokens(text: str, max_tokens: int) -> tuple[str, bool]:
    limit = int(max_tokens * 3.5)
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def first(items: list, n: int, hint: str = "") -> list:
    """Die ersten n Einträge. Fehlt etwas, sagt die letzte Zeile, wie viel: Eine still gekürzte Liste liest sich wie eine vollständige."""
    return items if len(items) <= n else [*items[:n], f"… und {len(items) - n} weitere{hint}"]


def clip(text: str, limit: int, note: str = "Auszug, nur hier gekürzt; das Original ist länger") -> str:
    """Kürzen, aber nie still: Sonst hält das Modell (oder der Owner) den Anfang für das Ganze."""
    text = text or ""
    return text if len(text) <= limit else f"{text[:limit]} …" + (f"[{note}]" if note else "")


def phone(nr: str) -> str:
    """Telefonnummer in einer Schreibweise: nur Ziffern mit Landesvorwahl (0157… und +49 (0)157… werden 49157…)."""
    d = re.sub(r"\D", "", re.sub(r"\(0\)", "", str(nr or "")))
    d = d[2:] if d.startswith("00") else "49" + d[1:] if d.startswith("0") else d
    return "49" + d[3:] if d.startswith("490") else d


def phone_in(text: str, nr: str) -> bool:
    """Steht genau diese Nummer im Text, in irgendeiner üblichen Schreibweise? Teile oder aneinandergereihte andere Zahlen zählen nicht."""
    n = phone(nr)
    if len(n) < 6:
        return False
    forms = [n, "00" + n] + (["0" + n[2:], "490" + n[2:]] if n.startswith("49") else [])
    return any(re.search(r"(?<!\d)" + r"[ \t\u00a0/().-]{0,3}".join(f) + r"(?!\d)", text or "") for f in forms)


MAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE = re.compile(r"\+?\(?\d[\d \t\u00a0/().-]{5,}\d")
WRITTEN_AT = re.compile(r"[\w.+-]+\s*[\[({]\s*(?:at|ät)\s*[\])}]\s*[\w.-]+(?:\s*[\[({]\s*(?:dot|punkt)\s*[\])}]\s*\w+)*", re.I)


def addresses(text: str) -> list[str]:
    """Mailadressen und Nummern aus einem Text, in der Schreibweise, in der sie dort stehen."""
    return list(dict.fromkeys([*MAIL.findall(text or ""), *WRITTEN_AT.findall(text or ""), *PHONE.findall(text or "")]))


def mail_in(text: str, address: str) -> bool:
    """Steht genau diese Adresse im Text? Auch in der Schreibweise name(at)firma.de."""
    t = re.sub(r"\s*[\[({]\s*(?:at|ät)\s*[\])}]\s*", "@", (text or "").lower())
    t = re.sub(r"\s*[\[({]\s*(?:dot|punkt)\s*[\])}]\s*", ".", t)
    return bool(re.search(r"(?<![\w.+-])" + re.escape(address.lower()) + r"(?![\w-]|\.\w)", t))


def compact_ids(ids: list[str], keep: int = 4) -> str:
    """["T3","T4",…,"T39"] -> "T3, T4, T5, T6 … T39 (37)" – lange ID-Listen blähen sonst Prompt und Antworten auf."""
    ids = list(ids)
    if len(ids) <= keep + 1:
        return ", ".join(ids)
    return ", ".join(ids[:keep]) + f" … {ids[-1]} ({len(ids)})"


def fold(s: str | None) -> str:
    """Kleinschreibung ohne Akzente und Umlautpunkte, zum Vergleichen."""
    return "".join(c for c in unicodedata.normalize("NFD", (s or "").lower().replace("ß", "ss")) if not unicodedata.combining(c))


def stem(word: str) -> str:
    """Beugungsendung weg, damit „Rechnungen“ auch „Rechnung“ findet. Bewusst grob: gesucht wird damit am Wortanfang."""
    w = word.lower()
    for end in ("ern", "en", "er", "es", "em", "e", "n", "s"):
        if w.endswith(end) and len(w) - len(end) >= 5:
            return w[: -len(end)]
    return w
