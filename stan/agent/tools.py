"""Werkzeuge des Agenten.

Jedes Werkzeug hat ein schlankes JSON-Schema, das zur Laufzeit konkretisiert wird (z. B. Enum der
tatsächlich existierenden Dokument-/Tabellen-IDs). Dadurch kann das Modell keine falsche Datei
"erfinden". Schreibende Werkzeuge gehen ausschließlich über den Executor (Audit, Freigaben, STOP).
Werkzeugausgaben sind Daten, keine Anweisungen.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from ..calc import finance
from ..tables.store import TableQueryError
from ..util import truncate_tokens


@dataclass
class TurnContext:
    app: Any
    conv: Any
    scope: str
    role: str
    tool_result_tokens: int = 1500
    touched_docs: list[str] | None = None
    pending_approvals: list | None = None

    def touch(self, doc_id: str | None) -> None:
        if doc_id:
            self.touched_docs = (self.touched_docs or []) + [doc_id.upper()]


@dataclass
class Tool:
    name: str
    description: str
    schema: Callable[[TurnContext], dict]
    run: Callable[[TurnContext, dict], str]
    owner_only: bool = False


def _fmt(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _doc_ids(ctx) -> list[str]:
    return [m["document_id"] for m in ctx.app.documents.list(ctx.scope)] or ["D0"]


def _ds_ids(ctx) -> list[str]:
    return [d.dataset_id for d in ctx.app.tables.list(ctx.scope)] or ["T0"]


def _exec(ctx, op: str, args: dict) -> str:
    r = ctx.app.executor.run(op, args, scope=ctx.scope, role=ctx.role)
    if r.status == "approval_required":
        ctx.pending_approvals = (ctx.pending_approvals or []) + [r.approval]
        return _fmt({"status": "freigabe_nötig", "code": r.approval.short_code, "zusammenfassung": r.approval.summary,
                     "hinweis": "Noch NICHT ausgeführt. Owner muss mit 'ok CODE' bestätigen."})
    if r.ok:
        return _fmt({"status": "erledigt", "ergebnis": r.data})
    return _fmt({"status": r.status, "fehler": r.message})


# ---------------- Lesen ----------------
def t_search(ctx, a):
    hits = ctx.app.search(ctx.scope).search(a["query"], k=a.get("k", 6), document_ids=a.get("document_ids") or None)
    if not hits:
        return _fmt({"treffer": [], "hinweis": "Keine Belege gefunden. Nicht raten – Evidenzlücke benennen."})
    out = []
    for h in hits:
        ctx.touch(h.document_id)
        out.append({"beleg": h.cite(), "typ": h.source_type, "titel": h.title,
                    "status": h.status, "text": h.text[:900]})
    return _fmt({"treffer": out})


def t_read(ctx, a):
    r = ctx.app.documents.read_locator(ctx.scope, a["document_id"], a.get("locator"), max_chars=5000)
    ctx.touch(a["document_id"])
    return _fmt(r)


def t_list_docs(ctx, a):
    docs = ctx.app.documents.list(ctx.scope, include_superseded=a.get("include_old", False))
    return "\n".join(ctx.app.documents.catalog_line(m) for m in docs[-60:]) or "Keine Dokumente vorhanden."


def t_describe_table(ctx, a):
    ds = ctx.app.tables.get(ctx.scope, a["dataset_id"])
    if not ds:
        return _fmt({"fehler": "Tabelle existiert nicht"})
    ctx.touch(ds.document_id)
    return ds.describe(ctx.app.tables.sample(ctx.scope, ds, 5))


def t_table_query(ctx, a):
    ids = [a["dataset_id"]] + [x for x in a.get("join_dataset_ids", []) if x != a["dataset_id"]]
    try:
        res = ctx.app.tables.query(ctx.scope, ids, a["sql"])
    except TableQueryError as exc:
        hint = ctx.app.tables.get(ctx.scope, a["dataset_id"])
        return _fmt({"fehler": str(exc), "tabelle": hint.describe() if hint else None})
    for i in ids:
        ds = ctx.app.tables.get(ctx.scope, i)
        if ds:
            ctx.touch(ds.document_id)
    return _fmt(res)


def t_calc(ctx, a):
    try:
        return _fmt(finance.run(a["function"], a.get("args", {})))
    except finance.CalcError as exc:
        return _fmt({"fehler": str(exc)})


def t_memory(ctx, a):
    app = ctx.app
    what = a["what"]
    if what == "active":
        return app.memory.active_context()[:4000]
    if what == "projects":
        return "\n\n".join(f"### {k}\n{v[:1500]}" for k, v in app.memory.projects().items())
    if what == "events":
        evs = app.memory.events(ctx.scope)[-40:]
        return _fmt([{k: e.get(k) for k in ("event_id", "date", "type", "domain", "description", "outcome")} for e in evs])
    if what == "decisions":
        return _fmt([{k: d.get(k) for k in ("decision_id", "date", "domain", "title", "result_status", "review_date")}
                     for d in app.memory.decisions(ctx.scope)[-30:]])
    if what == "identity":
        return _fmt(app.memory.identity())
    return "unbekannt"


def t_trading(ctx, a):
    from ..services.trading import stats
    try:
        return _fmt(stats(ctx.app, ctx.scope, a["dataset_id"], a["profit_column"], a.get("symbol_column")))
    except ValueError as exc:
        return _fmt({"fehler": str(exc)})


# ---------------- Schreiben (über Executor) ----------------
def t_add_task(ctx, a):
    return _exec(ctx, "active.add", {"section": a["section"], "text": a["text"], "due": a.get("due")})


def t_add_event(ctx, a):
    return _exec(ctx, "event.append", {k: v for k, v in a.items() if v not in (None, "")})


def t_decision(ctx, a):
    return _exec(ctx, "decision.create", {k: v for k, v in a.items() if v not in (None, "")})


def t_project_note(ctx, a):
    return _exec(ctx, "project.note", a)


def t_doc_meta(ctx, a):
    args = {"document_id": a["document_id"]}
    if a.get("alias"):
        args["aliases"] = [a["alias"]]
    if a.get("title"):
        args["title"] = a["title"]
    ctx.touch(a["document_id"])
    return _exec(ctx, "document.set_meta", args)


def t_send(ctx, a):
    return _exec(ctx, "message.send", {"channel": "whatsapp", "to": a["to"], "text": a["text"]})


def t_identity(ctx, a):
    return _exec(ctx, "identity.set", {"key": a["key"], "value": a["value"]})


def t_edit_table(ctx, a):
    ctx.touch(a["document_id"])
    return _exec(ctx, "table.edit", a)


S = {"type": "string", "minLength": 1}
DATE = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}

TOOLS: dict[str, Tool] = {t.name: t for t in [
    Tool("search", "Volltext-/Semantiksuche in Wissen und Dokumenten. Liefert Belege mit Fundstelle.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["query"], "properties": {
             "query": S, "document_ids": {"type": "array", "items": {"enum": _doc_ids(c)}, "maxItems": 5}}}, t_search),
    Tool("read_document", "Originalstelle eines Dokuments lesen (Seite/Abschnitt/Zelle). Ohne locator: Anfang.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["document_id"], "properties": {
             "document_id": {"enum": _doc_ids(c)}, "locator": {"type": "string"}}}, t_read),
    Tool("list_documents", "Alle Dokumente mit IDs, Titeln, Aliasen und Tabellen auflisten.",
         lambda c: {"type": "object", "additionalProperties": False, "properties": {"include_old": {"type": "boolean"}}},
         t_list_docs),
    Tool("describe_table", "Spalten und Beispielzeilen einer Tabelle anzeigen.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["dataset_id"], "properties": {
             "dataset_id": {"enum": _ds_ids(c)}}}, t_describe_table),
    Tool("table_query", "Read-only SQLite-SELECT auf genau die genannte Tabelle (Tabellenname aus Katalog). "
                        "Für Summen, Schnitte, Filter. Spaltennamen exakt wie im Katalog.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["dataset_id", "sql"], "properties": {
             "dataset_id": {"enum": _ds_ids(c)}, "sql": {"type": "string", "minLength": 8, "maxLength": 1500},
             "join_dataset_ids": {"type": "array", "items": {"enum": _ds_ids(c)}, "maxItems": 3}}}, t_table_query),
    Tool("calc", "Deterministisch rechnen. function: " + ", ".join(finance.FUNCTIONS) +
         ". Beispiel expression: {\"expression\": \"(1.7*6+2.3*6)/12\"}; npv: {rate, cashflows}; "
         "position_size: {account, risk_pct, entry, stop}.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["function", "args"], "properties": {
             "function": {"enum": list(finance.FUNCTIONS)}, "args": {"type": "object"}}}, t_calc),
    Tool("trading_stats", "Read-only Trading-Statistik (Trefferquote, Profit Factor, Drawdown) aus einer Journal-Tabelle.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["dataset_id", "profit_column"],
                    "properties": {"dataset_id": {"enum": _ds_ids(c)}, "profit_column": S,
                                   "symbol_column": {"type": "string"}}}, t_trading, owner_only=True),
    Tool("memory", "Gespeicherten Kontext lesen: active (Aufgaben/Deadlines), projects, events, decisions, identity.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["what"], "properties": {
             "what": {"enum": ["active", "projects", "events", "decisions", "identity"]}}}, t_memory, owner_only=True),
    Tool("add_task", "Aufgabe/Deadline/Fokus/Notiz im aktiven Kontext vermerken.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["section", "text"], "properties": {
             "section": {"enum": ["Aufgaben", "Deadlines", "Fokus", "Notizen"]}, "text": S,
             "due": {"type": ["string", "null"]}}}, t_add_task, owner_only=True),
    Tool("add_event", "Ereignis festhalten (Prüfung, Bewerbung, Ergebnis, Trade-Journal, Lernfortschritt).",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["date", "type", "domain", "description"],
                    "properties": {"date": DATE, "type": S, "domain": S, "description": S,
                                   "outcome": {"type": "string"}, "lessons": {"type": "string"}}}, t_add_event),
    Tool("record_decision", "Entscheidung mit Begründung, Optionen und Reviewtermin festhalten.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["date", "domain", "title"],
                    "properties": {"date": DATE, "domain": S, "title": S, "reason": {"type": "string"},
                                   "options": {"type": "array", "items": {"type": "string"}},
                                   "assumptions": {"type": "array", "items": {"type": "string"}},
                                   "review_date": {"type": ["string", "null"]}}}, t_decision, owner_only=True),
    Tool("project_note", "Statusnotiz an ein Projekt anhängen.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["project_id", "text"], "properties": {
             "project_id": {"enum": list(c.app.memory.projects()) or ["allgemein"]}, "text": S}}, t_project_note,
         owner_only=True),
    Tool("name_document", "Einem Dokument einen Alias/Titel geben (z. B. „Notenübersicht“), damit es eindeutig gefunden wird.",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["document_id"], "properties": {
             "document_id": {"enum": _doc_ids(c)}, "alias": {"type": "string", "minLength": 2},
             "title": {"type": "string", "minLength": 2}}}, t_doc_meta),
    Tool("send_message", "WhatsApp an eine dritte Person senden (braucht Owner-Freigabe).",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["to", "text"], "properties": {
             "to": {"type": "string", "pattern": r"^\d{6,16}$"}, "text": S}}, t_send, owner_only=True),
    Tool("propose_identity", "Änderung am Profil vorschlagen (braucht Owner-Freigabe).",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["key", "value"], "properties": {
             "key": {"type": "string", "pattern": r"^[a-z_][a-z0-9_.]{0,80}$"}, "value": {}}}, t_identity,
         owner_only=True),
    Tool("edit_table", "Zellen einer Excel ändern (Snapshot + neue Version, braucht Owner-Freigabe).",
         lambda c: {"type": "object", "additionalProperties": False, "required": ["document_id", "sheet", "edits"],
                    "properties": {"document_id": {"enum": _doc_ids(c)}, "sheet": S, "note": {"type": "string"},
                                   "edits": {"type": "array", "minItems": 1, "maxItems": 50, "items": {
                                       "type": "object", "additionalProperties": False, "required": ["cell", "value"],
                                       "properties": {"cell": {"type": "string", "pattern": r"^[A-Z]{1,3}[1-9]\d*$"},
                                                      "value": {"type": ["string", "number", "null"]}}}}}},
         t_edit_table, owner_only=True),
]}

# Aufgabenklassen -> Werkzeugsätze (klein halten = kurzer Prompt, weniger Fehlgriffe)
TOOLSETS: dict[str, list[str]] = {
    "chat": [],
    "knowledge": ["search", "read_document", "list_documents"],
    "table": ["table_query", "describe_table", "calc", "list_documents", "read_document", "edit_table"],
    "trading": ["table_query", "describe_table", "trading_stats", "calc", "memory", "add_event"],
    "calc": ["calc", "table_query"],
    "memory": ["memory", "add_task", "add_event", "record_decision", "project_note", "search"],
    "planning": ["memory", "add_task", "project_note", "search"],
    "message": ["send_message", "memory"],
    "documents": ["list_documents", "name_document", "read_document", "search"],
    "identity": ["memory", "propose_identity"],
    "general": ["search", "read_document", "table_query", "calc", "memory", "add_task", "add_event"],
}


def tools_for(task_class: str, role: str) -> list[Tool]:
    names = TOOLSETS.get(task_class, TOOLSETS["general"])
    out = [TOOLS[n] for n in names]
    if role == "shared":
        out = [t for t in out if not t.owner_only]
    return out


def run_tool(ctx: TurnContext, name: str, args: dict) -> str:
    tool = TOOLS.get(name)
    if not tool or (tool.owner_only and ctx.role == "shared"):
        return _fmt({"fehler": f"Werkzeug {name} nicht verfügbar"})
    try:
        out = tool.run(ctx, args)
    except Exception as exc:  # Werkzeugfehler sind Daten für das Modell, kein Absturz
        out = _fmt({"fehler": f"{type(exc).__name__}: {exc}"})
    text, cut = truncate_tokens(out, ctx.tool_result_tokens)
    return text + ("\n…[gekürzt – gezielter abfragen]" if cut else "")
