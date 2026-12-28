"""Executor-Operationen für Memory-Schreibzugriffe (Blueprint §6.3 Aktionsmatrix)."""

from __future__ import annotations

import difflib

from .. import schemas
from ..ops import undo
from ..ops.executor import Operation, OperationError, OpResult
from ..ops.trust import ORDERED, OWN, below
from ..paths import safe_write_bytes
from ..util import changing, clip, dump_yaml, first, iso, read_yaml, sha256_bytes, split_frontmatter
from .store import ID_RE, event_hash, file_hash, knowledge_doc, new_event

SOURCE_REF = {"type": "object", "properties": {"source_type": {"enum": ["document", "knowledge", "event", "decision"]},
                                              "source_id": {"type": "string"}, "locator": {"type": "string"}},
              "required": ["source_type", "source_id", "locator"]}


def _rel(app, path):
    return path.relative_to(app.layout.root)


def _write(app, path, text: str, exclusive: bool = False) -> str:
    data = text.encode("utf-8")
    undo.file(path)
    safe_write_bytes(app.layout.root, _rel(app, path), data, exclusive=exclusive)
    return sha256_bytes(data)


def _remove(path) -> None:
    undo.file(path)
    changing(path)
    path.unlink()


def not_owner(app, args, scope, role):
    return role != "owner"


def _diff(a: str, b: str, name: str) -> str:
    return "".join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), f"{name} (alt)", f"{name} (neu)"))


# ---------------- Events ----------------
def _event_append(app, args, scope):
    """Neues Event anhängen (Append-only, alte Einträge bleiben byteidentisch geschützt)."""
    ev = new_event(scope, **{k: args[k] for k in ("date", "type", "domain", "description") },
                   outcome=args.get("outcome", ""), lessons=args.get("lessons", ""),
                   connections=args.get("connections"), source_refs=args.get("source_refs"))
    year = int(args["date"][:4])
    path = app.memory.events_file(scope, year)
    old = (read_yaml(path, {}) or {}).get("events") or []
    new = old + [ev]
    app.memory.check_append_only(old, new)
    h = _write(app, path, app.memory.serialize_events(new))
    return OpResult({"event_id": ev["event_id"]}, target_ref=str(_rel(app, path)), after_hash=h)


def _event_amend(app, args, scope):
    """Bestehendes Event ändern – nur nach konkreter Diff-Bestätigung; neue Revision."""
    found = app.memory.find_event(scope, args["event_id"])
    if not found:
        raise OperationError("Event nicht gefunden")
    path, ev = found
    events = (read_yaml(path, {}) or {}).get("events") or []
    new_events = []
    for e in events:
        if e["event_id"] == args["event_id"]:
            e = {**e, **args["changes"], "event_id": e["event_id"], "revision": int(e.get("revision", 1)) + 1,
                 "amended_at": iso()}
        new_events.append(e)
    app.memory.check_append_only(events, new_events, allow_change=args["event_id"])
    h = _write(app, path, app.memory.serialize_events(new_events))
    return OpResult({"event_id": args["event_id"]}, target_ref=str(_rel(app, path)), after_hash=h)


def _event_target(app, args, scope):
    found = app.memory.find_event(scope, args["event_id"])
    return (str(_rel(app, found[0])), event_hash(found[1])) if found else (None, None)


def _event_amend_describe(app, args, scope):
    found = app.memory.find_event(scope, args["event_id"])
    old = dump_yaml(found[1]) if found else ""
    new = dump_yaml({**(found[1] if found else {}), **args["changes"]})
    return f"Event {args['event_id']} ändern", _diff(old, new, args["event_id"])


