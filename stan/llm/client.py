"""Client für llama.cpp `llama-server` (OpenAI-kompatibel + llama.cpp-Erweiterungen).

Wichtig für CPU-Betrieb:
- `cache_prompt=true` + fester `id_slot` je Konversation: der gemeinsame Präfix (Systemprompt + bisheriger
  Verlauf) liegt bereits im KV-Cache und wird NICHT bei jeder Nachricht neu verarbeitet.
- Thinking-Modus aus (chat_template_kwargs.enable_thinking=false) – verhindert minutenlange Gedankenschleifen.
- Strukturierte Ausgabe über JSON-Schema (Grammatik im Server), dadurch keine kaputten Tool-Calls.
- Genau ein generativer Job gleichzeitig (Lock). Ein Gespräch wartet nie auf Hintergrundarbeit: Die wird abgebrochen und
  danach von selbst wiederholt.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable

import httpx

from ..config import LLMConfig
from ..flaws import fits, garbled, looping, not_text, once, strays, strings, without_marks
from ..ops.work import WORK, gone
from .room import refit

log = logging.getLogger("stan.llm")
THINK_RE = re.compile(r"<think>.*?</think>\s*", re.S)
WATCH_FROM = 300  # ab so vielen möglichen Token wird mitgelesen


class LLMError(Exception):
    pass


def open_choice(node: dict) -> dict | None:
    """„Welches Vorhandene?“ (Kennungen, Namen) darf die Grammatik nicht erzwingen: Gibt es das Gemeinte nicht, müsste das Modell sonst ein anderes hinschreiben
    (nach „lebensplan“ gefragt, ging nur „bewerbung“). Es schreibt, was es meint, geprüft wird danach gegen die Liste. None = feste Auswahl, bleibt wie sie ist."""
    values = node.get("enum") if isinstance(node, dict) else None
    if not values:
        return None
    if node.get("vorhanden") and "" in values:  # leer = weglassen
        return {"type": "string", "maxLength": 80}
    words = [v for v in values if v == "keine"]  # „keine Anhänge“ steht neben den Kennungen
    rest = ",".join(str(v) for v in values if v != "keine") if words else ",".join(map(str, values))
    if m := re.fullmatch(r"([A-Z]{1,3})\d+(?:,\1\d+)*", rest):  # in einem Zug: Bei 1.000 Dokumenten steht dieselbe Liste in über 40 Werkzeugen
        number = f"{m[1]}[0-9]{{1,7}}"
        return {"type": "string", "pattern": f"^({'|'.join([*words, number])})$" if words else f"^{number}$"}
    if node.get("vorhanden"):
        return {"type": "integer"} if all(isinstance(v, int) for v in values) else {"type": "string", "minLength": 1, "maxLength": 80}
    return None


def _roomy(node):
    """Obergrenzen in Werkzeugargumenten etwas weiter fassen, als sie sind. Als harte Grammatik bricht die Grenze mitten im Satz ab oder macht aus 80 Mails 50,
    und das Modell hält es für erledigt. So schreibt es darüber hinaus, die Prüfung danach merkt es und sagt ihm, wie viel geht (loop.too_much)."""
    if isinstance(node, list):
        return [_roomy(x) for x in node]
    if not isinstance(node, dict):
        return node
    out = {k: _roomy(v) for k, v in node.items()}
    for k, least in (("maxLength", 20), ("maxItems", 2)):
        if isinstance(node.get(k), int):
            out[k] = node[k] + max(least, node[k] // 5)
    if isinstance(node.get("maximum"), int):
        del out["maximum"]
    return out


def grammar_schema(node):
    """Schema so umschreiben, dass llama.cpp daraus eine vollständige Grammatik baut: der Server kennt \\d in Mustern nicht
    und verlangt Anker – sonst lässt er an der Stelle stillschweigend beliebigen Text zu (falsche Datums- und Zeitformate)."""
    if isinstance(node, list):
        return [grammar_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    if choice := open_choice(node):
        node = {**{k: v for k, v in node.items() if k not in ("enum", "vorhanden", "type")}, **choice}
    out = {k: grammar_schema(v) for k, v in node.items()}
    if "action" in node and isinstance(out.get("args"), dict):
        out["args"] = _roomy(out["args"])
    pat = node.get("pattern")
    if isinstance(pat, str):
        pat = re.sub(r"\[([^\]]*)\\d([^\]]*)\]", r"[\g<1>0-9\g<2>]", pat).replace(r"\d", "[0-9]")
        out["pattern"] = ("" if pat.startswith("^") else "^.*") + pat + ("" if pat.endswith("$") else ".*$")
    return out


def background_slot(slots: int) -> int:
    """Letzter Slot gehört der Hintergrundarbeit (Skills, Prüfungen, Mails), die übrigen den Gesprächen."""
    return max(0, slots - 1)


def cut_at_quote(text: str) -> bool:
    """„Zitat" mit geradem Anführungszeichen beendet einen JSON-Text vorzeitig: Nach dem letzten „ kommt kein Schlusszeichen = abgeschnitten."""
    i = text.rfind("„")
    return i >= 0 and not re.search("[“”\"«»]", text[i:])


