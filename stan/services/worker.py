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
import time
from datetime import datetime

from ..llm.client import LLMBusy, LLMError
from ..ops.approvals import UNATTENDED
from ..ops.ledger import KINDS, ROUNDS, WITHOUT_MODEL, LeaseLost
from ..ops.work import WORK, Later, Work, duty
from ..util import BERLIN, clip, first_of, iso
from .control import quiet, shares
from .tasks import HANDLERS, Run

log = logging.getLogger("stan.worker")
IGNORE_SUFFIXES = (".part", ".tmp", ".crdownload", ".partial", ".swp", "~")


# Was der Owner selbst beauftragt hat, mit dem Namen, unter dem er es kennt
ORDERED = {"job": "Auftrag", "work_list": "Liste", "skill_run": "Ablauf", "research": "Recherche", "make_cards": "Lernkarten", "statement": "Kontoauszug"}


def milestones(p) -> int:
    """Wie weit eine Aufgabe ist: fertige Einträge einer Liste zählen viel, einzelne Schritte und Runden wenig. Wächst das, geht es voran."""
    if isinstance(p, list):
        return sum(map(milestones, p))
    if not isinstance(p, dict):
        return 0
    return (1000 * (p.get("state") in ("erledigt", "zurück")) + 10 * p.get("mal", 0) * isinstance(p.get("mal"), int) + 20 * bool(p.get("plan")) + 20 * bool(p.get("doc")) + 5 * (p["round"] if isinstance(p.get("round"), int) else 0)
            + sum(len(p[k]) for k in ("outputs", "log") if isinstance(p.get(k), list)) + sum(milestones(p[k]) for k in ("stand", "unterlauf", "run") if k in p))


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
        self.resume()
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

    def resume(self) -> None:
        """Was beim letzten Mal mittendrin war, geht sofort weiter."""
        with duty(self.app):
            for task in self.app.ledger.release_all():
                self.app.selfcheck.crashed(task)

    def stop(self) -> None:
        self.app.ledger.ended_well()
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
        self.each(("Heilung", lambda: app.keep and app.keep.tick(app)),
                  ("Meldungen", app.journal.follow),  # was gesagt werden soll, aber noch nicht hinausging
                  ("Zustellung", app.channels.flush))  # was vorhin nicht zugestellt werden konnte
        self.schedule()
        if app.stop.active():
            return
        self.each(("Erinnerungen", app.reminders.deliver), ("Ausfälle", self.watch), ("Selbstkontrolle", app.selfcheck.tick), ("Controlling", app.control.tick), ("Update", self.after_update), ("Selbstverwaltung", lambda: own.tick(app)),
                  ("Lernen", lambda: app.cfg.learning.enabled and app.courses.tick()), ("Eingangsordner", self.scan_inbox), ("Dienste", self.connectors))

    def each(self, *parts) -> None:
        """Ein Teil, der klemmt, hält die anderen nicht auf. Er kommt beim nächsten Durchlauf wieder dran, und der Vorfall ist festgehalten."""
        for name, fn in parts:
            try:
                fn()
            except LLMBusy:
                pass
            except Exception as exc:
                log.warning("%s: %s", name, exc, exc_info=exc)

    def after_update(self) -> None:
        from .update import finish
        finish(self.app)

    def jobs(self) -> None:
        """Hintergrundaufgaben, eine nach der anderen (brauchen meist das Modell)."""
        app = self.app
        self.each(("Verwaiste Arbeit", lambda: app.ledger.orphans(self.owner)), ("Suchverzeichnis", app.outbox.process), ("Meldungen", app.journal.follow))
        if app.stop.active():
            return
        if not getattr(self, "_revived", False):
            self._revived = True
            self.each(("Nachholen", app.ledger.revive_busy), ("Suchverzeichnis", app.outbox.revive), ("Bestand", self.migrate))  # früher als „belegt“ blockierte Aufgaben nachholen
        self.each(("Aufträge", app.ledger.heal))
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
        scopes = ["owner", *(p["pid"] for p in self.app.people.all())]
        for name, fn in (("Bewerbungsablauf", lambda: upgrade(self.app)), ("beschädigte Abläufe", self.app.skills.heal), ("Bildbeschreibungen", lambda: [d for s in scopes for d in self.app.documents.adopt_descriptions(s)]), ("ungelesene Scans", self.app.documents.reparse_unread)):
            try:
                done = fn()
                if done:
                    log.info("%s aktualisiert: %s", name, done)
            except Exception as exc:
                log.warning("%s: %s", name, exc)

    def run_task(self, task, lease) -> None:
        """Ein Anlauf. Was dabei geschieht, hält ops/work.py fest, bis der Stand gespeichert ist."""
        app, run, token, stopped = self.app, Run(self.app, task, lease), WORK.set(Work(self.app, task.task_id)), None
        began = time.monotonic()
        try:
            if app.stop.active():
                app.ledger.finish(lease, "ready", error="STOP aktiv", uncounted=True)
            elif work := HANDLERS.get(task.kind):
                work(run)
                run.close()
            else:
                app.ledger.finish(lease, "blocked", error=f"unbekannte Task-Art {task.kind}")
        except (Exception, Later) as exc:
            stopped = exc
        finally:
            WORK.reset(token)
        if stopped:
            self._stopped(task, lease, stopped)
        app.journal.follow(task.task_id)
        took = time.monotonic() - began
        quiet(lambda: app.control.worked(task, took, shares(app.llm, began, took)))

    def _stopped(self, task, lease, exc: BaseException) -> None:
        app = self.app
        if isinstance(exc, LeaseLost):
            log.warning("Lease verloren für %s – Ergebnis verworfen", task.task_id)
        elif isinstance(exc, Later):
            log.info("%s wartet: %s", task.task_id, exc)
            app.ledger.put_off(lease, str(exc), exc.wait_s)
        elif isinstance(exc, LLMBusy):  # nur belegt: ohne Fehlversuch-Grenze später erneut, nie „blockiert“
            app.ledger.put_off(lease, "wartet, bis das Modell frei ist", 180)
        elif isinstance(exc, LLMError):
            if app.stop.active() or not app.llm.health().get("ok"):  # angehalten oder Modell weg: nicht die Schuld der Aufgabe
                app.ledger.put_off(lease, str(exc), 60)
            else:
                self.failed(task, lease, str(exc), 120)
        else:
            log.error("Task %s fehlgeschlagen", task.task_id, exc_info=exc)
            self.failed(task, lease, f"{type(exc).__name__}: {exc}", 60)

    def failed(self, task, lease, error: str, wait_s: int) -> None:
        """Noch einmal versuchen oder hängen lassen. Was der Owner selbst beauftragt hat, verschwindet dabei nie wortlos."""
        app = self.app
        with app.db.tx() as c:
            Work.forget(c, task.task_id)
        if task.max_attempts > 1 and self._moved_on(task, lease):  # seit dem letzten Fehler ging es voran: Das ist ein neuer Fehler, nicht derselbe noch einmal
            return app.ledger.finish(lease, "retry_wait", error=error, retry_after_s=wait_s, progress=True)
        final = task.attempts >= task.max_attempts
        if final and app.selfcheck.rescue(task, lease, error):
            return
        with duty(app):  # liegen lassen und es sagen gehört zusammen
            app.ledger.finish(lease, "blocked" if final else "retry_wait", error=error, retry_after_s=wait_s * task.attempts)
            if final:
                self._over(task, lease, error)

    def _over(self, task, lease, error: str) -> None:
        if task.kind == "course":
            self.app.courses.gave_up(task.payload)
        if task.kind in ORDERED and task.scope == "owner":
            self._gave_up(task, error)
        elif task.scope != "owner":
            Run(self.app, task, lease).tell("Das hat leider nicht geklappt. Schick es mir bitte noch einmal, am besten den Text der Anzeige statt des Links." if task.kind == "skill_run" else "Das hat leider nicht geklappt. Versuch es bitte später noch einmal.")

    def _moved_on(self, task, lease) -> bool:
        """Kam die Aufgabe seit dem letzten Fehler weiter? Sonst legten ein paar kurze Ausfälle, über Stunden verteilt, einen langen Auftrag still."""
        now = self.app.ledger.get(task.task_id)
        far = milestones(now.payload) if now else 0
        if far <= (now.payload.get("fehler_bei", 0) if now else 0):
            return False
        now.payload["fehler_bei"] = task.payload["fehler_bei"] = far
        self.app.ledger.save_payload(lease, now.payload)
        return True

    def _gave_up(self, task, error: str) -> None:
        app, p, tried = self.app, task.payload, task.payload.get("rettung")
        what = first_of(p, "title", "goal", "topic", "name", "document_id")
        key = f"hängt:{task.task_id}"
        if not tried and app.db.one("SELECT 1 FROM meta WHERE key=?", (key,)):  # schon gesagt: Weitere Versuche laufen still, bis es klappt
            return
        again = (f"Ich habe es {tried}-mal auf anderem Weg versucht und komme allein nicht weiter. Im Anhang ist ein Fehlerbericht ohne private Inhalte, den du Claude schicken kannst." if tried
                 else "Ich versuche es in einer Stunde von selbst noch einmal, der Stand ist gespeichert." if task.max_attempts > 1 else "Sag Bescheid, wenn ich es noch einmal versuchen soll.")
        notes = "\n\nBis dahin:\n" + clip("\n".join(p["notes"]), 2500) if p.get("notes") else ""
        files = [app.selfcheck.report(f"Auftrag gescheitert: {error}", app.ledger.get(task.task_id))] if tried else None
        with duty(app):
            app.db.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, iso()))
            app.channels.notify_owner(f"{ORDERED[task.kind]} „{clip(' '.join(what.split()), 90)}“ hängt: {clip(error, 200)}. {again}{notes}", files=files)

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
                with duty(app):
                    app.db.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (f"ausfall:{key}", since + ("|gemeldet" if tell else "")))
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
                    app.selfcheck.connector(key, exc, minutes)
        lc = app.cfg.learning
        now = datetime.now(BERLIN)
        if lc.enabled and lc.daily_reminder and now.hour >= lc.reminder_hour:
            key = f"learn_reminder:{now.date().isoformat()}"
            if not app.db.one("SELECT 1 FROM meta WHERE key=?", (key,)):
                with duty(app):
                    app.db.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, iso()))
                    if n := app.learning.stats("owner")["fällig_gesamt"]:
                        app.channels.notify_owner(f"{n} Lernkarten fällig. Ein „lernen“ genügt.", push="STAN: Lernkarten fällig", push_kind="reminders")

    # ---------------- Zeitplan ----------------
    def schedule(self) -> None:
        """Was heute ansteht. Jede Zeile für sich: Klemmt eine, stehen die anderen trotzdem an."""
        from .reflect import due
        app, now = self.app, datetime.now(BERLIN)
        day, wa, kc, bk = now.date().isoformat(), app.cfg.whatsapp, app.cfg.kairos, app.cfg.backup

        def plan(kind: str, priority: int, key: str):
            return lambda: app.ledger.add(kind, {}, priority=priority, dedupe_key=key)
        parts = [
            (now.hour >= wa.briefing_hour, "Briefing", plan("briefing", 6, f"briefing:{day}")),
            (wa.enabled and wa.weekly_plan and now.weekday() == 6 and now.hour >= wa.weekly_plan_hour, "Wochenplan", plan("weekly_plan", 6, f"weekly:{day}")),
            (kc.enabled and kc.reminders and now.hour >= kc.remind_hour, "Kairos-Erinnerungen", lambda: app.kairos.remind()),
            (True, "Lernen aus Gesprächen", lambda: (upto := due(app)) and app.ledger.add("learn", {}, priority=7, dedupe_key=f"learn:{upto}")),
            (app.cfg.agent.think_ahead and app.cfg.agent.think_ahead_hour <= now.hour < 21, "Mitdenken", plan("ahead", 7, f"ahead:{day}")),
            (now.hour >= 10, "Fristen", lambda: self.deadlines(f"fristen:{day}")),
            (app.cfg.checks.enabled, "Prüfaufgaben", lambda: app.checks.enqueue_due()),
            (bk.enabled and bk.repo and now.hour >= bk.schedule_hour, "Datensicherung", plan("backup", 3, f"backup:{day}")),
            (now.day == 1 and now.hour >= 6, "Rückblick", plan("reflection", 8, f"reflection:{now:%Y-%m}"))]
        self.each(*((name, fn) for on, name, fn in parts if on))

    def deadlines(self, key: str) -> None:
        app = self.app
        if app.db.one("SELECT 1 FROM meta WHERE key=?", (key,)):
            return
        self.each(("Bewerbungen", app.applications.remind), ("Verträge", app.contracts.remind))
        with app.db.tx() as c:  # erst danach: Endet der Prozess dazwischen, sieht er noch einmal nach
            c.execute("DELETE FROM meta WHERE key LIKE 'fristen:%'")
            c.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (key, iso()))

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
            with duty(app):
                app.db.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (done_key, iso()))
                if problem:
                    app.channels.notify_owner(f"„{p.name}“ aus dem Eingangsordner konnte ich nicht einlesen: {problem[:300]}", push_kind="reminders")
            self._inbox_state[key] = (*sig, 1)
        for k in list(self._inbox_state):
            if k not in seen_now:
                del self._inbox_state[k]

