"""Lern-Operationen über den Executor (Audit, STOP)."""

from __future__ import annotations

from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import OWN, below

CARD = {"type": "string", "pattern": r"^C\d{1,8}$"}


def _make(app, a, scope):
    """Lernkarten aus einem Dokument im Hintergrund erzeugen (Ledger-Task)."""
    m = app.documents.manifest(scope, a["document_id"])
    if not m:
        raise OperationError(f"Dokument {a['document_id']} unbekannt")
    if not app.documents.segments(scope, a["document_id"]):
        raise OperationError(f"{a['document_id']} enthält keinen lesbaren Text")
    key = f"cards:{scope}:{a['document_id'].upper()}:{m.get('original_sha256', '')}"
    if app.ledger.under_way(key):
        return OpResult({"dokument": a["document_id"].upper(), "titel": m.get("title"), "hinweis": "Läuft schon; STAN meldet sich, wenn die Karten fertig sind."})
    tid = app.ledger.add("make_cards", {"document_id": a["document_id"].upper(), "max_cards": a.get("max_cards")},
                         scope=scope, priority=5, dedupe_key=key)
    return OpResult({"task": tid, "dokument": a["document_id"].upper(), "titel": m.get("title"),
                     "hinweis": "Läuft im Hintergrund; STAN meldet sich, wenn die Karten fertig sind."})


def _review(app, a, scope):
    k = app.learning.get(a["card_id"])
    if not k or k["scope"] != scope:
        raise OperationError("Karte unbekannt")
    return OpResult(app.learning.apply_grade(a["card_id"], a["grade"], a.get("answer"), a.get("verdict")),
                    target_ref=f"card:{a['card_id']}")


def _flag(app, a, scope):
    k = app.learning.get(a["card_id"])
    if not k or k["scope"] != scope:
        raise OperationError("Karte unbekannt")
    app.learning.flag(a["card_id"], a.get("reason", ""))
    return OpResult({"gemeldet": a["card_id"]}, target_ref=f"card:{a['card_id']}")


def _remove_describe(app, a, scope):
    n = app.learning.documents(scope, active=False).get(a["document_id"].upper())
    if not n:
        raise OperationError(f"Zu {a['document_id']} gibt es keine Lernkarten")
    return f"{n} Lernkarten zu {a['document_id']} löschen", "Mitsamt Lernstand. Das Dokument bleibt."


def _remove(app, a, scope):
    _remove_describe(app, a, scope)  # nichts da: sagen statt „0 gelöscht“
    with app.db.tx() as c:
        ids = [r["card_id"] for r in c.execute("SELECT card_id FROM cards WHERE scope=? AND document_id=?", (scope, a["document_id"].upper()))]
        c.executemany("DELETE FROM card_reviews WHERE card_id=?", [(i,) for i in ids])
        c.executemany("DELETE FROM cards WHERE card_id=?", [(i,) for i in ids])
    return OpResult({"gelöscht": len(ids)}, target_ref=f"cards:{a['document_id']}")


def register(ex) -> None:
    allr = {"owner", "runtime", "shared", "system"}
    ex.register(Operation("learning.make_cards", {
        "type": "object", "additionalProperties": False, "required": ["document_id"],
        "properties": {"document_id": {"type": "string", "pattern": r"^[Dd]\d{1,7}$"},
                       "max_cards": {"type": "integer", "minimum": 1, "maximum": 200}}},
        _make, roles=allr, side_effects=["Hintergrund-Task"]))
    ex.register(Operation("learning.review", {
        "type": "object", "additionalProperties": False, "required": ["card_id", "grade"],
        "properties": {"card_id": CARD, "grade": {"type": "integer", "minimum": 1, "maximum": 4},
                       "verdict": {"type": "string", "maxLength": 40}, "answer": {"type": "string", "maxLength": 1000}}},
        _review, roles=allr, side_effects=["Lernfortschritt"]))
    ex.register(Operation("learning.remove", {
        "type": "object", "additionalProperties": False, "required": ["document_id"], "properties": {"document_id": {"type": "string", "pattern": r"^[Dd]\d{1,7}$"}}},
        _remove, roles={"owner", "runtime"}, approval=below(OWN), describe=_remove_describe, side_effects=["Lernkarten löschen"]))
    ex.register(Operation("learning.flag", {
        "type": "object", "additionalProperties": False, "required": ["card_id"],
        "properties": {"card_id": CARD, "reason": {"type": "string", "maxLength": 200}}},
        _flag, roles=allr, side_effects=["Karte sperren"]))
