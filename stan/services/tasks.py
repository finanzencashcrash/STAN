"""Was hinter jeder Art von Hintergrundaufgabe steckt. Der Worker (worker.py) holt eine Aufgabe aus dem Ledger und ruft hier ihren Eintrag auf.

Ein Eintrag bekommt einen Run und sagt mit done oder more, wie es ausging, und mit tell, was der Auftraggeber davon hört. Beides wird zusammen festgeschrieben, wenn der Eintrag
zurückkehrt (ops/work.py): Bricht STAN vorher ab, beginnt er von vorn und bekommt alles schon Getane zurück, bricht er danach ab, geht die Nachricht beim nächsten Start raus.
Fehler fängt der Worker auf, sie zählen dort als Versuch.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ..ops.ledger import Lease, Task

LEASE_S = 1800
HANDLERS: dict[str, object] = {}
FOR_PEOPLE = ("make_cards", "skill_run", "person_order")  # was andere Personen bestellen können


def handles(kind: str):
    def register(fn):
        HANDLERS[kind] = fn
        return fn
    return register


@dataclass
class Run:
    app: object
    task: Task
    lease: Lease
    end: Callable[[], None] | None = None  # wie es ausging, festgeschrieben wird es am Schluss

    def close(self) -> None:
        if self.end:
            self.end()

    @property
    def payload(self) -> dict:
        return self.task.payload

    def beat(self) -> None:
        self.app.ledger.heartbeat(self.lease, LEASE_S)

    def save(self) -> None:
        self.app.ledger.save_payload(self.lease, self.payload)

    def done(self, result: dict | None = None) -> None:
        self.end = lambda: self.app.ledger.finish(self.lease, "done", result=result)

    def more(self, more: bool, result: dict | None = None) -> None:
        """Nächste Runde oder fertig. Zwischen zwei Runden kommen auch andere Aufgaben an die Reihe."""
        self.end = lambda: self.app.ledger.finish(self.lease, "ready" if more else "done", result=None if more else result, uncounted=more, progress=more)

    def went(self, how: str) -> None:
        """weiter, fertig oder pause: Bei pause bleibt der Stand liegen, „weiter“ holt ihn wieder hervor."""
        if how == "pause":
            self.end = lambda: self.app.ledger.pause(self.lease, "Der Stand ist gespeichert, „mach weiter“ setzt genau dort fort")
        else:
            self.more(how == "weiter")

    def tell(self, text: str | None, about: str = "", kind: str = "reminders", **how) -> None:
        """Wer es bestellt hat, bekommt das Ergebnis: der Owner oder die Person, in deren Bereich es entstanden ist."""
        if text and self.task.scope != "owner":
            if self.task.kind in FOR_PEOPLE:
                conv = self.app.sessions.get(self.payload["conv_id"]) if self.payload.get("conv_id") else None
                self.app.people.deliver(self.task.scope, conv, text, how.get("files"))
        elif text:
            self.app.channels.notify_owner(text, push=f"STAN: {about}" if about else None, push_kind=kind, **how)

    def heavy(self) -> bool:
        """Große Aufgabe: nur, wenn der Rechner Luft hat, sonst in fünf Minuten noch einmal."""
        ok, why = self.app.resources.admit_heavy()
        if not ok:
            self.end = lambda: self.app.ledger.put_off(self.lease, why, 300)
        return ok

    def title(self) -> str:
        did = self.payload["document_id"]
        return (self.app.documents.manifest(self.task.scope, did) or {}).get("title") or did


# ---------------- Dokumente und Lernen ----------------
@handles("compile_document")
def _compile(r: Run) -> None:
    from ..documents.compiler import compile_document
    if r.heavy():
        r.done({"knowledge_ids": compile_document(r.app, r.task.scope, r.payload["document_id"])})


@handles("make_cards")
def _cards(r: Run) -> None:
    if not r.heavy():
        return
    ids = r.app.learning.generate(r.task.scope, r.payload["document_id"], r.payload.get("max_cards"))
    r.done({"cards": ids})
    r.tell(f"{len(ids)} Lernkarten aus „{r.title()}“ erstellt, verteilt über das ganze Dokument. „lernen {r.payload['document_id']}“ startet die Abfrage." if ids
           else f"Aus „{r.title()}“ ließ sich keine belegbare Lernkarte gewinnen. Das Dokument gibt nicht genug her.")


@handles("course")
def _course(r: Run) -> None:
    r.done(r.app.courses.work(r.payload, r.task.attempts))


@handles("statement")
def _statement(r: Run) -> None:
    def save() -> None:
        r.beat()
        r.save()
    res = r.app.contracts.read(r.payload["document_id"], r.payload.setdefault("stand", {}), save)
    r.payload["stand"] = {}  # die Buchungen stehen jetzt in der Tabelle, nicht noch einmal in der Aufgabe
    save()
    r.done({"buchungen": res["buchungen"]})
    r.tell(r.app.contracts.told(r.title(), res), "Kontoauszug ausgewertet")


# ---------------- Post ----------------
@handles("mail_triage")
def _triage(r: Run) -> None:
    from .mailwatch import triage
    r.done(triage(r.app, r.payload["mail"], r.task.task_id, r.lease))


@handles("application_mail")
def _application(r: Run) -> None:
    note = r.app.applications.from_mail(r.app.google.mail_get(r.payload["mail"]), sent=bool(r.payload.get("sent")))
    r.done({"stand": note})
    r.tell(note, "Bewerbungen", "mail")


# ---------------- Aufträge ----------------
@handles("job")
def _job(r: Run) -> None:
    from .job import step
    r.went(step(r.app, r.task, r.lease))


@handles("work_list")
def _work_list(r: Run) -> None:
    from .worklist import step
    r.went(step(r.app, r.task, r.lease))


@handles("check_run")
def _check(r: Run) -> None:
    from .checks import step
    more, msg, files = step(r.app, r.payload, r.beat, r.save, lambda: r.app.ledger.waiting(r.task.task_id))
    r.more(more, {"notified": bool(msg)})
    check = r.app.checks.get(r.payload["check_id"])
    known = check and check.get("conv_id") and r.app.sessions.get(check["conv_id"])  # steht schon in dem Gespräch, in dem die Prüfung angelegt wurde
    r.tell(msg, "Prüfung", files=files, remember=not known)


@handles("skill_run")
def _skill(r: Run) -> None:
    from .flow import report, run_skill, told
    from .skills import SkillError
    app, p = r.app, r.payload
    conv = app.sessions.get(p["conv_id"]) if p.get("conv_id") else None
    try:
        res = run_skill(app, r.task.scope, p["name"], p.get("input", ""), p.get("documents"), conv=conv, heartbeat=r.beat, state=p.setdefault("run", {}), save=r.save, sk=p.get("sk"))
    except SkillError as exc:
        r.done({"error": str(exc)})
        return r.tell(f"{'Bewerbung' if p.get('sk') else 'Ablauf ' + p['name']} nicht gestartet: {exc}")
    text = report(res) if not p.get("sk") else told(res)
    r.done({**{k: res[k] for k in ("skill", "error", "document_id")}, "steps": len(res["outputs"])})
    if conv:  # damit „mach den zweiten Absatz kürzer“ danach weiß, worum es geht
        app.sessions.add(conv.conv_id, "assistant", text, {"actions": res["actions"], "announce": False, "skill": res["skill"]})
    r.tell(text, f"{res['title']} fertig", files=res["files"], remember=conv is None)


@handles("person_order")
def _person_order(r: Run) -> None:
    """Der Owner hat es für jemanden bestellt, der STAN selbst nutzt: läuft in dessen Gespräch, das Ergebnis geht nur dorthin."""
    app, p = r.app, r.app.people.get(r.task.scope)
    if not p or not p["aktiv"] or not p["phones"]:
        return r.done({"error": "Person nicht mehr erreichbar"})
    with app.channels.turn(f"whatsapp:{p['phones'][0]}"):
        conv = app.sessions.get_or_create("whatsapp", p["phones"][0], p["pid"], "shared")
        reply = app.agent.handle(conv, r.payload["text"], patient=True, note=f"Diesen Auftrag hat {app.cfg.owner_name} für {p['name']} erteilt. Deine Antwort geht an {p['name']}: Sag dazu, von wem der Auftrag kommt.")
    r.done({"ok": True})
    r.tell(reply.text, files=reply.files)
    app.channels.notify_owner(f"Der Auftrag für {p['name']} ist bearbeitet, die Antwort ging an {p['name']}.")


@handles("research")
def _research(r: Run) -> None:
    from .research import ResearchError, run_research, summary_line
    try:
        res = run_research(r.app, r.task.scope, r.payload["topic"])
    except ResearchError as exc:
        r.done({"error": str(exc)})
        return r.tell(f"Recherche „{r.payload['topic']}“ abgebrochen: {exc}")
    r.done({k: res[k] for k in ("document_id", "sources", "topic")})
    r.tell(summary_line(res), "Recherche fertig")


# ---------------- Von selbst ----------------
@handles("learn")
def _learn(r: Run) -> None:
    from .reflect import learn
    r.done({"gemerkt": [x["id"] for x in learn(r.app)]})


@handles("lessons")
def _lessons(r: Run) -> None:
    r.done({"gelernt": r.app.selfcheck.learn(r.payload)})


@handles("repair")
def _repair(r: Run) -> None:
    from . import repair
    if not r.heavy():
        return
    if got := repair.run(r.app, r.payload, r.beat):
        stand, text, daten = got
        r.tell(text, "Eigener Fehler behoben")

        def end():
            with r.app.db.tx():
                r.app.control.mark(r.payload["vorfall"], stand, daten)
                r.app.ledger.finish(r.lease, "done")
        r.end = end
    else:
        r.done()


@handles("ahead")
def _ahead(r: Run) -> None:
    from .ahead import think
    msg = think(r.app, heartbeat=r.beat)
    r.tell(msg, "Hinweis")
    r.done({"gemeldet": bool(msg)})


@handles("weekly_plan")
def _week(r: Run) -> None:
    from .weekly import build_week
    week = build_week(r.app)
    text = week + r.app.kairos.week_section()  # Kairos nur in der Nachricht, nicht im Gesprächsverlauf
    r.done({"chars": len(text)})
    r.tell(text, "Wochenplan", remember=week)


@handles("briefing")
def _briefing(r: Run) -> None:
    from .briefing import build_briefing
    res = r.app.executor.run("briefing.write", {}, role="system", task_id=r.task.task_id, lease=r.lease)
    r.done(res.data)
    if res.ok and res.data.get("changed") and r.app.cfg.whatsapp.enabled and r.app.cfg.whatsapp.daily_briefing:
        text = build_briefing(r.app)  # Kairos nur in der Nachricht, nicht in der gespeicherten Briefing-Datei
        r.tell(text + r.app.kairos.briefing_section(), remember=text)


@handles("reflection")
def _reflection(r: Run) -> None:
    from .reflection import write_reflection
    r.done({"report": write_reflection(r.app)})


@handles("backup")
def _backup(r: Run) -> None:
    from .own import backup
    res, msg = backup(r.app, r.payload, lambda: r.app.executor.run("backup.run", {}, role="system", task_id=r.task.task_id, lease=r.lease))
    r.done(res)
    r.tell(msg, "Backup fehlgeschlagen" if "error" in res else "Backup")