# ---------------- Decisions ----------------
def _decision_create(app, args, scope):
    """Neue Entscheidung strukturiert festhalten."""
    from ..util import new_id
    did = new_id("dec").lower()
    doc = {"schema_version": 1, "decision_id": did, "scope": scope, "date": args["date"], "domain": args["domain"],
           "title": args["title"], "reason": args.get("reason", ""), "context": args.get("context", ""),
           "options": args.get("options", []), "assumptions": args.get("assumptions", []),
           "evidence": args.get("evidence", []), "result": args.get("result", ""), "result_status": "open",
           "rating": None, "lessons": "", "review_date": args.get("review_date"), "revision": 1,
           "created_at": iso()}
    path = app.memory.decision_path(scope, did)
    h = _write(app, path, dump_yaml(doc), exclusive=True)
    return OpResult({"decision_id": did}, target_ref=str(_rel(app, path)), after_hash=h)


def _decision_update(app, args, scope):
    """Bestehende Entscheidung ergänzen (Ergebnis, Rating, Lessons) – neue Revision."""
    path = app.memory.decision_path(scope, args["decision_id"])
    doc = read_yaml(path)
    if not doc:
        raise OperationError("Decision nicht gefunden")
    doc.update({k: v for k, v in args["changes"].items() if k not in ("decision_id", "scope", "schema_version")})
    doc["revision"] = int(doc.get("revision", 1)) + 1
    doc["updated_at"] = iso()
    h = _write(app, path, dump_yaml(doc))
    return OpResult({"decision_id": args["decision_id"]}, target_ref=str(_rel(app, path)), after_hash=h)


def _record_remove(app, args, scope):
    """Falsch Festgehaltenes wieder streichen. Der bisherige Stand bleibt im Archiv daneben."""
    if found := app.memory.find_event(scope, args["id"]):
        path = found[0]
        rest = [e for e in read_yaml(path)["events"] if e["event_id"] != args["id"]]
        old = _archive(app, path)
        _write(app, path, app.memory.serialize_events(rest))
    else:
        path = app.memory.decision_path(scope, args["id"])
        if not path.exists():
            raise OperationError("Diesen Eintrag gibt es nicht")
        old = _archive(app, path)
        _remove(path)
    return OpResult({"entfernt": args["id"]}, target_ref=str(_rel(app, old)))


def _decision_target(app, args, scope):
    p = app.memory.decision_path(scope, args["decision_id"])
    return str(_rel(app, p)), file_hash(p)


# ---------------- Identity / Ontology ----------------
def _set_dotted(d: dict, dotted: str, value):
    keys = dotted.split(".")
    cur = d
    for k in keys[:-1]:
        cur = cur.setdefault(k, {})
        if not isinstance(cur, dict):
            raise OperationError(f"{k} ist kein Objekt")
    cur[keys[-1]] = value


def _identity_set(app, args, scope):
    """identity.yaml ändern – nur mit ausdrücklicher Owner-Bestätigung."""
    p = app.layout.identity
    doc = read_yaml(p, {}) or {}
    _set_dotted(doc, args["key"], args["value"])
    if doc.get("status") not in ("confirmed", "partial"):  # sonst stünde es nirgends, wo er es sieht
        doc["status"] = "partial"
    doc["updated_at"] = iso()
    h = _write(app, p, dump_yaml(doc))
    return OpResult({"key": args["key"]}, target_ref="identity/identity.yaml", after_hash=h)


def _identity_describe(app, args, scope):
    old = dump_yaml(app.memory.identity())
    doc = app.memory.identity()
    _set_dotted(doc, args["key"], args["value"])
    return f"Identität ändern: {args['key']}", _diff(old, dump_yaml(doc), "identity.yaml")


def _ontology_add(app, args, scope):
    """Bestätigten Begriff in die Ontologie aufnehmen (neue ontology_revision)."""
    p = app.layout.ontology
    doc = read_yaml(p, {}) or {}
    doms = doc.setdefault("core_domains", {})
    items = doms.setdefault(args["domain"], [])
    if args["term"] not in items:
        items.append(args["term"])
    doc["ontology_revision"] = int(doc.get("ontology_revision", 0)) + 1
    h = _write(app, p, dump_yaml(doc))
    _drop_proposal(app, args["domain"], args["term"])
    return OpResult({"ontology_revision": doc["ontology_revision"]}, target_ref="identity/ontology.yaml", after_hash=h)


def _proposals_path(app):
    return app.layout.root / "staging" / "ontology_proposals.yaml"


