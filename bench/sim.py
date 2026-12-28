"""Nachgestellter llama-server für Zeitmessungen ohne Modell.

Er rechnet nichts, er zählt: Wie viele Token müsste der echte Server neu einlesen, wie viele schreiben? Die Regeln für den Zwischenspeicher sind die aus
llama.cpp (tools/server/server-context.cpp) für Modelle, die ihren Zustand nicht zurückspulen können (Qwen3.5 bis Qwen4, „hybrid“): Weicht der neue Prompt
vom alten ab, geht es nur ab einem gesicherten Punkt weiter. Gesichert wird am Anfang der letzten Nutzernachricht und 516 und 4 Token vor dem Ende.
Das Tempo stammt aus `stan bench` auf dem Ziel-PC (Ryzen 9700X, 35B-A3B Q4): 128 Token/s lesen, 14,2 Token/s schreiben.
"""

from __future__ import annotations

import json
import re
import time

from stan.llm.client import LLMBusy, LLMClient

READ, WRITE, FIXED_MS = 128.0, 14.2, 150.0
TOKEN = re.compile(r"<\|im_\w+\|>|</?think>| ?[^\W\d_]{1,5}|\d| ?[^\w\s]{1,2}|\s+|_|.", re.S)


def tokens(text: str) -> list[str]:
    return TOKEN.findall(text)


def render(messages: list[dict]) -> tuple[list[str], int]:
    """ChatML wie bei Qwen, dazu die Stelle, an der die letzte Nutzernachricht anfängt."""
    out, last_user = [], 0
    for m in messages:
        if m["role"] == "user":
            last_user = len(out)
        out += tokens(f"<|im_start|>{m['role']}\n{m['content']}<|im_end|>\n")
    return out + tokens("<|im_start|>assistant\n<think>\n\n</think>\n\n"), last_user


class Slot:
    def __init__(self):
        self.tokens: list[str] = []
        self.points: list[int] = []

    def reuse(self, new: list[str]) -> int:
        n = 0
        for a, b in zip(self.tokens, new):
            if a != b:
                break
            n += 1
        if n < len(self.tokens):  # abgewichen: zurück zum letzten gesicherten Punkt davor
            n = max((p for p in self.points if p <= n), default=0)
        self.points = [p for p in self.points if p <= n]
        return min(n, len(new) - 1)

    def read(self, new: list[str], last_user: int, start: int, upto: int) -> None:
        for p in (last_user, len(new) - 516, len(new) - 4):
            if start < p <= upto:
                self.points.append(p)
        self.points = sorted({p for p in self.points if p == min(self.points) or p + 8192 >= len(new)})[-32:]
        self.tokens = new[:upto]


class _Response:
    status_code = 200

    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


def nothing(schema: dict):
    """Die leerste Antwort, die zur Vorlage passt."""
    if schema.get("enum"):
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object":
        return {k: nothing(v) for k, v in (schema.get("properties") or {}).items() if k in (schema.get("required") or [])}
    return {"array": [], "boolean": False, "integer": 0, "number": 0}.get(kind, "")


class SimLLM(LLMClient):
    """Echter Client, nachgestellter Server, eigene Uhr."""

    PAUSE_S = 0

    def __init__(self, cfg):
        super().__init__(cfg)
        self.server = [Slot() for _ in range(max(1, cfg.slots))]
        self.script: list = []
        self.log: list[dict] = []
        self.budget_ms = float("inf")  # wie lange der Owner bis zur nächsten Nachricht braucht

    def health(self):
        return {"ok": True, "status": "nachgestellt", "n_ctx": self.cfg.context_tokens}

    def slot_action(self, slot, action, filename=None, *, wait_s=10):
        return False

    def _generate(self, body, on_token, background=False):
        return self._whole(self._post(body, background).json(), body, time.monotonic())  # auch wo der echte Client mitliest

    def _post(self, body, background=False):
        ahead = body["max_tokens"] <= 1
        new, last_user = render(body["messages"])
        slot = self.server[body.get("id_slot") or 0]
        start = slot.reuse(new)
        read_ms = (len(new) - start) / READ * 1000 + FIXED_MS
        if ahead and read_ms > self.budget_ms:  # die nächste Nachricht kam dazwischen: Gelesenes bleibt
            done = start + int(max(0.0, self.budget_ms - FIXED_MS) / 1000 * READ)
            slot.read(new, last_user, start, min(done, len(new) - 1))
            self.log.append({"art": "voraus", "neu": done - start, "aus_cache": start, "geschrieben": 0, "ms": self.budget_ms, "fertig": False})
            self.budget_ms = 0
            raise LLMBusy("Nachricht kam dazwischen")
        slot.read(new, last_user, start, len(new))
        text = "." if ahead else self._say(body)
        out = tokens(text)
        write_ms = 0 if ahead else len(out) / WRITE * 1000
        slot.tokens = slot.tokens + out
        if ahead:
            self.budget_ms -= read_ms
        self.log.append({"art": "voraus" if ahead else "antwort", "neu": len(new) - start, "aus_cache": start, "geschrieben": 0 if ahead else len(out), "ms": read_ms + write_ms, "fertig": True})
        return _Response({"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": len(new), "completion_tokens": len(out)},
                          "timings": {"cache_n": start, "prompt_ms": read_ms, "predicted_ms": write_ms}})

    def _say(self, body) -> str:
        if self.script:
            step = self.script.pop(0)
        else:  # auf eine Rückfrage zur fertigen Antwort: dieselbe noch einmal
            try:
                step = json.loads(body["messages"][-2]["content"])
                step = step if step["action"] == "answer" else {}
            except (ValueError, KeyError, TypeError, IndexError):
                step = {}
            step = step or {"action": "answer", "text": "Alles klar.", "stand": "auskunft"}
        step = step(body["messages"]) if callable(step) else step
        if isinstance(step, str) and "response_format" in body:
            schema = body["response_format"]["json_schema"]["schema"]
            empty = nothing(schema)
            field = next((k for k in schema.get("required") or [] if schema["properties"][k].get("type") == "string"), None)
            if field:  # ein langer Text steht in einem Datensatz
                return json.dumps({**empty, field: step}, ensure_ascii=False)
            self.script.insert(0, step)  # steht nicht im Drehbuch: die Endkontrolle fragt dazwischen, ob etwas zu beanstanden ist
            return json.dumps(empty, ensure_ascii=False)
        if "response_format" not in body:
            return step if isinstance(step, str) else step.get("text", "Alles klar.")
        if step.get("action") == "answer":
            step = {"action": "answer", "text": step["text"], "stand": step.get("stand", "auskunft")}
            if step.pop("gleich", None) or "wie_zuvor" in json.dumps(body["response_format"]) and step["text"] in str(body["messages"][-2]["content"]):
                return '{"action": "wie_zuvor"}'
        return json.dumps(step, ensure_ascii=False)
