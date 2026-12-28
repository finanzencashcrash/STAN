"""Kanonische Memory-Dateien (Blueprint §14): Identity, Projects, Active, Knowledge, Events, Decisions.

Lese-Funktionen sind frei; Schreiben geschieht ausschließlich über die Executor-Operationen in
stan.memory.ops. Alle Formate sind menschenlesbares YAML/Markdown.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..paths import Layout, check_scope
from ..util import (dump_yaml, iso, join_frontmatter, new_id, read_text, read_yaml, sha256_bytes, sha256_file,
                    split_frontmatter, canonical_json)

ID_RE = re.compile(r"^[a-z][a-z0-9_]{2,80}$")


def file_hash(path: Path) -> str | None:
    return sha256_file(path) if path.exists() else None


def event_hash(ev: dict) -> str:
    return sha256_bytes(canonical_json(ev).encode())


CONTACT = {"name": "", "telefon": ""}
EVENTS = {"events": [{"event_id": "", "date": "", "description": ""}]}


class MemoryStore:
    def __init__(self, layout: Layout):
        self.L = layout

    # ---------- Identity / Ontology ----------
    def identity(self) -> dict:
        return read_yaml(self.L.identity, {}, {"goals": [""], "preferences": {}, "decision_principles": [""], "name": ""}) or {}

    def ontology(self) -> dict:
        return read_yaml(self.L.ontology, {}, {"core_domains": {}}) or {}

    def ontology_terms(self) -> set[str]:
        terms: set[str] = set()
        for dom, items in (self.ontology().get("core_domains") or {}).items():
            terms.add(dom)
            terms.update(x for x in items if isinstance(x, str)) if isinstance(items, list) else None
        return terms

    # ---------- Active / Projects ----------
    def active_context(self) -> str:
        p = self.L.active_context
        return read_text(p, "")

    # ---------- Merkliste („merk dir …“): kurze Fakten und Vorlieben, stehen immer im Prompt ----------
    def facts_path(self, scope: str = "owner") -> Path:
        return self.L.scope_root(scope) / "memory" / "merkliste.md"

    def facts(self, scope: str = "owner") -> list[dict]:
        p = self.facts_path(scope)
        if not p.exists():
            return []
        rx = re.compile(r"^- \[(N\d+)\] (.*?)(?: \((\d{4}-\d{2}-\d{2})\))?$")
        return [{"id": m.group(1), "text": m.group(2), "date": m.group(3)}
                for m in (rx.match(l) for l in read_text(p).splitlines()) if m]

    def open_items(self) -> list[tuple[str, str]]:
        """Einträge des aktiven Kontexts als (Abschnitt, Text)."""
        out, sec = [], ""
        for line in self.active_context().splitlines():
            if line.startswith("## "):
                sec = line[3:].strip()
            elif re.match(r"^- (?!\s*(\(|_|–$))\S", line):
                out.append((sec, line[2:].strip()))
        return out

    def projects(self) -> dict[str, str]:
        out = {}
        if self.L.projects.exists():
            for p in sorted(self.L.projects.glob("*.md")):
                out[p.stem] = read_text(p)
        return out

    def contacts(self) -> dict[str, dict]:
        """Alle Kontakte nach Kennung. Was sich nicht lesen lässt, fehlt allein."""
        return {p.stem: d for p in sorted(self.L.contacts.glob("*.yaml")) if (d := read_yaml(p, {}, CONTACT))}

    def project_path(self, project_id: str) -> Path:
        if not ID_RE.match(project_id):
            raise ValueError(f"Ein Projekt „{project_id}“ gibt es nicht. Kennungen sind klein geschrieben, ohne Leerzeichen und Umlaute")
        return self.L.projects / f"{project_id}.md"

    # ---------- Events ----------
    def events_file(self, scope: str, year: int) -> Path:
        return self.L.events_dir(scope) / f"{year}.yaml"

    def events(self, scope: str = "owner", year: int | None = None) -> list[dict]:
        d = self.L.events_dir(scope)
        files = [self.events_file(scope, year)] if year else sorted(d.glob("*.yaml")) if d.exists() else []
        out: list[dict] = []
        for f in files:
            out.extend(self.events_in(f))
        return out

    @staticmethod
    def events_in(path: Path) -> list[dict]:
        return read_yaml(path, {}, EVENTS).get("events") or []

    def find_event(self, scope: str, event_id: str) -> tuple[Path, dict] | None:
        d = self.L.events_dir(scope)
        if not d.exists():
            return None
        for f in sorted(d.glob("*.yaml")):
            for ev in self.events_in(f):
                if ev.get("event_id") == event_id:
                    return f, ev
        return None

    @staticmethod
    def serialize_events(events: list[dict]) -> str:
        return dump_yaml({"schema_version": 1, "events": events})

    @staticmethod
    def check_append_only(old: list[dict], new: list[dict], allow_change: str | None = None) -> None:
        """Alle bisherigen event_id/Contenthash-Paare müssen unverändert bleiben (außer genehmigter Änderung)."""
        new_by_id = {e["event_id"]: e for e in new}
        for e in old:
            n = new_by_id.get(e["event_id"])
            if n is None:
                raise ValueError(f"Event {e['event_id']} würde entfernt")
            if e["event_id"] != allow_change and event_hash(n) != event_hash(e):
                raise ValueError(f"Event {e['event_id']} würde verändert")

    # ---------- Decisions ----------
    def decision_path(self, scope: str, decision_id: str) -> Path:
        if not ID_RE.match(decision_id):
            raise ValueError("ungültige decision_id")
        return self.L.decisions_dir(scope) / f"{decision_id}.yaml"

    def decisions(self, scope: str = "owner") -> list[dict]:
        d = self.L.decisions_dir(scope)
        return [x for p in sorted(d.glob("*.yaml")) if (x := read_yaml(p, {}))] if d.exists() else []

    # ---------- Knowledge ----------
    def knowledge_path(self, scope: str, knowledge_id: str) -> Path:
        if not ID_RE.match(knowledge_id):
            raise ValueError("ungültige knowledge_id")
        return self.L.knowledge_dir(scope) / f"{knowledge_id}.md"

    def knowledge(self, scope: str, knowledge_id: str) -> tuple[dict, str] | None:
        p = self.knowledge_path(scope, knowledge_id)
        if not p.exists():
            return None
        return split_frontmatter(read_text(p))

    def knowledge_list(self, scope: str = "owner") -> list[dict]:
        d = self.L.knowledge_dir(scope)
        out = []
        if d.exists():
            for p in sorted(d.glob("*.md")):
                meta, _ = split_frontmatter(read_text(p))
                out.append(meta)
        return out

    def knowledge_dependents(self, scope: str, document_id: str) -> list[dict]:
        """Alle Knowledge-Items, die sich auf ein Dokument stützen (für Änderungsradar E12)."""
        out = []
        for meta in self.knowledge_list(scope):
            for ref in meta.get("source_refs") or []:
                if ref.get("source_type") == "document" and ref.get("source_id") == document_id:
                    out.append(meta)
                    break
        return out

    # ---------- Index ----------
    def render_index(self) -> str:
        """memory/index.md – abgeleiteter Wegweiser, keine Wahrheit."""
        lines = ["# STAN Memory-Index", "", f"_automatisch erzeugt {iso()}, nicht von Hand bearbeiten_", ""]
        lines += ["## Projekte"] + [f"- projects/{k}.md" for k in self.projects()] + [""]
        kl = self.knowledge_list("owner")
        lines += [f"## Knowledge ({len(kl)})"]
        for m in kl[-200:]:
            lines.append(f"- {m.get('knowledge_id')}: {m.get('title')} [{m.get('domain')}, {m.get('claims_status')}]")
        ev = self.events("owner")
        lines += ["", f"## Events ({len(ev)})"] + [f"- {e.get('date')} {e.get('type')}: {e.get('description','')[:80]}"
                                                  for e in ev[-30:]]
        dc = self.decisions("owner")
        lines += ["", f"## Decisions ({len(dc)})"] + [f"- {d.get('decision_id')}: {d.get('title') or d.get('reason','')[:80]}"
                                                     for d in dc[-30:]]
        return "\n".join(lines) + "\n"


def new_event(scope: str, *, date: str, type: str, domain: str, description: str, outcome: str = "",
              lessons: str = "", connections: list | None = None, source_refs: list | None = None) -> dict:
    check_scope(scope)
    return {"event_id": new_id("ev"), "revision": 1, "scope": scope, "date": date, "type": type, "domain": domain,
            "description": description, "outcome": outcome, "lessons": lessons, "connections": connections or [],
            "source_refs": source_refs or [], "recorded_at": iso()}


def knowledge_doc(meta: dict, sections: dict[str, str]) -> str:
    body = [f"# {meta['title']}", ""]
    for name, text in sections.items():
        body += [f"## {name}", "", (text or "nicht enthalten").strip(), ""]
    return join_frontmatter(meta, "\n".join(body))