def _drop_proposal(app, domain, term):
    p = _proposals_path(app)
    data = read_yaml(p, {"proposals": []})
    data["proposals"] = [x for x in data.get("proposals", []) if not (x["domain"] == domain and x["term"] == term)]
    _write(app, p, dump_yaml(data))


def _ontology_propose(app, args, scope):
    """Unbekannten Begriff als proposed in Staging vormerken (keine Ontologieänderung)."""
    p = _proposals_path(app)
    data = read_yaml(p, {"proposals": []}) or {"proposals": []}
    if not any(x["domain"] == args["domain"] and x["term"] == args["term"] for x in data["proposals"]):
        data["proposals"].append({"domain": args["domain"], "term": args["term"], "reason": args.get("reason", ""),
                                  "proposed_at": iso(), "status": "proposed"})
    h = _write(app, p, dump_yaml(data))
    return OpResult({"status": "proposed"}, target_ref="staging/ontology_proposals.yaml", after_hash=h)


# ---------------- Active / Projects / Contacts ----------------
def _active_add(app, args, scope):
    """Eintrag in active_context.md unter einer Sektion anhängen (keine Ziel-/Strategieänderung)."""
    p = app.layout.active_context
    text = p.read_text(encoding="utf-8") if p.exists() else "# Aktiver Kontext\n"
    header = f"## {args['section']}"
    line = f"- {args['text'].strip()}" + (f" (bis {args['due']})" if args.get("due") else "")
    if header in text:
        idx = text.index(header) + len(header)
        nxt = text.find("\n## ", idx)
        nxt = len(text) if nxt == -1 else nxt
        text = text[:nxt].rstrip("\n") + "\n" + line + "\n" + text[nxt:]
    else:
        text = text.rstrip("\n") + f"\n\n{header}\n{line}\n"
    h = _write(app, p, text)
    return OpResult({"ok": True}, target_ref="active_context.md", after_hash=h)


def _active_change(app, args, scope):
    """Einen Eintrag im aktiven Kontext erledigen/entfernen oder ändern (Suche über einen eindeutigen Textteil)."""
    p = app.layout.active_context
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    want = args["match"].strip().lower()
    hits = [i for i, l in enumerate(lines) if l.startswith("- ") and want in l.lower()]
    exact = [i for i in hits if lines[i][2:].strip().lower() == want]
    hits = exact or hits
    if len(hits) != 1:
        items = [t for _, t in app.memory.open_items()]
        raise OperationError(("Kein Eintrag passt" if not hits else "Mehrere Einträge passen, genauer angeben")
                             + ". Vorhanden: " + ("; ".join(first([x[:80] for x in items], 25)) or "keine"))
    old = lines[hits[0]][2:]
    if args["action"] == "change":
        lines[hits[0]] = "- " + args["new"].strip()
    else:
        lines.pop(hits[0])
    h = _write(app, p, "\n".join(lines) + "\n")
    rest = [t[:80] for _, t in app.memory.open_items()]
    return OpResult({"text": old, "status": "geändert" if args["action"] == "change" else "abgehakt",
                     "bleibt offen (nicht erwähnt = nicht abhaken)": rest[:12]},
                    target_ref="active_context.md", after_hash=h)


MAX_FACTS = 120


def _facts_write(app, scope: str, facts: list[dict]) -> str:
    app.memory.facts_path(scope).parent.mkdir(parents=True, exist_ok=True)
    return _write(app, app.memory.facts_path(scope), "# Merkliste\n\n" + "".join(
        f"- [{f['id']}] {f['text']} ({f.get('date') or iso()[:10]})\n" for f in facts))


