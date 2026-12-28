"""Kanal-Hub: Identität + Scope je Absender, serielle Verarbeitung je Konversation, Antwortversand.

- Was der Owner schreibt, während STAN noch arbeitet, erreicht die laufende Arbeit beim nächsten Schritt (Korrektur, Ergänzung, „wie weit bist du?“),
  statt hinterher als eigene Nachricht dran zu kommen. Reine Befehle (/stop, /status) gehen sofort.
- Eingang und Ausgang liegen im Briefkasten (post.py): Ein Neustart oder eine getrennte Verbindung verliert nichts.
"""

from __future__ import annotations

import base64
import json
import logging
import queue
import random
import re
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from functools import cached_property

from ..llm.client import LLMError, LLMUnavailable
from ..ops.work import DUTY, PATIENT, WORK, Later
from ..util import cell, clip, iso, new_id, phone

log = logging.getLogger("stan.channels")

# Befehle und Freigabecodes werden nie mit anderen Nachrichten zusammengefasst
NO_MERGE = re.compile(r"^\s*([/!]\w+|(ok|ja|freigeben|nein|ablehnen)\s+[A-Z2-9]{5}\s*$|(fertig|stopp?|ende)\W*$)", re.I)
PROGRESS = ["Bin noch dran.", "Dauert einen Moment länger. Ich melde mich gleich."]  # weiß nichts vom Gespräch: keine Sprüche


class Unsendable(Exception):
    """Diese Sendung geht grundsätzlich nicht (zu groß, ungültig) – ein neuer Versuch hilft nicht."""


@dataclass
class Inbound:
    channel: str
    peer: str                     # z. B. Telefonnummer oder "local"
    text: str
    attachments: list[tuple[str, bytes]] = field(default_factory=list)
    message_id: str | None = None
    is_group: bool = False
    group_id: str | None = None
    quoted: str | None = None     # Text der zitierten Nachricht (Antwort auf …)
    self_chat: bool = False       # WhatsApp „Nachricht an dich selbst“ (nur vom Sidecar gesetzt)
    voice: bool = False           # Anhang ist eine Sprachnachricht -> transkribieren statt ablegen
    reply_to: str | None = None   # Kanaladresse für Zwischenmeldungen/Sprachantwort
    problem: str | None = None    # Anhang kam nicht mit (zu groß, Abruf fehlgeschlagen)


def mergeable(msg: Inbound) -> bool:
    return bool(msg.text.strip()) and not msg.attachments and not msg.voice and not NO_MERGE.match(msg.text)


MAX_PICTURES = 30


def pictures(msg: Inbound) -> bool:
    """Nur Bilder, höchstens mit Bildunterschrift: Ein Album kommt als viele einzelne Nachrichten an."""
    from ..connectors.vision import image_mime
    return bool(msg.attachments) and not msg.voice and not msg.problem and not NO_MERGE.match(msg.text) and all(image_mime(name) for name, _ in msg.attachments)


def belongs(a: Inbound, b: Inbound) -> bool:
    """Gehört b noch zur selben Nachricht wie a?"""
    return (mergeable(a) or pictures(a)) and (mergeable(b) or pictures(b)) and len(a.attachments) + len(b.attachments) <= MAX_PICTURES


# Reine Auskünfte und Schalter: brauchen weder Modell noch Gespräch und warten deshalb auf nichts
AT_ONCE = re.compile(r"^\s*[/!](stop|weiter|status|hilfe|help|freigaben|erinnerungen|aufgaben|docs|dokumente)\b", re.I)
# gilt einer Freigabefrage, nicht der laufenden Arbeit
YES_NO = re.compile(r"^\s*((ja|jo|ok|okay|nein|nee|passt)\b[\s.!]*$|(ok|ja|freigeben|nein|ablehnen)\s+[A-Z2-9]{5}\s*$)", re.I)
MAX_CRASHES = 3
SIGN = "STAN: "
TALK_S = 900
CALLED = re.compile(r"^\W*(?:(?:hey|hi|hallo|moin|servus|ok|okay|guten (?:morgen|tag|abend))\W+)?stan\b", re.I)
LEAVE = re.compile(r"^\W*(?:stan\W+)?(?:fertig|ende|tschüss|tschau|ciao)\W*(?:stan\W*)?$", re.I)


@dataclass
class Item:
    msg: Inbound
    ident: tuple[str, str]
    reply: object
    ids: list[int] = field(default_factory=list)
    note: str = ""
    said: list[str] = field(default_factory=list)  # was währenddessen dazukam: gehört bei einem neuen Anlauf dazu
    begun: bool = False
    fails: int = 0
    told: bool = False     # dass das Modell gerade fehlt, sagt STAN einmal


