"""Ausgehende Nachrichten an Dritte – immer mit vollständig aufgelöstem Ziel und Inhalt freigegeben."""

from __future__ import annotations

from ..ops.executor import ExternalUncertain, Operation, OperationError, OpResult
from ..ops.trust import ORDERED, OWN, below
from ..people import RIGHTS
from ..util import phone, read_yaml


def contact_of(app, number: str) -> str | None:
    """Name des gespeicherten Kontakts mit genau dieser Nummer."""
    for p in sorted(app.layout.contacts.glob("*.yaml")):
        d = read_yaml(p, {}) or {}
        if d.get("telefon") and phone(d["telefon"]) == phone(number):
            return d.get("name") or p.stem
    return (app.people.by_phone(number) or {}).get("name")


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
    if person := app.people.by_phone(args["to"]):  # antwortet sie STAN darauf, muss er wissen, worum es ging
        conv = app.sessions.get_or_create("whatsapp", person["phones"][0], person["pid"], "shared")
        app.sessions.add(conv.conv_id, "assistant", f"[Nachricht von {app.cfg.owner_name}, die ich überbracht habe] {args['text']}", {"announce": False})
    return OpResult({"sent": True, **({"dateien": len(files)} if files else {})}, target_ref=f"{args['channel']}:{args['to']}")


# ---------------- Personen mit eigenem Bereich ----------------
def _person(fn, *a, **kw):
    from ..people import PersonError
    try:
        return fn(*a, **kw)
    except PersonError as exc:
        raise OperationError(str(exc)) from exc


def _active(app, scope: str) -> dict:
    p = app.people.get(scope)
    if not p or not p["aktiv"]:
        raise OperationError("Diese Person ist nicht (mehr) angelegt")
    return p


def _phone_of(p: dict) -> str:
    if not p["phones"]:
        raise OperationError(f"Für {p['name']} ist keine Nummer eingetragen")
    return p["phones"][0]


def _person_save(app, a, scope):
    """Person mit eigenem Bereich anlegen oder ändern. Rechte des Owners kann hier niemand bekommen."""
    who = _person(app.people.one, a["name"])["pid"] if a["was"] == "aendern" else ""
    p = _person(app.people.save, a.get("neuer_name") or ("" if who else a["name"]), nr=a.get("telefon", ""), may=a.get("darf"), who=who)
    return OpResult({"person": p["name"], "nummer": "+" + p["phones"][0] if p["phones"] else "keine", "darf": p["darf"], "rolle": "eigener Bereich, kein Zugriff auf deine Daten, kein Besitzer"}, target_ref=p["pid"])


def _person_save_describe(app, a, scope):
    nr = f"+{phone(a['telefon'])}" if a.get("telefon") else "unverändert" if a["was"] == "aendern" else "keine"
    return f"{a['name']} {'ändern' if a['was'] == 'aendern' else 'als Person mit eigenem Bereich anlegen'}", f"Nummer: {nr}\nDarf: {', '.join(a.get('darf') or ['wie bisher' if a['was'] == 'aendern' else 'alles im eigenen Bereich'])}"


def _person_gone(app, a, scope):
    """Zugang sperren oder (zurueck) wieder öffnen."""
    p = _person(app.people.one, a["name"], True)
    _person(app.people.back if a.get("zurueck") else app.people.remove, p["pid"])
    return OpResult({"person": p["name"], "zugang": "wieder offen" if a.get("zurueck") else "gesperrt", "bereich": "bleibt gespeichert"}, target_ref=p["pid"])


def _assign(app, a, scope):
    """Dokumente, die der Owner geschickt hat, der Person zuordnen, um die es geht. In seinem eigenen Bestand sind sie danach nicht mehr."""
    p, out = _person(app.people.one, a["name"]), []
    for d in a["documents"]:
        m = app.documents.manifest("owner", d)
        if not m or m.get("hidden"):
            raise OperationError(f"Dokument {d} gibt es nicht")
        name, data = app.documents.original("owner", m["document_id"])
        ref = app.documents.receive(p["pid"], name, data, {"channel": "whatsapp", "von": "owner"})
        r = app.executor.run("document.ingest", {"quarantine_ref": ref}, scope=p["pid"], role="system")
        if not r.ok:
            raise OperationError(f"{name}: {r.message}")
        app.executor.run("document.hide", {"document_id": m["document_id"]}, role="owner")
        out.append(name)
    return OpResult({"person": p["name"], "zugeordnet": out}, target_ref=p["pid"])


