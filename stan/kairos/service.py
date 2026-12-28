"""STAN als Zugang zu Kairos: Abfragen, Eingang, Planvorschläge, Erinnerungen.

Nur für den Besitzer. Gespräche hierzu landen nicht im Chatverlauf und nicht im Gedächtnis. Kairos-Daten
sieht das Sprachmodell nur für die aktuelle Frage. In Kairos wird nichts direkt geändert: Alles von STAN
landet als Vorschlag im Kairos-Eingang (beim nächsten Abgleich).
"""

from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime

from ..ops.work import duty, first_time
from ..util import BERLIN, sha256_bytes
from . import digest as D
from .store import KairosStore

log = logging.getLogger("stan.kairos")

CMD = re.compile(r"^[/!](kairos|eingang)\b\s*(.*)$", re.I | re.S)

@dataclass
class KReply:
    text: str
    files: list = field(default_factory=list)


class KairosService:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.kairos
        self.store = KairosStore(app.layout.root / "kairos" / "kairos.sqlite")

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.enabled)

    def _snap(self):
        s = self.store.snapshot()
        if not s:
            return None
        return s

    def _need_snap(self) -> tuple[dict, datetime] | KReply:
        s = self._snap()
        if not s:
            return KReply("Von Kairos ist noch kein Stand da. Öffne Kairos auf dem Laptop (Tailscale an), "
                          "dann gleicht es innerhalb von 5 Minuten ab.")
        return s

    def _with_stand(self, text: str, received: datetime) -> str:
        return f"{text}\n\n{D.stand(received)}"

    # ---------------- Einstieg ----------------
    def handle(self, conv, text: str) -> KReply | None:
        if not self.enabled or conv.role != "owner":
            return None
        text = (text or "").strip()
        m = CMD.match(text)
        if m:
            return self.command(conv, m.group(1).lower(), m.group(2).strip())
        return None  # freie Sätze beantwortet das Modell mit kairos_read, kairos_capture und kairos_plan

    def command(self, conv, cmd: str, arg: str) -> KReply:
        if cmd == "eingang":
            return self.capture(arg) if arg else KReply("Nutzung: /eingang Rückruf Meier morgen 14 Uhr")
        a = arg.lower()
        if a in ("", "heute"):
            s = self._need_snap()
            if isinstance(s, KReply):
                return s
            snap, rec = s
            return KReply(self._with_stand("\n\n".join([D.overview(snap), D.day_plan(D.plan_for_today(snap) or snap.get("dayPlan") or {}), D.tasks(snap, "warten")]), rec))
        if a == "status":
            age = self.store.age_hours()
            q = self.store.queued_count()
            return KReply(("Noch kein Stand von Kairos." if age is None else f"Letzter Stand vor {age:.1f} Stunden.")
                          + f" {q} Eintrag/Einträge warten auf den nächsten Abgleich.")
        intent = {"morgen": "morgen", "plan": "plan", "aufgaben": "aufgaben", "warten": "warten", "fristen": "fristen",
                  "woche": "woche", "fokus": "fokus", "überfällig": "ueberfaellig", "ueberfaellig": "ueberfaellig"}.get(a)
        if intent:
            return self.answer(intent)
        return KReply("Befehle: /kairos (heute), /kairos morgen, /kairos aufgaben, /kairos warten, /kairos fristen, "
                      "/kairos woche, /kairos status, /eingang TEXT. Oder frag einfach.")

    def answer(self, intent: str) -> KReply:
        s = self._need_snap()
        if isinstance(s, KReply):
            return s
        snap, rec = s
        txt = {"plan": lambda: D.day_plan(D.plan_for_today(snap) or snap.get("dayPlan") or {}),
               "morgen": lambda: D.day_plan(snap.get("tomorrowPlan") or {}, "Morgen"),
               "aufgaben": lambda: D.tasks(snap, "offen"), "ueberfaellig": lambda: D.tasks(snap, "ueberfaellig"),
               "warten": lambda: D.tasks(snap, "warten"), "fokus": lambda: D.tasks(snap, "fokus"),
               "fristen": lambda: D.deadlines(snap),
               "woche": lambda: (snap.get("weekBriefing") or "Kein Wochenüberblick im Stand.").strip()}[intent]()
        return KReply(self._with_stand(txt, rec))

    def capture(self, text: str) -> KReply:
        text = text.strip()
        if not text:
            return KReply("Was soll in den Eingang?")
        self.store.enqueue("capture", {"text": text[:2000]})
        age = self.store.age_hours()
        when = "beim nächsten Abgleich" if age is not None and age < 0.25 else "sobald Kairos wieder läuft"
        return KReply(f"Notiert für Kairos: „{text[:200]}“. Landet im Eingang, {when}.")

    def plan(self, title: str, steps: list[dict]) -> int:
        """Vorhaben mit Schritten als Vorschlag in den Kairos-Eingang; angenommen wird dort."""
        self.store.enqueue("plan", {"title": title, "steps": [
            {"text": s["text"], "minutes": s["minuten"], "done": s.get("fertig", "")} for s in steps]})
        return len(steps)

    # ---------------- Briefing, Wochenplan, Erinnerungen ----------------
    def briefing_section(self) -> str:
        s = self._snap() if self.enabled else None
        if not s or (self.store.age_hours() or 99) > 48:
            return ""
        return D.briefing_section(*s)

    def week_section(self) -> str:
        s = self._snap() if self.enabled else None
        if not s or (self.store.age_hours() or 99) > 72:
            return ""
        return D.week_section(*s)

    def reminders(self) -> str | None:
        """Neue Erinnerungen von heute (je Eintrag nur einmal)."""
        text, keys = self._news()
        self.store.mark(keys)
        return text

    def remind(self) -> None:
        """Dasselbe als Meldung. Die Vermerke liegen in Kairos' eigener Datenbank, deshalb merkt sich STAN selbst, was er schon gesagt hat: Endet der Prozess dazwischen, kommt nichts doppelt."""
        text, keys = self._news()
        if text:
            with duty(self.app):
                if first_time(self.app, f"kairos:{sha256_bytes(' '.join(sorted(keys)).encode())[:24]}"):
                    self.app.channels.notify_owner(text, push="STAN: Kairos", push_kind="reminders", remember=False)
        self.store.mark(keys)

    def _news(self) -> tuple[str | None, list[str]]:
        """Nachfassen fällig, Kündigungsfristen, Geburtstage: der Text und die Kennungen der Einträge darin."""
        if not self.enabled or not self.cfg.reminders:
            return None, []
        s = self._snap()
        if not s:
            return None, []
        snap, rec = s
        today = datetime.now(BERLIN).date().isoformat()
        out, keys = [], []

        def fresh(key: str) -> bool:
            if self.store.marked(key) or key in keys:
                return False
            keys.append(key)
            return True
        for t in snap.get("tasks") or []:
            if t.get("kind") in ("waiting", "callback") and t.get("remindOn") and t["remindOn"] <= today:
                if fresh(f"{today}:nachfassen:{t.get('id')}"):
                    out.append(f"• Nachfassen: {t.get('title', '')}" + (f" (wartet auf {t['waitingOn']})" if t.get("waitingOn") else ""))
        for c in (snap.get("today") or {}).get("contracts") or []:
            dd = c.get("daysToDeadline")
            if dd in (30, 14, 7, 3, 1, 0) and fresh(f"{today}:vertrag:{c.get('id')}:{dd}"):
                out.append(f"• Kündigungsfrist {c.get('title', '')}: " + ("heute" if dd == 0 else f"in {dd} Tagen"))
        for p in (snap.get("today") or {}).get("people") or []:
            if p.get("inDays") in (0, 1) and fresh(f"{today}:person:{p.get('id')}:{p.get('kind')}"):
                out.append(f"• {'Geburtstag' if p.get('kind') == 'birthday' else 'Jubiläum'} {p.get('name', '')} "
                           f"{'heute' if p.get('inDays') == 0 else 'morgen'}")
        if not out:
            return None, []
        return "Kairos-Erinnerungen\n" + "\n".join(out) + f"\n{D.stand(rec)}", keys


def new_token() -> str:
    return secrets.token_urlsafe(32)
