"""Hintergrunddienste in einem Thread (ein Scheduler pro Aufgabe, Blueprint §16):

- Outbox-Verarbeitung (Suchindex)
- Ledger-Tasks: compile_document (LLM, sequenziell, Ressourcen-Admission), reflection, briefing
- Inbox-Watcher: ROOT/documents/incoming – reagiert nur auf stabile Dateien (Größe/mtime unverändert)
- Zeitplan: tägliches Briefing, monatliche Reflection, stündlicher Deadline-Check
Interaktive Chats haben Vorrang: das LLM-Lock wird von Hintergrundjobs nur kurz angefragt.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime

from ..llm.client import LLMBusy, LLMError, LLMUnavailable
from ..ops.approvals import UNATTENDED
from ..ops.ledger import KINDS, LeaseLost
from ..util import BERLIN, iso

log = logging.getLogger("stan.worker")
IGNORE_SUFFIXES = (".part", ".tmp", ".crdownload", ".partial", ".swp", "~")


def _known_conv(app, check_id: int) -> bool:
    """Prüfergebnis steht schon in dem Gespräch, in dem die Prüfung angelegt wurde."""
    c = app.checks.get(check_id)
    return bool(c and c.get("conv_id") and app.sessions.get(c["conv_id"]))


class Worker:
    def __init__(self, app, interval_s: float = 5.0):
        self.app = app
        self.interval = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._timer: threading.Thread | None = None
        self._inbox_state: dict[str, tuple[int, float, int]] = {}
        self.owner = f"worker-{id(self):x}"

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, args=(self.jobs,), name="stan-worker", daemon=True)
        self._thread.start()
        # eigener Faden: Erinnerungen und Mailabruf warten nicht, bis ein minutenlanger Ablauf fertig ist
        self._timer = threading.Thread(target=self._run, args=(self.timers,), name="stan-timer", daemon=True)
        self._timer.start()

    def stop(self) -> None:
        self._stop.set()
        for t in (self._timer, self._thread):
            if t:
                t.join(timeout=30)

    def _run(self, work) -> None:
        while not self._stop.is_set():
            try:
                work()
            except Exception:
                log.exception("Worker-Tick fehlgeschlagen")
            self._stop.wait(self.interval)

    # ---------------- ein Durchlauf ----------------
    def tick(self) -> None:
        """Beides nacheinander (Tests, `stan worker`)."""
        self.timers()
        self.jobs()

    def timers(self) -> None:
        """Alles mit Uhrzeit: Zeitplan, Erinnerungen, Eingangsordner, Mail- und Kalenderabruf."""
        app = self.app
        self.schedule()
        if app.stop.active():
            return
        try:
            app.reminders.deliver()
        except Exception as exc:
            log.warning("Erinnerungen: %s", exc)
        self.scan_inbox()
        self.connectors()

    def jobs(self) -> None:
        """Hintergrundaufgaben, eine nach der anderen (brauchen meist das Modell)."""
        app = self.app
        app.outbox.process()
        if not getattr(self, "_revived", False):
            self._revived = True
            app.ledger.revive_busy()  # früher als „belegt“ blockierte Aufgaben nachholen
            self.migrate()
        app.ledger.heal()
        if getattr(app, "warm_done", None) is False:
            return  # erst das Gespräch bereit machen, dann die eigenen Aufgaben
        self.keep_warm()
        self.save_slots()
        if app.resources.background_paused():
            return
        if getattr(app.__dict__.get("vision"), "busy", 0):
            return  # Bildanalyse läuft: CPU nicht zusätzlich mit Hintergrund-LLM-Jobs belasten
        got = app.ledger.acquire(self.owner, kinds=KINDS, lease_s=1800)
        if got:
            token = UNATTENDED.set(True)  # Freigaben aus dem Hintergrund gelten länger
            try:
                self.run_task(*got)
            finally:
                UNATTENDED.reset(token)

    def migrate(self) -> None:
        """Einmal je Start: ältere Bestände auf den heutigen Stand bringen."""
        from .application import upgrade
        for name, fn in (("Bewerbungsablauf", lambda: upgrade(self.app)), ("ungelesene Scans", self.app.documents.reparse_unread)):
            try:
                done = fn()
                if done:
                    log.info("%s aktualisiert: %s", name, done)
            except Exception as exc:
                log.warning("%s: %s", name, exc)

    def run_task(self, task, lease) -> None:
        app = self.app
        try:
            if app.stop.active():
                app.ledger.finish(lease, "ready", error="STOP aktiv")
                return
            if task.kind == "compile_document":
                ok, why = app.resources.admit_heavy()
                if not ok:
                    app.ledger.finish(lease, "retry_wait", error=why, retry_after_s=300)
                    return
                from ..documents.compiler import compile_document
                kids = compile_document(app, task.scope, task.payload["document_id"])
                app.ledger.check_fence(lease)
                app.ledger.finish(lease, "done", result={"knowledge_ids": kids})
            elif task.kind == "mail_triage":
                from .mailwatch import triage
                res = triage(app, task.payload["mail"], task.task_id, lease)
                app.ledger.check_fence(lease)
                app.ledger.finish(lease, "done", result=res)
            elif task.kind == "make_cards":
                ok, why = app.resources.admit_heavy()
                if not ok:
                    app.ledger.finish(lease, "retry_wait", error=why, retry_after_s=300)
                    return
                ids = app.learning.generate(task.scope, task.payload["document_id"], task.payload.get("max_cards"))
                app.ledger.check_fence(lease)
                app.ledger.finish(lease, "done", result={"cards": ids})
                if task.scope == "owner":
                    did = task.payload["document_id"]
                    app.channels.notify_owner(
                        f"{len(ids)} Lernkarten aus {did} erstellt. „lernen {did}“ startet die Abfrage." if ids
                        else f"Aus {did} ließ sich keine belegbare Lernkarte gewinnen. Das Dokument gibt nicht genug her.", push_kind="reminders")
            elif task.kind == "research":
                from .research import ResearchError, run_research, summary_line
                try:
                    res = run_research(app, task.scope, task.payload["topic"])
                except ResearchError as exc:
                    app.ledger.finish(lease, "done", result={"error": str(exc)})
                    if task.scope == "owner":
                        app.channels.notify_owner(f"Recherche „{task.payload['topic']}“ abgebrochen: {exc}")
                    return
                app.ledger.check_fence(lease)
                app.ledger.finish(lease, "done", result={k: res[k] for k in ("document_id", "sources", "topic")})
                if task.scope == "owner":
                    app.channels.notify_owner(summary_line(res), push="STAN: Recherche fertig", push_kind="reminders")
            elif task.kind == "ahead":
                from .ahead import think
                msg = think(app, heartbeat=lambda: app.ledger.heartbeat(lease, 1800))
                if msg:
                    app.channels.notify_owner(msg, push="STAN: Hinweis", push_kind="reminders")
                app.ledger.finish(lease, "done", result={"gemeldet": bool(msg)})
            elif task.kind == "learn":
                from .reflect import learn
                app.ledger.finish(lease, "done", result={"gemerkt": [x["id"] for x in learn(app)]})
            elif task.kind == "skill_run":
                self.run_skill(task, lease)
            elif task.kind in ("work_list", "job"):
                from . import job, worklist
                step = job.step if task.kind == "job" else worklist.step
                more = step(app, task, lease)
                # zwischen zwei Einträgen kommen auch andere Aufgaben an die Reihe
                app.ledger.finish(lease, "ready" if more else "done", uncounted=more)
            elif task.kind == "check_run":
                from .checks import execute
                msg = execute(app, task.payload["check_id"], manual=bool(task.payload.get("manual")),
                              heartbeat=lambda: app.ledger.heartbeat(lease, 1800))
                app.ledger.finish(lease, "done", result={"notified": bool(msg)})
                if msg:
                    app.channels.notify_owner(msg, push="STAN: Prüfung", push_kind="reminders",
                                              remember=not _known_conv(app, task.payload["check_id"]))
            elif task.kind == "weekly_plan":
                from .weekly import build_week
                week = build_week(app)
                text = week + app.kairos.week_section()
                app.ledger.finish(lease, "done", result={"chars": len(text)})
                app.channels.notify_owner(text, push="STAN: Wochenplan", push_kind="reminders", remember=week)
            elif task.kind == "backup":
                res = app.executor.run("backup.run", {}, role="system", task_id=task.task_id, lease=lease)
                if res.ok:
                    app.ledger.finish(lease, "done", result={"archive": res.data.get("archive")})
                else:
                    app.ledger.finish(lease, "done", result={"error": res.message})
                    app.channels.notify_owner(f"Backup fehlgeschlagen: {res.message[:300]}",
                                              push="STAN: Backup fehlgeschlagen", push_kind="reminders")
            elif task.kind == "reflection":
                from .reflection import write_reflection
                app.ledger.finish(lease, "done", result={"report": write_reflection(app)})
            elif task.kind == "briefing":
                res = app.executor.run("briefing.write", {}, role="system", task_id=task.task_id, lease=lease)
                app.ledger.finish(lease, "done", result=res.data)
                if res.ok and res.data.get("changed") and app.cfg.whatsapp.enabled and app.cfg.whatsapp.daily_briefing:
                    from .briefing import build_briefing
                    # Kairos-Teil nur in der Nachricht, nicht in der gespeicherten Briefing-Datei
                    text = build_briefing(app)
                    app.channels.notify_owner(text + app.kairos.briefing_section(), remember=text)
            else:
                app.ledger.finish(lease, "blocked", error=f"unbekannte Task-Art {task.kind}")
        except LeaseLost:
            log.warning("Lease verloren für %s – Ergebnis verworfen", task.task_id)
        except LLMBusy:
            # nur belegt: ohne Fehlversuch-Grenze später erneut, nie „blockiert“
            app.ledger.finish(lease, "retry_wait", error="wartet, bis das Modell frei ist", retry_after_s=180, uncounted=True)
        except (LLMUnavailable, LLMError) as exc:
            status = "blocked" if task.attempts >= task.max_attempts else "retry_wait"
            app.ledger.finish(lease, status, error=str(exc), retry_after_s=120 * task.attempts)
        except Exception as exc:
            log.exception("Task %s fehlgeschlagen", task.task_id)
            status = "blocked" if task.attempts >= task.max_attempts else "retry_wait"
            app.ledger.finish(lease, status, error=f"{type(exc).__name__}: {exc}", retry_after_s=60 * task.attempts)

    def run_skill(self, task, lease) -> None:
        """Skill-Lauf: Schritte nacheinander, Lease-Heartbeat je Schritt, Ergebnis an Owner und in den Chatverlauf.
        Kein automatischer Neustart (max_attempts=1): sonst entstünden doppelte Mailentwürfe."""
        from .skills import SkillError, report, run_skill
        app = self.app
        p = task.payload
        conv = app.sessions.get(p["conv_id"]) if p.get("conv_id") else None
        try:
            res = run_skill(app, task.scope, p["name"], p.get("input", ""), p.get("documents"), conv=conv,
                            heartbeat=lambda: app.ledger.heartbeat(lease, 1800))
        except SkillError as exc:
            app.ledger.finish(lease, "done", result={"error": str(exc)})
            if task.scope == "owner":
                app.channels.notify_owner(f"Ablauf {p['name']} nicht gestartet: {exc}")
            return
        app.ledger.check_fence(lease)
        app.ledger.finish(lease, "done", result={k: res[k] for k in ("skill", "error", "document_id")} |
                          {"steps": len(res["outputs"])})
        text = report(res)
        if conv:  # damit „mach den zweiten Absatz kürzer“ danach weiß, worum es geht
            app.sessions.add(conv.conv_id, "assistant", text, {"actions": res["actions"], "announce": False,
                                                                "skill": res["skill"]})
        if task.scope == "owner":
            app.channels.notify_owner(text, push=f"STAN: {res['title']} fertig", push_kind="reminders", files=res["files"],
                                      remember=conv is None)

    def keep_warm(self) -> None:
        from ..llm.warm import refresh
        llm = self.app.__dict__.get("llm")
        if getattr(self.app, "warm_done", False) and hasattr(llm, "slot_action") and not llm.busy():
            try:
                refresh(self.app)
            except LLMError as exc:
                log.info("Vorab einlesen später: %s", exc)

    def save_slots(self) -> None:
        """Prompt-Cache regelmäßig sichern, aber nur, wenn das Modell gerade nichts zu tun hat."""
        from .mailwatch import due
        app = self.app
        llm = app.__dict__.get("llm")
        if not app.cfg.llm.persist_slots or not getattr(app, "warm_done", False) or not hasattr(llm, "slot_action") \
                or llm.busy():
            return
        if due(app, "slot_save", app.cfg.llm.slot_save_minutes):
            from ..llm.warm import save_all
            save_all(app, wait_s=1)

    # ---------------- Connectoren (je eigener Takt, Fehler bleiben lokal) ----------------
    def connectors(self) -> None:
        from .mailwatch import calendar_reminders, due, poll
        app = self.app
        jobs = []
        if app.cfg.google.enabled and app.google.connected():
            jobs.append(("mail_poll", app.cfg.google.poll_minutes, lambda: poll(app)))
            jobs.append(("cal_reminder", 5, lambda: calendar_reminders(app)))
        if app.cfg.online.news_feeds:
            jobs.append(("news_poll", app.cfg.online.news_poll_hours * 60, lambda: app.web.poll_news()))
        for key, minutes, fn in jobs:
            if due(app, key, minutes):
                try:
                    fn()
                except Exception as exc:
                    log.warning("%s fehlgeschlagen: %s", key, exc)
        lc = app.cfg.learning
        now = datetime.now(BERLIN)
        if lc.enabled and lc.daily_reminder and now.hour >= lc.reminder_hour:
            key = f"learn_reminder:{now.date().isoformat()}"
            if not app.db.one("SELECT 1 FROM meta WHERE key=?", (key,)):
                with app.db.tx() as c:
                    c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, iso()))
                n = app.learning.stats("owner")["fällig_gesamt"]
                if n:
                    app.channels.notify_owner(f"{n} Lernkarten fällig. Ein „lernen“ genügt.",
                                              push="STAN: Lernkarten fällig", push_kind="reminders")

    # ---------------- Zeitplan ----------------
    def schedule(self) -> None:
        app = self.app
        now = datetime.now(BERLIN)
        if now.hour >= app.cfg.whatsapp.briefing_hour:
            app.ledger.add("briefing", {}, priority=6, dedupe_key=f"briefing:{now.date().isoformat()}")
        wa = app.cfg.whatsapp
        if wa.enabled and wa.weekly_plan and now.weekday() == 6 and now.hour >= wa.weekly_plan_hour:
            app.ledger.add("weekly_plan", {}, priority=6, dedupe_key=f"weekly:{now.date().isoformat()}")
        kc = app.cfg.kairos
        if kc.enabled and kc.reminders and now.hour >= kc.remind_hour:
            try:
                msg = app.kairos.reminders()
                if msg:
                    app.channels.notify_owner(msg, push="STAN: Kairos", push_kind="reminders", remember=False)
            except Exception as exc:
                log.warning("Kairos-Erinnerungen: %s", exc)
        try:
            from .reflect import due
            upto = due(app)
            if upto:
                app.ledger.add("learn", {}, priority=7, dedupe_key=f"learn:{upto}")
        except Exception as exc:
            log.warning("Lernen aus Gesprächen: %s", exc)
        if app.cfg.agent.think_ahead and app.cfg.agent.think_ahead_hour <= now.hour < 21:
            app.ledger.add("ahead", {}, priority=7, max_attempts=1, dedupe_key=f"ahead:{now.date().isoformat()}")
        if app.cfg.checks.enabled:
            try:
                app.checks.enqueue_due()
            except Exception as exc:
                log.warning("Prüfaufgaben: %s", exc)
        bk = app.cfg.backup
        if bk.enabled and bk.repo and now.hour >= bk.schedule_hour:
            app.ledger.add("backup", {}, priority=3, dedupe_key=f"backup:{now.date().isoformat()}")
        if now.day == 1 and now.hour >= 6:
            app.ledger.add("reflection", {}, priority=8, dedupe_key=f"reflection:{now.strftime('%Y-%m')}")

    # ---------------- Inbox ----------------
    def scan_inbox(self) -> None:
        app = self.app
        inbox = app.layout.inbox
        if not inbox.exists():
            return
        seen_now = set()
        for p in inbox.iterdir():
            if not p.is_file() or p.is_symlink() or p.name.startswith(".") or p.name.endswith(IGNORE_SUFFIXES):
                continue
            st = p.stat()
            key = p.name
            seen_now.add(key)
            sig = (st.st_size, st.st_mtime)
            prev = self._inbox_state.get(key)
            if prev is None or prev[:2] != sig:
                self._inbox_state[key] = (*sig, 0)
                continue
            if prev[2] == 1:
                continue  # bereits verarbeitet
            done_key = f"inbox_done:{key}:{st.st_size}:{int(st.st_mtime)}"
            if app.db.one("SELECT 1 FROM meta WHERE key=?", (done_key,)):
                self._inbox_state[key] = (*sig, 1)
                continue
            try:
                data = p.read_bytes()
                qref = app.documents.receive("owner", p.name, data, {"channel": "inbox", "path": p.name})
                res = app.executor.run("document.ingest", {"quarantine_ref": qref}, role="system")
                log.info("Inbox %s -> %s %s", p.name, res.status, (res.data or {}).get("document_id"))
            except Exception as exc:
                log.warning("Inbox %s fehlgeschlagen: %s", p.name, exc)
            with app.db.tx() as c:
                c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (done_key, iso()))
            self._inbox_state[key] = (*sig, 1)
        for k in list(self._inbox_state):
            if k not in seen_now:
                del self._inbox_state[k]

