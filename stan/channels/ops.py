"""Ausgehende Nachrichten an Dritte – immer mit vollständig aufgelöstem Ziel und Inhalt freigegeben."""

from __future__ import annotations

from ..ops.executor import ExternalUncertain, Operation, OperationError, OpResult
from ..util import phone, read_yaml


def contact_of(app, number: str) -> str | None:
    """Name des gespeicherten Kontakts mit genau dieser Nummer."""
    for p in sorted(app.layout.contacts.glob("*.yaml")):
        d = read_yaml(p, {}) or {}
        if d.get("telefon") and phone(d["telefon"]) == phone(number):
            return d.get("name") or p.stem
    return None


def _describe(app, args, scope):
    who = contact_of(app, args["to"])
    return (f"WhatsApp an {who or '+' + args['to']} senden",
            f"Empfänger: {who + ', ' if who else ''}+{args['to']}{'' if who else ' (keiner deiner Kontakte, bitte die Nummer prüfen)'}\nInhalt:\n{args['text']}")


def _send(app, args, scope):
    """Nachricht über den Kanal-Sidecar an einen Empfänger senden."""
    hub = app.channels
    ch = hub.get(args["channel"])
    if ch is None:
        raise OperationError(f"Kanal {args['channel']} nicht aktiv")
    try:
        ch.send_text(args["to"], args["text"])
    except TimeoutError as exc:
        raise ExternalUncertain(str(exc)) from exc
    return OpResult({"sent": True}, target_ref=f"{args['channel']}:{args['to']}")


def register(ex) -> None:
    ex.register(Operation("message.send", {
        "type": "object", "required": ["channel", "to", "text"], "additionalProperties": False,
        "properties": {"channel": {"enum": ["whatsapp"]}, "to": {"type": "string", "pattern": r"^\d{6,16}$"},
                       "text": {"type": "string", "minLength": 1, "maxLength": 4000}}},
        _send, roles={"owner", "runtime"}, approval="always", external=True, describe=_describe,
        side_effects=["externe Nachricht"]))
