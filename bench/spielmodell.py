"""Ein gespieltes Sprachmodell hinter dem echten Client: antwortet auf jede Anfrage passend zum verlangten Schema, sofort und immer gleich. Für die Prüfstände, die ganz STAN messen.

Echt bleibt alles auf STANs Seite, auch der Client mit seinen Wiederholungen. Gespielt ist nur, was sonst llama.cpp schickt.
"""

from __future__ import annotations

import json
import re
import zlib

import httpx


def fill(schema: dict, key: str = "", seed: str = "") -> object:
    """Etwas Gültiges zu einem Schema, immer dasselbe. Leer, wo leer erlaubt ist."""
    s = schema or {}
    if "const" in s:
        return s["const"]
    if "enum" in s:
        return s["enum"][0]
    if "oneOf" in s or "anyOf" in s:
        return fill((s.get("oneOf") or s["anyOf"])[0], key, seed)
    kind = s.get("type")
    kind = kind[0] if isinstance(kind, list) else kind
    if kind == "object":
        return {k: fill(v, k, seed) for k, v in s.get("properties", {}).items() if k in s.get("required", [])}
    if kind == "array":
        return [fill(s.get("items", {}), key, f"{seed}{i}") for i in range(s.get("minItems", 0))]
    if kind == "boolean":
        return False
    if kind in ("integer", "number"):
        return s.get("minimum", 1)
    if pat := s.get("pattern"):
        for v in ("", "2027-01-05", "10:00", "D1", "M1", "2027-01-05T10:00", "abc", "1"):
            if re.search(pat, v):
                return v
    least = s.get("minLength", 0)
    words = f"Angabe {zlib.crc32((key + seed).encode()) % 1000} zu {key or 'allem'}"
    return (words + " und noch etwas mehr dazu" * (least // 20 + 1))[:max(least, min(len(words), s.get("maxLength", 999)))] if least else ""


class Played:
    """act(props, schema, messages, body) sagt, was das Modell antwortet: Text, Datensatz oder None für „irgendetwas Gültiges“."""

    def __init__(self, act):
        self.act, self.n, self.read, self.wrote, self.asked = act, 0, 0, 0, []
        self.before = ""  # was der Zwischenspeicher noch hat

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/props":
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 32768}})
        if req.url.path != "/v1/chat/completions":
            return httpx.Response(200, json={})
        body = json.loads(req.content)
        schema = ((body.get("response_format") or {}).get("json_schema") or {}).get("schema") or {}
        props = schema.get("properties", {})
        self.n += 1
        self.asked.append((props, body))
        plain = set(props) == {"text"}  # ein freier Text, nur in ein Feld gefasst (LLMClient.prose)
        got = self.act({}, {}, body["messages"], body) if plain else self.act(props, schema, body["messages"], body)
        if plain:
            got = {"text": got if isinstance(got, str) else "In Ordnung."}
        if got is None:
            got = fill(schema) if schema else "In Ordnung."
        return self.said(got if isinstance(got, str) else json.dumps(got, ensure_ascii=False), body)

    def said(self, text: str, body: dict) -> httpx.Response:
        whole = json.dumps(body["messages"], ensure_ascii=False)
        same = next((i for i, (a, b) in enumerate(zip(whole, self.before)) if a != b), min(len(whole), len(self.before)))
        self.before = whole
        finish, room = "stop", body["max_tokens"] * 3
        if len(text) > room:
            text, finish = text[:room], "length"
        fresh, out = (len(whole) - same) // 3, len(text) // 3
        self.read += fresh
        use = {"usage": {"prompt_tokens": len(whole) // 3, "completion_tokens": out}, "timings": {"cache_n": same // 3, "prompt_ms": fresh / 0.125, "predicted_ms": out / 0.0138}}
        if not body.get("stream"):
            self.wrote += out
            return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": finish}], **use})
        parts = [text[i:i + 12] for i in range(0, len(text), 12)]

        def lines():
            for x in parts:  # wird vorher aufgelegt, schreibt der Server auch nicht weiter
                self.wrote += len(x) / 3
                yield f"data: {json.dumps({'choices': [{'delta': {'content': x}}]})}\n\n".encode()
            yield f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': finish}], **use})}\n\ndata: [DONE]\n\n".encode()
        return httpx.Response(200, content=lines(), headers={"content-type": "text/event-stream"})

    def seconds(self) -> float:
        """Was das auf dem Rechner des Owners etwa dauert: 125 Token je Sekunde lesen, 13,8 schreiben."""
        return self.read / 125 + self.wrote / 13.8


def attach(app, act) -> Played:
    """Den echten Client der App mit dem gespielten Modell verbinden."""
    from stan.llm.client import LLMClient
    LLMClient.PAUSE_S = 0
    played = Played(act)
    app.__dict__.pop("llm", None)
    llm = app.llm  # so gebaut wie im Dienst, mit allem, was daran hängt
    assert isinstance(llm, LLMClient)
    llm._http = llm._bg_http = httpx.Client(base_url="http://llm", transport=httpx.MockTransport(played))
    app.__dict__["llm"] = llm
    return played


def actions(schema: dict) -> dict:
    """Welche Schritte gerade möglich sind: Name -> Schema. Gibt es einen Schritt zweimal, zählt der ausführlichere."""
    out: dict = {}
    for v in schema.get("oneOf", []):
        name = v.get("properties", {}).get("action", {}).get("const")
        if name and len(v["properties"]) > len(out.get(name, {}).get("properties", {})):
            out[name] = v
    return out