class ChannelHub:
    def __init__(self, app):
        self.app = app
        self.channels: dict[str, object] = {}
        self._queues: dict[str, queue.Queue] = {}
        self._turns: dict[str, threading.RLock] = {}
        self._busy: set[str] = set()
        self._lock = threading.Lock()
        self._out = threading.RLock()
        self.heard: dict[str, float] = {}  # Person -> wann zuletzt mit STAN gesprochen
        self.fresh: set[str] = set()       # hat ihn gerade erst angesprochen
        app.journal.handlers["whatsapp"] = self.outgoing
        app.journal.handlers["owner"] = lambda d, key: self._tell_owner(**{**d, "files": unpacked(d["files"])}, key=key) and None
        app.journal.handlers["abfrage"] = lambda d, key: app.sessions.set_state(d["conv_id"], d["state"]) and None
        app.journal.handlers["person"] = lambda d, key: self._tell("whatsapp", d["to"], d["text"], unpacked(d["files"]), key) and None
        self.stuck: dict[tuple[str, str], str] = {}  # wohin gerade nichts durchkommt und warum

    @cached_property
    def post(self):
        from .post import Post
        return Post(self.app.layout.root / "sessions" / "post.sqlite")

    def register(self, name: str, channel) -> None:
        self.channels[name] = channel

    def get(self, name: str):
        return self.channels.get(name)

    def status(self) -> dict:
        out = {}
        for name, ch in self.channels.items():
            try:
                out[name] = ch.status()
            except Exception as exc:
                out[name] = f"Fehler: {exc}"
        return out or "keine"

    def resolve_identity(self, msg: Inbound) -> tuple[str, str] | None:
        """(scope, role) oder None = ignorieren. Fremde bekommen nie Owner-Kontext."""
        cfg = self.app.cfg.whatsapp
        if msg.channel in ("web", "cli"):
            return "owner", "owner"
        if msg.channel == "whatsapp":
            if msg.self_chat and cfg.self_chat and not msg.is_group:
                return "owner", "owner"
            if msg.is_group:
                if msg.group_id not in cfg.allow_groups or msg.peer not in cfg.owner_numbers:
                    return None
                return "owner", "owner"
            if msg.peer in cfg.owner_numbers:
                return "owner", "owner"
            if person := self.app.people.by_phone(msg.peer):
                return person["pid"], "shared"
        return None

    # ---------------- Andere Personen ----------------
    def shares_number(self) -> bool:
        """Läuft STAN auf der eigenen Nummer des Owners? Dann schreiben seine Bekannten dort auch ihm selbst, und STAN darf nur antworten, wenn er gemeint ist."""
        wa, own = self.get("whatsapp"), self.app.cfg.whatsapp.owner_numbers
        if not hasattr(wa, "self_phone"):
            return False
        mine = wa.self_phone()
        return not mine or not own or phone(mine) in {phone(x) for x in own}

    def wants(self, msg: Inbound) -> bool:
        ident = self.resolve_identity(msg)
        return ident is not None and (ident[1] == "owner" or self._meant(msg, ident[0], ask=True))

    def _meant(self, msg: Inbound, pid: str, ask: bool = False) -> bool:
        """Ist STAN gemeint? Auf eigener Nummer immer, sonst nach „Stan, …“, einem Zitat von STAN oder solange das Gespräch läuft."""
        if not self.shares_number():
            return True
        talk = time.time() - self.heard.get(pid, 0) < TALK_S
        if CALLED.match(msg.text or "") or (msg.quoted or "").startswith(SIGN):
            if not talk:
                self.fresh.add(pid)
            talk = True
        if not talk:
            return False
        if not ask and LEAVE.match(msg.text or ""):
            self.heard.pop(pid, None)
            self.fresh.discard(pid)
            self.send("whatsapp", msg.reply_to or msg.peer, text=f"{SIGN}Alles klar, ich höre hier nicht mehr mit. Mit „Stan, …“ bin ich wieder da.")
            return False
        self.heard[pid] = time.time()
        return True

    def signed(self, ident: tuple[str, str], text: str) -> str:
        """Auf der Nummer des Owners muss die andere Person sehen, dass nicht er schreibt."""
        if ident[1] != "shared" or not text or not self.shares_number():
            return text
        self.heard[ident[0]] = time.time()
        hint = ""
        if ident[0] in self.fresh:
            self.fresh.discard(ident[0])
            hint = "\n\n(Ich lese hier jetzt mit, bis du „Stan, fertig“ schreibst oder eine Viertelstunde Ruhe ist.)"
        return f"{SIGN}{text}{hint}"

    def outgoing(self, d: dict, key: str) -> dict:
        """Eine festgeschriebene Nachricht an jemand anderen (ops/journal.py, after): in den Ausgang und gleich los. Mit derselben Kennung geschieht nichts zweimal."""
        app = self.app
        files = [app.documents.original(d["scope"], i) for i in d.get("documents") or []]
        from ..documents.make import mime_of
        if d.get("verlauf"):
            pid, said = d["verlauf"]
            conv = app.sessions.get_or_create("whatsapp", d["to"], pid, "shared").conv_id
            if not any(h["content"] == said for h in app.sessions.history(conv, 1)):
                app.sessions.add(conv, "assistant", said, {"announce": False})
        self.post.queue_all("whatsapp", d["to"], d["text"], [(n, data, mime_of(n)) for n, data in files], key)
        self.flush("whatsapp", d["to"], force=True)
        return {} if not self.post.waiting("whatsapp", d["to"]) else {"zustellung": "liegt bereit und geht von selbst raus, sobald WhatsApp wieder verbunden ist. Nicht noch einmal schicken"}

    def to_person(self, p: dict, text: str, files=None) -> None:
        """An genau diese Person, an die Nummer, die für sie eingetragen ist."""
        text = self.signed((p["pid"], "shared"), text)
        if work := WORK.get():
            work.say("person", {"to": p["phones"][0], "text": text, "files": packed(files)})
        elif at := DUTY.get():
            self.app.journal.report(at, "person", {"to": p["phones"][0], "text": text, "files": packed(files)})
        else:
            self._tell("whatsapp", p["phones"][0], text, files)

    # ---------------- Wohin mit Meldungen ----------------
    def _owner_wrote(self, msg: Inbound, ident: tuple[str, str]) -> None:
        """Den Chat merken, aus dem der Owner schreibt: Dort kommen Antworten nachweislich an, also gehen auch Berichte und Erinnerungen dorthin.
        Die eigene Nummer allein genügt nicht, WhatsApp führt den Chat mit sich selbst oft unter einer anderen Adresse (…@lid)."""
        if msg.channel != "whatsapp" or ident[1] != "owner" or msg.is_group or not msg.reply_to:
            return
        try:
            old = self.owner_address()
            if old == msg.reply_to:
                return
            with self.app.db.tx() as c:
                c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('wa_owner_chat', ?)", (json.dumps({"chat": msg.reply_to, "peer": msg.peer, "self": msg.self_chat}),))
            if old and (n := self.post.move("whatsapp", old, msg.reply_to)):
                log.info("%d wartende Sendungen gehen jetzt in den Chat, aus dem der Owner schreibt", n)
        except Exception as exc:  # die Nachricht selbst geht vor
            log.warning("Chat des Owners nicht gemerkt: %s", exc)

    def is_owner(self, number: str) -> bool:
        cfg, wa = self.app.cfg.whatsapp, self.get("whatsapp")
        own = [*cfg.owner_numbers, wa.self_phone() if cfg.self_chat and hasattr(wa, "self_phone") else "", (self.owner_address() or "").split("@")[0].split(":")[0]]
        return phone(number) in {phone(x) for x in own if x}

    def owner_address(self) -> str | None:
        cfg, wa = self.app.cfg.whatsapp, self.get("whatsapp")
        if row := self.app.db.one("SELECT value FROM meta WHERE key='wa_owner_chat'"):
            d = cell(row["value"], {})
            if d.get("chat") and (d.get("peer") in cfg.owner_numbers or d.get("self") and cfg.self_chat):  # gilt nur, solange dieser Chat noch als Owner zählt
                return d["chat"]
        return wa.owner_target() if hasattr(wa, "owner_target") else (cfg.owner_numbers[:1] or [None])[0]

    def undelivered(self) -> str:
        """Was fertig ist, aber beim Owner noch nicht ankam."""
        w = self.post.waiting("whatsapp")
        if not w:
            return ""
        why = next((self.stuck[k] for x in w if (k := (x["kanal"], x["ziel"])) in self.stuck), "")
        return f"{len(w)}, älteste von {datetime.fromtimestamp(w[0]['ts']):%d.%m. %H:%M}" + (f" ({why[:150]})" if why else "")

    # ---------------- Eingang ----------------
    def submit(self, msg: Inbound, reply_fn) -> bool:
        """Nachricht einreihen; Verarbeitung seriell je Absender in eigenem Thread."""
        ident = self.resolve_identity(msg)
        if ident is None:
            log.info("ignoriere Nachricht von nicht autorisiertem Absender auf %s", msg.channel)
            return False
        key = msg.message_id and f"msg:{msg.channel}:{msg.message_id}"
        if key and self.app.db.one("SELECT 1 FROM meta WHERE key=?", (key,)):  # von vor dem Umzug in den Briefkasten
            return False
        if ident[1] == "shared":
            if not self._meant(msg, ident[0]):
                return False
            self.app.people.wrote(ident[0])
        i = self.post.put(msg.channel, {k: v for k, v in asdict(msg).items() if k != "attachments"}, msg.attachments, key)
        if i is None:
            return False
        self._owner_wrote(msg, ident)
        item = Item(msg, ident, reply_fn, [i])
        key = f"{msg.channel}:{msg.group_id or msg.peer}"
        if ident[1] == "owner" and key in self._busy and not msg.attachments and AT_ONCE.match(msg.text):
            threading.Thread(target=self._process, args=(key, item), daemon=True, name="command").start()
        else:
            self._enqueue(key, item)
        return True

    def _enqueue(self, key: str, item: Item) -> None:
        with self._lock:
            q = self._queues.get(key)
            if q is None:
                q = queue.Queue()
                self._queues[key] = q
                threading.Thread(target=self._drain, args=(key, q), daemon=True, name=f"conv-{key}").start()
        q.put(item)

    def resume(self) -> int:
        """Nach einem Start: Unbeantwortetes wieder aufnehmen. Was dabei schon ausgeführt war, erfährt das Modell."""
        n, left = 0, self.post.left()
        if begun := [r["angefangen"] for r in left if r["angefangen"]]:
            self.app.approvals.reopen(iso(datetime.fromtimestamp(min(begun), timezone.utc)))
        for r in left:
            ch, msg = self.get(r["kanal"]), Inbound(**r["daten"], attachments=r["anhang"])
            ident = self.resolve_identity(msg)
            if not ch or not hasattr(ch, "replier") or ident is None:
                self.post.done([r["id"]])
                continue
            reply = ch.replier(msg.reply_to or msg.peer)
            if (said := self._already_answered(msg, ident, r)) is not None:  # fertig, aber der Absturz kam vor dem Abschicken
                self.post.done([r["id"]], to=(msg.channel, msg.reply_to or msg.peer) if said else None, text=self.signed(ident, said))
                continue
            if r["versuche"] >= MAX_CRASHES:  # dieselbe Nachricht hat STAN mehrmals mitgerissen: nicht noch einmal
                self.post.done([r["id"]], to=(msg.channel, msg.reply_to or msg.peer), text=f"{SIGN if ident[1] == 'shared' and self.shares_number() else ''}Bei deiner Nachricht „{msg.text[:200] or 'Datei'}“ bin ich mehrmals abgestürzt. Schick sie mir bitte noch einmal, am besten in kleineren Teilen.")
                continue
            self._enqueue(f"{msg.channel}:{msg.group_id or msg.peer}", Item(msg, ident, reply, [r["id"]], self._interrupted(ident[0], r["angefangen"])))
            n += 1
        try:
            self.flush()
        except Exception as exc:
            log.warning("Zustellung später: %s", exc)
        return n

    def _already_answered(self, msg: Inbound, ident: tuple[str, str], row: dict) -> str | None:
        """Steht die Antwort auf diese Nachricht schon im Verlauf? „“ = ja, zusammen mit einer anderen Nachricht, die sie mitnimmt."""
        conv = self.app.sessions.get_or_create(msg.channel, msg.group_id or msg.peer, *ident)
        hist, since = self.app.sessions.history(conv.conv_id, 40), iso(datetime.fromtimestamp(row["ts"], timezone.utc))
        for h, nxt in zip(hist, hist[1:]):
            ids = h["meta"].get("post") or []
            if row["id"] in ids and h["ts"] >= since and nxt["role"] == "assistant":
                return nxt["content"] if row["id"] == ids[0] else ""
        return None

    def _interrupted(self, scope: str, since: float | None, why: str = "wurde STAN durch einen Neustart unterbrochen") -> str:
        if not since:
            return ""
        rows = self.app.db.query("SELECT operation, args_json, state FROM executions x WHERE scope=? AND state IN ('committed','outcome_unknown') AND created_at>=? AND EXISTS "
                                 "(SELECT 1 FROM audit_events a WHERE a.execution_id=x.execution_id AND a.actor_role!='system') ORDER BY created_at",
                                 (scope, iso(datetime.fromtimestamp(since, timezone.utc))))
        done, half = ("; ".join(f"{r['operation']} {clip(r['args_json'] or '', 160)}" for r in rows[-25:] if (r["state"] == "committed") is sure) for sure in (True, False))
        return (f"Bei dieser Nachricht {why} und fängt noch einmal an. "
                + (f"Seitdem schon ausgeführt, nicht wiederholen: {done}" if done else "" if half else "Ausgeführt war noch nichts.")
                + (f"\nLief gerade und ist noch nicht erledigt: {half}. Mit denselben Angaben noch einmal aufrufen. Hat es schon gewirkt, kommt nur das Ergebnis zurück, doppelt entsteht nichts." if half else ""))

    def _drain(self, key: str, q: queue.Queue) -> None:
        while True:
            item = q.get()
            wait = self.app.cfg.whatsapp.debounce_s if item.msg.channel == "whatsapp" else 0
            if wait > 0 and (mergeable(item.msg) or pictures(item.msg)):
                # Kurz warten: „Hey“ + „kannst du…“ + „und morgen?“ werden ein Turn statt drei
                while True:
                    try:
                        nxt = q.get(timeout=wait * 2 if item.msg.attachments else wait)  # Bilder müssen erst geladen werden
                    except queue.Empty:
                        break
                    if not belongs(item.msg, nxt.msg) or nxt.ident != item.ident:
                        _put_back(q, nxt)
                        break
                    m, n = item.msg, nxt.msg
                    item = Item(replace(m, text=f"{m.text}\n{n.text}".strip(), attachments=[*m.attachments, *n.attachments], message_id=n.message_id, quoted=m.quoted or n.quoted), item.ident, nxt.reply,
                                item.ids + nxt.ids, item.note or nxt.note)
            self._busy.add(key)
            try:
                self._process(key, item, q)
            except Exception:  # etwa Platte voll: Dieser Faden muss weiterleben, sonst antwortet STAN hier nie wieder
                log.exception("Nachricht bleibt im Briefkasten")
                item.fails += 1
                time.sleep(min(300, 5 * 2 ** item.fails))
                _put_back(q, item)
            finally:
                self._busy.discard(key)

    def quiet(self) -> bool:
        """Schreibt gerade niemand mit STAN, und ist jede Antwort draußen?"""
        if self._busy:
            return False
        with self._lock:
            turns = list(self._turns.values())
        for t in turns:
            if not t.acquire(blocking=False):
                return False
            t.release()
        return True

    def turn(self, key: str) -> threading.RLock:
        """Je Gespräch arbeitet immer nur eine Antwort."""
        with self._lock:
            return self._turns.setdefault(key, threading.RLock())

    def _listen(self, q: queue.Queue | None, item: Item, heard: list[str]) -> list[str]:
        """Was in diesem Gespräch dazugekommen ist, während die Antwort entsteht."""
        out = []
        while q is not None:
            try:
                nxt = q.get_nowait()
            except queue.Empty:
                break
            m = nxt.msg
            if nxt.ident != item.ident or m.text.lstrip().startswith(("/", "!")) or YES_NO.match(m.text) \
                    or (m.attachments and not m.voice) or m.problem:
                _put_back(q, nxt)
                break
            text = m.text
            if m.voice and m.attachments:
                spoken, problem = self._transcribe(m.attachments[0])
                if problem:
                    _put_back(q, nxt)
                    break
                heard.append(spoken)
                text = f"{text}\n{spoken}".strip()
            item.ids += nxt.ids
            out.append(f"(auf „{m.quoted[:300]}“) {text}" if m.quoted else text)
            item.said.append(out[-1])
        return out

    def _model_ready(self, item: Item) -> None:
        """Lädt das Modell noch oder ist es ausgefallen: einmal Bescheid sagen und warten, statt mit einem Fehler abzuweisen. Die Nachricht liegt so lange
        im Briefkasten, auch über einen Neustart hinweg."""
        msg = item.msg
        if msg.channel != "whatsapp" or msg.text.lstrip().startswith(("/", "!")) or self.app.llm.health().get("ok"):
            return
        if not item.told:
            item.told = True
            self._answer(msg, item.reply, self.signed(item.ident, "Das Sprachmodell startet noch. Ich antworte, sobald es bereit ist."))
        while not self.app.stop.active():
            time.sleep(3)
            if self.app.llm.health().get("ok"):
                return

    TRIES = 3

    def _ask(self, key: str, item: Item, q: queue.Queue | None, text: str, attachments: list, heard: list[str], spoken: bool):
        """Die Antwort holen. Fällt das Modell mittendrin aus oder geht im Programm etwas schief, fängt STAN von selbst noch einmal an und weiß,
        was schon ausgeführt ist: Der Owner soll nichts zweimal schreiben müssen."""
        msg, note, n = item.msg, item.note, 0
        while True:
            self._model_ready(item)
            if item.said:
                text, item.said = "\n".join([text, *item.said]).strip(), []
            since, patient = time.time(), msg.channel == "whatsapp" and n < self.TRIES
            token = PATIENT.set(patient)
            try:
                with self.turn(key):
                    conv = self.app.sessions.get_or_create(msg.channel, msg.group_id or msg.peer, *item.ident)
                    return self.app.agent.handle(conv, text, attachments, quoted=msg.quoted, note=note, spoken=spoken, ids=item.ids, patient=patient,
                                                 incoming=lambda: self._listen(q, item, heard))
            except LLMUnavailable:
                why = "fiel das Sprachmodell kurz aus. STAN wartet, bis es wieder da ist,"
            except (Exception, Later) as exc:
                stuck = isinstance(exc, (sqlite3.OperationalError, OSError, Later))  # Platte voll oder Datenbank belegt: vergeht oft, aber nicht in Sekunden
                n += 0.2 if stuck else 1
                if not patient:
                    raise
                log.warning("Neuer Anlauf für diese Nachricht: %s: %s", type(exc).__name__, exc, exc_info=not isinstance(exc, LLMError))
                why = "ging beim ersten Mal im Programm etwas schief. STAN hat sie noch"
                time.sleep(20 if stuck else 2 * n)
            finally:
                PATIENT.reset(token)
            note = "\n".join(x for x in (item.note, self._interrupted(item.ident[0], since, why)) if x)

    def _process(self, key: str, item: Item, q: queue.Queue | None = None) -> None:
        msg, reply_fn = item.msg, item.reply
        role, to = item.ident[1], (msg.channel, msg.reply_to or msg.peer)
        ch = self.get(msg.channel)
        started = time.monotonic()
        timer = None
        after = self.app.cfg.whatsapp.progress_after_s if msg.channel == "whatsapp" else 0
        if after > 0 and msg.reply_to and hasattr(ch, "progress"):
            timer = threading.Timer(after, lambda: ch.progress(msg.reply_to, self.signed(item.ident, random.choice(PROGRESS))))
            timer.daemon = True
            timer.start()
        if not item.begun:
            self.post.begin(item.ids)
            item.begun = True
        try:
            text, attachments, heard, spoken = msg.text, msg.attachments, [], False
            if msg.problem and not text.strip() and not attachments:
                return self._finish(item, reply_fn, msg.problem)
            if msg.problem:
                self._answer(msg, reply_fn, self.signed(item.ident, msg.problem))
            if msg.voice and attachments:
                said, problem = self._transcribe(attachments[0])
                if problem:
                    return self._finish(item, reply_fn, problem)
                text, attachments, spoken = (f"{text}\n{said}".strip() if text else said), [], True
                heard.append(text)
            if q is None:  # Befehl neben der laufenden Arbeit
                conv = self.app.sessions.get_or_create(msg.channel, msg.group_id or msg.peer, *item.ident)
                return self._finish(item, reply_fn, self.app.agent.handle(conv, text).text)
            try:
                reply = self._ask(key, item, q, text, attachments, heard, spoken)
            except Exception as exc:
                log.exception("Verarbeitung fehlgeschlagen")
                return self._finish(item, reply_fn, f"Interner Fehler ({type(exc).__name__}). Details stehen im Log.")
            if timer:
                timer.cancel()
            self._finish(item, reply_fn, "".join(f"Verstanden: „{h}“\n\n" for h in heard) + reply.text, reply.files)
            n = self.app.cfg.notify  # für eigene Nachrichten (Chat mit dir selbst) meldet WhatsApp am Handy nichts
            if role == "owner" and msg.channel == "whatsapp" and n.answers and not getattr(reply, "handed_over", False) and time.monotonic() - started >= n.answers_after_s:
                self.app.push.send("STAN: Fertig", "Die Antwort steht in WhatsApp.")
            if spoken and hasattr(ch, "send_voice") and self.app.voice.can_speak():
                try:
                    ch.send_voice(to[1], self.app.voice.synthesize(reply.text))
                except Exception as exc:
                    log.warning("Sprachantwort fehlgeschlagen: %s", exc)
        finally:
            if timer:
                timer.cancel()

    def _finish(self, item: Item, reply_fn, text: str, files=None) -> None:
        """Nachricht erledigt und Antwort im Ausgang, beides in einem Zug. Zugestellt wird sofort, wenn es geht."""
        msg = item.msg
        if not hasattr(self.get(msg.channel), "replier"):
            self._answer(msg, reply_fn, text)
            return self.post.done(item.ids)
        to, text = (msg.channel, msg.reply_to or msg.peer), self.signed(item.ident, text)
        self.post.done(item.ids, to=to, text=text, files=files if files and hasattr(self.get(msg.channel), "send_media") else ())
        try:
            self.flush(*to, force=True)
        except Exception as exc:  # liegt im Ausgang, der nächste Durchlauf stellt sie zu
            log.warning("Zustellung später: %s", exc)

    # ---------------- Ausgang ----------------
    def _answer(self, msg: Inbound, reply_fn, text: str) -> None:
        """Antwort schicken; geht es gerade nicht, liegt sie im Ausgang."""
        to = msg.reply_to or msg.peer
        if hasattr(self.get(msg.channel), "replier"):
            self.send(msg.channel, to, text=text)
            return
        try:
            reply_fn(text)
        except Exception as exc:
            log.warning("Antwort nicht zugestellt: %s", exc)

    def _tell(self, channel: str, to: str, text: str, files=None, key: str | None = None) -> tuple[bool, bool]:
        """Text und Dateien zusammen in den Ausgang und gleich los. (zum ersten Mal, schon zugestellt). Mit derselben Kennung geschieht nichts zweimal."""
        files = [f for f in files or [] if hasattr(self.get(channel), "send_media")]
        with self._out:
            fresh = self.post.queue_all(channel, to, text, files, key or new_id("s"))
            self.flush(channel, to, force=True)
            return fresh, not self.post.waiting(channel, to)

    def send(self, channel: str, to: str, **what) -> bool:
        """Über den Ausgang senden: Er wird sofort geleert, wenn es geht, sonst später. True = schon zugestellt."""
        with self._out:
            i = self.post.queue(channel, to, **what)
            self.flush(channel, to, force=True)
            return self.post.item(i) is None

    def flush(self, channel: str | None = None, to: str | None = None, force: bool = False) -> int:
        """Wartendes der Reihe nach zustellen. Klemmt ein Empfänger, wartet dort alles Weitere: Die Reihenfolge bleibt."""
        n, stuck = 0, set()
        with self._out:
            if (old := [x for x in self.post.expired() if x["ziel"].isdigit() and x["ziel"] != self.owner_address()]):
                self.notify_owner("Nicht zugestellt, WhatsApp war zu lange weg: " + "; ".join(f"an +{x['ziel']}: „{x['name'] or clip(x['text'] or '', 80)}“" for x in old) + ". Sag Bescheid, wenn ich es noch schicken soll.")
            for w in self.post.waiting(channel, to):
                ch, dest = self.get(w["kanal"]), (w["kanal"], w["ziel"])
                if dest in stuck or not ch or not force and w["naechster"] > time.time():
                    stuck.add(dest)
                    continue
                x = self.post.item(w["id"])
                keyed = {"key": f"p{x['id']}-{int(x['ts'])}"} if getattr(ch, "keyed", False) else {}
                mine = x["ziel"] == self.owner_address() or not str(x["ziel"]).isdigit()  # an andere geht nur, was der Owner freigegeben hat, ohne Zusätze
                late = f"(von {datetime.fromtimestamp(x['ts']):%d.%m. %H:%M}, ging eben nicht raus)\n" if mine and time.time() - x["ts"] > 900 else ""
                try:
                    if x["art"] == "datei":
                        ch.send_media(x["ziel"], x["name"], x["inhalt"], x["mime"], **keyed)
                    else:
                        ch.send_text(x["ziel"], late + x["text"], **keyed)
                except Unsendable as exc:  # wird auch später nicht besser
                    log.warning("Nicht zustellbar: %s", exc)
                    self.post.sent(x["id"])
                    if not mine:
                        self.notify_owner(f"An +{x['ziel']} ließ sich „{x['name'] or clip(x['text'] or '', 80)}“ nicht schicken: {exc}")
                    elif x["art"] == "datei":
                        self.post.queue(x["kanal"], x["ziel"], text=f"„{x['name'] or 'Die Nachricht'}“ ließ sich nicht schicken: {exc}. In der Web-Oberfläche ist es abrufbar.")
                    continue
                except Exception as exc:
                    log.warning("Zustellung später erneut: %s", exc)
                    self.post.failed(x["id"])
                    self.stuck[dest] = str(exc)
                    stuck.add(dest)
                    continue
                self.post.sent(x["id"])
                self.stuck.pop(dest, None)
                n += 1
        return n

    def _transcribe(self, att: tuple[str, bytes]) -> tuple[str, str | None]:
        voice = self.app.voice
        if not voice.can_transcribe():
            return "", "Sprachnachricht erhalten, aber ohne lokale Transkription kann ich sie nicht hören " \
                       "(pip install 'stan[stt]'). Bis dahin bitte tippen."
        try:
            heard = voice.transcribe(att[1], att[0])
        except Exception as exc:
            log.warning("Transkription fehlgeschlagen: %s", exc)
            return "", f"Transkription fehlgeschlagen ({type(exc).__name__}). Bitte nochmal oder tippen."
        if not heard:
            return "", "Nichts Verständliches gehört. Rauschen ist kein Auftrag."
        return heard, None

    def asked_in(self, code: str):
        """Das Gespräch, in dem diese Freigabe zur Frage stand."""
        mine = [c for c in self.app.sessions.list() if c.role == "owner"]
        return next((c for c in mine if any(code in m["content"] for m in self.app.sessions.history(c.conv_id, 30))), None) or self._owner_conv()

    def _owner_conv(self):
        """Das Gespräch, in dem der Owner Meldungen liest und beantwortet: WhatsApp, ohne WhatsApp die Web-Oberfläche."""
        mine = [c for c in self.app.sessions.list() if c.role == "owner"]
        return next((c for c in mine if c.channel == "whatsapp"), None) or next((c for c in mine if c.channel == "web"), None)

    def notify_owner(self, text: str, *, push: str | None = None, push_kind: str = "reminders", files=None,
                     remember: bool | str = True) -> bool:
        """Owner benachrichtigen: vollständiger Text per WhatsApp, optional neutraler Push (ohne Inhalt).
        Die Meldung kommt in den Gesprächsverlauf, damit „erledigt“, „ja“ oder „schreib ihm“ danach Bezug hat.
        remember als Text: nur dieser Teil kommt in den Verlauf (Kairos-Daten bleiben draußen).

        Ist WhatsApp nicht erreichbar, wird die Meldung nachgereicht und ein neutraler Push versucht. Aus einer Hintergrundaufgabe geht sie mit deren gespeichertem Stand hinaus,
        aus einer Pflicht nach der Uhr mit deren Vermerk (ops/work.py)."""
        data = {"text": text, "push": push, "push_kind": push_kind, "files": packed(files), "remember": remember}
        if work := WORK.get():
            return work.say("owner", data)
        if at := DUTY.get():
            return self.app.journal.report(at, "owner", data) or True
        return self._tell_owner(text, push, push_kind, files, remember)

    def _tell_owner(self, text: str, push: str | None, push_kind: str, files, remember: bool | str, key: str | None = None) -> bool:
        wa = self.get("whatsapp")
        target = self.owner_address()
        fresh, delivered = True, False
        if wa and target:
            fresh, delivered = self._tell("whatsapp", target, text, files, key)
        elif files:
            text += "\n\nDateien abgelegt: " + ", ".join(self.app.finance.export("owner", files))
        if remember:
            try:
                c = self._owner_conv()
                if c:
                    self.app.sessions.add(c.conv_id, "assistant", remember if isinstance(remember, str) else text, {"announce": False, "notice": True}, key=key)
            except Exception as exc:
                log.warning("Meldung nicht im Verlauf: %s", exc)
        pusher = self.app.push
        if fresh and pusher.enabled and (push or not delivered) and getattr(pusher.cfg, push_kind, True):
            pusher.send(push or "STAN: Neue Nachricht", "Details in WhatsApp oder in der STAN-Web-UI.",
                        click=pusher.cfg.review_url.split("#")[0])
        return delivered


def packed(files) -> list[list[str]]:
    return [[name, base64.b64encode(data).decode(), mime] for name, data, mime in files or []]


def unpacked(files) -> list[tuple[str, bytes, str]]:
    return [(name, base64.b64decode(data), mime) for name, data, mime in files or []]


def _put_back(q: queue.Queue, item: Item) -> None:
    """Wieder ganz nach vorn: Die Reihenfolge des Owners bleibt."""
    with q.mutex:
        q.queue.appendleft(item)
        q.not_empty.notify()
