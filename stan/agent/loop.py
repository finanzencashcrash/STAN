"""Eingang: Was mit einer Nachricht geschieht, bevor (und falls) das Modell sie bekommt. Dateien ablegen, Bilder ansehen, Freigaben entscheiden, Befehle (commands.py).
Alles Übrige geht an Turn (turn.py), einen Durchgang von der Nachricht zur Antwort. Worauf beides achtet:

- Hänger/Limits: harte Schritt-, Zeit- und Tokenbudgets; jede Grenze führt zu einer Antwort, nicht zum Abbruch.
- Loops: identischer Werkzeugaufruf wird erkannt und erzwingt die Antwort; ungültige Schritte in Folge beenden die Schleife.
- Kein Stichwort entscheidet: Das Modell sieht bei jeder Nachricht alle Werkzeuge und wählt selbst.
- Ankündigen statt Handeln, vorschnell aufgeben: Das Modell schätzt jede Antwort selbst ein („stand“). Sagt es „nicht
  gefunden“, „geht nicht“ oder „noch offen“, fragt die Schleife einmal nach und nennt, was noch nicht versucht wurde.
- Kaputte Tool-Calls: Schrittentscheidung per JSON-Schema (Grammatik) mit Enum der echten IDs.
- Langsames Kontextladen: gleichbleibender Präfix + Prompt-Cache;
  Belege/Tabellenschema werden vorab eingefügt, damit die meisten Fragen in 1–2 Modellaufrufen fertig sind.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from typing import Callable

from ..documents.parsers import sniff_kind
from ..ops.approvals import ALL_AT_ONCE, ApprovalError
from ..services import job
from ..util import clip, compact_ids, spared
from . import broker, commands, standing
from .router import Route, route
from .tools import TurnContext, tools_for
from .turn import Live, Reply, Turn

log = logging.getLogger("stan.agent")
SHORT_YES = re.compile(r"^\s*(ok|okay|ja|passt|freigeben|go|mach)\W*$", re.I)
# Antwort direkt auf die eben gezeigte Freigabe – Code nicht nötig, ein verhörter Code (Sprachnotiz) schadet nicht
CONFIRM_YES = re.compile(r"^\s*(?i:ja|jo|ok|okay|passt|freigeben|genau|bestätige\w*|mach( das)?|leg (ihn|es) an)\b[\s,.!]*"
                         r"((?i:bitte|gerne?|mach( das)?|leg (ihn|es) an)|(?=[A-Z0-9 ]*[0-9A-Z]{3})[A-Z0-9][A-Z0-9 ]{2,10})?[\s.!]*$")
CONFIRM_NO = re.compile(r"^\s*(nein|nee|ne|nö|doch nicht|abbrechen|ablehnen|lass es|stopp?)[\s.!]*$", re.I)
OK_CODE = re.compile(r"^\s*(ok|ja|freigeben|nein|ablehnen)\s+[A-Z2-9]{5}\s*$", re.I)
SHORT_NO = re.compile(r"^\s*(nein|ne|nö|ablehnen|lass es|stopp?)\W*$", re.I)


def approval_channel(conv) -> str | None:
    if conv.role != "owner" and not conv.by_owner:
        return None
    return {"whatsapp": "whatsapp_owner", "web": "web_session", "cli": "cli_local"}.get(conv.channel)


CARRY_ON = ("[Freigabe erteilt: {}. Das Ergebnis steht direkt darüber.] Mach mit dem Auftrag weiter, zu dem das gehört, bis er ganz erledigt ist. "
            "Ist er damit erledigt, sag nur kurz das Ergebnis.")


WORKS_ON = "Damit mache ich jetzt im Hintergrund weiter, das Ergebnis kommt von selbst."


@dataclass
class Taken:
    """Was aus den mitgeschickten Dateien geworden ist."""
    docs: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    seen: list[str] = field(default_factory=list)       # was auf Bildern zu sehen ist
    pictures: list[dict] = field(default_factory=list)  # einsortierte Bilder


class Agent:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.agent

    # ---------------- Eingang ----------------
    def handle(self, conv, text: str, attachments: list[tuple[str, bytes]] | None = None,
               on_token: Callable[[str], None] | None = None, quoted: str | None = None, note: str = "", spoken: bool = False,
               incoming: Callable[[], list[str]] | None = None, ids: list[int] | None = None, patient: bool = False) -> Reply:
        """incoming: was der Owner schreibt, während die Antwort entsteht. note: Hinweis des Programms zu dieser Nachricht (Neustart mittendrin)."""
        text = (text or "").strip()
        app, suffix = self.app, ""
        how = {"on_token": on_token, "quoted": quoted, "note": note, "spoken": spoken, "incoming": incoming, "ids": ids, "patient": patient}
        if conv.role == "owner":
            st = app.people.working_for(conv.conv_id)
            if st and st.get("vorbei"):
                suffix = f"\n\n(Die Arbeit für {app.people.name(st['pid'])} habe ich beendet, das hier galt wieder dir.)"
            elif st and not self._mine(text):
                return self._for_person(conv, st["pid"], text, attachments, how)
        plan = app.finance.handle if conv.role == "owner" or "lebensplan" in app.people.tools(conv.scope, conv.by_owner) else lambda *_: None
        if text and not attachments:
            if text.startswith(("/", "!")):
                hit = app.kairos.handle(conv, text)
                if hit is not None:
                    app.sessions.add(conv.conv_id, "user", text)
                    app.sessions.add(conv.conv_id, "assistant", hit.text[:1500], {"announce": False})
                hit = hit or plan(conv, text)
                if hit is not None:
                    return Reply(hit.text, files=hit.files)
            elif not quoted and not OK_CODE.match(text):
                # Offener Fragebogen: Ob die Nachricht die Antwort ist, entscheidet das Modell. Der Lebensplan bleibt
                # getrennt (nicht im Chatverlauf, nicht im Gedächtnis).
                hit = plan(conv, text)
                if hit is not None and hit.text is not None:
                    return Reply(hit.text, files=hit.files)
                suffix += hit.suffix if hit is not None else ""
        reply = self._handle(conv, text, attachments, on_token, quoted, Live(incoming or list, note, spoken, ids if ids is not None else [], patient))
        reply.text += suffix
        if conv.role == "owner" and not reply.approvals and not text.startswith(("/", "!")):
            from ..services.reflect import news
            reply.text += spared("Neues Gelerntes", lambda: news(app), "")
        if conv.role == "owner" and (st := app.people.working_for(conv.conv_id)) and st.get("auftrag"):  # eben begonnen: gleich anfangen
            app.people.work_for(conv.conv_id, st["pid"])
            first = self._for_person(conv, st["pid"], st["auftrag"], None, {**how, "quoted": None, "note": ""})
            reply = replace(first, text=f"{reply.text}\n\n{first.text}")
        return reply

    # ---------------- Der Owner arbeitet für eine andere Person ----------------
    @staticmethod
    def _mine(text: str) -> bool:
        """Freigaben mit Code und Befehle gelten immer STAN selbst, außer denen, die es je Bereich gibt."""
        return bool(OK_CODE.match(text)) or text.startswith(("/", "!")) and not re.match(r"^[/!](plan|finanzplan|lebensplan|docs|dokumente|neu|reset|alias|lernen|karten)\b", text, re.I)

    def _for_person(self, conv, pid: str, text: str, attachments, how: dict) -> Reply:
        """Dasselbe Gespräch, aber im Bereich der Person: eigener Verlauf, eigene Dokumente, eigene Werkzeuge. Vom Owner kommt dort nichts hinein."""
        app = self.app
        there = app.sessions.get_or_create(conv.channel, f"{conv.peer}#{pid}", pid, "shared")
        app.people._meta(f"zurueck:{there.conv_id}", None)
        reply = self.handle(there, text, attachments, **how)
        back = app.people._read(f"zurueck:{there.conv_id}")
        if back is None:
            app.people.work_for(conv.conv_id, pid)  # die Stunde zählt ab jetzt
            return replace(reply, text=f"Für {app.people.name(pid)}:\n{reply.text}")
        app.people.work_for(conv.conv_id, None)
        if not back or attachments:
            return reply
        mine = self.handle(conv, text, None, **how)
        return replace(mine, text=f"{reply.text}\n\n{mine.text}")

    def _handle(self, conv, text: str, attachments: list[tuple[str, bytes]] | None = None,
                on_token: Callable[[str], None] | None = None, quoted: str | None = None, live: Live | None = None) -> Reply:
        text, quoted, live = (text or "").strip(), clip((quoted or "").strip(), 2000) or None, live or Live()
        got = self._take(conv, attachments or [], text, live)
        if got.pictures:
            return self._sorted(conv, got)
        if hit := self._decided(conv, text, quoted, bool(attachments), on_token):
            return hit
        if not text:
            return self._only_files(conv, got) if attachments else Reply("Leere Nachricht.")
        out, waiting = self._quiz(conv, text) if not attachments else (None, "")
        if out:
            return out
        r = route(text)
        if r.command and not attachments:
            if r.command == "bericht" and conv.role == "owner":  # geht auch, wenn das Modell weg ist
                return Reply("Fehlerbericht ohne private Inhalte, zum Weiterleiten an Claude:", files=[self.app.selfcheck.report(r.command_args)])
            return Reply(commands.run(self.app, conv, r))
        reply = Turn(self, conv, r, got.docs, on_token, quoted=quoted, seen=got.seen, live=live).run()
        if got.notes:
            reply.text = "\n".join(got.notes) + "\n\n" + reply.text
        reply.text += waiting
        return reply

    # ---------------- Mitgeschickte Dateien ----------------
    def _take(self, conv, attachments: list[tuple[str, bytes]], text: str, live: Live) -> Taken:
        """Dateien aufnehmen. Ein Bild ohne Text wird einsortiert, mit Text angesehen."""
        got = Taken()
        for filename, data in attachments:
            note, doc_id = self._ingest(conv, filename, data)
            got.notes.append(note)
            if doc_id:
                got.docs.append(doc_id)
            if not doc_id or sniff_kind(data, filename) == "archive":  # das Modell muss davon wissen, sonst antwortet es, als wäre nichts gekommen
                live.note = f"{live.note}\nDatei aus dieser Nachricht: {note}".strip()
            if not text:
                if pic := self._sort_picture(conv, filename, data, doc_id):
                    got.pictures.append(pic)
            elif seen := self._look(conv, filename, data, text, doc_id):
                got.seen.append(seen)
        return got

    def _sorted(self, conv, got: Taken) -> Reply:
        from ..services import pictures
        where = ", ".join(f"{s['doc'] or 'ohne Ablage'}" + (f" liegt in {s['pfad']}" if s.get("pfad") else "") for s in got.pictures)
        return self._noted(conv, f"[Bild gesendet: {where}]", pictures.summary(got.pictures), got.docs)

    def _only_files(self, conv, got: Taken) -> Reply:
        return self._noted(conv, f"[Datei gesendet: {', '.join(got.docs) or 'fehlgeschlagen'}]", "\n".join(got.notes) + "\nWas soll ich damit machen?", got.docs)

    def _noted(self, conv, said: str, reply: str, docs: list[str]) -> Reply:
        """Ohne Modell beantwortet: trotzdem in den Verlauf, damit „fass das zusammen“ danach weiß, worum es geht."""
        ws = broker.resolve_working_set(self.app, conv, "", docs)
        self.app.sessions.set_working_set(conv.conv_id, ws)
        conv.working_set = ws
        self.app.sessions.add(conv.conv_id, "user", said)
        self.app.sessions.add(conv.conv_id, "assistant", reply)
        return Reply(reply)

    # ---------------- Antworten, die ohne Modell gehen ----------------
    def _decided(self, conv, text: str, quoted: str | None, files: bool, on_token) -> Reply | None:
        """Eine Entscheidung über eine Freigabe: auf die zitierte Nachricht, auf die letzte Frage oder mit Code."""
        if quoted and approval_channel(conv) and (m := re.search(r"\b(?:ok|nein) ([A-Z2-9]{5})\b", quoted)) and (SHORT_YES.match(text) or SHORT_NO.match(text)):
            return self._decide_and_go(conv, m[1], bool(SHORT_YES.match(text)), on_token)
        if not text or files:
            return None
        if hit := self._confirm_last(conv, text, on_token):
            return hit
        r = route(text)
        if r.command in ("ok", "nein") and approval_channel(conv):
            return self._decide_and_go(conv, r.command_args.strip().upper(), r.command == "ok", on_token)
        return None

    def _quiz(self, conv, text: str) -> tuple[Reply | None, str]:
        """Läuft eine Abfrage, ist die Nachricht meist die Antwort darauf. Sonst nur der Hinweis, dass die Karte noch wartet."""
        try:
            quiz = self.app.learning.waiting(conv)
        except Exception:
            log.exception("Lernen ist kaputt, das Gespräch geht ohne weiter")
            return None, ""
        if not quiz or text.startswith(("/", "!")) or OK_CODE.match(text):
            return None, ""
        if (out := self.app.learning.answer(conv, text)) is not None:
            self.app.sessions.add(conv.conv_id, "user", text)
            self.app.sessions.add(conv.conv_id, "assistant", out, {"quiz": True})
            return Reply(out), ""
        return None, "" if quiz.get("takt") else "\n\n(Die Abfrage wartet: Antworte auf die letzte Karte oder schreib „fertig“.)"

    def _confirm_last(self, conv, text: str, on_token=None) -> Reply | None:
        """„ja“/„nein“ direkt nach einer Freigabe-Frage entscheidet genau diese eine."""
        yes, no = CONFIRM_YES.match(text), CONFIRM_NO.match(text)
        if not (yes or no) or not approval_channel(conv):
            return None
        # Alles, was STAN seit der letzten Nachricht des Owners gezeigt hat: Eine Meldung dazwischen macht das „ja“ nicht wertlos
        since = []
        for h in reversed(self.app.sessions.history(conv.conv_id, limit=12)):
            if h["role"] != "assistant":
                break
            since.append(h["content"])
        if not since:
            return None
        pending = {a.short_code for a in self.app.approvals.pending()}
        per_message = [[c for c in dict.fromkeys(re.findall(r"\bok ([A-Z2-9]{5})\b", x)) if c in pending] for x in since]
        shown = next((codes for codes in per_message if codes), [])  # gemeint ist die jüngste Frage, nicht jede alte
        given = set(re.findall(r"\b[A-Z2-9]{5}\b", text))
        if not shown or (given & pending - set(shown)):
            return None
        if named := [c for c in shown if c in given]:
            shown = named
        elif len(shown) > 1 and ALL_AT_ONCE not in "\n".join(since):  # nur wenn dastand, dass „ja“ für alle gilt
            return None
        if len(shown) == 1:
            return self._decide_and_go(conv, shown[0], bool(yes), on_token)
        asked = [self.app.approvals.by_code(c) for c in shown]
        later = {a.approval_id: how for a in asked if a and (how := self.app.approvals.resumes(a.approval_id))}
        text = "\n\n".join(self._decide_all(conv, shown, bool(yes)))
        if not (yes and later):
            return Reply(text)
        if taken := job.go_on(self.app, list(later), text):
            text, later = f"{text}\n\n{WORKS_ON}", {i: how for i, how in later.items() if i not in taken}
            if not later:
                return Reply(text)
        reply = Turn(self, conv, Route(CARRY_ON.format(f"{len(shown)} Freigaben")), [], on_token, foreign=any("fremd" in x for x in later.values()), pc_free=any("+pc" in x for x in later.values())).run()
        reply.text = f"{text}\n\n{reply.text}"
        return reply

    def _decide_all(self, conv, codes: list[str], approve: bool) -> list[str]:
        """Mehrere auf einmal, der Reihe nach. Befehle und Dateien auf dem PC bauen meist aufeinander auf: Geht einer schief, bleiben die übrigen davon liegen."""
        out, stopped = [], False
        for c in codes:
            a = self.app.approvals.by_code(c)
            on_pc = bool(a) and str(a.payload.get("operation", "")).startswith("pc.")
            if approve and stopped and on_pc:
                self.app.approvals.withdraw([a.approval_id], "davor ging etwas schief")
                out.append(f"Nicht ausgeführt, weil davor etwas schiefging: {a.summary}")
                continue
            said = self._decide(conv, c, approve)
            out.append(said)
            stopped = stopped or on_pc and (not said.startswith("Erledigt") or bool(re.search(r"^Exit (?!0$)\S+$", said, re.M)))
        return out

    def _look(self, conv, filename: str, data: bytes, question: str, doc_id: str | None) -> str | None:
        """Bild mit lokalem Vision-Modell beschreiben; Beschreibung optional als durchsuchbares Dokument ablegen."""
        from ..connectors.vision import image_mime
        app = self.app
        mime = image_mime(filename)
        if not mime or not app.vision.enabled:
            return None
        try:
            desc = app.vision.describe(data, mime, question)
        except Exception as exc:
            return f"Bild nicht auswertbar: {exc}"
        self._keep_description(conv, doc_id, desc, question)
        hint = ""
        if doc_id and self._files_pictures(conv):
            from ..services import pictures
            hint = f"\n(Liegt noch in keinem Ordner auf dem PC. Einsortieren: pc_write mit aus={doc_id}. Vorhandene Ordner: {', '.join(pictures.known(app.pc.home)[:20]) or 'keine'})"
        return f"Bild {doc_id or filename}:\n{desc}{hint}"

    def _files_pictures(self, conv) -> bool:
        return conv.role == "owner" and self.app.cfg.pc.enabled and self.app.cfg.vision.sort

    def _sort_picture(self, conv, filename: str, data: bytes, doc_id: str | None) -> dict | None:
        """Bild ohne Auftrag: kurz ansehen und in den passenden Ordner legen."""
        from ..connectors.vision import image_mime
        from ..services import pictures
        app = self.app
        mime = image_mime(filename)
        if not mime or not app.vision.enabled:
            return None
        out = {"doc": doc_id, "kurz": "", "ordner": None, "pfad": None}
        files = bool(doc_id) and self._files_pictures(conv)
        day, exact = pictures.when(data)
        try:
            got = app.vision.sort(data, mime, f"{'Taken' if exact else 'Sent (date taken unknown)'}: {day:%d.%m.%Y %H:%M}", pictures.known(app.pc.home) if files else [])
        except Exception as exc:
            return out | {"kurz": f"Bild {doc_id or filename} nicht auswertbar: {exc}"}
        out["kurz"] = got["kurz"] or "Bild ohne erkennbaren Inhalt"
        self._keep_description(conv, doc_id, f"{got['titel']}\n{got['beschreibung']}".strip())
        if files and got["ordner"]:
            try:
                if done := pictures.file(app, conv.scope, doc_id, filename, data, got["ordner"], got["titel"]):
                    out["pfad"], out["ordner"] = str(done[0]), done[1]
            except Exception as exc:
                log.warning("Bild nicht einsortiert: %s", exc)
            if not out["pfad"]:
                out["kurz"] += " (Einsortieren hat nicht geklappt, das Bild ist aber in STAN gespeichert.)"
        return out

    def _keep_description(self, conv, doc_id: str | None, desc: str, question: str = "") -> None:
        app = self.app
        if app.cfg.vision.save_description and doc_id:
            try:
                app.documents.describe(conv.scope, doc_id, desc, question)
            except Exception as exc:
                log.info("Bildbeschreibung nicht abgelegt: %s", exc)

    def _ingest(self, conv, filename: str, data: bytes) -> tuple[str, str | None]:
        app = self.app
        try:
            qref = app.documents.receive(conv.scope, filename, data, {"channel": conv.channel, "peer": conv.peer})
        except Exception as exc:
            return f"{filename}: abgelehnt – {exc}", None
        role = "shared" if conv.role == "shared" else "runtime"
        res = app.executor.run("document.ingest", {"quarantine_ref": qref}, scope=conv.scope, role=role)
        if not res.ok:
            if conv.role == "owner" and app.cfg.pc.enabled:  # ZIP, Video, Programmdatei …: nicht wegwerfen, mit Befehlen lässt sich damit arbeiten
                try:
                    return f"{filename} kann ich nicht direkt lesen ({res.message}). Die Datei liegt auf dem PC unter {app.pc.keep(filename, data)}", None
                except OSError as exc:
                    log.warning("Datei nicht abgelegt: %s", exc)
            return f"{filename}: nicht übernommen – {res.message}", None
        d = res.data
        parts = [f"{filename} abgelegt als [{d['document_id']}] {d['title']}"]
        if d["duplicate"]:
            parts.append("(bereits vorhanden)")
        if conv.role == "owner" and app.cfg.pc.enabled and sniff_kind(data, filename) == "archive":
            try:  # der Text daraus ist gelesen; auspacken und alles andere geht auf dem PC
                parts.append(f"(Archiv, zum Auspacken unter {app.pc.keep(filename, data)})")
            except OSError as exc:
                log.warning("Archiv nicht abgelegt: %s", exc)
        if d["dataset_ids"]:
            parts.append("Tabellen: " + compact_ids(d["dataset_ids"]))
        if d.get("supersedes"):
            parts.append(f"ersetzt {d['supersedes']}")
        if d["warnings"]:
            parts.append("Hinweis: " + "; ".join(d["warnings"][:2]))
        return " ".join(parts), d["document_id"]

    # ---------------- Befehle (deterministisch, ohne LLM) ----------------
    def _decide_and_go(self, conv, code: str, approve: bool, on_token=None) -> Reply:
        """Entscheiden und, wenn daran noch Arbeit hängt, gleich weitermachen statt auf die nächste Nachricht zu warten."""
        appr = self.app.approvals.by_code(code)
        text = self._decide(conv, code, approve)
        how = self.app.approvals.resumes(appr.approval_id) if appr and approve and approval_channel(conv) else None
        if not how:
            return Reply(text)
        if job.go_on(self.app, [appr.approval_id], text):
            return Reply(f"{text}\n\n{WORKS_ON}")
        reply = Turn(self, conv, Route(CARRY_ON.format(appr.summary)), [], on_token, foreign="fremd" in how, pc_free="+pc" in how).run()
        shell = appr.payload.get("operation") == "pc.shell"
        reply.text = reply.text if shell and text.startswith("Erledigt") else f"{text}\n\n{reply.text}"
        return reply

    def carry_on(self, conv, summary: str, foreign: bool = True, pc_free: bool = False) -> Reply:
        """Nach einer Freigabe außerhalb des Gesprächs (Web-Oberfläche) dort weitermachen, wo die Arbeit darauf wartete."""
        with self.app.channels.turn(f"{conv.channel}:{conv.peer}"):
            return Turn(self, conv, Route(CARRY_ON.format(summary)), [], None, foreign=foreign, pc_free=pc_free).run()

    def _decide(self, conv, code: str, approve: bool) -> str:
        """Freigabe entscheiden und das Ergebnis im Verlauf vermerken: Sonst hält das Modell sie für noch offen."""
        text, action = self._decide_core(conv, code, approve)
        if action:
            self.app.sessions.add(conv.conv_id, "user", f"{'ok' if approve else 'nein'} {code}")
            self.app.sessions.add(conv.conv_id, "assistant", text, {"actions": [action], "announce": False})
        return text

    def _decide_core(self, conv, code: str, approve: bool) -> tuple[str, dict | None]:
        app = self.app
        channel = approval_channel(conv)
        if not channel:
            return "Freigaben sind nur über einen authentifizierten Owner-Kanal möglich.", None
        appr = app.approvals.by_code(code)
        if not appr:
            return f"Keine offene Freigabe mit Code {code}.", None
        try:
            appr = app.approvals.decide(appr.approval_id, approve=approve, actor_id=f"{conv.channel}:{conv.peer}",
                                        channel=channel)
        except ApprovalError as exc:
            return f"Freigabe nicht möglich: {exc}", None
        return self.settle(appr, approve)[:2]

    def settle(self, appr, approve: bool) -> tuple[str, dict, object]:
        """Eine getroffene Entscheidung umsetzen: Text für den Owner, Eintrag für den Verlauf, Ergebnis."""
        app, code = self.app, appr.short_code
        op = appr.payload.get("operation", "freigabe")
        if not approve:
            return f"Abgelehnt: {appr.summary}", {"op": op, "status": "abgelehnt", "code": code, "text": appr.summary[:120]}, None
        app.ledger.release_approved(appr.approval_id)
        p = appr.payload
        res = app.executor.run(p["operation"], p["args"], scope=p["scope"], role="runtime", approval_id=appr.approval_id)
        if res.ok:
            if op == "pc.shell":
                return f"Erledigt: {appr.payload['args']['befehl'][:300]}\nExit {res.data['exit']}\n{clip(res.data['ausgabe'], 6000, 'Ausgabe gekürzt')}", \
                    {"op": "pc_shell", "status": "erledigt", "code": code, "text": f"Exit {res.data['exit']}"}, res
            details = ", ".join(f"{k}: {clip(str(v), 2000, 'gekürzt')}" for k, v in (res.data or {}).items()
                                if isinstance(v, (str, int, float)) and k not in ("message_id", "thread_id", "sent", "gesendet"))
            return f"Erledigt: {appr.summary}" + (f"\n{details}" if details else ""), \
                {"op": op, "status": "erledigt", "code": code, "text": appr.summary[:120]}, res
        if res.status == "outcome_unknown":
            return f"Ergebnis unklar ({res.message}). Ich wiederhole das nicht automatisch – bitte prüfen.", \
                {"op": op, "status": "unklar", "code": code, "text": appr.summary[:120]}, res
        return f"Nicht ausgeführt: {res.message}", {"op": op, "status": "fehler", "code": code, "text": (res.message or "")[:120]}, res

    def static_prompt(self, conv) -> str:
        """Fester Anfang des Prompts, genau wie im Gespräch (zum Vorwärmen)."""
        app = self.app
        tools = tools_for(app, conv.role, conv)
        inline = self.inline(tools, app.cfg.llm.max_answer_tokens)
        static = self.static(conv, tools, TurnContext(app, None, conv.scope, "runtime", touched_docs=[]), inline)
        return broker.system_prompt(app, conv) + (f"\n\n{static}" if static and self.cfg.tools_in_system else "")

    def inline(self, tools, answer_tokens: int) -> bool:
        """Antwort direkt im Schritt (ein Modellaufruf weniger), außer bei langen Antworten („detail:“)."""
        return bool(tools) and self.cfg.inline_answer and answer_tokens <= 1200

    def static(self, conv, tools, ctx, inline: bool) -> str:
        """Werkzeuge und Schrittanweisung: vorne stehen sie im Prompt-Cache und werden nicht jedes Mal neu eingelesen."""
        if not tools:
            return ""
        step_text = broker.STEP_INSTRUCTION_INLINE.replace("{hint}", "") if inline else broker.STEP_INSTRUCTION
        parts = [broker.tools_block(tools, ctx), step_text.strip()]
        if conv.role == "shared":
            from .person_tools import spoken_to
            parts = [spoken_to(x) for x in parts]
        if conv.role == "owner":
            parts.append(broker.skills_line(self.app) if self.app.cfg.skills.enabled else "")
        return "\n\n".join(x for x in parts if x)

    def history_budget(self) -> int:
        """Gelesen wird der Verlauf nur einmal, länger kostet also kaum etwas und STAN weiß mehr vom Gespräch."""
        return max(self.cfg.history_tokens, self.app.cfg.llm.context_tokens // 5)

    def assemble(self, conv, system: str, last: str, ws: list[str], *, idle: bool = False) -> list[dict]:
        room = min(self.cfg.context_tokens, max(200, (self.app.cfg.llm.context_tokens - 9000) // 4))  # 9000: Werkzeuge und Platz für die Antwort
        history, done = broker.weave(self.app, conv, standing.sync(self.app, conv, ws, room, idle=idle))
        return [{"role": "system", "content": system}, *history, {"role": "user", "content": f"{done}\n{last}" if done else last}]

    def warm_messages(self, conv) -> list[dict]:
        """Alles, was vor der nächsten Nachricht schon feststeht. In der Pause ist auch Zeit, einen langen Verlauf zusammenzufassen."""
        if broker.compact_history(self.app, conv, self.history_budget() * 3 // 4):
            standing.rewrite(self.app, conv)
        return self.assemble(conv, self.static_prompt(conv), ".", broker.resolve_working_set(self.app, conv, "", []), idle=True)