def _fact_add(app, args, scope):
    """Fakt oder Vorliebe dauerhaft merken; mit replace wird ein vorhandener Eintrag ersetzt."""
    facts = app.memory.facts(scope)
    text = " ".join(args["text"].split())
    if any(f["text"].lower() == text.lower() for f in facts):
        return OpResult({"text": text, "hinweis": "stand schon auf der Merkliste"})
    rid = args.get("replace")
    if rid:
        if not any(f["id"] == rid for f in facts):
            raise OperationError(f"{rid} steht nicht auf der Merkliste")
        facts = [{**f, "text": text, "date": iso()[:10]} if f["id"] == rid else f for f in facts]
    else:
        if len(facts) >= MAX_FACTS:
            raise OperationError("Merkliste voll – erst etwas entfernen")
        row = app.db.one("SELECT value FROM meta WHERE key='fact_counter'")
        n = max([int(row["value"]) if row else 0] + [int(f["id"][1:]) for f in facts]) + 1
        with app.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('fact_counter', ?)", (str(n),))
        rid = f"N{n}"
        facts.append({"id": rid, "text": text, "date": iso()[:10]})
    h = _facts_write(app, scope, facts)
    return OpResult({"id": rid, "text": text}, target_ref="memory/merkliste.md", after_hash=h)


def _fact_remove(app, args, scope):
    """Eintrag von der Merkliste streichen."""
    facts = app.memory.facts(scope)
    gone = next((f for f in facts if f["id"] == args["id"]), None)
    if not gone:
        raise OperationError(f"{args['id']} steht nicht auf der Merkliste")
    h = _facts_write(app, scope, [f for f in facts if f is not gone])
    return OpResult({"id": gone["id"], "text": gone["text"], "status": "gestrichen"}, target_ref="memory/merkliste.md", after_hash=h)


def _active_replace(app, args, scope):
    """active_context.md komplett ersetzen (Owner-Bestätigung)."""
    h = _write(app, app.layout.active_context, args["content"])
    return OpResult({"ok": True}, target_ref="active_context.md", after_hash=h)


def _active_target(app, args, scope):
    return "active_context.md", file_hash(app.layout.active_context)


def _active_describe(app, args, scope):
    return "Aktiven Kontext ersetzen", _diff(app.memory.active_context(), args["content"], "active_context.md")


def _project_note(app, args, scope):
    """Datierte Statusnotiz an ein Projekt anhängen."""
    p = app.memory.project_path(args["project_id"])
    text = p.read_text(encoding="utf-8") if p.exists() else f"# {args['project_id']}\n"
    if "## Log" not in text:
        text = text.rstrip("\n") + "\n\n## Log\n"
    text = text.rstrip("\n") + f"\n- {iso()[:10]}: {args['text'].strip()}\n"
    h = _write(app, p, text)
    return OpResult({"ok": True}, target_ref=str(_rel(app, p)), after_hash=h)


def _project_write(app, args, scope):
    """Projektdatei ersetzen (Owner-Bestätigung)."""
    p = app.memory.project_path(args["project_id"])
    if args.get("zurueck"):  # letzte archivierte Fassung; die jetzige geht dafür ins Archiv, also ist auch das umkehrbar
        now = p.read_text(encoding="utf-8").strip() if p.exists() else ""
        kept = [x.read_text(encoding="utf-8") for x in sorted((p.parent / "archiv").glob(f"*-{p.name}"), reverse=True)]
        args = {**args, "content": next((x for x in kept if x.strip() != now), "")}
        if not args["content"]:
            raise OperationError("Davon gibt es keine frühere Fassung")
    if not args["content"].strip():  # auflösen: aus der Liste, aber nicht verloren
        if not p.exists():
            raise OperationError("Projekt nicht gefunden")
        old = _archive(app, p)
        _remove(p)
        return OpResult({"ok": True, "archiviert": args["project_id"]}, target_ref=str(_rel(app, old)))
    if p.exists() and p.read_text(encoding="utf-8").strip() not in ("", args["content"].strip()):  # die alte Fassung bleibt im Archiv
        _archive(app, p)
    h = _write(app, p, args["content"])
    return OpResult({"ok": True}, target_ref=str(_rel(app, p)), after_hash=h)


def _archive(app, p):
    old = p.parent / "archiv" / f"{iso()[:19].replace(':', '')}-{p.name}"
    _write(app, old, p.read_text(encoding="utf-8"))
    return old


