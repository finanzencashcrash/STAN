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
from ..ops.ledger import KINDS, ROUNDS, WITHOUT_MODEL, LeaseLost
from ..util import BERLIN, clip, iso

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
        self._ahead: threading.Thread | None = None
        self._inbox_state: dict[str, tuple[int, float, int]] = {}
        self._last_round: str | None = None  # Aufgabe, die gerade eine Runde hatte: Danach sind erst die anderen dran
        self.owner = f"worker-{id(self):x}"

    def start(self) -> None:
        self.app.ledger.release_all()  # was beim letzten Mal mittendrin war, geht sofort weiter
        self._thread = threading.Thread(target=self._run, args=(self.jobs,), name="stan-worker", daemon=True)
        self._thread.start()
        # eigener Faden: Erinnerungen und Mailabruf warten nicht, bis ein minutenlanger Ablauf fertig ist
        self._timer = threading.Thread(target=self._run, args=(self.timers,), name="stan-timer", daemon=True)
        self._timer.start()
        # noch einer: Vorauslesen fängt gleich nach der Antwort an, auch wenn gerade ein Auftrag läuft
        self._ahead = threading.Thread(target=self._read_ahead, name="stan-vorauslesen", daemon=True)
        self._ahead.start()

    def _read_ahead(self) -> None:
        while not self._stop.is_set():
            self.app.ahead.wait(self.interval)
            self.app.ahead.clear()
            try:
                self.keep_warm()
            except Exception:
                log.exception("Vorauslesen fehlgeschlagen")

    def stop(self) -> None:
        self._stop.set()
        self.app.ahead.set()
        for t in (self._timer, self._thread, self._ahead):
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
        from . import own
        app = self.app
        app.channels.flush()  # was vorhin nicht zugestellt werden konnte
        self.schedule()
        if app.stop.active():
            return
        self.watch()
        for name, fn in (("Selbstkontrolle", app.selfcheck.tick), ("Update", self.after_update), ("Selbstverwaltung", lambda: own.tick(app))):
            try:
                fn()
            except Exception as exc:
                log.warning("%s: %s", name, exc)
        try:
            app.reminders.deliver()
        except Exception as exc:
            log.warning("Erinnerungen: %s", exc)
        if app.cfg.learning.enabled:
            try:
                app.courses.tick()
            except Exception as exc:
                log.warning("Lernfrage: %s", exc)
        self.scan_inbox()
        self.connectors()

    def after_update(self) -> None:
        from .update import finish
        finish(self.app)

    def jobs(self) -> None:
        """Hintergrundaufgaben, eine nach der anderen (brauchen meist das Modell)."""
        app = self.app
        app.outbox.process()
        if app.stop.active():
            return
        if not getattr(self, "_revived", False):
            self._revived = True
            app.ledger.revive_busy()  # früher als „belegt“ blockierte Aufgaben nachholen
            self.migrate()
        app.ledger.heal()
        if getattr(app, "warm_done", None) is False:
            return  # erst das Gespräch bereit machen, dann die eigenen Aufgaben
        self.save_slots()
        if app.resources.background_paused():
            return
        if getattr(app.__dict__.get("vision"), "busy", 0):
            return  # Bildanalyse läuft: CPU nicht zusätzlich mit Hintergrund-LLM-Jobs belasten
        # Ohne Modell nur, was ohne auskommt: Alles andere würde nur Fehlversuche sammeln
        kinds = KINDS if app.llm.health().get("ok") else WITHOUT_MODEL
        got = app.ledger.acquire(self.owner, kinds=kinds, lease_s=1800, after=self._last_round)
        self._last_round = got[0].task_id if got and got[0].kind in ROUNDS else None
        if got:
            token = UNATTENDED.set(True)  # Freigaben aus dem Hintergrund gelten länger
            try:
                self.run_task(*got)
            finally:
                UNATTENDED.reset(token)

    def migrate(self) -> None:
        """Einmal je Start: ältere Bestände auf den heutigen Stand bringen."""
        from .application import upgrade
        scopes = ["owner", *(p if p.startswith("person_") else f"person_{p}" for p in dict.fromkeys(self.app.cfg.whatsapp.shared_contacts.values()))]
        for name, fn in (("Bewerbungsablauf", lambda: upgrade(self.app)), ("Bildbeschreibungen", lambda: [d for s in scopes for d in self.app.documents.adopt_descriptions(s)]), ("ungelesene Scans", self.app.documents.reparse_unread)):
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
                app.ledger.finish(lease, "ready", error="STOP aktiv", uncounted=True)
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
                    name = (app.documents.manifest(task.scope, did) or {}).get("title") or did
                    app.channels.notify_owner(
                        f"{len(ids)} Lernkarten aus „{name}“ erstellt, verteilt über das ganze Dokument. „lernen {did}“ startet die Abfrage." if ids
                        else f"Aus „{name}“ ließ sich keine belegbare Lernkarte gewinnen. Das Dokument gibt nicht genug her.", push_kind="reminders")
            elif task.kind == "course":
                res = app.courses.work(task.payload, task.attempts)
                app.ledger.check_fence(lease)
                app.ledger.finish(lease, "done", result=res)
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
            elif task.kind == "application_mail":
                note = app.applications.from_mail(app.google.mail_get(task.payload["mail"]), sent=bool(task.payload.get("sent")))
                app.ledger.finish(lease, "done", result={"stand": note})
                if note:
                    app.channels.notify_owner(note, push="STAN: Bewerbungen", push_kind="mail")
            elif task.kind == "statement":
                p = task.payload

                def save() -> None:
                    app.ledger.heartbeat(lease, 1800)
                    app.ledger.save_payload(lease, p)
                res = app.contracts.read(p["document_id"], p.setdefault("stand", {}), save)
                p["stand"] = {}  # die Buchungen stehen jetzt in der Tabelle, nicht noch einmal in der Aufgabe
                save()
                app.ledger.finish(lease, "done", result={"buchungen": res["buchungen"]})
                name = (app.documents.manifest("owner", p["document_id"]) or {}).get("title") or p["document_id"]
                app.channels.notify_owner(app.contracts.told(name, res), push="STAN: Kontoauszug ausgewertet", push_kind="reminders")
            elif task.kind == "lessons":
                app.ledger.finish(lease, "done", result={"gelernt": app.selfcheck.learn(task.payload)})
            elif task.kind == "skill_run":
                self.run_skill(task, lease)
            elif task.kind in ("work_list", "job"):
                from . import job, worklist
                step = job.step if task.kind == "job" else worklist.step
                more = step(app, task, lease)
                # zwischen zwei Einträgen kommen auch andere Aufgaben an die Reihe
                app.ledger.finish(lease, "ready" if more else "done", uncounted=more, progress=more)
            elif task.kind == "check_run":
                from .checks import step
                more, msg, files = step(app, task.payload, lambda: app.ledger.heartbeat(lease, 1800), lambda: app.ledger.save_payload(lease, task.payload))
                app.ledger.finish(lease, "ready" if more else "done", result=None if more else {"notified": bool(msg)}, uncounted=more, progress=more)
                if msg:
                    app.channels.notify_owner(msg, push="STAN: Prüfung", push_kind="reminders", files=files,
                                              remember=not _known_conv(app, task.payload["check_id"]))
            elif task.kind == "weekly_plan":
                from .weekly import build_week
                week = build_week(app)
                text = week + app.kairos.week_section()
                app.ledger.finish(lease, "done", result={"chars": len(text)})
                app.channels.notify_owner(text, push="STAN: Wochenplan", push_kind="reminders", remember=week)
            elif task.kind == "backup":
                from .own import backup
                res, msg = backup(app, task.payload, lambda: app.executor.run("backup.run", {}, role="system", task_id=task.task_id, lease=lease))
                app.ledger.finish(lease, "done", result=res)
                if msg:
                    app.channels.notify_owner(msg, push="STAN: Backup fehlgeschlagen" if "error" in res else "STAN: Backup", push_kind="reminders")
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
            if app.stop.active() or not app.llm.health().get("ok"):  # angehalten oder Modell weg: nicht die Schuld der Aufgabe
                app.ledger.finish(lease, "retry_wait", error=str(exc), retry_after_s=60, uncounted=True)
            else:
                self.failed(task, lease, str(exc), 120)
        except Exception as exc:
            log.exception("Task %s fehlgeschlagen", task.task_id)
            self.failed(task, lease, f"{type(exc).__name__}: {exc}", 60)

    def failed(self, task, lease, error: str, wait_s: int) -> None:
        """Noch einmal versuchen oder hängen lassen. Was der Owner selbst beauftragt hat, verschwindet dabei nie wortlos."""
        app = self.app
        final = task.attempts >= task.max_attempts
        if final and app.selfcheck.rescue(task, lease, error):
            return
        app.ledger.finish(lease, "blocked" if final else "retry_wait", error=error, retry_after_s=wait_s * task.attempts)
        if final and task.kind == "course":
            app.courses.gave_up(task.payload)
        names = {"job": "Auftrag", "work_list": "Liste", "skill_run": "Ablauf", "research": "Recherche", "make_cards": "Lernkarten", "statement": "Kontoauszug"}
        if final and task.kind in names and task.scope == "owner":
            p = task.payload
            what = p.get("title") or p.get("goal") or p.get("topic") or p.get("name") or p.get("document_id") or ""
            notes = "\n\nBis dahin:\n" + clip("\n".join(p["notes"]), 2500) if p.get("notes") else ""
            again = "Ich versuche es in ein paar Stunden von selbst noch einmal." if task.max_attempts > 1 else "Sag Bescheid, wenn ich es noch einmal versuchen soll."
            tried = p.get("rettung")
            if tried:
                again = f"Ich habe es {tried}-mal auf anderem Weg versucht und komme allein nicht weiter. Im Anhang ist ein Fehlerbericht ohne private Inhalte, den du Claude schicken kannst."
            app.channels.notify_owner(f"{names[task.kind]} „{clip(' '.join(what.split()), 90)}“ hängt: {clip(error, 200)}. {again}{notes}",
                                      files=[app.selfcheck.report(f"Auftrag gescheitert: {error}", app.ledger.get(task.task_id))] if tried else None)

    def run_skill(self, task, lease) -> None:
        """Skill-Lauf: Schritte nacheinander, Ergebnis an Owner und in den Chatverlauf. Der Stand liegt nach jedem Schritt in der Aufgabe,
        nach einem Neustart geht es dort weiter; ein angefangener Werkzeugschritt wird nicht wiederholt."""
        from .flow import report, run_skill
        from .skills import SkillError
        app = self.app
        p = task.payload
        conv = app.sessions.get(p["conv_id"]) if p.get("conv_id") else None
        try:
            res = run_skill(app, task.scope, p["name"], p.get("input", ""), p.get("documents"), conv=conv,
                            heartbeat=lambda: app.ledger.heartbeat(lease, 1800),
                            state=p.setdefault("run", {}), save=lambda: app.ledger.save_payload(lease, p))
        except SkillError as exc:
            app.ledger.finish(lease, "done", result={"error": str(exc)})
            if task.scope == "owner":
                app.channels.notify_owner(f"Ablauf {p['name']} nicht gestartet: {exc}")
            return
        text = report(res)
        app.ledger.check_fence(lease)
        app.ledger.finish(lease, "done", result={k: res[k] for k in ("skill", "error", "document_id")} |
                          {"steps": len(res["outputs"])})
        if conv:  # damit „mach den zweiten Absatz kürzer“ danach weiß, worum es geht
            app.sessions.add(conv.conv_id, "assistant", text, {"actions": res["actions"], "announce": False,
                                                                "skill": res["skill"]})
        if task.scope == "owner":
            app.channels.notify_owner(text, push=f"STAN: {res['title']} fertig", push_kind="reminders", files=res["files"],
                                      remember=conv is None)

    def keep_warm(self) -> None:
        from ..llm.warm import refresh
        llm = self.app.__dict__.get("llm")
        if getattr(self.app, "warm_done", False) and hasattr(llm, "slot_action") and not self.app.stop.active() and llm.health().get("ok"):
            try:
                refresh(self.app)
            except LLMError as exc:
                log.debug("Vorauslesen später: %s", exc)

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

    # ---------------- Ausfälle ----------------
    OUTAGE_MIN = 10
    HEAL_MIN = 4  # das Modell lädt bis zu zwei Minuten, so lange ist Schweigen normal
    UNITS = {"modell": "stan-llm", "whatsapp": "stan-whatsapp"}

    def _heal(self, key: str, minutes: float) -> None:
        """Was hängt, erst selbst neu starten. Nur im laufenden Dienst (nicht in Tests und Messungen) und höchstens alle halbe Stunde."""
        from . import heal
        from .mailwatch import due
        hangs = key == "modell" and getattr(self.app.llm, "stalled", 0) >= 2
        if getattr(self.app, "live", False) and key in self.UNITS and (hangs or minutes >= self.HEAL_MIN) and due(self.app, f"heal:{key}", 30) and heal.restart(self.UNITS[key]) and hangs:
            self.app.llm.stalled = 0

    def watch(self) -> None:
        """Merken, wenn etwas dauerhaft ausfällt, und es einmal sagen. Sonst fällt es erst auf, wenn wochenlang keine Mail mehr geprüft wurde."""
        from . import tune
        from .mailwatch import due
        app = self.app
        if not due(app, "watch", 1) or tune.running(app.cfg):  # beim Ausmessen ist das Modell mit Absicht aus
            return
        if getattr(app, "live", False):
            tune.tidy(app.cfg)
        down = {}
        if getattr(app.llm, "stalled", 0) >= 2 or not app.llm.health().get("ok"):
            down["modell"] = ("Das Sprachmodell antwortet nicht, auch ein Neustart hat nicht geholfen. Deine Nachrichten hebe ich auf. "
                              "Auf dem PC zeigt das hier den Grund: journalctl --user -u stan-llm -n 30")
        wa = app.channels.get("whatsapp")
        if wa and hasattr(wa, "connected") and not wa.connected():
            down["whatsapp"] = "WhatsApp ist nicht verbunden. Was ich dir schicken wollte, reiche ich nach. Bleibt es dabei, in der Web-Oberfläche neu koppeln."
        if app.cfg.google.enabled and getattr(app.google, "expired", False):
            down["google"] = ("Die Google-Anmeldung ist abgelaufen, ich sehe gerade weder Mails noch Kalender. Bitte auf dem PC einmal ausführen: ~/.local/share/stan/venv/bin/stan "
                              "google login\nPassiert das jede Woche, steht die App in der Google Cloud Console noch auf „Testen“; dort auf „In Produktion“ stellen.")
        now = datetime.now(BERLIN)
        for key in ("modell", "whatsapp", "google"):
            row = app.db.one("SELECT value FROM meta WHERE key=?", (f"ausfall:{key}",))
            if key not in down:
                if row:
                    with app.db.tx() as c:
                        c.execute("DELETE FROM meta WHERE key=?", (f"ausfall:{key}",))
                continue
            since, _, told = (row["value"] if row else now.isoformat()).partition("|")
            minutes = (now - datetime.fromisoformat(since)).total_seconds() / 60
            if not (key == "whatsapp" and wa.status() in ("qr", "logged_out")):  # abgemeldet: Da hilft nur neu koppeln
                self._heal(key, minutes)
            tell = not told and minutes >= (0 if key == "google" else self.OUTAGE_MIN)
            if not row or tell:
                with app.db.tx() as c:
                    c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (f"ausfall:{key}", since + ("|gemeldet" if tell else "")))
            if tell:
                log.warning("Ausfall: %s", down[key])
                app.channels.notify_owner(down[key], push={"modell": "STAN: Sprachmodell aus", "whatsapp": "STAN: WhatsApp getrennt", "google": "STAN: Google-Anmeldung abgelaufen"}[key])

    # ---------------- Connectoren (je eigener Takt, Fehler bleiben lokal) ----------------
    def connectors(self) -> None:
        from .mailwatch import calendar_reminders, due, poll
        app = self.app
        jobs = []
        if app.cfg.google.enabled and app.google.connected():
            jobs.append(("mail_poll", app.cfg.google.poll_minutes, lambda: poll(app)))
            jobs.append(("sent_poll", 60, app.applications.poll_sent))
            jobs.append(("cal_reminder", 5, lambda: calendar_reminders(app)))
        if app.cfg.online.news_feeds:
            jobs.append(("news_poll", app.cfg.online.news_poll_hours * 60, lambda: app.web.poll_news()))
        for key, minutes, fn in jobs:
            if due(app, key, minutes):
                try:
                    fn()
                    app.selfcheck.connector(key, None)
                except Exception as exc:
                    log.warning("%s fehlgeschlagen: %s", key, exc)
                    app.selfcheck.connector(key, exc)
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
        if now.hour >= 10 and not app.db.one("SELECT 1 FROM meta WHERE key=?", (key := f"fristen:{now.date().isoformat()}",)):
            with app.db.tx() as c:
                c.execute("DELETE FROM meta WHERE key LIKE 'fristen:%'")
                c.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (key, iso()))
            for name, fn in (("Bewerbungen", app.applications.remind), ("Verträge", app.contracts.remind)):
                try:
                    fn()
                except Exception as exc:
                    log.warning("%s: %s", name, exc)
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
                problem = "" if res.ok else res.message
            except Exception as exc:
                log.warning("Inbox %s fehlgeschlagen: %s", p.name, exc)
                problem = str(exc)
            if problem:
                app.channels.notify_owner(f"„{p.name}“ aus dem Eingangsordner konnte ich nicht einlesen: {problem[:300]}", push_kind="reminders")
            with app.db.tx() as c:
                c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (done_key, iso()))
            self._inbox_state[key] = (*sig, 1)
        for k in list(self._inbox_state):
            if k not in seen_now:
                del self._inbox_state[k]

