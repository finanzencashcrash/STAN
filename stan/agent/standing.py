"""Was das Programm weiß, steht im Gespräch und wird nur noch ergänzt.

Das Modell liest auf der CPU rund 130 Token in der Sekunde, und Modelle wie Qwen3.5 bis Qwen4 können ihren Zwischenspeicher nicht zurückspulen: Ändert sich vorn
etwas, lesen sie alles dahinter neu. Früher standen Merkliste, Aufgaben, Datum und Dokumente bei jeder Nachricht neu am Ende, also wurden sie jedes Mal gelesen.

Jetzt steht dieser Stand einmal am Anfang des Gesprächs. Ändert sich etwas, kommt an genau dieser Stelle im Verlauf ein kurzer Nachtrag dazu, der von da an stehen bleibt.
Der Prompt wächst nur noch hinten. Was vor der nächsten Nachricht feststeht, liest STAN in der Pause voraus (llm/warm.py), übrig bleibt die Nachricht selbst.

Der Verlauf bleibt die Wahrheit: Aus ihm und den Nachträgen entsteht der Prompt jedes Mal Zeichen für Zeichen gleich, auch nach einem Neustart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from ..services.own import approvals
from ..util import BERLIN, approx_tokens, compact_ids, spared, utcnow

HEAD = "<stand>\n{}\n</stand>"
UPDATE = "<stand neu>\n{}\n</stand neu>"
MAX_TABLES_PER_DOC = 5  # große PDFs liefern oft dutzende Tabellen: nur wenige beschreiben, Rest per Werkzeug
OLDER_DOCS, OPEN_ITEMS = 15, 14
GROWTH_TOKENS = 2500    # so viel Nachtrag darf sich ansammeln, danach wird der Stand neu geschrieben


@dataclass
class Part:
    title: str
    lines: list[str]
    valid: set[str] | None = field(default=None)  # alles, was noch gilt, auch wenn es hier nicht steht. None = Wegfallen muss niemand wissen


def _facts(app, scope: str) -> Part:
    lines = [f"- {f['id']}: {f['text']}" for f in app.memory.facts(scope)]
    return Part(f"Merkliste ({'vom Owner, ' if scope == 'owner' else ''}gilt immer)", lines, set(lines))


def _open_items(app) -> Part:
    """Offene Aufgaben, Deadlines und Notizen mit Kennzeichnung, was überfällig ist."""
    import re
    today, lines = utcnow().astimezone(BERLIN).date().isoformat(), []
    for sec, text in app.memory.open_items():
        m = re.search(r"\d{4}-\d{2}-\d{2}", text)
        lines.append(f"- {sec}: {text[:160]}" + (" (überfällig)" if m and m.group(0) < today and sec in ("Deadlines", "Aufgaben") else ""))
    title = "Vermerkt (Aufgaben, Deadlines, Notizen)" + (f", die letzten {OPEN_ITEMS} von {len(lines)}, alle: memory active" if len(lines) > OPEN_ITEMS else "")
    return Part(title, lines[-OPEN_ITEMS:], set(lines))


def _approvals(app) -> Part:
    """Ohne diese Liste hielt er für erledigt, was noch auf das „ja“ wartete, und umgekehrt."""
    lines = [f"- [{a['code']}] {a['was']} (gefragt {a['gefragt']})" for a in approvals(app)]
    return Part("Offene Freigaben (warten auf das „ja“ des Owners; hat sich eine erledigt: selbstkontrolle was=zurueckziehen, vorher ist sie nicht weg)", lines, set(lines))


def _dates() -> Part:
    now, wd = utcnow().astimezone(BERLIN), ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
    return Part("Datumshilfe", [f"{wd[d.weekday()]} {d:%Y-%m-%d}" for d in (now + timedelta(days=i) for i in range(15))])


def _document(app, scope: str, m: dict, room: int) -> str:
    """Titel und Tabellen eines Dokuments, höchstens room Token."""
    lines, ds_ids, shown = ["- " + app.documents.catalog_line(m)], m.get("dataset_ids") or [], 0
    for ds_id in ds_ids[:MAX_TABLES_PER_DOC]:
        if ds := app.tables.get(scope, ds_id):
            desc = "  " + ds.describe(app.tables.sample(scope, ds, 3) if shown < 3 else None).replace("\n", "\n  ")
            desc = desc if len(desc) <= 1400 else desc[:1400] + " …"
            if approx_tokens("\n".join([*lines, desc])) > room:
                break
            lines.append(desc)
        shown += 1
    if rest := ds_ids[shown:]:
        lines.append(f"  … und {len(rest)} weitere Tabellen ({compact_ids(rest, 2)}); mit describe_table einzeln ansehen.")
    return "\n".join(lines)


def _documents(app, scope: str) -> Part:
    docs = [m for m in app.documents.look(scope).active if not app.documents.is_log(m)]  # Protokolle alter Läufe nur auf Nachfrage
    lines = [f"- [{m['document_id']}] {m.get('title')} ({m.get('filename', '').rsplit('.', 1)[-1]})" for m in docs]
    return Part("Dokumente" + (f", die neuesten {OLDER_DOCS} von {len(lines)}, alle: list_documents" if len(lines) > OLDER_DOCS else ""), lines[-OLDER_DOCS:], set(lines))


def parts(app, conv, working_set: list[str], budget_tokens: int) -> dict[str, Part]:
    """Der heutige Stand, nach Themen. Lässt sich eines gerade nicht lesen, fehlt nur dieses: Geantwortet wird immer."""
    owner = conv.role == "owner"
    out = {k: p for k, on, fn in (
        ("merkliste", True, lambda: _facts(app, conv.scope)), ("frueher", conv.summary, lambda: Part("Frühere Unterhaltung (Stichpunkte)", [conv.summary])), ("datum", True, _dates),
        ("vermerkt", owner, lambda: _open_items(app)), ("freigaben", owner, lambda: _approvals(app)), ("dokumente", True, lambda: _documents(app, conv.scope))) if on and (p := spared(f"Stand: {k}", fn))}
    used, in_use = 0, []
    for did in working_set:
        if not (m := app.documents.manifest(conv.scope, did)) or not (text := spared(f"Stand: {did}", lambda: _document(app, conv.scope, m, budget_tokens - used))):
            continue
        used += approx_tokens(text)
        in_use.append(did)
        out[f"dok:{did}"] = Part(f"Einzelheiten zu {did}", [text])
    if in_use:
        out["arbeitsset"] = Part("Darum geht es in dieser Unterhaltung (Arbeitsset, das Wichtigste zuerst)", [", ".join(in_use)])
    return out


def _whole(now: dict[str, Part]) -> str:
    return "\n\n".join(f"{p.title}:\n" + (", " if k == "datum" else "\n").join(p.lines) for k, p in now.items() if p.lines)


def _changes(known: dict[str, list[str]], now: dict[str, Part]) -> str:
    out = []
    for k, p in now.items():
        old = known.get(k, [])
        if new := [x for x in p.lines if x not in old]:
            out.append(f"{p.title}{', neu' if old and p.valid is not None else ''}:\n" + (", " if k == "datum" else "\n").join(new))
        if p.valid is not None and (gone := [x for x in old if x not in p.valid]):
            out.append(f"{p.title.split(' (')[0].split(',')[0]}, gilt nicht mehr:\n" + "\n".join(x[:90] for x in gone))
    return "\n\n".join(out)


def sync(app, conv, working_set: list[str], budget_tokens: int, *, idle: bool = False) -> list[dict]:
    """Nachträge zu diesem Gespräch, auf den heutigen Stand gebracht: [{"after": Nummer der Nachricht davor, "text": …}]."""
    st = app.sessions.standing(conv.conv_id)
    first, last = app.sessions.span(conv.conv_id)
    now = parts(app, conv, working_set, budget_tokens)
    grown = sum(approx_tokens(i["text"]) for i in st["items"][1:]) if st else 0
    if not st or st["first"] not in (first, 0) or st["room"] != budget_tokens or grown > GROWTH_TOKENS * (1 if idle else 2):
        st = {"first": first, "room": budget_tokens, "items": [{"after": 0, "text": HEAD.format(_whole(now))}], "known": {k: p.lines for k, p in now.items()}}
    else:
        text = _changes(st["known"], now)
        if not text and st["first"] == first:
            return st["items"]
        if text:
            st["items"].append({"after": last, "text": UPDATE.format(text)})
        st["first"] = first
        for k, p in now.items():  # bekannt bleibt, was im Verlauf steht, auch wenn es gerade nicht zum Thema gehört
            old = [x for x in st["known"].get(k, []) if p.valid is None or x in p.valid]
            st["known"][k] = p.lines if k in ("arbeitsset", "frueher") or k.startswith("dok:") else [*old, *(x for x in p.lines if x not in old)]
    app.sessions.set_standing(conv.conv_id, st)
    return st["items"]


def rewrite(app, conv) -> None:
    """Beim nächsten Mal den Stand ganz neu schreiben (nach dem Zusammenfassen, oder wenn der Platz nicht reicht)."""
    app.sessions.set_standing(conv.conv_id, None)
