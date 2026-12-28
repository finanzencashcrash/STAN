"""Lernkarten und geführte Abfrage (Blueprint E06: Evidence-to-Action und Lernen).

- Karten entstehen aus Dokumenten (Skripte, Folien, Zusammenfassungen) – jede mit Fundstelle (D3@page:4),
  Erzeugerversion und Prüfstatus. Zahlen in Antworten müssen in der Quelle stehen, sonst wird die Karte verworfen.
- Wiederholungstermine sind deterministisch (SM-2-Variante mit Noten 1–4 wie bei Karteikarten-Apps).
- Abfrage im Chat (WhatsApp/Web/CLI): STAN stellt eine Frage, du antwortest frei, STAN bewertet
  (Modell oder Selbstbewertung), zeigt die Musterlösung mit Quelle und stellt die nächste Frage.
- Neue Dokumentversion -> Karten der alten Version werden als veraltet markiert (E12) statt still weiterzulaufen.
- Export als TSV (für Anki o. Ä. importierbar), keine Pflicht zu externer Software.
"""

from __future__ import annotations

import json
import re
import time
from datetime import date, timedelta

from .. import PIPELINE_VERSION
from ..ops.work import DUTY, step
from ..util import BERLIN, iso, utcnow
from .course import SCHEMA as COURSES

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS cards (
         card_id TEXT PRIMARY KEY, scope TEXT NOT NULL, document_id TEXT NOT NULL, deck TEXT NOT NULL,
         question TEXT NOT NULL, answer TEXT NOT NULL, locator TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
         review_status TEXT NOT NULL DEFAULT 'ungeprüft', generator TEXT NOT NULL, created_at TEXT NOT NULL,
         due TEXT NOT NULL, interval_days REAL NOT NULL DEFAULT 0, ease REAL NOT NULL DEFAULT 2.5,
         reps INTEGER NOT NULL DEFAULT 0, lapses INTEGER NOT NULL DEFAULT 0, last_grade INTEGER,
         UNIQUE(scope, document_id, question))""",
    "CREATE INDEX IF NOT EXISTS cards_due ON cards(scope, status, due)",
    """CREATE TABLE IF NOT EXISTS card_reviews (
         id INTEGER PRIMARY KEY AUTOINCREMENT, card_id TEXT NOT NULL, ts TEXT NOT NULL, grade INTEGER NOT NULL,
         answer TEXT, verdict TEXT)""",
]

CARD_SCHEMA_TMPL = {
    "type": "object", "additionalProperties": False, "required": ["karten"],
    "properties": {"karten": {"type": "array", "maxItems": 6, "items": {
        "type": "object", "additionalProperties": False, "required": ["frage", "antwort", "fundstelle"],
        "properties": {"frage": {"type": "string", "minLength": 8, "maxLength": 300},
                       "antwort": {"type": "string", "minLength": 1, "maxLength": 600},
                       "fundstelle": {"enum": []}}}}}}

CARD_SYSTEM = """Create flashcards from a study text. German output.
- Only content stated in the text. Numbers exactly as written.
- One card = one clearly answerable question (definition, relation, formula, difference, process).
- Answers 1–3 short lines. No yes/no questions, no questions about page numbers.
- fundstelle = the bracketed locator the answer comes from.
- Empty sections (TOC, references, admin): no cards."""

GRADE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["bewertung", "feedback"],
                "properties": {"bewertung": {"enum": ["richtig", "teilweise", "falsch"]},
                               "feedback": {"type": "string", "maxLength": 300}}}
GRADE_SYSTEM = """You are STAN, grading a flashcard answer. Output only JSON.
- Compare content with the model answer, not wording.
- richtig = core complete; teilweise = key part missing/vague; falsch = wrong or empty.
- feedback: German, one short sentence, du-form, dry JARVIS-like wit allowed. No emojis."""

NUM_RE = re.compile(r"\d+(?:[.,]\d+)?")
MEANINGS = {"weiss_nicht": "weiß die Antwort nicht oder will die Karte überspringen", "beenden": "will die Abfrage beenden",
            "doch_richtig": "widerspricht der letzten Bewertung: war doch richtig bzw. gewusst",
            "karte_falsch": "sagt, dass die letzte Karte selbst fehlerhaft ist",
            "erklaeren": "versteht die Frage oder das Thema nicht, will einen Tipp oder etwas dazu erklärt haben",
            "anderes": "will gerade etwas anderes von STAN, was mit der Karte nichts zu tun hat"}
GRADES = {1: "nicht gewusst", 2: "schwer", 3: "gut", 4: "leicht"}


def _today() -> date:
    return utcnow().astimezone(BERLIN).date()


def schedule(interval: float, ease: float, reps: int, lapses: int, grade: int) -> tuple[float, float, int, int]:
    """Deterministische SM-2-Variante. Rückgabe: (interval_days, ease, reps, lapses)."""
    if grade <= 1:
        return 0.0, max(1.3, ease - 0.2), 0, lapses + 1
    if grade == 2:
        return max(1.0, round(interval * 1.2, 2)), max(1.3, ease - 0.15), reps + 1, lapses
    if reps == 0:
        nxt = 1.0 if grade == 3 else 3.0
    elif reps == 1:
        nxt = 3.0 if grade == 3 else 6.0
    else:
        nxt = interval * ease * (1.3 if grade == 4 else 1.0)
    return round(min(nxt, 365.0), 2), ease + (0.15 if grade == 4 else 0.0), reps + 1, lapses


class Learning:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.learning
        with app.db.tx() as c:
            for stmt in SCHEMA:
                c.execute(stmt)
            for stmt in COURSES:
                c.execute(stmt)
            have = {r["name"] for r in c.execute("PRAGMA table_info(cards)")}
            for name, kind in (("course_id", "INTEGER"), ("unit_id", "INTEGER"), ("art", "TEXT NOT NULL DEFAULT 'wissen'")):  # Lernkurse (course.py)
                if name not in have:
                    c.execute(f"ALTER TABLE cards ADD COLUMN {name} {kind}")

    # ---------------- Karten ----------------
    def _next_id(self, c) -> str:
        row = c.execute("SELECT value FROM meta WHERE key='ref_counter:card'").fetchone()
        n = int(row[0]) + 1 if row else 1
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('ref_counter:card', ?)", (str(n),))
        return f"C{n}"

    def add_cards(self, scope: str, document_id: str, deck: str, cards: list[dict], generator: str, *, course_id: int | None = None,
                  unit_id: int | None = None, due: str | None = None) -> list[str]:
        ids = []
        with self.app.db.tx() as c:
            for k in cards:
                if c.execute("SELECT 1 FROM cards WHERE scope=? AND document_id=? AND question=?",
                             (scope, document_id, k["frage"])).fetchone():
                    continue
                cid = self._next_id(c)
                c.execute("INSERT INTO cards(card_id, scope, document_id, deck, question, answer, locator, generator, "
                          "created_at, due, course_id, unit_id, art) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (cid, scope, document_id, deck, k["frage"].strip(), k["antwort"].strip(), k["fundstelle"],
                           generator, iso(), due or _today().isoformat(), course_id, unit_id, k.get("art") or "wissen"))
                ids.append(cid)
        return ids

    def documents(self, scope: str, active: bool = True) -> dict[str, int]:
        """Dokumente mit Karten und wie viele."""
        return {r["document_id"]: r["n"] for r in self.app.db.query(
            "SELECT document_id, COUNT(*) n FROM cards WHERE scope=? AND course_id IS NULL" + (" AND status='active'" if active else "") + " GROUP BY document_id", (scope,))}

    def generate(self, scope: str, document_id: str, max_cards: int | None = None) -> list[str]:
        """Karten aus einem Dokument erzeugen (LLM, sequenziell, belegt)."""
        from ..documents.compiler import _batches
        app = self.app
        m = app.documents.manifest(scope, document_id)
        if not m:
            raise ValueError(f"Dokument {document_id} unbekannt")
        limit = max_cards or self.cfg.cards_per_document
        deck = (m.get("aliases") or [None])[0] or m.get("title") or document_id
        segs = [s for s in app.documents.segments(scope, document_id) if len(s["text"].strip()) > 120]
        made: list[str] = []
        seen_q = {r["question"].lower() for r in app.db.query("SELECT question FROM cards WHERE scope=? AND document_id=?",
                                                               (scope, document_id))}
        batches = _batches(segs)
        # Mehr Text als Karten: gleichmäßig über das ganze Dokument, nicht nur aus dem Anfang
        want = min(len(batches), max(1, -(-limit // 3)))
        order = [batches[i * len(batches) // want] for i in range(want)]
        for n, batch in enumerate(order):
            if len(made) >= limit:
                break
            share = -(-(limit - len(made)) // (want - n))
            schema = json.loads(json.dumps(CARD_SCHEMA_TMPL))
            schema["properties"]["karten"]["items"]["properties"]["fundstelle"]["enum"] = [s["locator"] for s in batch]
            text = "\n\n".join(f"[{s['locator']}]\n{s['text']}" for s in batch)
            out = app.llm.json([{"role": "system", "content": CARD_SYSTEM},
                                {"role": "user", "content": f"Dokument: {deck}\n\n{text}"}], schema, max_tokens=1200,
                               priority="background", wait_s=900)
            by_loc = {s["locator"]: s["text"] for s in batch}
            good = []
            for k in out.get("karten", []):
                src = by_loc.get(k["fundstelle"], "")
                nums_src = {n.replace(",", ".") for n in NUM_RE.findall(src)}
                if any(n.replace(",", ".") not in nums_src for n in NUM_RE.findall(k["antwort"])):
                    continue  # Zahl nicht belegt -> Karte verwerfen
                if k["frage"].lower() in seen_q:
                    continue
                seen_q.add(k["frage"].lower())
                good.append(k)
            made += step(app, f"karten {document_id} {n}", lambda new=good[:share]: self.add_cards(scope, document_id, deck, new, f"{app.cfg.llm.model_id}/{PIPELINE_VERSION}"))
        return made

    def mark_stale(self, scope: str, old_doc: str, new_doc: str) -> int:
        with self.app.db.tx() as c:
            cur = c.execute("UPDATE cards SET status='stale', review_status='veraltet' WHERE scope=? AND document_id=? "
                            "AND status='active' AND course_id IS NULL", (scope, old_doc))
            n = cur.rowcount
        if n:
            from ..services.radar import add_review
            add_review(self.app, {"type": "lernkarten_veraltet", "key": f"cards:{old_doc}->{new_doc}",
                                  "title": f"{n} Lernkarten aus {old_doc} veraltet – neue Version {new_doc}. "
                                           f"„Lernkarten aus {new_doc} erstellen“"})
        return n

    def get(self, card_id: str) -> dict | None:
        r = self.app.db.one("SELECT * FROM cards WHERE card_id=?", (card_id,))
        return dict(r) if r else None

    def due_cards(self, scope: str, document_ids: list[str] | None = None, limit: int = 10) -> list[dict]:
        sql = "SELECT * FROM cards WHERE scope=? AND status='active' AND due<=? AND (course_id IS NULL OR course_id IN (SELECT id FROM courses WHERE status='aktiv'))"
        params: list = [scope, _today().isoformat()]
        if document_ids:
            sql += f" AND document_id IN ({','.join('?' * len(document_ids))})"
            params += document_ids
        sql += " ORDER BY due, reps, card_id LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.app.db.query(sql, tuple(params))]

    def apply_grade(self, card_id: str, grade: int, answer: str | None = None, verdict: str | None = None) -> dict:
        k = self.get(card_id)
        if not k:
            raise ValueError(f"Karte {card_id} unbekannt")
        interval, ease, reps, lapses = schedule(k["interval_days"], k["ease"], k["reps"], k["lapses"], grade)
        due = (_today() + timedelta(days=round(interval))).isoformat()
        exam = self.app.db.one("SELECT exam FROM courses WHERE id=?", (k["course_id"],)) if k["course_id"] else None
        if exam and exam["exam"] and _today() + timedelta(days=1) < date.fromisoformat(exam["exam"]) <= date.fromisoformat(due):
            due = (date.fromisoformat(exam["exam"]) - timedelta(days=1)).isoformat()  # vor der Prüfung noch einmal
        with self.app.db.tx() as c:
            c.execute("UPDATE cards SET interval_days=?, ease=?, reps=?, lapses=?, last_grade=?, due=? WHERE card_id=?",
                      (interval, ease, reps, lapses, grade, due, card_id))
            c.execute("INSERT INTO card_reviews(card_id, ts, grade, answer, verdict) VALUES (?,?,?,?,?)",
                      (card_id, iso(), grade, (answer or "")[:1000], verdict))
        return {"card_id": card_id, "due": due, "interval_days": interval}

    def last_was_right(self, scope: str) -> str | None:
        """Der Owner widerspricht der letzten Bewertung, nachdem die Abfrage schon zu ist."""
        r = self.app.db.one("SELECT r.card_id FROM card_reviews r JOIN cards c ON c.card_id=r.card_id WHERE c.scope=? ORDER BY r.id DESC LIMIT 1", (scope,))
        if r:
            self.apply_grade(r["card_id"], 3, verdict="korrigiert")
        return r["card_id"] if r else None

    def waiting(self, conv) -> dict | None:
        """Offene Abfrage. Eine Frage aus dem Takt verfällt nach ein paar Stunden, sonst hinge sie an jedem späteren Satz."""
        q = (conv.state or {}).get("quiz")
        if q and q.get("takt") and time.time() > q["bis"]:
            self.app.sessions.set_state(conv.conv_id, {})
            conv.state = {}
            return None
        return q

    def flag(self, card_id: str, reason: str = "") -> None:
        with self.app.db.tx() as c:
            c.execute("UPDATE cards SET status='suspended', review_status=? WHERE card_id=?",
                      (f"gemeldet: {reason}"[:200] if reason else "gemeldet", card_id))

    def stats(self, scope: str) -> dict:
        db = self.app.db
        today = _today().isoformat()
        rows = db.query("SELECT deck, document_id, COUNT(*) n, SUM(CASE WHEN due<=? THEN 1 ELSE 0 END) faellig, "
                        "SUM(CASE WHEN reps>=2 THEN 1 ELSE 0 END) sitzt FROM cards WHERE scope=? AND status='active' AND due<'9999' "
                        "AND (course_id IS NULL OR course_id IN (SELECT id FROM courses WHERE status='aktiv')) "
                        "GROUP BY document_id ORDER BY deck", (today, scope))
        week = iso(utcnow() - timedelta(days=7))
        rev = db.one("SELECT COUNT(*) n, SUM(CASE WHEN r.grade>=3 THEN 1 ELSE 0 END) ok FROM card_reviews r JOIN cards c "
                     "ON c.card_id=r.card_id WHERE c.scope=? AND r.ts>=?", (scope, week))
        return {"stapel": [dict(r) for r in rows], "fällig_gesamt": sum(r["faellig"] or 0 for r in rows),
                "wiederholungen_7_tage": rev["n"] or 0, "davon_gewusst": rev["ok"] or 0}

    def export_tsv(self, scope: str, document_ids: list[str] | None = None) -> str:
        sql = "SELECT question, answer, document_id, locator, deck FROM cards WHERE scope=? AND status='active'"
        params: list = [scope]
        if document_ids:
            sql += f" AND document_id IN ({','.join('?' * len(document_ids))})"
            params += document_ids
        lines = ["#separator:tab", "#html:false", "#columns:Frage\tAntwort\tQuelle\tStapel"]
        for r in self.app.db.query(sql + " ORDER BY card_id", tuple(params)):
            clean = [str(x).replace("\t", " ").replace("\n", " / ") for x in
                     (r["question"], r["answer"], f"{r['document_id']}@{r['locator']}", r["deck"])]
            lines.append("\t".join(clean))
        return "\n".join(lines) + "\n"

    # ---------------- Geführte Abfrage ----------------
    def _ask(self, card: dict, i: int, n: int) -> str:
        return (f"Frage {i}/{n} ({card['deck']}):" if n > 1 else f"{card['deck']}:") + f"\n{card['question']}"

    def begin(self, conv, ids: list[str], **more) -> str:
        """Eine Abfrage über diese Karten beginnen. more: takt (kam von selbst, bis = gilt bis), exam (Probeklausur eines Kurses)."""
        state = {"quiz": {"cards": ids, "i": 0, "richtig": 0, "teilweise": 0, "falsch": 0, "await_grade": False, "last": None, **more}}
        if at := DUTY.get():  # kam von selbst: Die Abfrage beginnt mit der Meldung, die sie stellt
            self.app.journal.report(at, "abfrage", {"conv_id": conv.conv_id, "state": state})
        else:
            self.app.sessions.set_state(conv.conv_id, state)
        conv.state = state
        return self._ask(self.get(ids[0]), 1, len(ids))

    @staticmethod
    def _source(card: dict) -> str:
        from .course import page
        if card["course_id"]:
            return f" ({page(card['locator'])})" if card["locator"] else ""
        return f" [{card['document_id']}@{card['locator']}]"

    def _from_courses(self, conv, course: int | None = None) -> list[dict]:
        """Karten aller aktiven Kurse abwechselnd, dazwischen einzelne Stapel ohne Kurs."""
        cards, skip = [], set()
        loose = [k for k in self.due_cards(conv.scope, None, 200) if not k["course_id"]] if not course else []
        while len(cards) < self.cfg.session_cards:
            got = self.app.courses.pick(conv.scope, skip, [course] if course else None)
            if got:
                cards.append(got)
                skip.add(got["card_id"])
            if loose:
                cards.append(loose.pop(0))
            elif not got:
                break
        return cards[:self.cfg.session_cards]

    def start(self, conv, document_ids: list[str] | None = None, course: int | None = None) -> str:
        app = self.app
        if course or document_ids is None and app.courses.list(conv.scope, "aktiv"):
            cards = self._from_courses(conv, course)
        else:
            cards = self.due_cards(conv.scope, document_ids, self.cfg.session_cards)
        if not cards and document_ids:
            # nichts fällig -> zum Üben die am längsten nicht gesehenen Karten
            q = (f"SELECT * FROM cards WHERE scope=? AND status='active' AND due<'9999' AND document_id IN "
                 f"({','.join('?' * len(document_ids))}) ORDER BY due LIMIT ?")
            cards = [dict(r) for r in app.db.query(q, (conv.scope, *document_ids, self.cfg.session_cards))]
        if not cards:
            total = app.db.one("SELECT COUNT(*) n FROM cards WHERE scope=? AND status='active'", (conv.scope,))["n"]
            if app.courses.list(conv.scope) and not document_ids:
                if not any(app.courses.units(c, "dran") for c in app.courses.list(conv.scope) if course in (None, c["id"])):
                    return "Abfragen kann ich erst, was du schon hattest, und das ist noch nichts. Deshalb erst die erste Einheit:\n\n" + app.courses.learn(conv.scope, app.courses.get(course, conv.scope) if course else None)
                return "Von dem, was du schon hattest, ist gerade nichts fällig. „Weiter lernen“ bringt die nächste Einheit.\n" + app.courses.text(conv.scope)
            if not total:
                return ("Es gibt noch keine Lernkarten. Schick mir ein Skript oder schreib z. B. "
                        "„Erstelle Lernkarten aus D3“.")
            return "Heute ist nichts fällig. Wer trotzdem üben will: „lernen D3“."
        first = self.begin(conv, [c["card_id"] for c in cards])
        intro = (f"Abfrage: {len(cards)} Karten. Antworte frei – „weiß nicht“ zeigt die Lösung, "
                 "„fertig“ beendet, „Karte falsch“ meldet eine fehlerhafte Karte.\n\n")
        return intro + first

    def _finish(self, conv, q: dict, prefix: str = "") -> str:
        self.app.sessions.set_state(conv.conv_id, {})
        conv.state = {}
        if q.get("takt"):  # kam von selbst: keine Rundenbilanz für eine einzelne Frage
            return prefix.strip() or "Gut, dann später weiter."
        if q.get("exam"):
            return self._result(q)
        done = q["richtig"] + q["teilweise"] + q["falsch"]
        nxt = self.app.db.one("SELECT MIN(due) d FROM cards WHERE scope=? AND status='active' AND due>?",
                              (conv.scope, _today().isoformat()))["d"]
        tail = f"\nNächste fällige Karten: {date.fromisoformat(nxt).strftime('%d.%m.')}" if nxt else ""
        return (prefix + f"Runde beendet: {done} Karten – {q['richtig']} richtig, {q['teilweise']} teilweise, {q['falsch']} falsch."
                + tail)

    def _result(self, q: dict) -> str:
        """Auswertung der Probeklausur."""
        done = q["richtig"] + q["teilweise"] + q["falsch"]
        if not done:
            return "Probeklausur abgebrochen, noch keine Antwort gewertet."
        score = round(100 * (q["richtig"] + q["teilweise"] / 2) / done)
        out = f"Probeklausur: {score} % ({q['richtig']} richtig, {q['teilweise']} teilweise, {q['falsch']} falsch" + (f", {len(q['cards']) - done} offen" if done < len(q["cards"]) else "") + ")"
        wrong = [self.get(i) for i in q.get("wrong", [])]
        if wrong:
            out += "\n\nDas saß noch nicht:" + "".join(f"\n• {k['question']}\n  → {k['answer']}{self._source(k)}" for k in wrong[:10] if k)
            out += "\n\nDiese Karten kommen jetzt wieder öfter dran."
        return out

    def _grade_llm(self, card: dict, answer: str) -> tuple[str, str]:
        out = self.app.llm.json([{"role": "system", "content": GRADE_SYSTEM},
                                 {"role": "user", "content": f"Frage: {card['question']}\nMusterlösung: {card['answer']}\n"
                                                             f"Antwort: {answer}"}], GRADE_SCHEMA, max_tokens=300)
        return out["bewertung"], out.get("feedback", "")

    def answer(self, conv, text: str) -> str | None:
        """Nächste Nachricht während einer Abfrage verarbeiten; None = gehört nicht zur Abfrage."""
        from ..agent.intent import meaning
        state = dict(conv.state or {})
        q = state["quiz"]
        card = self.get(q["cards"][q["i"]]) if q["i"] < len(q["cards"]) else None
        art, _ = meaning(self.app, (f"Karteikarte: {card['question']}" if card else "") + (" (Bewerte dich mit 1–4.)" if q.get("await_grade") else ""),
                         text, MEANINGS, {"fertig": "beenden", "weiß nicht": "weiss_nicht", "doch richtig": "doch_richtig"})
        if art == "anderes":
            return None
        if art == "erklaeren" and card and not q.get("exam"):
            return self._explained(card, text)
        if art == "beenden":
            return self._finish(conv, q)
        if art == "karte_falsch" and q.get("last"):
            self.app.executor.run("learning.flag", {"card_id": q["last"], "reason": text[:150]}, scope=conv.scope, role="runtime")
            return self._next(conv, q, f"Karte {q['last']} gemeldet und aus der Abfrage genommen.\n\n")
        if art == "doch_richtig" and q.get("last") and q.get("last_verdict") in ("falsch", "teilweise"):
            return self._corrected(conv, state)
        if card is None:  # inzwischen gelöscht
            q["i"] += 1
            return self._next(conv, q)
        return self._judged(conv, state, card, text, art)

    def _explained(self, card: dict, text: str) -> str:
        try:
            return self.app.courses.explain(card, text) + f"\n\nZurück zur Frage:\n{card['question']}"
        except Exception:  # Modell weg: dann wenigstens die Lösung
            return f"Ich kann gerade nicht erklären. Musterlösung: {card['answer']}"

    def _corrected(self, conv, state: dict) -> str:
        """„doch richtig“: Die letzte Bewertung war zu streng."""
        q = state["quiz"]
        self.app.executor.run("learning.review", {"card_id": q["last"], "grade": 3, "verdict": "korrigiert"}, scope=conv.scope, role="runtime")
        q[q["last_verdict"]] -= 1
        q["richtig"] += 1
        q["last_verdict"] = "richtig"
        self._remember(conv, state)
        return self._next(conv, q, "Korrigiert: richtig.\n\n")

    def _judged(self, conv, state: dict, card: dict, text: str, art: str) -> str:
        """Die Antwort bewerten: mit dem Modell, oder der Lernende bewertet sich selbst."""
        q, feedback, own = state["quiz"], "", text
        if q.get("await_grade"):
            if not (m := re.match(r"^\s*([1-4])\s*$", text)):
                return "Bitte bewerte mit 1 (nicht gewusst), 2 (schwer), 3 (gut) oder 4 (leicht)."
            grade, own = int(m[1]), q.get("pending_answer", "")
            verdict = {1: "falsch", 2: "teilweise"}.get(grade, "richtig")
            q["await_grade"] = False
        elif art == "weiss_nicht":
            verdict, grade = "falsch", 1
        else:
            got = self._graded(card, text)
            if not got:
                q["await_grade"], q["pending_answer"] = True, text
                self._remember(conv, state)
                return f"Musterlösung: {card['answer']}{self._source(card)}\n\nWie gut wusstest du es? 1 nicht · 2 schwer · 3 gut · 4 leicht"
            verdict, feedback = got
            grade = {"richtig": 3, "teilweise": 2, "falsch": 1}[verdict]
        self.app.executor.run("learning.review", {"card_id": card["card_id"], "grade": grade, "verdict": verdict, "answer": own[:1000]}, scope=conv.scope, role="runtime")
        q[verdict] += 1
        q["last"], q["last_verdict"], q["i"] = card["card_id"], verdict, q["i"] + 1
        told = self._told(q, card, verdict, feedback, art == "weiss_nicht")
        self._remember(conv, state)
        return self._next(conv, q, told)

    def _graded(self, card: dict, text: str) -> tuple[str, str] | None:
        try:
            return self._grade_llm(card, text) if self.cfg.llm_grading else None
        except Exception:
            return None

    def _told(self, q: dict, card: dict, verdict: str, feedback: str, gave_up: bool) -> str:
        """Was nach einer Antwort dasteht. In der Probeklausur kommt die Auflösung erst am Schluss."""
        if q.get("exam"):
            if verdict != "richtig":
                q.setdefault("wrong", []).append(card["card_id"])
            return "Notiert.\n\n"
        if verdict == "falsch" and not q.get("takt") and q["cards"].count(card["card_id"]) < 2:
            q["cards"].append(card["card_id"])  # am Ende der Runde noch einmal
        word = "Dann zur Auflösung." if gave_up and verdict == "falsch" else {"richtig": "Richtig.", "teilweise": "Teilweise.", "falsch": "Nicht ganz."}[verdict]
        appeal = "\n(Falsch bewertet? „doch richtig“)" if verdict != "richtig" and self.cfg.llm_grading and not gave_up else ""
        return " ".join(x for x in (word, feedback) if x) + f"\nMusterlösung: {card['answer']}{self._source(card)}{appeal}\n\n"

    def _remember(self, conv, state: dict) -> None:
        self.app.sessions.set_state(conv.conv_id, state)
        conv.state = state

    def _next(self, conv, q: dict, before: str = "") -> str:
        """Die nächste Frage, oder die Bilanz."""
        n = len(q["cards"])
        if q["i"] < n:
            return before + self._ask(self.get(q["cards"][q["i"]]), q["i"] + 1, n)
        return self._finish(conv, q, "" if q.get("exam") else before)
