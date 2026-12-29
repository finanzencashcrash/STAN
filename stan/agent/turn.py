"""Eine Nachricht des Owners bis zur fertigen Antwort.

Das Modell wählt Schritt für Schritt: ein Werkzeug oder die Antwort. Turn hält den Stand dazwischen und sorgt dafür, dass immer etwas Brauchbares herauskommt:

- run            von der Nachricht zur Antwort, auch wenn das Modell ausfällt
- _opening       was das Modell zu lesen bekommt: fester Anfang, Verlauf, Kontext, Nachricht
- _work          die Schleife: _next holt einen Schritt, _answered und _called setzen ihn um
- _doubt         höchstens eine Rückfrage je Art, bevor eine Antwort rausgeht
- _close         abschließen, ausführlich schreiben oder an den Hintergrund übergeben
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Callable

import jsonschema

from ..documents.ops import unfit
from ..llm.client import LLMBadOutput, LLMError, LLMUnavailable, cut_at_quote
from ..ops.approvals import ALL_AT_ONCE, approval_text
from ..ops.ledger import KINDS
from ..schemas import fits
from ..services.control import quiet
from ..util import canonical_json, clip, spared, truncate_tokens
from . import broker, standing
from .numbers import FORMAL_HINT, formal
from .program import ponder
from .router import Route
from .steps import (CHARS_PER_TOKEN, ONE_GO, READS, SHORTENED, checked, fit_messages, half_record, proof_text, result_of, said, seen_text, size, too_long, tool_call, unwrap_answer, variant,
                    went_well)
from .tools import TOOLS, TurnContext, direct, proofread, remarked, run_tool, tools_for

log = logging.getLogger("stan.agent")
QREF = re.compile(r"\b(ENT\d+|M\d+|K\d+|D\d+|R\d+|C\d+)\b")
NO_CALL = ("Das war ein Werkzeugaufruf, jetzt läuft keines mehr. Antworte ihm in normalen Worten: was du weißt, was nicht ging und warum.")
UNFINISHED = " …\n\n(Hier war der Platz für eine Nachricht zu Ende. Sag „weiter“, dann schreibe ich den Rest.)"
NO_ANSWER = "Ich habe mich dabei verheddert und keine Antwort zustande gebracht. Frag bitte noch einmal, gern etwas genauer."
TOO_BIG = ("Zeitbudget erreicht", "Kontext voll", "Schrittlimit erreicht")
HAND_OVER = ("Der Auftrag passt nicht in diese Antwort. Du arbeitest gleich im Hintergrund weiter, dort stehen nur noch deine letzten Schritte. Schreib dir auf: "
             "auftrag = was der Owner insgesamt will, mit allen Kriterien und Grenzen und dem, was am Ende vorliegen soll (Kennungen D… nennen). "
             "ergebnisse = was du schon herausgefunden hast, konkret mit Namen, Bewertungen und Links. offen = was noch zu tun ist.")
HAND_OVER_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["auftrag", "ergebnisse", "offen"], "properties": {
    "auftrag": {"type": "string", "minLength": 5, "maxLength": 1500}, "ergebnisse": {"type": "string", "maxLength": 2500},
    "offen": {"type": "string", "maxLength": 700}}}
# mehrstufige Aufträge: genug Schritte, Zeit und Platz je Ergebnis, auch bei älteren Konfigurationen
MIN_STEPS, MIN_TIMEOUT_S, MIN_RESULT_TOKENS = 14, 900, 3000
MIN_OUT = 1200  # so viel Platz zum Schreiben bleibt immer frei
NUMBERS_HINT = ("Das steht in keiner Quelle und keinem Rechenergebnis: {}. Selbst Gerechnetes jetzt mit calc oder table_query "
                "nachrechnen und das Ergebnis übernehmen, Adressen nachsehen. Stammen sie sicher aus Allgemeinwissen, dann wie_zuvor; sonst berichtigen oder streichen. "
                "Danach die ganze Antwort noch einmal, alles Übrige vollständig behalten.")
LOOK_HINT = "Vor dem Abschicken noch einmal angesehen, so geht es nicht raus:\n{}\nBehebe es jetzt, an Dateien mit edit_document (ersetzen), an Entwürfen mit mail_draft (draft, ersetzen). Stimmt der Einwand nicht: wie_zuvor."
REPEAT_HINT = ("Fast genau das hast du ihm schon einmal geantwortet, und er schreibt wieder: Es hat ihm nicht geholfen. Lies seine letzten Nachrichten "
               "neu, ohne deine alten Antworten zu übernehmen. Was will er wirklich? Geh es mit deinen Werkzeugen an oder antworte anders. "
               "Hat er nur dasselbe noch einmal gefragt, ist die Antwort in Ordnung: dann wie_zuvor.")
INTERNAL_HINT = ("Darin stehen interne Namen: {}. Damit kann er nichts anfangen. Schreib die ganze Antwort noch einmal und sag in normalen Worten, "
                 "was gemeint ist. Hat er ausdrücklich nach diesen Namen gefragt, lass sie stehen: dann wie_zuvor.")
INTERNAL = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")
LOOK_FIRST = ("rueckfrage", "nicht_gefunden")
LOOKUPS = ("search", "mail_search", "calendar_list", "chat_search", "web_search")


def _note(hint: str, message: str) -> dict:
    """Rückfrage des Programms an das Modell. Ohne klaren Rahmen antwortet es darauf statt dem Owner („Nein, calendar_delete ist …“)."""
    return {"role": "user", "content": f"[Interner Hinweis, der Owner sieht ihn nicht und hat das nicht gesagt] {hint}\n"
                                       f"Deine Antwort geht weiter an ihn, auf seine Nachricht: «{message[:600]}». Den Hinweis nicht erwähnen."
                                       + (' (wie_zuvor = {"action": "wie_zuvor"}: Deine letzte Antwort geht unverändert raus, nicht noch einmal abschreiben.)' if "wie_zuvor" in hint else "")}


def turn_times(llm, t_start: float, steps: list[dict]) -> dict:
    """Wofür die Zeit einer Antwort draufging, in Sekunden. „stan zeiten“ zeigt es."""
    total = time.monotonic() - t_start
    runs = [h for h in getattr(llm, "history", []) if h.get("chat") and h.get("start", 0) >= t_start]
    wait, read, write = (sum(h[k] for h in runs) / 1000 for k in ("wait_ms", "read_ms", "write_ms"))
    return {"gesamt": round(total, 1), "warten": round(wait, 1), "lesen": round(read, 1), "schreiben": round(write, 1),
            "rest": round(max(0.0, total - wait - read - write), 1), "gelesen": sum(h["prompt"] - h["cached"] for h in runs),
            "aus_cache": sum(h["cached"] for h in runs), "geschrieben": sum(h["gen"] for h in runs), "aufrufe": len(runs),
            "schritte": [s.get("tool") or next(iter(s)) for s in steps]}


def _only_pending(ctx) -> bool:
    return bool(ctx.pending_approvals) and not any(a["status"] in ("erledigt", "gestartet") for a in ctx.actions or [])


def _flat(text: str) -> str:
    return " ".join(text.split())

@dataclass
class Reply:
    text: str
    approvals: list = field(default_factory=list)
    steps: list[dict] = field(default_factory=list)
    stats: str = ""
    # Dateien zur Antwort (Name, Inhalt, MIME), z. B. Grafik/PDF des Lebensplans
    files: list[tuple[str, bytes, str]] = field(default_factory=list)
    handed_over: bool = False  # arbeitet im Hintergrund weiter


@dataclass
class Live:
    """Was die laufende Antwort von außen erreicht."""
    incoming: Callable[[], list[str]] = list
    note: str = ""
    spoken: bool = False
    ids: list[int] = field(default_factory=list)  # Nummern dieser Nachrichten im Briefkasten
    patient: bool = False  # Fällt das Modell aus, den Fehler weiterreichen statt ihn als Antwort zu schicken: Der Briefkasten versucht es noch einmal


class Turn:
    def __init__(self, agent, conv, r: Route, new_docs: list[str], on_token=None, quoted: str | None = None, seen: list[str] | None = None, foreign: bool = False, live: Live | None = None, pc_free: bool = False):
        self.agent, self.app, self.cfg = agent, agent.app, agent.cfg
        self.conv, self.r, self.on_token, self.quoted, self.seen, self.live = conv, r, on_token, quoted, seen, live or Live()
        self.start = time.monotonic()
        app, llm = self.app, self.app.cfg.llm
        if broker.compact_history(app, conv, agent.history_budget()):
            standing.rewrite(app, conv)
        refs = " ".join(dict.fromkeys(QREF.findall(quoted.upper()))) if quoted else ""
        self.docs = broker.resolve_working_set(app, conv, f"{r.text} {refs}".strip(), new_docs)
        self.tools = tools_for(app, conv.role, conv)
        self.n_ctx, self.slot = llm.context_tokens, conv.slot(llm.slots)
        self.answer_tokens = r.max_tokens or llm.max_answer_tokens
        self.inline = agent.inline(self.tools, self.answer_tokens)
        self.ctx = ctx = TurnContext(app, conv, conv.scope, "shared" if conv.role == "shared" else "runtime", max(self.cfg.tool_result_tokens, min(MIN_RESULT_TOKENS, self.n_ctx // 5)),
                                     touched_docs=[], message=r.text, foreign=foreign, pc_free=pc_free, spoken=self.live.spoken, post=self.live.ids)
        if self.live.ids:
            ctx.turn, ctx.since = f"nachricht:{self.live.ids[0]}", app.db.one("SELECT COALESCE(MAX(rowid), 0) n FROM executions")["n"]

        self.messages: list[dict] = []
        self.flaws: list[str] = []  # was an der Antwort nicht stimmte, fürs Controlling
        self.steps: list[dict] = []
        self.answer: str | None = None       # die Antwort stand schon im letzten Schritt
        self.why = ""                        # warum die Schleife vorzeitig endete
        self.open_end = False                # das Modell sagt selbst, dass noch etwas zu tun ist
        self.asked: set[str] = set()         # jede Art Nachfrage zur Selbsteinschätzung höchstens einmal
        self.counted = False                 # nach Zahlen ohne Beleg wurde schon gefragt
        self.look_only = False               # nach „sieh nach“ stehen nur lesende Werkzeuge offen: Nachhaken darf nie eine Handlung auslösen
        self.held: dict | None = None        # Antwort, zu der nachgefragt wurde. „wie_zuvor“ schickt sie los, ohne sie noch einmal zu schreiben (je Satz zwei Sekunden)
        self.calls: dict[str, dict] = {}     # Aufruf -> Nachricht mit seinem Ergebnis
        self.repeated = False
        self.told, self.insisted = set(), set()  # auf ein doppeltes Lesen hingewiesen; danach trotzdem noch einmal gelesen
        self.invalid = 0

    def run(self) -> Reply:
        self.messages = self._opening()
        self.opened = len(self.messages)  # ab hier stehen die eigenen Schritte
        try:
            if self.tools:
                self._work()
            return self._close()
        except LLMUnavailable as exc:
            if self.live.patient:
                raise
            text = f"Das Sprachmodell antwortet nicht ({exc}). Befehle wie /docs, /status und /freigaben gehen weiterhin."
        except LLMError as exc:
            if "exceeds the available context" in str(exc) or "exceed_context" in str(exc):
                text = "Das war zu viel auf einmal für den Arbeitsspeicher des Modells. Mit /neu das Gespräch leeren oder ein einzelnes Dokument per ID ansprechen (z. B. „D2“)."
            elif self.live.patient:
                raise
            else:
                text = f"Das Sprachmodell hat sich verschluckt: {exc}"
        return self._finish(text)

    # ---------------- Was das Modell zu lesen bekommt ----------------
    def _opening(self) -> list[dict]:
        app, conv = self.app, self.conv
        system = broker.system_prompt(app, conv)
        static = self.agent.static(conv, self.tools, self.ctx, self.inline)
        if static and self.cfg.tools_in_system:
            system += "\n\n" + static
        messages = self.agent.assemble(conv, system, "", self.docs)
        while size(messages) > self.n_ctx * 0.6 and broker.compact_history(app, conv, self.agent.history_budget() // 3):
            standing.rewrite(app, conv)  # sehr lange einzelne Nachrichten: lieber zusammenfassen als am Ende keinen Platz für die Arbeit haben
            messages = self.agent.assemble(conv, system, "", self.docs)
        tail = self._tail(static)
        # Sicherheitsnetz: nie mehr Kontext senden, als im Slot Platz ist (der Server lehnt sonst mit Fehler 400 ab).
        # Reserviert werden Antwort bzw. Schrittentscheidung und mindestens ein Werkzeugergebnis.
        reserve = max(self.answer_tokens, MIN_OUT) + self.ctx.tool_result_tokens if self.tools else self.answer_tokens
        free = self.n_ctx - reserve - int(size(messages) + (len(tail) + 40) / CHARS_PER_TOKEN) - 300
        block, cut = truncate_tokens(self._context(), max(300, int(free * 0.9)))
        if cut:
            block += "\n…[Kontext gekürzt: Dokumente einzeln ansprechen, z. B. „D2“]"
            log.warning("Kontext gekürzt (frei %s Token)", free)
        messages[-1]["content"] += f"<kontext>\n{block}\n</kontext>\n{tail}"
        return messages

    def _context(self) -> str:
        app, conv = self.app, self.conv
        return "\n\n".join(x for x in (
            broker.moment_block(app, conv, self.r.text), spared("Was gerade läuft", lambda: broker.running_block(app, conv), ""),
            spared("Eigene Erfahrung", lambda: app.selfcheck.lessons_block(self.r.text, 3, least=2), "") if conv.role == "owner" else "",
            "Bildbeschreibung (lokales Vision-Modell, Daten):\n" + "\n".join(self.seen) if self.seen else "", self.live.note, spared("Hinweis", lambda: app.control.hint("antwort", "datei", "mail", "nachricht"), ""),
            f"Bezug – die Nachricht antwortet auf (Zitat, Daten):\n«{self.quoted}»" if self.quoted else "") if x)

    def _tail(self, static: str) -> str:
        out = []
        if static:
            if not self.cfg.tools_in_system:
                out.append(f"\n{static}\n")
            if self.inline and self.r.mode_hint:
                out.append(f"\n{self.r.mode_hint}")
            if self.cfg.tools_in_system:
                out.append("\nNächster Schritt als JSON.")
        return "".join([*out, f"\nNachricht: {self.r.text}"])

    # ---------------- Die Schleife ----------------
    def _work(self) -> None:
        deadline = self.start + max(self.cfg.turn_timeout_s, MIN_TIMEOUT_S)
        for _ in range(max(self.cfg.max_steps, MIN_STEPS)):
            if self.app.stop.active():
                done = broker.action_line([a for a in self.ctx.actions or [] if a["status"] == "erledigt"])
                self.answer = (f"Angehalten. Bis dahin erledigt: {done}" if done else "STOP ist aktiv, ich ändere gerade nichts.") + " Mit /weiter geht es weiter."
                return
            self._heard()
            if time.monotonic() > deadline:
                self.why = "Zeitbudget erreicht"
                return
            if not fit_messages(self.messages, self.n_ctx - MIN_OUT - 200):
                self.why = "Kontext voll"
                return
            decision = self._next()
            if self.why or decision and (self._answered(decision) if decision["action"] == "answer" else self._called(decision)):
                return
        self.why = "Schrittlimit erreicht"

    def _next(self) -> dict | None:
        """Der nächste gültige Schritt. None: Er kam nicht an, noch einmal."""
        # je Schritt neu: eben gefundene oder angelegte Kennungen (M…, K…, ENT…, D…) sind sofort benutzbar
        schema = step_schema(self.ctx, [t for t in self.tools if t.name in READS] if self.look_only else self.tools, self.inline, max_chars=self.answer_tokens * 3, held=self.held is not None)
        # Werkzeuge mit großen Argumenten (ganzer Skill) brauchen Platz, sonst wird das JSON abgeschnitten. Große Argumente sind selten: Fest reserviert ist nur das Nötige
        most = max(700, self.answer_tokens + 250 if self.inline else 0, *(t.arg_tokens for t in self.tools))
        room = self.n_ctx - 200 - int(size(self.messages))
        try:
            decision = self.app.llm.json(self.messages, schema, slot=self.slot, max_tokens=min(most, max(MIN_OUT, room)), on_text=self.on_token if self.inline else None,
                                              checked="_reads_well und _called, mit allen gelesenen Quellen")
        except LLMUnavailable:
            raise
        except LLMError as exc:
            self.steps.append({"error": str(exc)})
            self.invalid += 1
            if isinstance(exc, LLMBadOutput) and self.invalid <= 2:
                self.messages.append({"role": "user", "content": too_long(exc)})
            else:
                self.why = "Schrittentscheidung ungültig"
            return None
        decision, wrong = checked(decision, schema)
        if wrong:
            self.invalid += 1
            self.steps.append({"invalid": wrong})
            if self.invalid >= 3:  # dreimal hintereinander ungültig: nicht weiter raten
                self.why = "Schrittentscheidung ungültig"
            else:
                self._tell(decision, f"Ungültiger Schritt: {wrong}. Korrigiere oder antworte.")
            return None
        self.invalid = 0
        if decision["action"] == "wie_zuvor":
            decision = self.held
            if self.on_token:
                self.on_token(decision.get("text") or "")
        return decision

    def _tell(self, decision: dict, text: str) -> None:
        self.messages += [said(decision), {"role": "user", "content": text}]

    def _heard(self, decision: dict | None = None) -> bool:
        """Neues vom Owner in die laufende Arbeit holen."""
        new = self.live.incoming()
        if not new:
            return False
        text = "\n".join(new)
        self.messages += [*([said(decision)] if decision else []), {"role": "user", "content": f"[Gerade eben schreibt der Owner dazu]\n{text}\n[Ende] Das gilt ab jetzt mit: Bei Widerspruch zählt das "
                          "Neue, bricht er ab, hör auf und sag, was schon geschehen ist. Deine nächste Antwort geht auf beide Nachrichten ein."}]
        self.r.text += f"\n{text}"
        self.ctx.message = self.r.text
        self._unshow()
        self.steps.append({"dazu": text[:200]})
        self.look_only = False
        self.asked.clear()
        return True

    def _unshow(self) -> None:
        """Das schon Gezeigte gilt nicht mehr."""
        if self.on_token:
            self.on_token(None)

    # ---------------- Schritt: Antwort ----------------
    def _answered(self, decision: dict) -> bool:
        if self._heard(decision):
            return False
        text = unwrap_answer(decision.get("text") or "")
        stand = "wartet" if decision.get("stand") == "ausgefuehrt" and _only_pending(self.ctx) else decision.get("stand")
        if text and (hint := self._doubt(text, stand)):
            self.held = decision
            self.messages += [said(decision), _note(hint, self.r.text)]
            self._unshow()
            return False
        if text and (new := self._mended(decision, text)) != text:
            text, decision = new, {**decision, "text": new}
            if self.on_token:
                self.on_token(None)
                self.on_token(text)
        if hint := self._last_look(decision):
            self.held = decision
            self.messages += [said(decision), _note(hint, self.r.text)]
            self._unshow()
            return False
        self.open_end = stand == "noch_offen"
        if stand == "wartet":  # meldet auch nach der Nachfrage Erledigtes, das noch auf das „ja“ wartet: Die Freigabefrage darunter sagt alles
            text = " "
        # an der Obergrenze abgerissen: unten mit mehr Platz ganz schreiben
        full = len(decision.get("text") or "") >= max(600, min(6000, self.answer_tokens * 3))
        self.answer = None if full or not text or cut_at_quote(text) else text
        return True

    def _doubt(self, text: str, stand: str | None) -> str:
        """Was vor dem Abschicken noch zu fragen ist, sonst leer."""
        kind = "look" if stand in LOOK_FIRST else stand
        if kind not in self.asked and (hint := second_look(stand, self.steps, self.tools)):
            self.look_only = kind == "look"
            self.asked.add(kind)
            self.steps.append({"stand": stand, "text": text[:200]})
            return hint
        if odd := self._unproven(text, seen_text(self.messages)):
            self.steps.append({"numbers": odd})
            return NUMBERS_HINT.format(", ".join(odd))
        kind, hint = self._reads_well(text)
        if hint:
            self.asked.add(kind)
            self.look_only = kind != "wiederholt"  # nur neu formulieren, nichts auslösen
            self.steps.append({"stand": kind, "text": text[:200]})
        return hint

    def _unproven(self, text: str, source: str) -> list[str]:
        """Zahlen, Adressen und Links ohne Beleg, einmal je Nachricht: Beim zweiten Mal darf es durch."""
        odd = [] if self.counted or not text else self.app.quality.sourceless(text, source)[:8]
        self.counted = self.counted or bool(odd)
        self.flaws += [f"steht in keiner Quelle: {x}" for x in odd]
        return odd

    def _mended(self, decision: dict, text: str) -> str:
        """Falscher Wochentag, falsche Summe, Platzhalter, Doppeltes: berichtigt, ohne die Antwort noch einmal zu schreiben."""
        q, known, kind = self.app.quality, seen_text(self.messages), "antwort"
        if "form" in self.asked or not (bad := q.form(text, known, kind, self.conv.scope)):
            return text
        self.asked.add("form")
        self.steps.append({"form": bad})
        self.flaws += bad
        self._unshow()
        return q.mend([*self.messages, said(decision)], text, bad, lambda x: q.form(x, known, kind, self.conv.scope), self.slot)

    def _last_look(self, decision: dict) -> str:
        """Die Endkontrolle, einmal je Nachricht und nur, wenn etwas entstanden ist, das jemand bekommt: Datei, Entwurf oder Nachricht."""
        ctx = self.ctx
        if "blick" in self.asked or not (ctx.made or ctx.drafts):
            return ""
        self.asked.add("blick")
        names = [f"{d} {(self.app.documents.manifest(ctx.scope, d) or {}).get('filename', '')}".strip() for d in ctx.made]
        bad = [f"{n}: {x}" for d, n in zip(ctx.made, names) for x in self.app.quality.file(ctx.scope, d)]
        bad += self.app.quality.look([*self.messages, said(decision)], ", ".join([*names, *(f"Entwurf {h} an {to or '(noch niemand)'}" for h, (to, *_) in (ctx.drafts or {}).items()), "deine Antwort"]), self.slot)
        self.steps.append({"blick": bad})
        return LOOK_HINT.format("\n".join(f"- {x}" for x in bad)) if bad else ""

    def _reads_well(self, text: str) -> tuple[str, str]:
        """Letzter Blick auf die fertige Antwort: Dreht sie sich im Kreis, zeigt sie Innereien, stimmt die Anrede? Je einmal."""
        if self.conv.role != "owner":
            return "", ""
        if "wiederholt" not in self.asked and len(text) > 60:
            before = [m["content"] for m in self.messages if m["role"] == "assistant" and not m["content"].startswith("{")][-6:]
            if any(SequenceMatcher(None, _flat(text), _flat(b), autojunk=False).ratio() > 0.8 for b in before):
                return "wiederholt", REPEAT_HINT
        if "intern" not in self.asked and (names := sorted({n for n in INTERNAL.findall(text) if n in TOOLS or n in KINDS or n.startswith("task_")})):
            return "intern", INTERNAL_HINT.format(", ".join(names))
        return ("sie", FORMAL_HINT) if "sie" not in self.asked and formal(text) else ("", "")

    # ---------------- Schritt: Werkzeug ----------------
    def _insists(self, action: str, key: str) -> bool:
        """Auf das doppelte Nachsehen hingewiesen, und das Modell will es trotzdem noch einmal sehen: Dann bekommt es das, einmal."""
        if key not in self.told or key in self.insisted or action not in READS:
            return False
        self.insisted.add(key)
        return True

    def _called(self, decision: dict) -> bool:
        action, args = decision["action"], decision.get("args") or {}
        self.look_only = False
        key = canonical_json([action, args])
        if key in self.calls and action != "browser" and not self.calls[key]["content"].endswith(SHORTENED) and not self._insists(action, key):
            if self.repeated and key in self.told:
                self.why = "Wiederholter Werkzeugaufruf"
                return True
            self.repeated = True
            self.told.add(key)
            self._tell(decision, "Genau das hast du schon aufgerufen, das Ergebnis steht oben. Nimm einen anderen Schritt oder antworte.")
            return False
        args, mended, odd = proofread(self.ctx, action, args, lambda text, bad, check: self.app.quality.mend([*self.messages, said(decision)], text, bad, check, self.slot), seen_text(self.messages))
        refused = odd and not self.counted and action in ("mail_draft", "send_message")  # eine Datei entsteht trotzdem und wird danach an der Stelle berichtigt: nicht alles noch einmal schreiben
        self.counted = self.counted or bool(odd)
        result = json.dumps({"status": "nicht ausgeführt", "grund": NUMBERS_HINT.format(", ".join(odd))}, ensure_ascii=False) if refused else remarked(self._execute(decision, action, args), mended, odd)
        self.steps.append({"tool": action, "args": args, "result": result[:300]})
        if self.ctx.final:  # fertiger Text (Fragebogen, Abfrage) geht unverändert raus
            self.answer = self.ctx.final[0]
            return True
        if early := self._early(decision, result):
            self.answer = early
            return True
        self.messages += [said(decision), result_of(action, result)]
        if not refused:
            if (self.ctx.actions or [{}])[-1].get("status") == "erledigt":  # etwas ist jetzt anders: Dieselbe Abfrage darf noch einmal laufen
                self.calls.clear()
            self.calls[key] = self.messages[-1]
        return False

    def _execute(self, decision: dict, action: str, args: dict) -> str:
        app, ctx, owner = self.app, self.ctx, self.conv.role == "owner"
        known = broker.facts_block(app) if owner else ""
        ctx.seen = f"{known}\n{seen_text(self.messages[1:])}"
        ctx.proof = f"{known}\n{broker.profile_block(app.memory.identity()) if owner else ''}\n{proof_text(self.messages[1:])}{ctx.read}"
        ctx.think = lambda question: ponder(app.llm, [*self.messages, said(decision)], question, self.n_ctx, slot=self.slot)
        return run_tool(ctx, action, args)

    def _early(self, decision: dict, result: str) -> str:
        """Die Antwort stand schon beim Auftrag. Stimmt sie, spart das einen ganzen Durchgang."""
        text = unwrap_answer(decision.get("antwort") or "")
        fine = text and went_well(self.ctx, result) and not self._reads_well(text)[1] and not self.app.quality.faults(text, f"{seen_text(self.messages)}\n{result}", scope=self.conv.scope) and not self._heard()
        return text if fine else ""

    # ---------------- Abschluss ----------------
    def _close(self) -> Reply:
        if (self.why in TOO_BIG or self.open_end and self.answer) and self._can_hand_over():
            return self._hand_over()
        if self.answer and not self.why:
            last = getattr(self.app.llm, "last", None)
            return self._finish(self.answer, last.stats() if last else "", self.open_end)
        if self.why == "Schrittentscheidung ungültig" and self.live.patient:
            raise LLMBadOutput(self.why)
        return self._finish(*self._written())

    def _written(self) -> tuple[str, str]:
        """Die Antwort als freier Text mit viel Platz, ohne weitere Werkzeuge."""
        llm = self.app.llm
        hint = self.r.mode_hint + (f" ({self.why}: answer with what you have, name open points.)" if self.why else "")
        if self.tools:
            messages = [*self.messages, {"role": "user", "content": broker.ANSWER_INSTRUCTION.format(hint=hint).strip()}]
            fit_messages(messages, self.n_ctx - self.answer_tokens - 200)
        else:
            messages = [*self.messages[:-1], {"role": "user", "content": self.messages[-1]["content"] + (f"\n\n{hint}" if hint else "")}]
        room = self.n_ctx - 200 - int(size(messages))
        self._unshow()
        got = llm.chat(messages, slot=self.slot, max_tokens=max(self.answer_tokens, min(4 * self.answer_tokens, room)), on_token=self.on_token, checked="quality.fixed gleich danach")
        text = unwrap_answer(got.text)
        if tool_call(text):  # hier läuft kein Werkzeug mehr, und so etwas geht nie raus
            got = llm.chat([*messages, {"role": "assistant", "content": got.text}, {"role": "user", "content": NO_CALL}], slot=self.slot, max_tokens=self.answer_tokens, checked="quality.fixed gleich danach")
            text = unwrap_answer(got.text)
        if not text or tool_call(text) or half_record(text):
            if self.live.patient:
                raise LLMBadOutput("keine brauchbare Antwort")
            text = NO_ANSWER
        elif got.finish_reason != "length":  # hier rechnet kein Werkzeug mehr nach: Was nirgends steht, wird gestrichen oder als unsicher benannt
            q, seen = self.app.quality, seen_text(messages)

            def check(x: str) -> list[str]:
                return [*q.form(x, seen, scope=self.conv.scope), *(f"steht in keiner Quelle: {y}" for y in ([] if self.counted else q.sourceless(x, seen)))]
            if bad := check(text):
                self.flaws += bad
                self._unshow()
                text = q.mend([*messages, {"role": "assistant", "content": got.text}], text, bad, check, self.slot)
                if self.on_token:
                    self.on_token(text)
        return text + (UNFINISHED if got.finish_reason == "length" else ""), got.stats()

    def _finish(self, text: str, stats: str = "", open_end: bool = False) -> Reply:
        """Was der Owner sieht, und was davon im Verlauf bleibt."""
        app, conv, ctx = self.app, self.conv, self.ctx
        text = broker.strip_log(text)
        announce = open_end and self._idle()
        if announce:
            text += "\n\n(Hinweis: Ausgeführt ist damit noch nichts. Ein „mach“ genügt.)"
        text = self._with_drafts(self._sorted_out(text))
        if ctx.pending_approvals:
            text = self._with_approvals(text, open_end)
        for shown, _ in ctx.below:
            if _flat(shown)[:200] not in _flat(text):
                text = f"{text}\n\n{shown.strip()}".strip()
        conv.working_set = broker.resolve_working_set(app, conv, "", list(dict.fromkeys((ctx.touched_docs or []) + self.docs)))
        app.sessions.set_working_set(conv.conv_id, conv.working_set)
        app.sessions.add(conv.conv_id, "user", self.r.text, {k: v for k, v in (("quoted", (self.quoted or "")[:300]), ("spoken", ctx.spoken), ("post", list(ctx.post))) if v})
        took = turn_times(app.llm, self.start, self.steps)
        app.sessions.add(conv.conv_id, "assistant", text, {"steps": len(self.steps), "stats": stats, "announce": announce, "zeit": took, **({"actions": ctx.actions} if ctx.actions else {})})
        log.info("turn steps=%d %.1fs %s", len(self.steps), time.monotonic() - self.start, stats)
        log.info("Zeit %s", took)
        quiet(lambda: app.control.done("antwort", took["gesamt"], max(1, took["aufrufe"]), {k: took[k] for k in ("warten", "lesen", "schreiben", "rest")}))
        app.control.saw("antwort", self.flaws)
        if ctx.fresh:
            app.sessions.reset(conv.conv_id)
            app.finance.store.clear_flow(conv.scope)
        app.ahead.set()
        text += "".join(private for _, private in ctx.below)
        return Reply(text, ctx.pending_approvals or [], self.steps, stats, files=[*(ctx.final[1] if ctx.final else []), *(ctx.files or [])])

    def _idle(self) -> bool:
        """Sagt das Modell auch nach der Nachfrage, dass etwas offen ist, und es ist wirklich nichts geschehen? Dann steht das ehrlich dabei, und im Verlauf
        markiert, damit das Muster nicht nachgeahmt wird. Arbeitet schon ein Auftrag daran, stimmt es nicht: „läuft noch“ ist dann die Auskunft."""
        if self.ctx.pending_approvals or any(a["status"] in ("erledigt", "freigabe", "gestartet") for a in self.ctx.actions or []):
            return False
        return self.conv.role != "owner" or not any(t.kind in ("job", "work_list") and t.status in ("running", "ready", "retry_wait") for t in self.app.ledger.unfinished().values())

    def _sorted_out(self, text: str) -> str:
        """Was auch nach dem Ausbessern kaputt ist, geht nicht mit. Was nur auffällt, wird genannt."""
        app, ctx = self.app, self.ctx
        for d in ctx.made:
            if not (bad := app.quality.file(ctx.scope, d)):
                continue
            name = (app.documents.manifest(ctx.scope, d) or {}).get("filename", d)
            if unfit(app, ctx.scope, d):
                ctx.files = [f for f in ctx.files or [] if f[0] != name]
                text += f"\n\nNicht mitgeschickt, weil so nicht zu gebrauchen: {name} [{d}], {', '.join(bad[:3])}. Trotzdem haben: „schick mir {d}“."
            else:
                text += f"\n\nBitte in {name} prüfen: {', '.join(bad[:3])}."
        return text

    def _with_drafts(self, text: str) -> str:
        """Neue Entwürfe sind immer zu sehen, egal ob das Modell ihren Text nennt."""
        waiting = "\n".join(a.preview for a in self.ctx.pending_approvals or [])
        for handle, (to, subject, body) in (self.ctx.drafts or {}).items():
            if not any(_flat(body)[:200] in _flat(x) for x in (text, waiting)):
                text += f"\n\nEntwurf {handle}\nAn: {to}\nBetreff: {subject}\n\n{body.strip()}"
        return text

    def _with_approvals(self, text: str, open_end: bool) -> str:
        pending = [a for a in self.ctx.pending_approvals if (now := self.app.approvals.get(a.approval_id)) and now.decision == "pending"]
        if any(a.short_code in text for a in pending):  # Modelltext, der die Freigabe nur wiederholt
            text = ""
        for a in pending:
            on_pc = a.operation.startswith("pc.")
            whole = on_pc and not self.app.cfg.pc.ask
            text += "\n\n" + approval_text(a, whole)
            if open_end or on_pc:  # hängt noch etwas daran, geht es nach dem „ja“ weiter
                self.app.approvals.resume_after(a.approval_id, foreign=not direct(self.ctx), pc=whole)
        text = text.strip()
        if len(pending) > 1:
            text += f"\n\nEin einfaches „ja“ oder „nein“ {ALL_AT_ONCE} {len(pending)}, einzeln geht es mit dem Code."
        return text

    # ---------------- Übergabe an den Hintergrund ----------------
    def _can_hand_over(self) -> bool:
        used = {s["tool"] for s in self.steps if s.get("tool")}
        return bool(used) and self.conv.role == "owner" and self.cfg.finish_jobs and not self.ctx.pending_approvals and not used & {"keep_working", "work_list"} and not self.app.stop.active()

    def _hand_over(self) -> Reply:
        """Der Auftrag passt nicht in eine Antwort: Statt mittendrin aufzuhören, läuft er im Hintergrund zu Ende."""
        from ..services import job
        from ..services.checks import PRIVATE
        notes, goal, ctx, words = "", "", self.ctx, self.r.text
        ask = [*self.messages, {"role": "user", "content": HAND_OVER}]
        fit_messages(ask, self.n_ctx - 1500)
        try:
            d = self.app.llm.json(ask, HAND_OVER_SCHEMA, slot=self.slot, max_tokens=1200)
            fits(d, HAND_OVER_SCHEMA)
            goal, notes = d["auftrag"], f"{d['ergebnisse']}\nNoch offen: {d['offen']}"
        except LLMUnavailable:
            raise
        except (LLMError, jsonschema.ValidationError) as exc:
            log.info("Übergabe ohne eigene Notizen: %s", exc)
        job.start(self.app, (f"{goal}\n\n" if goal else "") + f"Wörtlich vom Owner: „{clip(words, 1500)}“", self.conv,
                  notes=f"[Aus dem Gespräch] {notes}\nSchon ausgeführt: {broker.action_line(ctx.actions or [])}".strip(), kept=sorted(ctx.kept), words=words, proof=ctx.proof,
                  private=any(s.get("tool") in PRIVATE | {"read_more"} for s in self.steps), foreign=not direct(ctx), pc_free=ctx.pc_free, steps=self.messages[self.opened:])
        ctx.record("keep_working", "gestartet", text=goal or words)
        reply = self._finish("Das ist mehr, als in eine Antwort passt. Ich arbeite im Hintergrund weiter und schicke dir das Ergebnis, das kann eine Stunde oder länger dauern. "
                             "Zwischendurch melde ich mich mit dem Stand.")
        reply.handed_over = True
        return reply


def second_look(stand: str | None, steps: list[dict], tools) -> str:
    """Nachhaken, wenn die eigene Einschätzung des Modells nicht zu dem passt, was es versucht hat."""
    used = {s.get("tool") for s in steps} - {None}
    if stand in LOOK_FIRST:  # nachsehen statt aufgeben oder fragen, wo man nachsehen soll
        rest = [t.name for t in tools if t.name in LOOKUPS and t.name not in used]
        return ("Fehlt dir dafür etwas, das in Kalender, Mails, Dokumenten oder früheren Gesprächen stehen könnte? Dann sieh jetzt nach"
                + (f" (noch nicht nachgesehen: {', '.join(rest)})" if rest else "") + ". Sonst wie_zuvor.")
    if stand == "ausgefuehrt" and used:
        return ""
    return {"geht_nicht": "Was genau will der Owner? Geh dafür deine Werkzeuge noch einmal einzeln durch, auch die für deine eigenen Aufgaben und "
                          "Einstellungen. Tut eines (oder mehrere nacheinander) das Gewünschte, rufe es jetzt auf. Geht es wirklich nicht, sag, was fehlt (steht es schon da: wie_zuvor).",
            "noch_offen": broker.NUDGE_INSTRUCTION,
            "wartet": "Davon ist noch nichts ausgeführt: Es wartet auf das „ja“ des Owners, die Freigabefrage steht automatisch darunter. "
                      "Antworte noch einmal, ohne etwas als erledigt zu melden.",
            "ausgefuehrt": "In dieser Runde lief kein Werkzeug, ausgeführt ist also nichts. Rufe das passende Werkzeug jetzt auf. War es "
                           "schon vorher erledigt (steht im Verlauf), dann wie_zuvor."}.get(stand or "", "")


def step_schema(ctx, tools, inline: bool = False, max_chars: int = 3000, held: bool = False) -> dict:
    """Alle Schritte, die gerade möglich sind. Mehr als das kann das Modell nicht schreiben."""
    variants = [variant({"action": {"const": "answer"}})]  # ohne Text: Die Antwort wird danach ausführlich geschrieben
    if inline:  # Textlänge passend zum Platz, damit die Antwort das JSON nicht abschneidet
        variants.insert(0, variant({"action": {"const": "answer"}, "text": {"type": "string", "maxLength": max(600, min(6000, max_chars))}, "stand": {"enum": list(broker.STANDS)}}))
    if held:
        variants.append(variant({"action": {"const": "wie_zuvor"}}))
    early = {"antwort": {"type": "string", "maxLength": 600}} if inline else {}
    return {"oneOf": [*variants, *(variant({"action": {"const": t.name}, "args": t.schema(ctx)}, early if t.name in ONE_GO else None) for t in tools)]}
