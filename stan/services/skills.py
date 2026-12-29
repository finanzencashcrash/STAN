"""Skills: eigene, mehrstufige Abläufe, die STAN selbst anlegt, verbessert und ausführt.

Drei Arten liegen im selben Speicher: Anleitungen (Text, danach arbeitet das Modell selbst), Programme (agent/program.py) und Abläufe.
Ein Ablauf ist eine geprüfte Kette aus vorhandenen Bausteinen:

  Schritt = Anweisung + (optional) genau ein Werkzeug + ausgewählte Eingaben (Nutzereingabe, frühere Schritte,
  Dokumente wie Lebenslauf oder Vorlagen).

  Drei Arten Textschritt sparen dem Modell Arbeit: „fields“ holt mehrere benannte Angaben auf einmal, „revise“ nennt nur die Änderungen
  an einem früheren Text, „text“ setzt das Programm aus Vorhandenem zusammen, ganz ohne Modell.

Ausführung im Hintergrund (Ledger-Task „skill_run“), siehe flow.py. Werkzeuge laufen wie im Chat über den Executor: Audit, STOP und Freigaben (Senden nur mit ok CODE)
gelten unverändert. Jede Änderung am Skill wird versioniert (skills/.history), nichts geht verloren.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import jsonschema

from ..schemas import fits
from ..ops import undo
from ..ops.trust import DIRECT, OWN, below, reviewed
from ..util import atomic_write_text, cell, changing, damaged, iso, read_json, shaped

log = logging.getLogger("stan.skills")

NAME_RE = r"^[a-z][a-z0-9_-]{1,39}$"
# Werkzeuge, die ein Skill-Schritt nutzen darf (nur über den Executor bzw. lesend)
SKILL_TOOLS = ["web_open", "web_search", "search", "read_document", "mail_search", "mail_read", "mail_draft",
               "mail_send", "calendar_list", "calendar_add", "calendar_guests", "add_task", "set_reminder", "calc", "github_search",
               "github_read", "create_file", "table_query", "kairos_read", "kairos_capture", "weather", "ads_scan",
               "job_search", "diagramm", "edit_document", "list_documents", "describe_table", "edit_table", "trading_stats", "pc_shell", "pc_read", "pc_write", "chat_search",
               "mail_attachment", "mail_drafts", "calendar_change", "list_reminders", "add_event", "project_note", "save_contact", "send_message", "remember", "news",
               "mail_mark", "task_done", "change_reminder", "change_record", "project_write", "record_decision", "name_document", "memory", "learning_stats", "make_cards", "bewerbungen", "vertraege", "erweiterung", "programm"]
# Was in einem festen Schritt nicht geht, mit Grund – ein Test prüft, dass nichts stillschweigend fehlt
NOT_A_STEP = {
    "person": "Arbeit für andere läuft im Gespräch, in deren eigenem Bereich",
    **dict.fromkeys(["mail_trash", "mail_trash_senders", "mail_draft_delete", "calendar_delete", "remove_document", "forget", "cancel_reminder", "cards_delete", "skill_delete"],
                    "Löschen gehört nicht in eine feste Kette"),
    **dict.fromkeys(["skill_run", "skill_list", "skill_show", "skill_learn", "skill_write", "skill_save", "skill_edit", "skill_edit_step", "check_create", "check_list", "check_change", "check_run",
                     "keep_working", "work_list", "background_tasks", "selbstkontrolle", "research", "quiz_start", "lernkurs", "lebensplan"], "eigener Lauf oder Verwaltung von STAN selbst"),
    "calendar_setup": "einmal eingestellt, gilt es für alles",
    "browser": "braucht mehrere Handgriffe hintereinander, je nachdem, was die Seite zeigt: gehört in einen Auftrag",
    "rueckgaengig": "was zurück soll, sagt der Owner im Gespräch",
    "nachdenken": "gehört in ein Gespräch oder einen Auftrag, dort liegt das Ganze vor",
    **dict.fromkeys(["read_more", "send_file"], "Ergebnisse und Dateien reicht der Ablauf selbst weiter")}
REF_RE = r"^(eingabe|schritt[1-9]\d?|D\d{1,6})$"
# Werkzeug-Argument fest vorgeben: Text eines Schritts, bei Dokumenten auch mehrere („schritt6,D3“), oder „=fester Wert“
BIND_RE = r"^((eingabe|schritt[1-9]\d?(\.[a-z][a-z0-9_]{0,29})?|D\d{1,6})(,(schritt[1-9]\d?|D\d{1,6})){0,5}|=.{1,80})$"
# Platzhalter in einem festen Text
SLOT_RE = re.compile(r"\{(eingabe|heute|schritt([1-9]\d?)(?:\.([a-z][a-z0-9_]{0,29}))?)\}")
MAX_STEPS = 20


class SkillError(Exception):
    pass


FORM = {"name": "", "title": "", "goal": "", "input": "", "text": "", "trigger": [""], "documents": [""],
        "steps": [{"title": "", "instruction?": "", "tool?": "", "uses?": [""], "fields?": {}, "revise?": "", "text?": "", "bind?": {}}]}


def read_skill(path) -> dict | None:
    """Ein Ablauf aus seiner Datei, nur ganz oder gar nicht: Ohne einen seiner Schritte täte er etwas anderes."""
    for again in (False, True):
        sk, bad = shaped(read_json(path, {}), FORM)
        bad += [f"{k} fehlt" for k in ("name", "title", "goal", "steps") if sk.get(k) is None] if sk else []
        if not sk or not bad:
            return sk or None
        if again or not damaged(path, "; ".join(bad[:3])):
            return None
    return None


def step_schema(doc_ids: list[str] | None = None) -> dict:
    return {"type": "object", "additionalProperties": False, "required": ["title"], "properties": {
        "title": {"type": "string", "minLength": 2, "maxLength": 80},
        "instruction": {"type": "string", "minLength": 5, "maxLength": 2500},
        "tool": {"enum": SKILL_TOOLS, "vorhanden": True},
        "uses": {"type": "array", "maxItems": 6, "items": {"type": "string", "pattern": REF_RE}},
        "fields": {"type": "object", "minProperties": 1, "maxProperties": 15, "additionalProperties": {"type": "string", "maxLength": 300}},
        "revise": {"type": "string", "pattern": r"^schritt[1-9]\d?$"},
        "text": {"type": "string", "minLength": 1, "maxLength": 6000},
        # Ergebnis dieses Schritts gehört in die Meldung an den Owner (sonst der letzte Textschritt)
        "show": {"type": "boolean"},
        "bind": {"type": "object", "maxProperties": 5, "additionalProperties": {"type": "string", "pattern": BIND_RE}}}}


def skill_schema(max_steps: int = MAX_STEPS) -> dict:
    return {"type": "object", "additionalProperties": False,
            "required": ["name", "title", "goal", "input", "steps"], "properties": {
                "name": {"type": "string", "pattern": NAME_RE},
                "title": {"type": "string", "minLength": 3, "maxLength": 120},
                "goal": {"type": "string", "minLength": 5, "maxLength": 1200},
                "input": {"type": "string", "minLength": 3, "maxLength": 300},
                "trigger": {"type": "array", "maxItems": 8, "items": {"type": "string", "minLength": 3, "maxLength": 40}},
                "documents": {"type": "array", "maxItems": 8, "items": {"type": "string", "pattern": r"^D\d{1,6}$"}},
                "steps": {"type": "array", "minItems": 1, "maxItems": max_steps, "items": step_schema()}}}


def check(skill: dict, app=None, max_steps: int = MAX_STEPS) -> dict:
    """Schema plus Logik: Bezüge nur auf frühere Schritte und vorhandene Dokumente, bind nur bei Werkzeugschritten."""
    try:
        fits(skill, skill_schema(max_steps))
    except jsonschema.ValidationError as exc:
        where = "/".join(str(x) for x in exc.absolute_path)
        raise SkillError(f"Skill ungültig: {exc.message}" + (f" (bei {where})" if where else "")) from exc
    docs = [d.upper() for d in skill.get("documents") or []]
    for st in skill["steps"]:  # in einem Schritt genannte Dokumente gehören dazu, ohne sie noch einmal aufzuzählen
        docs += [x.upper() for v in [*(st.get("uses") or []), *(st.get("bind") or {}).values()] if not v.startswith("=") for x in v.split(",") if re.fullmatch(r"D\d+", x) and x.upper() not in docs]
        if app is not None:  # Kennungen in der Anweisung liest das Modell auch: Gibt es sie nicht, fiele das erst beim Lauf auf
            if gone := [d for d in re.findall(r"\bD\d{1,6}\b", st.get("instruction") or "") if int(d[1:]) > 9 and not app.documents.manifest("owner", d)]:
                raise SkillError(f"In der Anweisung „{st['title']}“ steht {gone[0]}, dieses Dokument gibt es nicht")
    if app is not None:
        missing = [d for d in docs if not app.documents.manifest("owner", d)]
        if missing:
            raise SkillError(f"Dokument(e) {', '.join(missing)} gibt es nicht")
    for i, st in enumerate(skill["steps"], 1):
        _check_kind(i, st)
        bound = [x for v in (st.get("bind") or {}).values() if not v.startswith("=") for x in v.split(",")]
        for ref in [*(st.get("uses") or []), *bound, *([st["revise"]] if st.get("revise") else []), *(m[1] for m in SLOT_RE.finditer(st.get("text") or ""))]:
            m = re.match(r"schritt(\d+)(?:\.(\w+))?$", ref)
            if m and int(m.group(1)) >= i:
                raise SkillError(f"Schritt {i} nutzt {ref} – nur frühere Schritte möglich")
            if m and m[2] and m[2] not in (skill["steps"][int(m[1]) - 1].get("fields") or {}):
                raise SkillError(f"Schritt {i} nutzt {ref}, aber Schritt {m[1]} hat in fields kein „{m[2]}“")
        if st.get("revise") and skill["steps"][int(st["revise"][7:]) - 1].get("tool"):
            raise SkillError(f"Schritt {i}: revise geht nur bei einem Schritt mit Text, {st['revise']} ist ein Werkzeug")
        if st.get("bind") and not st.get("tool"):
            raise SkillError(f"Schritt {i}: bind nur zusammen mit tool")
        if app is not None and st.get("tool"):
            _check_tool(app, i, st)
    skill = {k: v for k, v in skill.items()}
    skill["documents"] = docs
    skill["trigger"] = [t.lower().strip() for t in skill.get("trigger") or []]
    return skill


def pretends(st: dict, called: bool = False) -> str:
    """Das Werkzeug, von dem ein Textschritt nur redet: Er schreibt dann „PDF erstellt“ oder den ganzen Brief noch einmal, entstehen kann dabei nichts. Leer = in Ordnung. called: nur ein ausgeschriebener Aufruf zählt."""
    if st.get("tool") or st.get("text"):
        return ""
    said = " ".join([st.get("instruction") or "", *(st.get("fields") or {}).values()])
    return next((t for t in SKILL_TOOLS if re.search(rf"\b{t}" + (r"\b" if "_" in t and not called else r"\s*\("), said)), "")


def _check_kind(i: int, st: dict) -> None:
    if t := pretends(st):
        raise SkillError(f"Schritt {i} spricht von {t}, hat es aber nicht als tool. In einem Textschritt kann nichts angelegt oder verschickt werden: instruction nur für den Text, und {t} in einem eigenen Schritt mit tool={t} und bind")
    kinds = [k for k in ("tool", "fields", "revise", "text") if st.get(k)]
    if len(kinds) > 1:
        raise SkillError(f"Schritt {i}: {' und '.join(kinds)} gehen nicht zusammen, daraus zwei Schritte machen")
    if not st.get("instruction") and not (st.get("text") or st.get("fields") or st.get("tool") and st.get("bind")):
        raise SkillError(f"Schritt {i} braucht instruction (ohne geht es nur mit text, fields oder einem tool, dessen Argumente alle in bind stehen)")
    if bad := [k for k in st.get("fields") or {} if not re.fullmatch(r"[a-z][a-z0-9_]{0,29}", k)]:
        raise SkillError(f"Schritt {i}: Name {bad[0]!r} in fields nur aus kleinen Buchstaben, Ziffern und _")


def _check_tool(app, i: int, st: dict) -> None:
    """Passt der Schritt zu seinem Werkzeug? Sonst fiele es erst mitten im Lauf auf."""
    from ..agent.tools import TOOLS, TurnContext
    schema = TOOLS[st["tool"]].schema(TurnContext(app, None, "owner", "runtime", 1000, touched_docs=[]))
    known, bind = schema.get("properties", {}), st.get("bind") or {}
    if bad := [k for k in bind if k not in known]:
        raise SkillError(f"Schritt {i}: {st['tool']} kennt {', '.join(bad)} nicht. Möglich sind: {', '.join(known)}")
    if not st.get("instruction") and (gap := [k for k in schema.get("required", []) if k not in bind]):
        raise SkillError(f"Schritt {i}: Ohne instruction muss in bind stehen, was {st['tool']} braucht, es fehlt: {', '.join(gap)}")


def render(skill: dict) -> str:
    """Lesbare Fassung (für /skill NAME und skill_show)."""
    if skill.get("kind") == "anleitung":
        src = skill.get("source") or {}
        return (f"Anleitung „{skill['name']}“ (v{skill.get('version', 1)}): {skill['title']}\nZweck: {skill['goal'][:500]}\n"
                f"Quelle: {src.get('repo', 'selbst geschrieben')} {src.get('path', '')}\n"
                + (f"Fehlt hier: {'; '.join(skill['missing'])}\n" if skill.get("missing") else "")
                + f"\n{skill['text']}")
    if skill.get("kind") == "programm":
        return f"Programm „{skill['name']}“ (v{skill.get('version', 1)})\nZweck: {skill['goal']}\nAngaben (args): {skill['input']}\n\n{skill['text']}"
    lines = [f"Skill „{skill['name']}“ (v{skill.get('version', 1)}): {skill['title']}", f"Ziel: {skill['goal']}",
             f"Eingabe: {skill['input']}"]
    if skill.get("trigger"):
        lines.append("Auslöser: " + ", ".join(skill["trigger"]))
    if skill.get("documents"):
        lines.append("Dokumente: " + ", ".join(skill["documents"]))
    for i, st in enumerate(skill["steps"], 1):
        extra = []
        if st.get("tool"):
            extra.append(f"Werkzeug {st['tool']}")
        if st.get("uses"):
            extra.append("nutzt " + ", ".join(st["uses"]))
        if st.get("bind"):
            extra.append("fest: " + ", ".join(f"{k}={v}" for k, v in st["bind"].items()))
        if st.get("revise"):
            extra.append(f"ändert nur Stellen in {st['revise']}")
        if st.get("text"):
            extra.append("fester Text, ohne Modell")
        if st.get("show"):
            extra.append("wird gezeigt")
        lines.append(f"{i}. {st['title']}" + (f" ({'; '.join(extra)})" if extra else ""))
        # ungekürzt: Wer einen Schritt ändert, ohne sein Ende zu kennen, schreibt es weg
        lines += [f"   {x}" for x in (st.get("instruction"), st.get("text"), "; ".join(f"{k}: {v}" for k, v in (st.get("fields") or {}).items())) if x]
    return "\n".join(lines)


def in_full(sk: dict) -> str:
    """Der ganze Skill zum Lesen, nichts gekürzt."""
    lines = [f"Titel: {sk.get('title', '')}", f"Zweck: {sk.get('goal', '')}", f"Eingabe: {sk.get('input', '')}", f"Wann: {sk['trigger']}" if sk.get("trigger") else "",
             f"Dokumente: {', '.join(sk['documents'])}" if sk.get("documents") else "", sk.get("text", "")]
    for i, st in enumerate(sk.get("steps") or [], 1):
        lines.append(f"{i}. {st.get('title', '')}" + (f" (mit {st['tool']})" if st.get("tool") else ""))
        lines += [x for x in (st.get("instruction"), st.get("text"), "; ".join(f"{k}: {v}" for k, v in (st.get("fields") or {}).items()), f"Benutzt: {', '.join(st['uses'])}" if st.get("uses") else "",
                              "Fest: " + ", ".join(f"{k} = {str(v).lstrip('=')}" for k, v in st["bind"].items()) if st.get("bind") else "", f"Überarbeitet {st['revise']}" if st.get("revise") else "") if x]
    return "\n".join(x for x in lines if x)


PROGRAM_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["name", "title", "goal", "input", "text"], "properties": {
    "name": {"type": "string", "pattern": NAME_RE}, "title": {"type": "string", "minLength": 2, "maxLength": 120}, "goal": {"type": "string", "minLength": 5, "maxLength": 1200},
    "input": {"type": "string", "maxLength": 300}, "text": {"type": "string", "minLength": 3, "maxLength": 20000}}}


KIND_NAMES = {"anleitung": "Anleitung", "programm": "Programm"}  # alles andere ist ein Ablauf aus Schritten


class SkillStore:
    def __init__(self, app):
        self.app = app
        self.dir = app.layout.root / "skills"
        self.hist = self.dir / ".history"

    def _path(self, name: str):
        if not re.match(NAME_RE, name or ""):
            raise SkillError(f"ungültiger Skill-Name {name!r}")
        return self.dir / f"{name}.json"

    def list(self) -> list[dict]:
        if not self.dir.exists():
            return []
        out = []
        for p in sorted(self.dir.glob("*.json")):
            if sk := self._read(p.stem):
                out.append(sk)
        return out

    def names(self) -> list[str]:
        return [s["name"] for s in self.list()]

    def get(self, name: str) -> dict | None:
        p = self._path(name)
        if not p.exists():
            return None
        if sk := self._read(name):
            return sk
        raise SkillError(f"{name} ist beschädigt und eine frühere Fassung gibt es nicht")

    def _read(self, name: str) -> dict | None:
        """Der Ablauf, bei einer beschädigten Datei die letzte lesbare Fassung."""
        return next((sk for p in (self._path(name), *(was for _, was in sorted(self.versions(name).items(), reverse=True))) if (sk := read_skill(p))), None)

    def _fate(self, name: str) -> dict:
        r = self.app.db.one("SELECT value FROM meta WHERE key=?", (f"ablauf:{name}",))
        return cell(r["value"], {}) if r else {}

    def fared(self, name: str, **what) -> None:
        """Merken, welche Fassung zuletzt ganz durchgelaufen ist (gut) und welche hängen blieb (kaputt)."""
        if (now := {**self._fate(name), **what}) != self._fate(name):
            with self.app.db.tx() as c:
                c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (f"ablauf:{name}", json.dumps(now)))

    def proven(self, name: str) -> dict | None:
        """Die Fassung, die zuletzt ganz durchgelaufen ist, wenn es nicht die heutige ist."""
        now, n = self.get(name), self._fate(name).get("gut")
        if not now or not n or n == now.get("version") or n not in (was := self.versions(name)):
            return None
        sk = read_skill(was[n])
        return sk if sk and not sk.get("kind") and not any(pretends(s) for s in sk["steps"]) else None

    def usable(self, name: str) -> dict | None:
        """Womit gearbeitet wird: die heutige Fassung, es sei denn, sie blieb schon hängen und eine frühere lief durch."""
        now = self.get(name)
        return (self.proven(name) if now and now.get("version") and self._fate(name).get("kaputt") == now["version"] else None) or now

    def delete(self, name: str) -> dict:
        old = self.get(name)
        if not old:
            raise SkillError(f"Skill {name} gibt es nicht")
        self.hist.mkdir(parents=True, exist_ok=True)
        undo.file(self._path(name))
        for p in (gone := self.hist / f"{name}-v{old.get('version', 1)}-gelöscht.json", self._path(name)):
            changing(p)
        self._path(name).replace(gone)
        return old

    def save_guide(self, guide: dict) -> dict:
        """Anleitungs-Skill (Text statt Schrittkette)."""
        from .learn import GUIDE_SCHEMA
        try:
            fits(guide, GUIDE_SCHEMA)
        except jsonschema.ValidationError as exc:
            raise SkillError(f"Anleitung ungültig: {exc.message[:200]}") from exc
        old = self.get(guide["name"])
        if old and old.get("kind") != "anleitung":
            raise SkillError(f"{guide['name']} ist ein Ablauf mit Schritten. Ändern: skill_edit (Name, Ziel, Texte) oder skill_edit_step (einzelne Schritte). "
                             "Soll wirklich eine Anleitung daraus werden: erst skill_delete (eine Kopie bleibt), dann skill_write")
        return self._store({**guide, "kind": "anleitung", "input": "Auftrag", "steps": [], "trigger": [], "documents": []})

    def save_program(self, program: dict) -> dict:
        try:
            fits(program, PROGRAM_SCHEMA)
        except jsonschema.ValidationError as exc:
            raise SkillError(f"Programm ungültig: {exc.message[:200]}") from exc
        if (old := self.get(program["name"])) and old.get("kind") != "programm":
            raise SkillError(f"{program['name']} gibt es schon als {'Anleitung' if old.get('kind') else 'Ablauf'}, einen anderen Namen nehmen")
        return self._store({**program, "kind": "programm", "steps": [], "trigger": [], "documents": []})

    def save(self, skill: dict) -> dict:
        skill = {k: v for k, v in skill.items() if k not in ("version", "updated_at", "created_at")}
        skill = check(skill, self.app, max(MAX_STEPS, self.app.cfg.skills.max_steps))
        if kind := (self.get(skill["name"]) or {}).get("kind"):
            raise SkillError(f"{skill['name']} ist {'eine Anleitung' if kind == 'anleitung' else 'ein Programm'}. Ändern: skill_edit. Soll wirklich ein Ablauf daraus werden: erst skill_delete (eine Kopie bleibt), dann skill_save")
        return self._store(skill)

    def _store(self, skill: dict) -> dict:
        old = self.get(skill["name"])
        self.dir.mkdir(parents=True, exist_ok=True)
        self.hist.mkdir(parents=True, exist_ok=True)
        if old:
            atomic_write_text(self.hist / f"{old['name']}-v{old.get('version', 1)}.json",
                              json.dumps(old, ensure_ascii=False, indent=2))
        skill["version"] = (old or {}).get("version", 0) + 1
        skill["updated_at"] = iso()
        skill["created_at"] = (old or {}).get("created_at", skill["updated_at"])
        undo.file(self._path(skill["name"]))
        atomic_write_text(self._path(skill["name"]), json.dumps(skill, ensure_ascii=False, indent=2))
        return skill

    def versions(self, name: str) -> dict[int, Path]:
        """Frühere Fassungen, auch von gelöschten Skills."""
        out = {}
        for p in sorted(self.hist.glob(f"{name}-v*.json")) if self.hist.exists() else ():
            if m := re.fullmatch(rf"{re.escape(name)}-v(\d+)(-gelöscht)?\.json", p.name):
                out[int(m[1])] = p
        return out

    def restored(self, sk: dict) -> dict | None:
        """Ein Ablauf, der sich früher so umbauen ließ, dass ein Schritt sein Werkzeug nur noch erwähnt: Dieser Schritt kommt aus der letzten Fassung zurück, in der er arbeiten konnte. None: nichts zu tun."""
        steps, was = [dict(s) for s in sk.get("steps") or []], None
        for i, st in enumerate(steps):
            if not pretends(st, called=True):
                continue
            was = was if was is not None else [old for _, p in sorted(self.versions(sk["name"]).items(), reverse=True) if (old := read_skill(p)) and not old.get("kind")]
            rest = [s["title"] for n, s in enumerate(steps) if n != i]
            if good := next((old["steps"][i] for old in was if len(old["steps"]) == len(steps) and [s["title"] for n, s in enumerate(old["steps"]) if n != i] == rest and not pretends(old["steps"][i])), None):
                steps[i] = dict(good)
        return {**sk, "steps": steps} if steps != sk.get("steps") else None

    def heal(self) -> list[str]:
        """Beim Start: jeden so beschädigten Ablauf richten. Die beschädigte Fassung bleibt im Archiv."""
        done = []
        for sk in self.list():
            if not sk.get("kind") and (new := self.restored(sk)) and self.app.executor.run("skill.save", {"skill": {k: v for k, v in new.items() if k not in ("version", "updated_at", "created_at")}}, role="owner").ok:
                done.append(sk["name"])
        return done

    def edited(self, name: str, a: dict) -> dict:
        """Wie ein Skill beider Arten nach einer Änderung aussähe (umbenennen, Texte, Eckdaten, frühere Fassung). Gespeichert wird hier nichts."""
        old, new_name = self.get(name), a.get("neuer_name") or name
        sk = self._version(name, a.get("version"))
        kind = sk.get("kind")  # Anleitung und Programm bestehen aus einem Text, ein Ablauf aus Schritten
        fixed = {"anleitung": ("trigger", "documents", "input"), "programm": ("trigger", "documents")}.get(kind, ())
        sk.update({k: a[k] for k in ("title", "goal", "input", "trigger", "documents") if a.get(k) not in (None, "") and k not in fixed})
        if a.get("ersetzen") or a.get("anhaengen"):
            self._rewrite(sk, a)
        if new_name != name and self.get(new_name):
            raise SkillError(f"{new_name} gibt es schon")
        sk["name"] = new_name
        if old and new_name == name and all(sk.get(k) == old.get(k) for k in ("title", "goal", "input", "trigger", "documents", "text", "steps", "kind")):
            raise SkillError("Damit ändert sich nichts, genau so steht es schon da")
        return sk

    def edit(self, name: str, a: dict) -> dict:
        """Einen Skill ändern, ohne ihn neu zu schreiben."""
        old, sk = self.get(name), self.edited(name, a)
        new_name = sk["name"]
        out = self._saved(sk, renamed=new_name != name)
        if new_name != name and old:
            self.delete(name)
            with self.app.db.tx() as c:  # Prüfaufgaben, die ihn benutzen, ziehen mit um
                c.execute("UPDATE checks SET skill=? WHERE skill=?", (new_name, name))
        return out

    def _version(self, name: str, n: int | None) -> dict:
        """Die heutige Fassung, oder eine frühere."""
        now, was = self.get(name), self.versions(name)
        if n and n not in was:
            raise SkillError(f"Fassung {n} von {name} gibt es nicht. Vorhanden: {', '.join(map(str, was)) or 'keine frühere'}")
        if not n and not now:
            raise SkillError(f"Skill {name} gibt es nicht" + (f". Gelöscht, frühere Fassungen: {', '.join(map(str, was))} (zurückholen mit version)" if was else ""))
        return (read_skill(was[n]) or {}) if n else dict(now)

    @staticmethod
    def _rewrite(sk: dict, a: dict) -> None:
        """Textstellen ersetzen oder etwas anhängen."""
        from ..documents.ops import _same_place, apply_edits
        if sk.get("kind"):
            sk["text"] = apply_edits(sk["text"], a)
            return
        if a.get("anhaengen"):
            raise SkillError("Ein Ablauf besteht aus Schritten: neuen Schritt mit skill_edit_step action=insert einfügen")
        sk["steps"] = [dict(st) for st in sk["steps"]]
        places = [(sk, k) for k in ("title", "goal", "input")] + [(st, k) for st in sk["steps"] for k in ("title", "instruction", "text")]
        for e in a["ersetzen"]:
            spots = [(d, k, e["alt"]) for d, k in places if e["alt"] in d.get(k, "")] or \
                [(d, k, d[k][at[0]:at[1]]) for d, k in places if d.get(k) and (at := _same_place(d[k], e["alt"]))]  # nur anders umbrochen oder ausgezeichnet
            if not spots:
                raise SkillError(f"Nichts geändert. Diese Stelle steht so nicht in {sk['name']}: {e['alt'][:120]}. Erst skill_show, dann wörtlich abschreiben")
            for d, k, alt in spots:
                d[k] = d[k].replace(alt, e["neu"])

    def _saved(self, sk: dict, renamed: bool) -> dict:
        if not sk.get("kind"):
            return self.save(sk)
        if sk["kind"] == "programm":
            self._store(sk) if not renamed else self.save_program({k: sk[k] for k in PROGRAM_SCHEMA["properties"]})
            return self.get(sk["name"])
        from .learn import GUIDE_SCHEMA
        try:
            fits({k: v for k, v in sk.items() if k in GUIDE_SCHEMA["properties"]}, GUIDE_SCHEMA)
        except jsonschema.ValidationError as exc:
            raise SkillError(f"Anleitung ungültig: {exc.message[:200]}") from exc
        return self._store(sk)

    def edit_step(self, name: str, step: int, action: str, fields: dict) -> dict:
        return self.save(self.stepped(name, step, action, fields))

    def stepped(self, name: str, step: int, action: str, fields: dict) -> dict:
        """Wie der Ablauf mit diesem geänderten, neuen oder gelöschten Schritt aussähe."""
        sk = self.get(name)
        if not sk:
            raise SkillError(f"Skill {name} gibt es nicht")
        if sk.get("kind"):
            raise SkillError(f"{name} hat keine Schritte, ihren Text ändert skill_edit")
        steps = list(sk["steps"])
        if not 1 <= step <= len(steps) + (1 if action == "insert" else 0):
            raise SkillError(f"Schritt {step} gibt es nicht (1–{len(steps)})")
        if action == "delete":
            steps.pop(step - 1)
        elif action == "insert":
            steps.insert(step - 1, {k: v for k, v in fields.items() if v not in (None, "", [], {})})
        else:
            cur = dict(steps[step - 1])
            for k, v in fields.items():
                if v is None:
                    continue
                if v in ("", [], {}):
                    cur.pop(k, None)  # leerer Wert entfernt das Feld (z. B. Werkzeug weg)
                else:
                    cur[k] = v
            steps[step - 1] = cur
        if not steps:
            raise SkillError("Ein Skill braucht mindestens einen Schritt")
        if steps == sk["steps"]:
            raise SkillError(f"Damit ändert sich nichts, Schritt {step} ist schon genau so")
        return {**sk, "steps": steps}


# ---------------- Operationen (Executor: Audit, STOP) ----------------
def register(ex) -> None:
    from ..ops.executor import Operation, OperationError, OpResult
    from ..ops.words import changed

    def told(change, **more):
        """Speichert über den SkillStore und meldet Name und Fassung; was nicht geht, wird zur Meldung."""
        def run(app, a, scope):
            try:
                sk = change(app.skills, a)
            except SkillError as exc:
                raise OperationError(str(exc)) from exc
            return OpResult({"skill": sk["name"], "version": sk["version"], **({"schritte": len(sk["steps"])} if sk.get("steps") else {}), **more}, target_ref=f"skills/{sk['name']}.json")
        return run

    _save = told(lambda skills, a: skills.save(a["skill"]))

    def step_of(a: dict) -> tuple:
        return a["name"], a["step"], a.get("action", "replace"), {k: a[k] for k in ("title", "instruction", "tool", "uses", "bind", "show", "fields", "revise", "text") if k in a}
    _edit = told(lambda skills, a: skills.edit_step(*step_of(a)))
    _change = told(lambda skills, a: skills.edit(a["name"], a))
    _save_guide = told(lambda skills, a: skills.save_guide(a["guide"]), nutzen="Sag mir einfach die Aufgabe, ich lade die Anleitung dann selbst.")
    _save_program = told(lambda skills, a: skills.save_program(a["program"]))

    ex.register(Operation("skill.save_program", {"type": "object", "additionalProperties": False, "required": ["program"], "properties": {"program": {"type": "object"}}},
                          _save_program, roles={"owner", "runtime"}, approval=reviewed(), about=lambda a: f"skill:{a['program'].get('name')}",
                          describe=lambda app, a, scope: (f"Programm „{a['program']['name']}“ behalten", f"Zweck: {a['program']['goal']}\n\n{a['program']['text']}"),
                          side_effects=["Skill-Datei (versioniert)"]))

    def _guide_describe(app, a, scope):
        g = a["guide"]
        src = g.get("source")
        lines = [f"Zweck: {g['goal'][:400]}"]
        if src:
            lines.append(f"Quelle: github.com/{src['repo']} ({src['path']}), {len(g['text'])} Zeichen"
                         + (f", {len(g['files'])} Zusatzdatei(en)" if g.get("files") else ""))
            lines.append("Geht hier nicht: " + "; ".join(g["missing"]) if g.get("missing")
                         else "Braucht keine zusätzlichen Programme.")
        old = app.skills.get(g["name"])
        if old:
            lines.append(f"Ersetzt die vorhandene Fassung v{old.get('version', 1)}.")
        return f"Skill „{g['name']}“ " + (f"von {src['repo']} lernen" if src else "speichern"), "\n".join(lines)

    def _guide_approval(app, a, scope, role):
        g = a.get("guide") or {}
        if not g.get("source"):
            return below(OWN)(app, a, scope, role)
        from .learn import was_shown  # schon vorgestellt und jetzt ausgesucht: Das war die Zustimmung. Sonst zeigt die Freigabe, was übernommen würde
        return below(DIRECT)(app, a, scope, role) or not was_shown(app, g)

    def _delete(app, a, scope):
        try:
            sk = app.skills.delete(a["name"])
        except SkillError as exc:
            raise OperationError(str(exc)) from exc
        return OpResult({"skill": sk["name"], "status": "gelöscht (Kopie in skills/.history)"}, target_ref=f"skills/{sk['name']}.json")

    ex.register(Operation("skill.save_guide", {"type": "object", "additionalProperties": False, "required": ["guide"],
                                               "properties": {"guide": {"type": "object"}}},
                          _save_guide, roles={"owner", "runtime"}, approval=reviewed(), describe=_guide_describe, about=lambda a: f"skill:{a['guide'].get('name')}",
                          side_effects=["Skill-Datei (versioniert)"]))
    ex.register(Operation("skill.delete", {"type": "object", "additionalProperties": False, "required": ["name"],
                                           "properties": {"name": {"type": "string", "pattern": NAME_RE}}},
                          _delete, roles={"owner", "runtime"}, approval=reviewed(), side_effects=["Skill-Datei ins Archiv"]))
    def asked(app, a, scope):
        """Der Ablauf, wie er danach aussieht, in ganzen Worten; bei einem vorhandenen nur, was anders wird. Was nicht geht oder nichts ändert, fällt hier auf und nicht erst nach dem „ja“."""
        skills = app.skills
        new = {k: v for k, v in (a["skill"] if "skill" in a else skills.stepped(*step_of(a)) if "step" in a else skills.edited(a["name"], a)).items() if k not in ("version", "updated_at", "created_at")}
        if not new.get("kind"):
            new = check(new, app, max(MAX_STEPS, app.cfg.skills.max_steps))
        name, old = a.get("name") or new["name"], skills.get(a.get("name") or new["name"])
        what = {"anleitung": "Anleitung", "programm": "Programm"}.get(new.get("kind"), "Ablauf")
        if not old:
            return f"{what} „{name}“ speichern", in_full(new)
        diff = changed(in_full(old), in_full(new))
        if not diff and new["name"] == old["name"] and new.get("steps") == old.get("steps"):
            raise OperationError(f"Damit ändert sich nichts, „{name}“ ist schon genau so")
        return f"{what} „{name}“ ändern", "\n".join(x for x in (f"Neuer Name: {new['name']}" if new["name"] != name else "", diff or "Einzelheiten, wie die Schritte zusammenhängen", "Alles andere bleibt, wie es ist.") if x)

    ex.register(Operation("skill.save", {"type": "object", "additionalProperties": False, "required": ["skill"],
                                         "properties": {"skill": {"type": "object"}}},
                          _save, roles={"owner", "runtime"}, approval=reviewed(), describe=asked, about=lambda a: f"skill:{a['skill'].get('name')}", side_effects=["Skill-Datei (versioniert)"]))
    ss = step_schema()["properties"]
    part = {"type": "string", "maxLength": 20000}
    ex.register(Operation("skill.edit", {
        "type": "object", "additionalProperties": False, "required": ["name"], "minProperties": 2,
        "properties": {"name": {"type": "string", "pattern": NAME_RE}, "neuer_name": {"type": "string", "pattern": NAME_RE}, "title": {"type": "string", "minLength": 3, "maxLength": 120},
                       "goal": {"type": "string", "minLength": 5, "maxLength": 1200}, "input": {"type": "string", "minLength": 3, "maxLength": 300},
                       "documents": skill_schema()["properties"]["documents"], "trigger": skill_schema()["properties"]["trigger"], "anhaengen": part, "version": {"type": "integer", "minimum": 1},
                       "ersetzen": {"type": "array", "maxItems": 20, "items": {"type": "object", "additionalProperties": False, "required": ["alt", "neu"], "properties": {
                           "alt": {**part, "minLength": 2}, "neu": part}}}}},
        _change, roles={"owner", "runtime"}, approval=reviewed(), describe=asked, side_effects=["Skill-Datei (versioniert)"]))
    ex.register(Operation("skill.edit_step", {
        "type": "object", "additionalProperties": False, "required": ["name", "step"],
        "properties": {"name": {"type": "string", "pattern": NAME_RE}, "step": {"type": "integer", "minimum": 1, "maximum": MAX_STEPS},
                       "action": {"enum": ["replace", "insert", "delete"]},
                       "title": {"type": "string", "maxLength": 80}, "instruction": {"type": "string", "maxLength": 2500},
                       "tool": {"enum": SKILL_TOOLS + [""]}, "uses": ss["uses"], "bind": ss["bind"], "show": ss["show"],
                       "fields": {k: v for k, v in ss["fields"].items() if k != "minProperties"}, "revise": {"type": "string", "pattern": r"^(schritt[1-9]\d?)?$"}, "text": {"type": "string", "maxLength": 6000}}},
        _edit, roles={"owner", "runtime"}, approval=reviewed(), describe=asked, about=lambda a: f"skill:{a['name']}:{a['step']}:{','.join(sorted(a))}" if a.get("action", "replace") == "replace" else None, side_effects=["Skill-Datei (versioniert)"]))