def _cut_texts(d) -> list[str]:
    if isinstance(d, str):
        return [d] if cut_at_quote(d) else []
    return [x for v in (d.values() if isinstance(d, dict) else d if isinstance(d, list) else ()) for x in _cut_texts(v)]


def dataset(comp: Completion, schema: dict) -> dict:
    """Der Datensatz aus einer Antwort. Leeres, Abgebrochenes, Unlesbares und Unvollständiges gilt nicht."""
    text = comp.text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```\w*\n?|```$", "", text).strip()
    if not text:
        raise LLMBadOutput("leere strukturierte Ausgabe")
    if comp.finish_reason == "length":
        raise LLMBadOutput("strukturierte Ausgabe abgeschnitten", text)
    try:
        d = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMBadOutput(f"kein gültiges JSON: {text[:120]}") from exc
    if why := fits(d, schema) if isinstance(d, dict) else "kein Datensatz":
        raise LLMBadOutput(f"{why}: {text[:120]}")
    return d


def _all(messages: list[dict]) -> str:
    return "\n".join(m["content"] for m in messages if isinstance(m["content"], str))


RESPELL = ("An diesen Stellen stehen Schriftzeichen, die da nicht hingehören:\n{}\n\nSchreib jede Stelle noch einmal richtig, in derselben Reihenfolge, ohne Nummer. Alles andere daran bleibt Wort für Wort.")
PROSE = {"type": "object", "additionalProperties": False, "required": ["text"], "properties": {"text": {"type": "string", "minLength": 1}}}
CUT = ("Dein letzter Versuch brach mitten im Satz ab, bei: …{}\nGrund: Ein gerades Anführungszeichen beendet den Text. Gib alles noch einmal vollständig aus "
       "und schließ jedes „ mit “.")


class TextInside:
    """Liest beim Schreiben von {"action": "answer", "text": "…"} den Text schon mit, damit er sofort zu sehen ist."""
    START = re.compile(r'^\s*\{\s*"action"\s*:\s*"answer"\s*,\s*"text"\s*:\s*"')

    def __init__(self, out: Callable[[str], None]):
        self.out, self.raw, self.at, self.done = out, "", None, False

    def __call__(self, delta: str) -> None:
        if self.done:
            return
        self.raw += delta
        if self.at is None:
            if m := self.START.match(self.raw):
                self.at = m.end()
            else:
                self.done = len(self.raw) > 60
                return
        end = self.at
        while end < len(self.raw) and self.raw[end] != '"':
            step = 1 if self.raw[end] != "\\" else 6 if self.raw[end + 1:end + 2] == "u" else 2
            if end + step > len(self.raw):
                break  # die Umschreibung (\n, \u00e4) kommt noch
            end += step
        self.done = end < len(self.raw) and self.raw[end] == '"'
        piece = self.raw[self.at:end]
        if re.search(r"\\u[dD][89abAB][0-9a-fA-F]{2}$", piece):  # erste Hälfte eines Zeichens
            return
        self.at = end
        if piece:
            self.out(json.loads(f'"{piece}"', strict=False))


class LLMBadOutput(LLMError):
    """Das Modell hat geantwortet, aber unbrauchbar (abgeschnitten, kein JSON): Ein zweiter, kürzerer Versuch lohnt sich."""

    def __init__(self, message: str, partial: str = ""):
        super().__init__(message)
        self.partial = partial  # was bis dahin geschrieben war


class LLMUnavailable(LLMError):
    """Nicht erreichbar, startet gerade oder mitten in der Antwort weg: Kommt es wieder, geht dieselbe Anfrage noch einmal."""


class LLMHiccup(LLMError):
    """Ausrutscher des Servers (Fehler 5xx, Zeitüberschreitung): Ein zweiter Versuch hilft oft."""


