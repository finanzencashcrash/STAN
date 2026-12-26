"""Was hinter jeder Art von Hintergrundaufgabe steckt. Der Worker (worker.py) holt eine Aufgabe aus dem Ledger und ruft hier ihren Eintrag auf.

Ein Eintrag bekommt einen Run und sagt mit done oder more, wie es ausging. Erst danach geht die Meldung an den Owner raus: Bricht STAN dazwischen ab, fehlt höchstens
die Nachricht, die Arbeit passiert aber nicht doppelt. Fehler fängt der Worker auf, sie zählen dort als Versuch.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..ops.ledger import Lease, Task

LEASE_S = 1800
HANDLERS: dict[str, object] = {}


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

    @property
    def payload(self) -> dict:
        return self.task.payload

    def beat(self) -> None:
        self.app.ledger.heartbeat(self.lease, LEASE_S)

    def save(self) -> None:
        self.app.ledger.save_payload(self.lease, self.payload)

    def done(self, result: dict | None = None) -> None:
        self.app.ledger.finish(self.lease, "done", result=result)

    def more(self, more: bool, result: dict | None = None) -> None:
        """Nächste Runde oder fertig. Zwischen zwei Runden kommen auch andere Aufgaben an die Reihe."""
        self.app.ledger.finish(self.lease, "ready" if more else "done", result=None if more else result, uncounted=more, progress=more)

    def tell(self, text: str | None, about: str = "", kind: str = "reminders", **how) -> None:
        """Den Owner benachrichtigen, wenn es etwas zu sagen gibt und die Aufgabe seine ist."""
        if text and self.task.scope == "owner":
            self.app.channels.notify_owner(text, push=f"STAN: {about}" if about else None, push_kind=kind, **how)

    def heavy(self) -> bool:
        """Große Aufgabe: nur, wenn der Rechner Luft hat, sonst in fünf Minuten noch einmal."""
        ok, why = self.app.resources.admit_heavy()
        if not ok:
            self.app.ledger.finish(self.lease, "retry_wait", error=why, retry_after_s=300)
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
    r.more(step(r.app, r.task, r.lease))


@handles("work_list")
def _work_list(r: Run) -> None:
    from .worklist import step
    r.more(step(r.app, r.task, r.lease))


@handles("check_run")
def _check(r: Run) -> None:
    from .checks import step
    more, msg, files = step(r.app, r.payload, r.beat, r.save)
    r.more(more, {"notified": bool(msg)})
    check = r.app.checks.get(r.payload["check_id"])
    known = check and check.get("conv_id") and r.app.sessions.get(check["conv_id"])  # steht schon in dem Gespräch, in dem die Prüfung angelegt wurde
    r.tell(msg, "Prüfung", files=files, remember=not known)


@handles("skill_run")
def _skill(r: Run) -> None:
    from .flow import report, run_skill
    from .skills import SkillError
    app, p = r.app, r.payload
    conv = app.sessions.get(p["conv_id"]) if p.get("conv_id") else None
    try:
        res = run_skill(app, r.task.scope, p["name"], p.get("input", ""), p.get("documents"), conv=conv, heartbeat=r.beat, state=p.setdefault("run", {}), save=r.save)
    except SkillError as exc:
        r.done({"error": str(exc)})
        return r.tell(f"Ablauf {p['name']} nicht gestartet: {exc}")
    text = report(res)
    r.done({**{k: res[k] for k in ("skill", "error", "document_id")}, "steps": len(res["outputs"])})
    if conv:  # damit „mach den zweiten Absatz kürzer“ danach weiß, worum es geht
        app.sessions.add(conv.conv_id, "assistant", text, {"actions": res["actions"], "announce": False, "skill": res["skill"]})
    r.tell(text, f"{res['title']} fertig", files=res["files"], remember=conv is None)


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