def _to_person(app, a, scope):
    """Etwas aus dem Bereich einer Person an sie selbst. Der Empfänger steht fest, das Modell kann ihn nicht wählen."""
    p, hub = _active(app, scope), app.channels
    _phone_of(p)
    if hub.get("whatsapp") is None:
        raise OperationError("WhatsApp ist nicht aktiv")
    from ..documents.make import mime_of
    files = []
    for d in a.get("documents") or []:
        if not app.documents.manifest(scope, d):
            raise OperationError(f"Dokument {d} gibt es bei {p['name']} nicht")
        name, data = app.documents.original(scope, d)
        files.append((name, data, mime_of(name)))
    hub.to_person(p, a["text"], files)
    conv = app.sessions.get_or_create("whatsapp", p["phones"][0], scope, "shared")
    app.sessions.add(conv.conv_id, "assistant", a["text"] + (f"\n[Dateien: {', '.join(f[0] for f in files)}]" if files else ""), {"announce": False})
    return OpResult({"gesendet": True, "an": p["name"]}, target_ref=scope)


def _to_person_describe(app, a, scope):
    p = _active(app, scope)
    names = [(app.documents.manifest(scope, d) or {}).get("filename", d) for d in a.get("documents") or []]
    return f"WhatsApp an {p['name']} senden", f"Empfänger: {p['name']}, +{_phone_of(p)}\nInhalt:\n{a['text']}" + "".join(f"\nDatei: {n}" for n in names)


def _order(app, a, scope):
    """Auftrag im Bereich einer Person, die STAN selbst nutzt. Das Ergebnis geht nur an sie."""
    p = _active(app, scope)
    _phone_of(p)
    return OpResult({"aufgabe": app.ledger.add("person_order", {"text": a["text"]}, scope=scope, priority=4), "ergebnis_geht_an": p["name"]}, target_ref=scope)


def _order_describe(app, a, scope):
    p = _active(app, scope)
    return f"Auftrag für {p['name']}", f"Ich mache das im Bereich von {p['name']} und schicke das Ergebnis nur an +{_phone_of(p)}, nicht dir:\n{a['text']}"


def register(ex) -> None:
    ex.register(Operation("message.send", {
        "type": "object", "required": ["channel", "to", "text"], "additionalProperties": False,
        "properties": {"channel": {"enum": ["whatsapp"]}, "to": {"type": "string", "pattern": r"^\d{6,16}$"},
                       "text": {"type": "string", "minLength": 1, "maxLength": 4000},
                       "documents": {"type": "array", "maxItems": 5, "items": {"type": "string", "pattern": r"^D\d{1,7}$"}}}},
        _send, roles={"owner", "runtime"}, approval="always", external=True, describe=_describe,
        side_effects=["externe Nachricht"]))
    name, docs = {"type": "string", "minLength": 2, "maxLength": 80}, {"type": "array", "minItems": 1, "maxItems": 10, "items": {"type": "string", "pattern": r"^D\d{1,7}$"}}
    text, me = {"type": "string", "minLength": 1, "maxLength": 9000}, {"owner", "runtime"}
    ex.register(Operation("person.save", {
        "type": "object", "required": ["was", "name"], "additionalProperties": False,
        "properties": {"was": {"enum": ["anlegen", "aendern"]}, "name": name, "neuer_name": name, "telefon": {"type": "string", "maxLength": 40}, "darf": {"type": "array", "uniqueItems": True, "items": {"enum": list(RIGHTS)}}}},
        _person_save, roles=me, approval=below(OWN), describe=_person_save_describe, side_effects=["Personen"]))
    ex.register(Operation("person.access", {
        "type": "object", "required": ["name"], "additionalProperties": False, "properties": {"name": name, "zurueck": {"type": "boolean"}}},
        _person_gone, roles=me, approval=below(ORDERED), side_effects=["Personen"]))
    ex.register(Operation("person.assign", {
        "type": "object", "required": ["name", "documents"], "additionalProperties": False, "properties": {"name": name, "documents": docs}},
        _assign, roles=me, approval=below(ORDERED), side_effects=["Dokumente"]))
    ex.register(Operation("person.send", {
        "type": "object", "required": ["text"], "additionalProperties": False, "properties": {"text": {**text, "maxLength": 4000}, "documents": docs}},
        _to_person, roles={*me, "shared"}, approval="always", external=True, describe=_to_person_describe, side_effects=["externe Nachricht"]))
    ex.register(Operation("person.auftrag", {
        "type": "object", "required": ["text"], "additionalProperties": False, "properties": {"text": text}},
        _order, roles=me, approval="always", describe=_order_describe, side_effects=["Hintergrund-Task"]))
