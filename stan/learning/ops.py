"""Lern-Operationen über den Executor (Audit, STOP)."""

from __future__ import annotations

from datetime import date, datetime

from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import OWN, below, reviewed
from ..ops.words import in_words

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
    tid = app.ledger.add("make_cards", {"document_id": a["document_id"].upper(), "max_cards": a.get("max_cards"), "conv_id": a.get("gespraech")},
                         scope=scope, priority=5, dedupe_key=key)
    return OpResult({"task": tid, "dokument": a["document_id"].upper(), "titel": m.get("title"), **app.control.when("make_cards", {"document_id": a["document_id"]}, scope),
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
        ids = [r["card_id"] for r in c.execute("SELECT card_id FROM cards WHERE scope=? AND document_id=? AND course_id IS NULL", (scope, a["document_id"].upper()))]
        c.executemany("DELETE FROM card_reviews WHERE card_id=?", [(i,) for i in ids])
        c.executemany("DELETE FROM cards WHERE card_id=?", [(i,) for i in ids])
    return OpResult({"gelöscht": len(ids)}, target_ref=f"cards:{a['document_id']}")


# ---------------- Lernkurse ----------------
def _course(app, a, scope) -> dict:
    c = app.courses.get(a["kurs"], scope) if a.get("kurs") else None
    if c or a.get("kurs"):
        if not c:
            raise OperationError(f"Kurs {a['kurs']} gibt es nicht. Vorhanden: {', '.join(x['kurs'] + ' ' + x['title'] for x in app.courses.list(scope)) or 'keine'}")
        return c
    every = app.courses.list(scope)
    if len(every) != 1:
        raise OperationError("Bitte den Kurs nennen (kurs): " + (", ".join(f"{x['kurs']} {x['title']}" for x in every) or "es gibt noch keinen"))
    return every[0]


def _future(day: str | None) -> None:
    try:
        if day and date.fromisoformat(day) <= datetime.now().date():
            raise OperationError(f"Der Prüfungstermin {day} liegt nicht in der Zukunft")
    except ValueError:
        raise OperationError(f"Datum {day} gibt es nicht") from None


def _minutes(a: dict, r: dict) -> int | None:
    """„3 Einheiten am Tag“ in einen Abstand umrechnen."""
    if not a.get("fragen_am_tag"):
        return a.get("alle_minuten")
    von, bis = (datetime.strptime(a.get(k) or r[k], "%H:%M") for k in ("von", "bis"))
    return max(5, int((bis - von).total_seconds() // 60 // max(1, a["fragen_am_tag"] / (1 if (a.get("art") or r["art"]) == "einheiten" else a.get("fragen") or r["fragen"]) - 1 or 1)))


def _course_new(app, a, scope):
    cs, doc = app.courses, (a.get("document_id") or "").upper() or None
    if not a.get("titel"):
        raise OperationError("titel fehlt")
    _future(a.get("pruefung"))
    if doc and not app.documents.manifest(scope, doc):
        raise OperationError(f"Dokument {doc} gibt es nicht")
    if same := next((c for c in cs.list(scope) if c["title"].lower() == a["titel"].lower() or doc and c["document_id"] == doc), None):
        raise OperationError(f"Den Kurs gibt es schon: {same['kurs']} {same['title']}. Mit was=aendern anpassen.")
    try:
        c = cs.create(scope, a["titel"], doc, a.get("ziel", ""), a.get("pruefung", ""))
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    if a.get("gewicht") or a.get("kapitel"):
        c = cs.change(c, weight=a.get("gewicht"), focus=a.get("kapitel"))
    if any(a.get(k) is not None for k in ("alle_minuten", "fragen_am_tag", "von", "bis", "tage", "fragen", "art")):
        _set_rhythm(cs, a)
    return OpResult({**cs.overview(c), "takt": rhythm_text(cs.rhythm()), "hinweis": "Die erste Einheit wird gerade vorbereitet und kommt dann, die weiteren im Takt. Abgefragt wird nur, wenn er es will („frag mich ab“)."}, target_ref=c["kurs"])


def _course_edit(app, a, scope):
    cs, c = app.courses, _course(app, a, scope)
    _future(a.get("pruefung"))
    if a.get("kapitel") and not any(cs.in_focus({**c, "focus": a["kapitel"]}, u) for u in cs.units(c)):
        raise OperationError(f"Kapitel nicht gefunden. Es gibt: {', '.join(dict.fromkeys(u['chapter'] or u['title'] for u in cs.units(c)))[:1500]}")
    c = cs.change(c, title=a.get("titel"), goal=a.get("ziel"), exam=a.get("pruefung"), weight=a.get("gewicht"), focus=a.get("kapitel"), status=a.get("status"))
    cs.prepare_ahead()
    return OpResult(cs.overview(c), target_ref=c["kurs"])


def _course_stay(app, a, scope):
    cs, c = app.courses, _course(app, a, scope)
    try:
        u = cs.stay(c, " ".join(a.get("kapitel") or []))
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    return OpResult({"kurs": c["title"], "bleibt_bei": u["title"], "gilt": "bis er weiter will (was=lernen). Von selbst kommt so lange keine neue Einheit"}, target_ref=c["kurs"])


def _course_only(app, a, scope):
    """Nur diese Kurse laufen, die anderen pausieren (oder wieder alle)."""
    cs, all_ = app.courses, a["was"] == "alle"
    refs, known = ["alle"] if all_ else a.get("kurse") or [], {c["kurs"] for c in app.courses.list(scope)}
    if not refs or not all_ and not {r.upper() for r in refs} <= known:
        raise OperationError(f"kurse fehlt oder unbekannt. Vorhanden: {', '.join(sorted(known)) or 'keine'}")
    cs.only(scope, refs)
    cs.prepare_ahead()
    return OpResult({"laufen_abwechselnd": [c["title"] for c in cs.list(scope, "aktiv")], "pausieren": [c["title"] for c in cs.list(scope, "pausiert")]})


def _course_rhythm(app, a, scope):
    cs = app.courses
    return OpResult({"takt": rhythm_text(_set_rhythm(cs, a)), "tempo": {c["title"]: p for c in cs.list(scope, "aktiv") if (p := cs.pace(c))}})


def _course_was_right(app, a, scope):
    k = app.learning.last_was_right(scope)
    if not k:
        raise OperationError("Es gibt keine bewertete Antwort")
    return OpResult({"korrigiert": app.learning.get(k)["question"]})


COURSE = {"anlegen": _course_new, "bleiben": _course_stay, "aendern": _course_edit, "nur": _course_only, "alle": _course_only, "takt": _course_rhythm, "war_richtig": _course_was_right}


def _course_change(app, a, scope):
    if a["was"] not in COURSE:
        raise OperationError(f"{a['was']} geht so nicht")
    return COURSE[a["was"]](app, a, scope)


def _set_rhythm(cs, a: dict) -> dict:
    r = cs.rhythm()
    von, bis = a.get("von") or r["von"], a.get("bis") or r["bis"]
    if von >= bis:
        raise OperationError(f"Das Zeitfenster {von} bis {bis} ist leer (über Mitternacht geht nicht)")
    return cs.set_rhythm(an=a.get("an", True), minuten=_minutes(a, r), von=a.get("von"), bis=a.get("bis"), fragen=a.get("fragen"), art=a.get("art"),
                         tage=sorted(DAYS.index(t) for t in a["tage"]) if a.get("tage") else None, pause_bis=a.get("pause_bis", "" if a.get("an") else None))


def rhythm_text(r: dict) -> str:
    if not r["an"]:
        return "aus, es kommt nichts von selbst"
    days = "täglich" if len(r["tage"]) == 7 else ", ".join(DAYS[i] for i in r["tage"])
    what = "eine Lerneinheit, Fragen nur auf Zuruf" if r["art"] == "einheiten" else f"eine Lerneinheit oder {r['fragen']} Frage{'n' if r['fragen'] > 1 else ''} zu schon Gelerntem"
    return f"alle {r['minuten']} Minuten {what}, {days} von {r['von']} bis {r['bis']}" + (f", Pause bis {r['pause_bis']}" if r["pause_bis"] else "")


DAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
KU = {"type": "string", "pattern": r"^[Kk][Uu]\d{1,5}$"}
_DAY = {"type": "string", "pattern": r"^(|\d{4}-\d{2}-\d{2})$"}
_TIME = {"type": "string", "pattern": r"^([01]\d|2[0-3]):[0-5]\d$"}
COURSE_ARGS = {
    "titel": {"type": "string", "minLength": 2, "maxLength": 80}, "document_id": {"type": "string", "pattern": r"^[Dd]\d{1,7}$"}, "ziel": {"type": "string", "maxLength": 400},
    "pruefung": _DAY, "gewicht": {"type": "integer", "minimum": 1, "maximum": 5}, "kapitel": {"type": "array", "maxItems": 12, "items": {"type": "string", "minLength": 1, "maxLength": 120}},
    "status": {"enum": ["aktiv", "pausiert"]}, "kurse": {"type": "array", "minItems": 1, "maxItems": 20, "items": KU}, "an": {"type": "boolean"}, "art": {"enum": ["fragen", "einheiten"]},
    "alle_minuten": {"type": "integer", "minimum": 5, "maximum": 1440}, "fragen_am_tag": {"type": "integer", "minimum": 1, "maximum": 150}, "fragen": {"type": "integer", "minimum": 1, "maximum": 10},
    "von": _TIME, "bis": _TIME, "tage": {"type": "array", "minItems": 1, "maxItems": 7, "uniqueItems": True, "items": {"enum": DAYS}}, "pause_bis": _DAY}


def _course_gone(app, a, scope):
    c = _course(app, a, scope)
    return f"Lernkurs {c['title']} löschen", "Mitsamt Karten und Lernstand. Das Buch bleibt."


def _course_remove(app, a, scope):
    c = _course(app, a, scope)
    return OpResult({"gelöscht": c["title"], "karten": app.courses.delete(c)}, target_ref=c["kurs"])


def _less(a: dict) -> bool:
    """Bremsen und anhalten wirkt sofort: Dafür noch ein „ja“ zu verlangen, hieße weitermachen, obwohl er Stopp gesagt hat."""
    rest = {k for k, v in a.items() if v not in (None, "")} - {"was", "kurs"}
    return a["was"] in ("bleiben", "war_richtig") or a["was"] == "takt" and (a.get("an") is False or rest == {"pause_bis"}) or a["was"] == "aendern" and a.get("status") == "pausiert" and rest == {"status"}


def _course_describe(app, a, scope):
    what = {"anlegen": f"Lernkurs „{a.get('titel', '')}“ anlegen", "aendern": "Lernkurs ändern", "nur": "Nur noch diese Lernkurse", "alle": "Wieder alle Lernkurse", "takt": "Takt beim Lernen ändern"}
    name = next((c["title"] for c in app.courses.list(scope) if c["kurs"] == str(a.get("kurs", "")).upper()), "")
    return what.get(a["was"], "Lernkurs ändern") + (f": {name}" if name else ""), in_words({k: v for k, v in a.items() if k not in ("was", "kurs")})


def register(ex) -> None:
    ex.register(Operation("learning.course", {
        "type": "object", "additionalProperties": False, "required": ["was"],
        "properties": {"was": {"enum": ["anlegen", "bleiben", "aendern", "nur", "alle", "takt", "war_richtig"]}, "kurs": KU, **COURSE_ARGS}},
        _course_change, roles={"owner", "runtime"}, approval=reviewed(lambda app, a, scope: not _less(a)), describe=_course_describe, side_effects=["Lernkurs"]))
    ex.register(Operation("learning.course_remove", {
        "type": "object", "additionalProperties": False, "required": ["kurs"], "properties": {"kurs": KU}},
        _course_remove, roles={"owner", "runtime"}, approval=reviewed(), describe=_course_gone, side_effects=["Lernkurs löschen"]))
    allr = {"owner", "runtime", "shared", "system"}
    ex.register(Operation("learning.make_cards", {
        "type": "object", "additionalProperties": False, "required": ["document_id"],
        "properties": {"document_id": {"type": "string", "pattern": r"^[Dd]\d{1,7}$"},
                       "gespraech": {"type": "string", "maxLength": 80}, "max_cards": {"type": "integer", "minimum": 1, "maximum": 200}}},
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
