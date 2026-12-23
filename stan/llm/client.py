"""Client für llama.cpp `llama-server` (OpenAI-kompatibel + llama.cpp-Erweiterungen).

Wichtig für CPU-Betrieb:
- `cache_prompt=true` + fester `id_slot` je Konversation: der gemeinsame Präfix (Systemprompt + bisheriger
  Verlauf) liegt bereits im KV-Cache und wird NICHT bei jeder Nachricht neu verarbeitet.
- Thinking-Modus aus (chat_template_kwargs.enable_thinking=false) – verhindert minutenlange Gedankenschleifen.
- Strukturierte Ausgabe über JSON-Schema (Grammatik im Server), dadurch keine kaputten Tool-Calls.
- Genau ein generativer Job gleichzeitig (Lock), Hintergrundjobs warten.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import httpx

from ..config import LLMConfig

THINK_RE = re.compile(r"<think>.*?</think>\s*", re.S)


class LLMError(Exception):
    pass


def grammar_schema(node):
    """Schema so umschreiben, dass llama.cpp daraus eine vollständige Grammatik baut: der Server kennt \\d in Mustern nicht
    und verlangt Anker – sonst lässt er an der Stelle stillschweigend beliebigen Text zu (falsche Datums- und Zeitformate)."""
    if isinstance(node, list):
        return [grammar_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    out = {k: grammar_schema(v) for k, v in node.items()}
    pat = node.get("pattern")
    if isinstance(pat, str):
        pat = re.sub(r"\[([^\]]*)\\d([^\]]*)\]", r"[\g<1>0-9\g<2>]", pat).replace(r"\d", "[0-9]")
        out["pattern"] = ("" if pat.startswith("^") else "^.*") + pat + ("" if pat.endswith("$") else ".*$")
    return out


def background_slot(slots: int) -> int:
    """Letzter Slot gehört der Hintergrundarbeit (Skills, Prüfungen, Mails), die übrigen den Gesprächen."""
    return max(0, slots - 1)


class LLMUnavailable(LLMError):
    pass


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


class LLMClient:
    def __init__(self, cfg: LLMConfig):
        self.cfg = cfg
        self._gen_lock = threading.Lock()  # ein generativer Job gleichzeitig
        self._count_lock = threading.Lock()
        self._waiting = 0  # wartende Chat-Anfragen: Hintergrundjobs lassen ihnen den Vortritt
        self._http = httpx.Client(base_url=cfg.base_url, timeout=httpx.Timeout(cfg.request_timeout_s, connect=5.0))
        self.last: Completion | None = None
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
             priority: str = "interactive", wait_s: float | None = None) -> Completion:
        if slot is None and priority != "interactive":
            slot = background_slot(self.cfg.slots)  # sonst verdrängt Hintergrundarbeit den Prompt-Cache des Chats
        body: dict = {
            "model": self.cfg.model_id,
            "messages": messages,
            "max_tokens": max_tokens or self.cfg.max_answer_tokens,
            "temperature": self.cfg.temperature if temperature is None else temperature,
            "cache_prompt": True,
            "stream": on_token is not None,
        }
        if slot is not None:
            body["id_slot"] = slot
        if stop:
            body["stop"] = stop
        if self.cfg.disable_thinking:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        if json_schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "out", "schema": grammar_schema(json_schema)}}
            body["temperature"] = min(body["temperature"], 0.2)
        if priority == "interactive":
            with self._count_lock:
                self._waiting += 1
            try:
                acquired = self._gen_lock.acquire(timeout=self.cfg.request_timeout_s)
            finally:
                with self._count_lock:
                    self._waiting -= 1
        else:
            acquired = self._acquire_background(5 if wait_s is None else wait_s)
        if not acquired:
            raise LLMBusy("Sprachmodell ist belegt")
        t0 = time.monotonic()
        try:
            if on_token is None:
                r = self._post(body)
                data = r.json()
                choice = (data.get("choices") or [{}])[0]
                text = (choice.get("message") or {}).get("content") or ""
                comp = self._completion(text, data, choice.get("finish_reason"), t0)
            else:
                comp = self._stream(body, on_token, t0)
        finally:
            self._gen_lock.release()
        comp.text = THINK_RE.sub("", comp.text).strip()
        self.last = comp
        self.history = (self.history + [{"ts": time.time(), "prompt": comp.prompt_tokens, "cached": comp.cached_tokens,
                                         "gen": comp.completion_tokens, "ms": comp.total_ms}])[-50:]
        return comp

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
            if not self._waiting and self._gen_lock.acquire(timeout=0.2):
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)

    def busy(self) -> bool:
        return self._gen_lock.locked()

    def _post(self, body: dict) -> httpx.Response:
        try:
            r = self._http.post("/v1/chat/completions", json=body)
        except httpx.ConnectError as exc:
            raise LLMUnavailable(f"llama-server unter {self.cfg.base_url} nicht erreichbar") from exc
        except httpx.TimeoutException as exc:
            raise LLMError("Zeitüberschreitung beim Sprachmodell") from exc
        if r.status_code >= 400:
            raise LLMError(f"llama-server Fehler {r.status_code}: {r.text[:300]}")
        return r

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

    def _stream(self, body: dict, on_token: Callable[[str], None], t0: float) -> Completion:
        parts: list[str] = []
        last: dict = {}
        finish = None
        try:
            with self._http.stream("POST", "/v1/chat/completions", json=body) as r:
                if r.status_code >= 400:
                    raise LLMError(f"llama-server Fehler {r.status_code}: {r.read()[:300]!r}")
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
                    last = data
                    ch = (data.get("choices") or [{}])[0]
                    delta = (ch.get("delta") or {}).get("content") or ""
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
                    if delta:
                        parts.append(delta)
                        on_token(delta)
        except httpx.ConnectError as exc:
            raise LLMUnavailable(f"llama-server unter {self.cfg.base_url} nicht erreichbar") from exc
        except httpx.TimeoutException as exc:
            raise LLMError("Zeitüberschreitung beim Sprachmodell") from exc
        return self._completion("".join(parts), last, finish, t0)

    def json(self, messages: list[dict], schema: dict, *, slot: int | None = None, max_tokens: int = 512,
             priority: str = "interactive", wait_s: float | None = None) -> dict:
        """Strukturierte Ausgabe. Leere/abgebrochene/ungültige Ausgaben => LLMError (blockiert, kein Raten)."""
        comp = self.chat(messages, slot=slot, max_tokens=max_tokens, json_schema=schema, priority=priority,
                         wait_s=wait_s)
        text = comp.text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```\w*\n?|```$", "", text).strip()
        if not text:
            raise LLMError("leere strukturierte Ausgabe")
        if comp.finish_reason == "length":
            raise LLMError("strukturierte Ausgabe abgeschnitten")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"kein gültiges JSON: {text[:120]}") from exc
