"""Kleine, abhängigkeitsfreie Helfer: Zeit, IDs, Hashes, atomare Dateiausgabe, YAML."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import pickle
import sqlite3
import re
import secrets
import tempfile
import unicodedata
from contextvars import ContextVar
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


# Woraus gerade etwas entsteht: Kennung des laufenden Aufrufs. Damit lässt sich nach einem Absturz erkennen, ob er noch gewirkt hat
CALL: ContextVar[str] = ContextVar("aufruf", default="")


# Die laufende Aktion, die sich merkt, wie es vorher war (ops/journal.py)
RUN: ContextVar[Any] = ContextVar("stan_aktion", default=None)


def changing(path: Path | str) -> None:
    """Vor jedem Schreiben, Umbenennen oder Löschen einer Datei aufrufen: Scheitert die Aktion oder fällt der Strom aus, kommt sie so zurück, wie sie war."""
    if run := RUN.get():
        run.keep(Path(path))


def disk_full(exc: BaseException) -> None:
    """Nach einem misslungenen Schreiben: Liegt es an der Platte, warten Hintergrundarbeit und Gespräch, bis sie wieder geht (ops/work.py)."""
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS):
        from .ops.work import disk
        disk(exc, sure=True)


def payload_hash(obj: Any) -> str:
    return sha256_bytes(canonical_json(obj).encode("utf-8"))


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o640) -> None:
    """Schreibt in eine Temp-Datei im selben Verzeichnis und ersetzt atomar."""
    changing(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException as exc:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        disk_full(exc)
        raise


def atomic_write_text(path: Path, text: str, mode: int = 0o640) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode)


_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)  # dieselben Regeln, in C statt Python: rund zehnmal schneller
_yaml_seen: dict[str, tuple[tuple, bytes]] = {}


def load_yaml(text: Any) -> Any:
    return yaml.load(text, Loader=_LOADER)  # noqa: S506 – beides sind Safe-Loader


def file_mark(st: os.stat_result) -> tuple:
    """Hat sich eine Datei geändert? STAN ersetzt Dateien immer ganz (neue Nummer), Editoren ändern mindestens die Zeit."""
    return st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size


def read_yaml(path: Path, default: Any = None) -> Any:
    """Gelesen und zerlegt wird nur, was sich geändert hat. Jeder Aufrufer bekommt eine eigene Kopie."""
    key = str(path)
    try:
        mark = file_mark(os.stat(key))
    except FileNotFoundError:
        _yaml_seen.pop(key, None)
        return default
    hit = _yaml_seen.get(key)
    if not hit or hit[0] != mark:
        with open(key, encoding="utf-8") as fh:
            mark, data = file_mark(os.fstat(fh.fileno())), load_yaml(fh)
        hit = (mark, pickle.dumps(data, pickle.HIGHEST_PROTOCOL))
        if len(_yaml_seen) > 20_000:
            _yaml_seen.clear()
        _yaml_seen[key] = hit
    data = pickle.loads(hit[1])  # noqa: S301 – selbst erzeugt, nur im Speicher
    return default if data is None else data


def dump_yaml(obj: Any) -> str:
    return yaml.safe_dump(obj, allow_unicode=True, sort_keys=False, width=100)


def split_frontmatter(text: str) -> tuple[dict, str]:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            meta = load_yaml(text[4:end]) or {}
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


OS_WORDS = {"ENOSPC": "Der Speicher ist voll", "EACCES": "Keine Berechtigung", "EPERM": "Keine Berechtigung", "ENOENT": "Gibt es nicht", "EEXIST": "Gibt es schon", "ENAMETOOLONG": "Der Name ist zu lang (höchstens 255 Zeichen je Ordner oder Datei)",
            "EISDIR": "Das ist ein Ordner", "ENOTDIR": "Das ist kein Ordner", "EROFS": "Dort lässt sich nichts schreiben", "ENOTEMPTY": "Der Ordner ist nicht leer", "EMFILE": "Zu viele offene Dateien"}


def reason(exc: BaseException) -> str:
    """Woran es lag, in Worten, mit denen Modell und Owner etwas anfangen können. Eigene Meldungen sind schon lesbar, fremde bekommen ihre Art dazu."""
    import errno
    if isinstance(exc, OSError) and (word := OS_WORDS.get(errno.errorcode.get(exc.errno or 0, ""))):
        name = str(exc.filename or "")
        return word + (f": {name if len(name) < 200 else name[:80] + ' … ' + name[-40:]}" if name else "")
    tb = exc.__traceback__
    while tb and tb.tb_next:
        tb = tb.tb_next
    ours = type(exc).__module__.startswith("stan.") or (type(exc) in (ValueError, RuntimeError) and tb is not None and str(tb.tb_frame.f_globals.get("__name__", "")).startswith("stan."))
    if ours and str(exc):
        return str(exc)
    if isinstance(exc, KeyError):
        return f"Es fehlt die Angabe {exc}"
    return f"Unerwarteter Fehler im Programm ({type(exc).__name__}): {str(exc)[:300]}"


def fold(s: str | None) -> str:
    """Kleinschreibung ohne Akzente und Umlautpunkte, zum Vergleichen."""
    s = (s or "").lower().replace("ß", "ss")
    if s.isascii():
        return s
    s = unicodedata.normalize("NFD", s)
    for c in set(s):
        if unicodedata.combining(c):
            s = s.replace(c, "")
    return s


def substring_index(conn, name: str, table: str, expr: str) -> bool:
    """Verzeichnis aller Dreiergruppen von Buchstaben: findet „vertrag“ mitten in „Mietvertrag“, ohne jeden Text durchzugehen.
    Es hält sich selbst aktuell. False, wenn die SQLite-Version das nicht kann (dann wird wie früher alles durchgegangen)."""
    try:
        with conn:
            new = not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone()
            conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {name} USING fts5(t, tokenize='trigram')")
            put = f"INSERT INTO {name}(rowid, t) VALUES (new.rowid, {expr.format('new.')});"
            conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name}_ai AFTER INSERT ON {table} BEGIN {put} END")
            conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name}_ad AFTER DELETE ON {table} BEGIN DELETE FROM {name} WHERE rowid=old.rowid; END")
            if new:
                conn.execute(f"INSERT INTO {name}(rowid, t) SELECT rowid, {expr.format('')} FROM {table}")
        return True
    except sqlite3.OperationalError:
        return False


def inside_query(part: str) -> str:
    return '"' + part.replace('"', '""') + '"'


def stem(word: str) -> str:
    """Beugungsendung weg, damit „Rechnungen“ auch „Rechnung“ findet. Bewusst grob: gesucht wird damit am Wortanfang."""
    w = word.lower()
    for end in ("ern", "en", "er", "es", "em", "e", "n", "s"):
        if w.endswith(end) and len(w) - len(end) >= 5:
            return w[: -len(end)]
    return w


def first_of(d: dict, *names: str):
    """Der erste dieser Einträge, der etwas enthält, sonst leer."""
    return next((d[n] for n in names if d.get(n)), "")


INVISIBLE = re.compile("[\u00ad\u200b\u2060\ufeff]")
_WRAPPED = re.compile(r"(?<=[a-zäöüß])[-\u00ad]\n(?!(?:und|oder|bzw|bis|sowie|wie|als)\b)(?=[a-zäöüß]{2})")


def unwrapped(text: str) -> str:
    """Am Zeilenende getrennte Wörter wieder zusammen („Projekt-⏎management“) und ohne unsichtbare Trennstellen: Das Modell schriebe sie sonst so ab."""
    return INVISIBLE.sub("", _WRAPPED.sub("", text))


def printable(text: str) -> str:
    """Ohne Steuerzeichen: Die nehmen weder Word noch Excel noch XML an. Zeilenumbruch und Tabulator bleiben. Unsichtbare Trennstellen aus kopierten Texten
    gehen auch weg: Beim Umbruch würden daraus Trennstriche mitten in der Zeile oder an falscher Stelle."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff\u00ad\u200b\u2060\ufeff]", "", text)