class LLMTooLong(LLMError):
    """Die Anfrage passt nicht in den Arbeitsspeicher. needed: wie viele Token es wirklich waren, there: wie viele hineinpassen."""

    def __init__(self, message: str, needed: int, there: int):
        super().__init__(message)
        self.needed, self.there = needed, there


class LLMBusy(LLMError):
    """Modell rechnet gerade für jemand anderen – kein Fehler, später erneut."""


@dataclass
class Completion:
    text: str
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    prompt_ms: float = 0.0
    gen_ms: float = 0.0
    total_ms: float = 0.0
    finish_reason: str | None = None
    raw: dict = field(default_factory=dict)

    def stats(self) -> str:
        tps = self.completion_tokens / (self.gen_ms / 1000) if self.gen_ms else 0
        return (f"prompt {self.prompt_tokens} tok (cache {self.cached_tokens}) in {self.prompt_ms/1000:.1f}s, "
                f"gen {self.completion_tokens} tok {tps:.1f} tok/s, gesamt {self.total_ms/1000:.1f}s")


class _Interrupted(Exception):
    """Hintergrundanfrage abgebrochen, weil ein Gespräch das Modell braucht."""


class LLMClient:
    PAUSE_S = 10       # so lange nach einem Gespräch fängt der Hintergrund nichts Neues an (zwischen zwei Schritten liegen Sekunden)
    WAIT_S = 180       # so lange wartet ein Gespräch, wenn das Modell neu startet (Laden dauert bis zu zwei Minuten)
    MAX_INTERRUPTS = 5  # danach läuft eine Hintergrundanfrage zu Ende, sonst käme sie an einem gesprächigen Tag nie durch

    def __init__(self, cfg: LLMConfig, quality: Callable | None = None):
        self.quality = quality  # Hier geht durch, was das Modell schreibt, bevor es jemand zu sehen bekommt
        self.cfg = cfg
        self._gen_lock = threading.Lock()  # ein generativer Job gleichzeitig
        self._count_lock = threading.Lock()
        self._waiting = 0  # wartende Chat-Anfragen: Hintergrundjobs lassen ihnen den Vortritt
        self._http = httpx.Client(base_url=cfg.base_url, timeout=httpx.Timeout(cfg.request_timeout_s, connect=5.0))
        # eigene Verbindungen ohne Wiederverwendung: Nur so lässt sich genau die laufende Hintergrundanfrage kappen
        self._bg_http = httpx.Client(base_url=cfg.base_url, timeout=httpx.Timeout(cfg.request_timeout_s, connect=5.0),
                                     limits=httpx.Limits(max_keepalive_connections=0))
        self._bg_stream = None
        self._last_chat = float("-inf")
        self.last: Completion | None = None
        self.stalled = 0  # so oft hintereinander kam gar nichts: Ab zweimal startet der Worker den Modelldienst neu
        self.answered_at = time.time()  # Lebenszeichen für die Selbstkontrolle
        self.history: list[dict] = []  # letzte Messwerte fürs Cockpit

    def health(self) -> dict:
        try:
            r = self._http.get("/health", timeout=3)
            ok = r.status_code == 200
            props = {}
            try:
                props = self._http.get("/props", timeout=3).json()
            except Exception:
                pass
            n_ctx = (props.get("default_generation_settings") or {}).get("n_ctx")
            return {"ok": ok, "status": r.json().get("status") if ok else r.text[:200], "n_ctx": n_ctx,
                    "model": props.get("model_path")}
        except httpx.HTTPError as exc:
            return {"ok": False, "status": f"nicht erreichbar: {exc}"}

    def chat(self, messages: list[dict], *, slot: int | None = None, max_tokens: int | None = None,
             temperature: float | None = None, json_schema: dict | None = None,
             on_token: Callable[[str], None] | None = None, stop: list[str] | None = None,
             priority: str = "interactive", wait_s: float | None = None, preempt: bool = True, think: int = 0, checked: str = "") -> Completion:
        """think: So viele Token darf das Modell vorher überlegen (0 = gar nicht). Der Gesprächsanfang im Zwischenspeicher bleibt dabei gültig.
        checked: wie bei json. Ohne die Angabe ist der Text geprüft und berichtigt."""
        if json_schema is None and self.quality and not checked:
            messages = self.quality().told(messages)
        comp = self._chat(messages, slot=slot, max_tokens=max_tokens, temperature=temperature, json_schema=json_schema, on_token=on_token, stop=stop, priority=priority, wait_s=wait_s, preempt=preempt, think=think)
        if json_schema is None and self.quality and not checked and comp.text and comp.finish_reason != "length":
            comp.text = self.quality().fixed([*messages, {"role": "assistant", "content": comp.text}], comp.text, slot=slot, priority=priority, wait_s=wait_s)
        return comp

    def _chat(self, messages: list[dict], *, slot, max_tokens, temperature, json_schema, on_token, stop, priority: str, wait_s, preempt: bool, think: int) -> Completion:
        if slot is None and priority != "interactive":
            slot = background_slot(self.cfg.slots)  # sonst verdrängt Hintergrundarbeit den Prompt-Cache des Chats
        body: dict = {
            "model": self.cfg.model_id,
            "messages": messages,
            "max_tokens": max_tokens or self.cfg.max_answer_tokens,
            "temperature": self.cfg.temperature if temperature is None else temperature,
            "cache_prompt": True,
            "stream": on_token is not None or (max_tokens or self.cfg.max_answer_tokens) >= WATCH_FROM,  # mitlesen: Hängt das Modell oder dreht es sich im Kreis, fällt es sofort auf
        }
        if slot is not None:
            body["id_slot"] = slot
        if stop:
            body["stop"] = stop
        if think:
            body |= {"chat_template_kwargs": {"enable_thinking": True}, "thinking_budget_tokens": think, "reasoning_budget_message": "\n\nGenug überlegt, jetzt das Ergebnis.\n"}
        elif self.cfg.disable_thinking:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        if json_schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "out", "schema": grammar_schema(json_schema)}}
            body["temperature"] = min(body["temperature"], 0.2) if temperature is None else temperature
        work = WORK.get() if priority != "ahead" else None
        if work and (had := work.answered(key := work.key(body))):  # der unterbrochene Anlauf hat das schon gefragt
            return Completion(**had)
        try:
            try:
                comp = self._sound(messages, body, json_schema, on_token, priority, wait_s, preempt, think)
            except LLMTooLong as exc:  # die Schätzung lag daneben: nach der echten Zahl kürzen, statt dieselbe zu lange Anfrage noch einmal zu schicken
                if not refit(messages, exc.needed, exc.there, body["max_tokens"]):
                    raise
                log.info("Anfrage war zu lang (%d von %d Token), ältere Ergebnisse gekürzt", exc.needed, exc.there)
                comp = self._sound(messages, body, json_schema, on_token, priority, wait_s, preempt, think)
        except LLMBusy as exc:
            gone(exc, 180)
            raise
        except LLMUnavailable as exc:
            gone(exc, 60)
            raise
        if work:
            work.answer(key, {"text": comp.text, "finish_reason": comp.finish_reason})
        return comp

    def _sound(self, messages: list[dict], body: dict, json_schema: dict | None, on_token, priority: str, wait_s: float | None, preempt: bool, think: int) -> Completion:
        odd = None
        for _ in range(3):  # Kauderwelsch ist ein Ausrutscher: noch einmal, mit anderem Zufall. Zweimal dasselbe ist so gemeint
            comp = self._once(body, on_token, priority, wait_s, preempt)
            again = "Schleife" if comp.finish_reason == "loop" else garbled(comp.text, _all(messages)) or body["max_tokens"] > 8 and not_text(comp.text) if json_schema is None and not think else ""
            if not again or again == odd and again not in ("leere Antwort", "abgebrochener Datensatz"):
                break
            log.info("Antwort des Modells misslungen (%s), noch einmal", again.split("„")[0])
            odd, body["temperature"] = again, 0.7
            if on_token:
                on_token(None)
        if comp.finish_reason == "loop":
            comp.text, comp.finish_reason = once(comp.text) if json_schema is None else comp.text, "length"
        if json_schema is None and odd and not think:
            comp.text = without_marks(comp.text) or comp.text
        return comp

    def _once(self, body: dict, on_token, priority: str, wait_s: float | None, preempt: bool) -> Completion:
        start = time.monotonic()
        if priority == "interactive":
            comp = self._steady(lambda: self._run_chat(body, on_token), on_token)
        elif priority == "ahead":
            comp = self._run_ahead(body, 5 if wait_s is None else wait_s)
        else:
            comp = self._steady(lambda: self._run_background(body, on_token, 5 if wait_s is None else wait_s, preempt), on_token)
        comp.text = THINK_RE.sub("", comp.text).strip()
        self.last, self.answered_at, self.stalled = comp, time.time(), 0
        self.history = (self.history + [{"ts": time.time(), "prompt": comp.prompt_tokens, "cached": comp.cached_tokens,
                                         "gen": comp.completion_tokens, "ms": comp.total_ms, "chat": priority == "interactive", "start": start,
                                         "wait_ms": max(0.0, (time.monotonic() - start) * 1000 - comp.total_ms),
                                         "read_ms": comp.prompt_ms, "write_ms": comp.gen_ms}])[-400:]
        return comp

    def _patience(self, body: dict) -> httpx.Timeout:
        """Wie lange Stille normal ist, richtet sich nach der Arbeit: Lesen mit mindestens 40 Token je Sekunde, Schreiben mit 4 (gemessen sind 120 und 14).
        Mit einer festen Grenze fiele ein hängender Server erst nach zehn Minuten auf."""
        parts = [p for m in body["messages"] for p in (m["content"] if isinstance(m["content"], list) else [{"text": m["content"]}])]
        t = 90 + sum(len(p.get("text") or "") for p in parts) / 3 / 40 + 240 * sum("image_url" in p for p in parts) + (0 if body["stream"] else body["max_tokens"] / 4)
        return httpx.Timeout(min(self.cfg.request_timeout_s, t), connect=5.0)

    def _generate(self, body: dict, on_token, background: bool = False) -> Completion:
        t0 = time.monotonic()
        if body["stream"]:
            return self._stream(body, on_token, t0, background)
        return self._whole(self._post(body, background).json(), body, t0)

    def _whole(self, data: dict, body: dict, t0: float) -> Completion:
        choice = (data.get("choices") or [{}])[0]
        said = choice.get("message") or {}
        text = said.get("content") or ""
        if not THINK_RE.sub("", text).strip() and "thinking_budget_tokens" in body:  # der Platz ging fürs Überlegen drauf: Dessen Ende ist der Stand der Dinge
            text = (said.get("reasoning_content") or text).replace("<think>", "")[-2000:]
        return self._completion(text, data, choice.get("finish_reason"), t0)

    def _steady(self, run: Callable[[], Completion], on_token) -> Completion:
        """Eine Anfrage ändert nichts, sie darf also wiederholt werden: Ein Neustart oder Ausrutscher des Modells kostet Zeit, nicht die Antwort."""
        end, left, down = time.monotonic() + self.WAIT_S, 2, 0
        while True:
            try:
                return run()
            except LLMUnavailable as exc:
                down += 1
                if self.last is None or not self._back(end):  # hat es noch nie geantwortet, läuft es wohl gar nicht: gleich sagen
                    raise
                if down >= 3:  # es kommt wieder und ist bei genau dieser Anfrage gleich wieder weg: Warten hilft nicht, sonst ginge das ewig so
                    raise LLMHiccup(f"Das Sprachmodell bricht bei dieser Anfrage immer wieder ab ({exc})") from exc
            except LLMHiccup:
                left -= 1
                if left < 0:
                    raise
                time.sleep(2)
                self._back(end)
            if on_token:
                on_token(None)  # der halbe Text gilt nicht mehr

    def _back(self, end: float) -> bool:
        """Warten, bis das Modell wieder bereit ist."""
        while True:
            if self.health().get("ok"):
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(2)

    def _run_chat(self, body: dict, on_token) -> Completion:
        with self._count_lock:
            self._waiting += 1
            self._cut_background()
        try:
            acquired = self._gen_lock.acquire(timeout=self.cfg.request_timeout_s)
        finally:
            with self._count_lock:
                self._waiting -= 1
        if not acquired:
            raise LLMBusy("Sprachmodell ist belegt")
        try:
            return self._generate(body, on_token)
        finally:
            self._last_chat = time.monotonic()
            self._gen_lock.release()

    def _run_ahead(self, body: dict, wait_s: float) -> Completion:
        """Vorauslesen: gleich nach dem Gespräch, vor der übrigen Hintergrundarbeit, und sofort weg, wenn eine Nachricht kommt.
        Wiederholt wird nichts: Der Server behält, was er bis dahin gelesen hat, und genau das braucht die Nachricht."""
        if not self._gen_lock.acquire(timeout=wait_s):
            raise LLMBusy("Sprachmodell ist belegt")
        try:
            if self._waiting:
                raise LLMBusy("Eine Nachricht geht vor")
            return self._generate(body, None, background=True)
        except _Interrupted:
            raise LLMBusy("Eine Nachricht geht vor") from None
        finally:
            self._gen_lock.release()

    def _run_background(self, body: dict, on_token, wait_s: float, preempt: bool) -> Completion:
        for n in range(self.MAX_INTERRUPTS + 1):
            if not self._acquire_background(max(wait_s, 900) if n else wait_s):
                raise LLMBusy("Sprachmodell ist belegt")
            try:
                return self._generate(body, on_token, background=preempt and n < self.MAX_INTERRUPTS)
            except _Interrupted:
                continue
            finally:
                self._gen_lock.release()
        raise LLMBusy("Sprachmodell ist belegt")

    def _cut_background(self) -> None:
        """Verbindung der laufenden Hintergrundanfrage kappen; llama-server bricht sie dann ab. Aufruf nur mit _count_lock."""
        sock = self._bg_stream and self._bg_stream.get_extra_info("socket")
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # war gerade fertig

    def _trace(self, name: str, info: dict) -> None:
        if name == "connection.connect_tcp.complete":
            with self._count_lock:
                self._bg_stream = info["return_value"]
                if self._waiting:  # das Gespräch kam, bevor die Verbindung stand
                    self._cut_background()

    def slot_action(self, slot: int, action: str, filename: str | None = None, *, wait_s: float = 10) -> bool:
        """llama-server Slot-API: save | restore | erase. False bei Fehler (z. B. ohne --slot-save-path)."""
        if not self._gen_lock.acquire(timeout=wait_s):
            return False
        try:
            body = {"filename": filename} if filename else {}
            r = self._http.post(f"/slots/{slot}", params={"action": action}, json=body, timeout=300)
            return r.status_code == 200
        except httpx.HTTPError:
            return False
        finally:
            self._gen_lock.release()

    def _acquire_background(self, wait_s: float) -> bool:
        end = time.monotonic() + wait_s
        while True:
            if not self._waiting and time.monotonic() - self._last_chat >= self.PAUSE_S and self._gen_lock.acquire(timeout=0.2):
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)

    def busy(self) -> bool:
        return self._gen_lock.locked()

    def _how(self, body: dict, background: bool) -> tuple[httpx.Client, dict]:
        wait = self._patience(body)
        return (self._bg_http, {"json": body, "timeout": wait, "extensions": {"trace": self._trace, "timeout": wait.as_dict()}}) if background else (self._http, {"json": body, "timeout": wait})

    @contextmanager
    def _line(self, background: bool):
        """Was auf der Leitung schiefgehen kann, in den Fehlerarten von hier."""
        try:
            yield
        except httpx.ConnectError as exc:
            raise LLMUnavailable(f"llama-server unter {self.cfg.base_url} nicht erreichbar") from exc
        except httpx.TimeoutException as exc:
            self.stalled += 1
            raise LLMHiccup("Zeitüberschreitung beim Sprachmodell") from exc
        except httpx.TransportError as exc:
            if background and self._waiting:
                raise _Interrupted from exc
            raise LLMUnavailable(f"Verbindung zum Sprachmodell abgerissen: {exc}") from exc
        finally:
            if background:
                with self._count_lock:
                    self._bg_stream = None

    def _post(self, body: dict, background: bool = False) -> httpx.Response:
        with self._line(background):
            http, how = self._how(body, background)
            r = http.post("/v1/chat/completions", **how)
        self._check(r.status_code, r.text)
        return r

    @staticmethod
    def _check(status: int, text: str) -> None:
        if status == 503:
            raise LLMUnavailable("Das Modell lädt noch")
        if status >= 400 and (m := re.search(r'"n_prompt_tokens":\s*(\d+),\s*"n_ctx":\s*(\d+)', text) or re.search(r"\((\d+) tokens\) exceeds the available context size \((\d+) tokens\)", text)):
            raise LLMTooLong(f"llama-server Fehler {status}: {text[:300]}", int(m.group(1)), int(m.group(2)))
        if status >= 400:
            raise (LLMHiccup if status >= 500 else LLMError)(f"llama-server Fehler {status}: {text[:300]}")

    def _completion(self, text: str, data: dict, finish: str | None, t0: float) -> Completion:
        usage = data.get("usage") or {}
        timings = data.get("timings") or {}
        return Completion(
            text=text,
            prompt_tokens=usage.get("prompt_tokens") or timings.get("prompt_n", 0) + timings.get("cache_n", 0),
            cached_tokens=timings.get("cache_n", 0) or ((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0),
            completion_tokens=usage.get("completion_tokens") or timings.get("predicted_n", 0),
            prompt_ms=timings.get("prompt_ms", 0.0), gen_ms=timings.get("predicted_ms", 0.0),
            total_ms=(time.monotonic() - t0) * 1000, finish_reason=finish, raw={"timings": timings})

    def _stream(self, body: dict, on_token: Callable[[str], None] | None, t0: float, background: bool = False) -> Completion:
        """Mitlesen, während es schreibt. Dreht es sich im Kreis, wird sofort aufgelegt: Bis zur Obergrenze wären es Minuten."""
        parts: list[str] = []
        thought, last, finish, size, looked = [], {}, None, 0, 0
        with self._line(background):
            http, how = self._how(body, background)
            with http.stream("POST", "/v1/chat/completions", **how) as r:
                if r.status_code >= 400:
                    self._check(r.status_code, r.read().decode(errors="replace"))
                if "event-stream" not in r.headers.get("content-type", "") and not r.read().lstrip().startswith(b"data:"):  # dieser Server schickt alles auf einmal
                    return self._whole(r.json(), body, t0)
                for line in r.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        data = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    if data.get("error"):
                        raise LLMHiccup(f"llama-server Fehler: {str(data['error'])[:300]}")
                    last = data
                    ch = (data.get("choices") or [{}])[0]
                    delta = (ch.get("delta") or {}).get("content") or ""
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
                    if "thinking_budget_tokens" in body:
                        thought.append((ch.get("delta") or {}).get("reasoning_content") or "")
                    if delta:
                        parts.append(delta)
                        size += len(delta)
                        if on_token:
                            on_token(delta)
                        if size - looked >= 400:
                            looked = size
                            if looping("".join(parts)[-6000:].replace("\\n", "\n"), 5):
                                finish = "loop"
                                break
        if not finish and not last.get("timings"):  # mitten im Text zu Ende: Der Server ist weg, nicht fertig
            if background and self._waiting:  # eine gekappte Leitung endet manchmal einfach, ohne Fehler
                raise _Interrupted
            raise LLMUnavailable("Verbindung zum Sprachmodell abgerissen")
        text = "".join(parts)
        if thought and not THINK_RE.sub("", text).strip():
            text = "".join(thought).replace("<think>", "")[-2000:]
        return self._completion(text, last, finish, t0)

    def json(self, messages: list[dict], schema: dict, *, slot: int | None = None, max_tokens: int = 512,
             priority: str = "interactive", wait_s: float | None = None, on_text: Callable[[str | None], None] | None = None, checked: str = "") -> dict:
        """on_text bekommt den Text einer Antwort schon beim Schreiben. Strukturierte Ausgabe. Leere/abgebrochene/ungültige Ausgaben => LLMError (blockiert, kein Raten).
        Was zurückkommt, ist geprüft und, wo nötig, berichtigt. Prüft es der Aufrufer selbst, weil er mehr weiß (Quellen, Empfänger, Dateiart), nennt checked, wo das geschieht.
        Wer nichts sagt, bekommt die Prüfung: Vergessen kann man sie nicht (stan/doors.py)."""
        if self.quality and not checked:
            messages = self.quality().told(messages, schema)
        d = self._record(messages, schema, slot=slot, max_tokens=max_tokens, priority=priority, wait_s=wait_s, on_text=on_text)
        return d if checked or not self.quality else self.quality().record(messages, schema, d, slot=slot, priority=priority, wait_s=wait_s)

    def _record(self, messages: list[dict], schema: dict, *, slot: int | None, max_tokens: int, priority: str, wait_s: float | None, on_text: Callable[[str | None], None] | None) -> dict:
        """Endet ein Text an einem geraden Anführungszeichen, wird bis zu zweimal neu geschrieben, sonst ginge der Rest still verloren."""
        before = None
        for n in range(3):
            ask, odd = messages if not before else [*messages, {"role": "user", "content": CUT.format(before[0][-80:])}], None
            for fresh in range(3):
                try:
                    d = self._json(ask, schema, slot=slot, max_tokens=max_tokens, priority=priority, wait_s=wait_s, on_text=on_text, fresh=bool(fresh))
                    again = garbled("\n\n".join(strings(d)), _all(ask))
                    if not again or again == odd or fresh == 2:
                        break
                    if better := self._respelled(ask, d, schema, slot=slot, priority=priority, wait_s=wait_s):
                        d = better
                        break
                    log.info("Antwort des Modells misslungen (%s), noch einmal", again.split("„")[0])
                    odd = again
                except LLMBadOutput as exc:
                    if exc.partial or fresh == 2:  # zu lang hilft nur kürzer. Leeres oder Kauderwelsch ist ein Ausrutscher: einfach noch einmal, mit anderem Zufall
                        raise
                if on_text:
                    on_text(None)
            cut = _cut_texts(d)
            if not cut or cut == before:  # zweimal genau so geschrieben: dann ist es so gemeint
                break
            before = cut
            if on_text:
                on_text(None)
        return d

    def _respelled(self, messages: list[dict], d: dict, schema: dict, **how) -> dict | None:
        """Ein paar fremde Schriftzeichen in einem sonst guten Text: Nur diese Sätze kommen neu. Alles noch einmal zu schreiben, kostet bei einem Brief über eine Minute, und oft passiert es dann wieder.
        None: So geht es nicht, dann eben doch von vorn."""
        seen, whole = _all(messages), "\n\n".join(strings(d))
        bad = list(dict.fromkeys(x for s in strings(d) for x in strays(s, seen)))
        if not 0 < len(bad) <= 6 or len(whole) < 600 or sum(map(len, bad)) > len(whole) // 2:
            return None
        ask = [*messages, {"role": "assistant", "content": json.dumps(d, ensure_ascii=False)}, {"role": "user", "content": RESPELL.format("\n".join(f"{n}. {x}" for n, x in enumerate(bad, 1)))}]
        form = {"type": "object", "additionalProperties": False, "required": ["stellen"], "properties": {"stellen": {"type": "array", "minItems": len(bad), "maxItems": len(bad), "items": {"type": "string", "minLength": 1}}}}
        try:
            new = [str(x).strip() for x in self._json(ask, form, max_tokens=200 + sum(map(len, bad)), **how)["stellen"]]
        except LLMBadOutput:
            return None
        if any(not x or strays(x, seen) or not len(old) // 2 <= len(x) <= 2 * len(old) + 20 for old, x in zip(bad, new)):
            return None

        def put(v):
            if isinstance(v, str):
                for old, x in zip(bad, new):
                    v = v.replace(old, x)
                return v
            return {k: put(x) for k, x in v.items()} if isinstance(v, dict) else [put(x) for x in v] if isinstance(v, list) else v
        fixed = put(d)
        if fits(fixed, schema) or garbled("\n\n".join(strings(fixed)), seen):
            return None
        log.info("Falsche Schriftzeichen an %d Stellen berichtigt", len(bad))
        return fixed

    def _json(self, messages: list[dict], schema: dict, *, slot: int | None, max_tokens: int, priority: str, wait_s: float | None, on_text=None, fresh: bool = False) -> dict:
        comp = self.chat(messages, slot=slot, max_tokens=max_tokens, json_schema=schema, priority=priority, temperature=0.7 if fresh else None,
                         wait_s=wait_s, on_token=TextInside(on_text) if on_text else None)
        return dataset(comp, schema)

    def prose(self, messages: list[dict], **kw) -> Completion:
        """Ein Text, den andere lesen: eine Mail, ein Bericht. Er steht in einem Feld, also kann davor kein „Klar, mache ich“ und statt seiner kein Datensatz stehen."""
        got = self.text_in(messages, PROSE, **kw)
        if got.finish_reason == "stop":
            got.text = json.loads(got.text)["text"]
        elif begun := re.match(r'\s*\{\s*"text"\s*:\s*"', got.text):  # der Platz war voll: was bis dahin geschrieben war
            got.text = json.loads('"' + re.sub(r'(?<!\\)((?:\\\\)*)\\(u[0-9a-fA-F]{0,3})?$', r"\1", got.text[begun.end():]) + '"', strict=False)
        return got

    def text_in(self, messages: list[dict], schema: dict, *, checked: str = "", **kw) -> Completion:
        """Ein langer Text in einem Datensatz, geprüft wie jede strukturierte Ausgabe. Reicht nur der Platz nicht, kommt der Anfang zurück (finish_reason length)."""
        try:
            return Completion(text=json.dumps(self.json(messages, schema, checked=checked, **kw), ensure_ascii=False), finish_reason="stop")
        except LLMBadOutput as exc:
            if not exc.partial:
                raise
            return Completion(text=exc.partial, finish_reason="length")
