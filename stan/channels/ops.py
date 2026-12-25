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
            f"Empfänger: {who + ', ' if who else ''}+{args['to']}{'' if who else ' (keiner deiner Kontakte, bitte die Nummer prüfen)'}\nInhalt:\n{args['text']}"
            + "".join(f"\nDatei: {(app.documents.manifest(scope, d) or {}).get('filename', d)}" for d in args.get("documents") or []))


def _send(app, args, scope):
    """Nachricht über den Kanal-Sidecar an einen Empfänger senden."""
    hub = app.channels
    ch = hub.get(args["channel"])
    if ch is None:
        raise OperationError(f"Kanal {args['channel']} nicht aktiv")
    files = []
    for d in args.get("documents") or []:
        m = app.documents.manifest(scope, d)
        if not m:
            raise OperationError(f"Dokument {d} gibt es nicht")
        files.append((m["filename"], app.documents.original(scope, d)[1]))
    if files and not hasattr(ch, "send_media"):
        raise OperationError(f"Über {args['channel']} gehen keine Dateien")
    try:
        ch.send_text(args["to"], args["text"])
    except TimeoutError as exc:
        raise ExternalUncertain(str(exc)) from exc
    from ..documents.make import mime_of
    for name, data in files:
        try:
            ch.send_media(args["to"], name, data, mime_of(name))
        except Exception as exc:  # der Text ist schon raus: nicht noch einmal von vorn
            raise ExternalUncertain(f"Der Text ist angekommen, bei {name} ist das unklar: {exc}") from exc
    return OpResult({"sent": True, **({"dateien": len(files)} if files else {})}, target_ref=f"{args['channel']}:{args['to']}")


def register(ex) -> None:
    ex.register(Operation("message.send", {
        "type": "object", "required": ["channel", "to", "text"], "additionalProperties": False,
        "properties": {"channel": {"enum": ["whatsapp"]}, "to": {"type": "string", "pattern": r"^\d{6,16}$"},
                       "text": {"type": "string", "minLength": 1, "maxLength": 4000},
                       "documents": {"type": "array", "maxItems": 5, "items": {"type": "string", "pattern": r"^D\d{1,7}$"}}}},
        _send, roles={"owner", "runtime"}, approval="always", external=True, describe=_describe,
        side_effects=["externe Nachricht"]))