def _project_target(app, args, scope):
    p = app.memory.project_path(args["project_id"])
    return str(_rel(app, p)), file_hash(p)


def _project_describe(app, args, scope):
    p = app.memory.project_path(args["project_id"])
    old = p.read_text(encoding="utf-8") if p.exists() else ""
    if args.get("zurueck"):
        return f"Projekt {args['project_id']}: frühere Fassung zurückholen", clip(old, 600)
    return f"Projekt {args['project_id']} ersetzen", _diff(old, args["content"], p.name)


def _contact_upsert(app, args, scope):
    """Kontakt anlegen/aktualisieren."""
    if not ID_RE.match(args["contact_id"]):
        raise OperationError("ungültige contact_id")
    p = app.layout.contacts / f"{args['contact_id']}.yaml"
    doc = read_yaml(p, {}) or {}
    if args.get("entfernen"):
        if not doc:
            raise OperationError("Diesen Kontakt gibt es nicht")
        old = _archive(app, p)
        _remove(p)
        return OpResult({"entfernt": doc.get("name") or args["contact_id"]}, target_ref=str(_rel(app, old)))
    doc.update(args["data"])
    doc = {k: v for k, v in doc.items() if v != ""}
    doc["contact_id"] = args["contact_id"]
    doc["updated_at"] = iso()
    h = _write(app, p, dump_yaml(doc))
    return OpResult({"contact_id": args["contact_id"]}, target_ref=str(_rel(app, p)), after_hash=h)


# ---------------- Knowledge ----------------
def _knowledge_publish(app, args, scope):
    """Validiertes Knowledge-Item kanonisch publizieren; alte Revision bleibt erhalten, Index-Update via Outbox."""
    meta = dict(args["meta"])
    kid = meta["knowledge_id"]
    p = app.memory.knowledge_path(scope, kid)
    existing = app.memory.knowledge(scope, kid)
    if existing:
        old_meta, _old_body = existing
        meta["revision"] = int(old_meta.get("revision", 1)) + 1
        meta.setdefault("supersedes_revision", old_meta.get("revision", 1))
        rev_dir = p.parent / ".revisions" / kid
        _write(app, rev_dir / f"{old_meta.get('revision', 1)}.md", p.read_text(encoding="utf-8"))
    else:
        meta["revision"] = 1
    meta["scope"] = scope
    meta["schema_version"] = 1
    errs = schemas.errors("knowledge", {k: v for k, v in meta.items() if k in schemas.bundle()["$defs"]["knowledge"]["properties"]})
    if errs:
        raise OperationError("Knowledge-Frontmatter ungültig: " + "; ".join(errs[:3]))
    text = knowledge_doc(meta, args["sections"])
    h = _write(app, p, text)
    app.outbox.enqueue("index_knowledge", scope, kid, meta["revision"])
    return OpResult({"knowledge_id": kid, "revision": meta["revision"]}, target_ref=str(_rel(app, p)), after_hash=h)


def _knowledge_status(app, args, scope):
    """claims_status eines Knowledge-Items setzen (z. B. user_confirmed, disputed)."""
    p = app.memory.knowledge_path(scope, args["knowledge_id"])
    if not p.exists():
        raise OperationError("Knowledge nicht gefunden")
    meta, body = split_frontmatter(p.read_text(encoding="utf-8"))
    meta["claims_status"] = args["claims_status"]
    from ..util import join_frontmatter
    h = _write(app, p, join_frontmatter(meta, body))
    return OpResult({"ok": True}, target_ref=str(_rel(app, p)), after_hash=h)


def _index_rebuild(app, args, scope):
    """memory/index.md aus kanonischen Dateien neu erzeugen."""
    h = _write(app, app.layout.memory_index, app.memory.render_index())
    return OpResult({"ok": True}, target_ref="memory/index.md", after_hash=h)


STR = {"type": "string", "minLength": 1}
DATE = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}


