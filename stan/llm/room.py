"""Passt der Verlauf in den Arbeitsspeicher des Modells? Geschätzt wird vor der Anfrage. Sagt der Server trotzdem, dass es zu viel war, nennt er die echte Zahl, und danach wird gekürzt."""

from __future__ import annotations

CHARS_PER_TOKEN = 3.0  # vorsichtig (JSON, Zahlen, Umlaute); approx_tokens rechnet für Fließtext mit 3,5
RESULT_PREFIX = "Ergebnis von "
SHORTENED = "\n…[hier von dir selbst gekürzt, um Platz zu schaffen. Das Original ist länger; wird der Rest gebraucht, noch einmal lesen]"


def fit_messages(messages: list[dict], budget_tokens: float) -> bool:
    """Werkzeugergebnisse wachsen pro Schritt. Passt der Verlauf nicht mehr in den Slot, werden ältere
    Ergebnisse gekürzt (das jüngste bleibt). False, wenn es auch danach nicht passt."""
    if size(messages) <= budget_tokens:
        return True
    results = [m for m in messages if m["role"] == "user" and isinstance(m["content"], str) and m["content"].startswith(RESULT_PREFIX)]
    for m in results[:-1]:
        if size(messages) <= budget_tokens:
            break
        if len(m["content"]) > 900:
            m["content"] = m["content"][:800] + SHORTENED
    if size(messages) > budget_tokens and results:  # das jüngste nur so weit kürzen, wie nötig
        last = results[-1]
        keep = int(len(last["content"]) - (size(messages) - budget_tokens) * CHARS_PER_TOKEN) - len(SHORTENED)
        if keep >= 800:
            last["content"] = last["content"][:keep] + SHORTENED
    return size(messages) <= budget_tokens


def size(messages: list[dict]) -> float:
    """Geschätzter Platzbedarf in Token, eher zu hoch."""
    return sum(len(m["content"]) for m in messages) / CHARS_PER_TOKEN


def refit(messages: list[dict], needed: int, there: int, answer: int) -> bool:
    """Der Server hat nachgezählt: needed Token waren es, there passen hinein. Kürzen, bis auch die Antwort noch Platz hat."""
    return needed > 0 and fit_messages(messages, size(messages) * max(0, there - min(answer, 1500) - 100) / needed)