def register(ex) -> None:
    allr = {"owner", "runtime", "shared", "system"}
    ex.register(Operation("event.append", {
        "type": "object", "required": ["date", "type", "domain", "description"], "additionalProperties": False,
        "properties": {"date": DATE, "type": STR, "domain": STR, "description": STR, "outcome": {"type": "string"},
                       "lessons": {"type": "string"}, "connections": {"type": "array", "items": {"type": "string"}},
                       "source_refs": {"type": "array", "items": SOURCE_REF}}},
        _event_append, roles=allr, side_effects=["events/<year>.yaml append"],
        applied=lambda app, a, s, since: next(({"event_id": x["event_id"]} for x in (read_yaml(app.memory.events_file(s, int(a["date"][:4])), {}) or {}).get("events") or []
                                               if x["description"] == a["description"] and str(x["date"]) == a["date"] and x["type"] == a["type"]), None)))
    ex.register(Operation("event.amend", {
        "type": "object", "required": ["event_id", "changes"], "additionalProperties": False,
        "properties": {"event_id": STR, "changes": {"type": "object", "minProperties": 1}}},
        _event_amend, roles={"owner", "runtime"}, approval=below(ORDERED), describe=_event_amend_describe,
        target_state=_event_target, side_effects=["events/<year>.yaml change"]))
    ex.register(Operation("decision.create", {
        "type": "object", "required": ["date", "domain", "title"], "additionalProperties": False,
        "properties": {"date": DATE, "domain": STR, "title": STR, "reason": {"type": "string"},
                       "context": {"type": "string"}, "options": {"type": "array"}, "assumptions": {"type": "array"},
                       "evidence": {"type": "array"}, "result": {"type": "string"},
                       "review_date": {"type": ["string", "null"]}}},
        _decision_create, roles=allr, side_effects=["decisions/<id>.yaml create"]))
    ex.register(Operation("decision.update", {
        "type": "object", "required": ["decision_id", "changes"], "additionalProperties": False,
        "properties": {"decision_id": STR, "changes": {"type": "object", "minProperties": 1}}},
        _decision_update, roles={"owner", "runtime"}, approval=below(ORDERED), target_state=_decision_target,
        side_effects=["decisions/<id>.yaml change"]))
    ex.register(Operation("record.remove", {
        "type": "object", "required": ["id"], "additionalProperties": False, "properties": {"id": STR}},
        _record_remove, roles={"owner", "runtime"}, approval=below(ORDERED), describe=lambda app, a, s: (f"Eintrag {a['id']} streichen", "Der alte Stand bleibt im Archiv."),
        side_effects=["Eintrag ins Archiv"]))
    ex.register(Operation("identity.set", {
        "type": "object", "required": ["key", "value"], "additionalProperties": False,
        "properties": {"key": {"type": "string", "pattern": r"^[a-z_][a-z0-9_.]{0,80}$"}, "value": {}}},
        _identity_set, roles={"owner", "runtime"}, approval=below(ORDERED), describe=_identity_describe,
        target_state=lambda app, a, s: ("identity/identity.yaml", file_hash(app.layout.identity)),
        side_effects=["identity/identity.yaml change"]))
    ex.register(Operation("ontology.add", {
        "type": "object", "required": ["domain", "term"], "additionalProperties": False,
        "properties": {"domain": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{1,40}$"},
                       "term": {"type": "string", "pattern": r"^[a-z0-9][a-z0-9_]{1,60}$"}}},
        _ontology_add, roles={"owner", "runtime"}, approval=not_owner,
        target_state=lambda app, a, s: ("identity/ontology.yaml", file_hash(app.layout.ontology)),
        side_effects=["identity/ontology.yaml change"]))
    ex.register(Operation("ontology.propose", {
        "type": "object", "required": ["domain", "term"], "additionalProperties": False,
        "properties": {"domain": STR, "term": STR, "reason": {"type": "string"}}},
        _ontology_propose, roles={"owner", "runtime", "system"}, side_effects=["staging proposal"]))
    ex.register(Operation("active.add", {
        "type": "object", "required": ["section", "text"], "additionalProperties": False,
        "properties": {"section": {"enum": ["Fokus", "Aufgaben", "Deadlines", "Notizen"]}, "text": STR,
                       "due": {"type": ["string", "null"]}}},
        _active_add, roles={"owner", "runtime"}, side_effects=["active_context.md append"],
        applied=lambda app, a, s, since: (a["section"], a["text"].strip() + (f" (bis {a['due']})" if a.get("due") else "")) in app.memory.open_items() and {"ok": True}))
    ex.register(Operation("active.change", {
        "type": "object", "required": ["match", "action"], "additionalProperties": False,
        "properties": {"match": {"type": "string", "minLength": 3}, "action": {"enum": ["done", "change"]}, "new": STR}},
        _active_change, roles={"owner", "runtime"}, side_effects=["active_context.md Zeile"]))
    ex.register(Operation("fact.add", {
        "type": "object", "required": ["text"], "additionalProperties": False,
        "properties": {"text": {"type": "string", "minLength": 3, "maxLength": 400},
                       "replace": {"type": "string", "pattern": r"^N\d+$"}}},
        _fact_add, roles={"owner", "runtime", "shared"}, approval=below(OWN), repeatable=True,  # was schon dasteht, kommt kein zweites Mal dazu
        describe=lambda app, a, s: (f"Dauerhaft merken: {a['text'][:80]}", a["text"]), side_effects=["memory/merkliste.md"]))
    ex.register(Operation("fact.remove", {
        "type": "object", "required": ["id"], "additionalProperties": False,
        "properties": {"id": {"type": "string", "pattern": r"^N\d+$"}}},
        _fact_remove, roles={"owner", "runtime", "shared"}, approval=below(OWN), side_effects=["memory/merkliste.md"]))
    ex.register(Operation("active.replace", {
        "type": "object", "required": ["content"], "additionalProperties": False, "properties": {"content": STR}},
        _active_replace, roles={"owner", "runtime"}, approval=not_owner, describe=_active_describe,
        target_state=_active_target, side_effects=["active_context.md replace"]))
    ex.register(Operation("project.note", {
        "type": "object", "required": ["project_id", "text"], "additionalProperties": False,
        "properties": {"project_id": STR, "text": STR}},
        _project_note, roles={"owner", "runtime"}, side_effects=["projects/<id>.md append"]))
    ex.register(Operation("project.write", {
        "type": "object", "required": ["project_id", "content"], "additionalProperties": False,
        "properties": {"project_id": STR, "content": {"type": "string", "maxLength": 50000}, "zurueck": {"type": "boolean"}}},
        _project_write, roles={"owner", "runtime"}, approval=below(ORDERED), describe=_project_describe, about=lambda a: f"projekt:{a['project_id']}",
        target_state=_project_target, repeatable=True, side_effects=["projects/<id>.md replace"]))
    ex.register(Operation("contact.upsert", {
        "type": "object", "required": ["contact_id", "data"], "additionalProperties": False,
        "properties": {"contact_id": STR, "data": {"type": "object"}, "entfernen": {"type": "boolean"}}},
        _contact_upsert, roles={"owner", "runtime"}, approval=below(ORDERED), repeatable=True, side_effects=["contacts/<id>.yaml"]))
    ex.register(Operation("knowledge.publish", {
        "type": "object", "required": ["meta", "sections"], "additionalProperties": False,
        "properties": {"meta": {"type": "object", "required": ["knowledge_id", "title", "domain"]},
                       "sections": {"type": "object", "additionalProperties": {"type": "string"}}}},
        _knowledge_publish, roles={"owner", "system", "shared"}, side_effects=["knowledge/<id>.md", "outbox"]))
    ex.register(Operation("knowledge.set_status", {
        "type": "object", "required": ["knowledge_id", "claims_status"], "additionalProperties": False,
        "properties": {"knowledge_id": STR,
                       "claims_status": {"enum": ["extracted", "source_checked", "user_confirmed", "disputed"]}}},
        _knowledge_status, roles={"owner", "runtime"}, approval=not_owner))
    ex.register(Operation("index.rebuild", {"type": "object", "additionalProperties": False, "properties": {}},
                          _index_rebuild, roles={"owner", "system", "maintenance"}, allowed_during_stop=True))
