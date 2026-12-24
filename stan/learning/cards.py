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
from datetime import date, timedelta

from .. import PIPELINE_VERSION
from ..util import BERLIN, iso, utcnow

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

    # ---------------- Karten ----------------
    def _next_id(self, c) -> str:
        row = c.execute("SELECT value FROM meta WHERE key='ref_counter:card'").fetchone()
        n = int(row[0]) + 1 if row else 1
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('ref_counter:card', ?)", (str(n),))
        return f"C{n}"

    def add_cards(self, scope: str, document_id: str, deck: str, cards: list[dict], generator: str) -> list[str]:
        ids = []
        with self.app.db.tx() as c:
            for k in cards:
                if c.execute("SELECT 1 FROM cards WHERE scope=? AND document_id=? AND question=?",
                             (scope, document_id, k["frage"])).fetchone():
                    continue
                cid = self._next_id(c)
                c.execute("INSERT INTO cards(card_id, scope, document_id, deck, question, answer, locator, generator, "
                          "created_at, due) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (cid, scope, document_id, deck, k["frage"].strip(), k["antwort"].strip(), k["fundstelle"],
                           generator, iso(), _today().isoformat()))
                ids.append(cid)
        return ids

    def documents(self, scope: str, active: bool = True) -> dict[str, int]:
        """Dokumente mit Karten und wie viele."""
        return {r["document_id"]: r["n"] for r in self.app.db.query(
            "SELECT document_id, COUNT(*) n FROM cards WHERE scope=?" + (" AND status='active'" if active else "") + " GROUP BY document_id", (scope,))}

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
            made += self.add_cards(scope, document_id, deck, good[:share],
                                   f"{app.cfg.llm.model_id}/{PIPELINE_VERSION}")
        return made

    def mark_stale(self, scope: str, old_doc: str, new_doc: str) -> int:
        with self.app.db.tx() as c:
            cur = c.execute("UPDATE cards SET status='stale', review_status='veraltet' WHERE scope=? AND document_id=? "
                            "AND status='active'", (scope, old_doc))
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
        sql = "SELECT * FROM cards WHERE scope=? AND status='active' AND due<=?"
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
        with self.app.db.tx() as c:
            c.execute("UPDATE cards SET interval_days=?, ease=?, reps=?, lapses=?, last_grade=?, due=? WHERE card_id=?",
                      (interval, ease, reps, lapses, grade, due, card_id))
            c.execute("INSERT INTO card_reviews(card_id, ts, grade, answer, verdict) VALUES (?,?,?,?,?)",
                      (card_id, iso(), grade, (answer or "")[:1000], verdict))
        return {"card_id": card_id, "due": due, "interval_days": interval}

    def flag(self, card_id: str, reason: str = "") -> None:
        with self.app.db.tx() as c:
            c.execute("UPDATE cards SET status='suspended', review_status=? WHERE card_id=?",
                      (f"gemeldet: {reason}"[:200] if reason else "gemeldet", card_id))

    def stats(self, scope: str) -> dict:
        db = self.app.db
        today = _today().isoformat()
        rows = db.query("SELECT deck, document_id, COUNT(*) n, SUM(CASE WHEN due<=? THEN 1 ELSE 0 END) faellig, "
                        "SUM(CASE WHEN reps>=2 THEN 1 ELSE 0 END) sitzt FROM cards WHERE scope=? AND status='active' "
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
        return f"Frage {i}/{n} ({card['deck']}):\n{card['question']}"

    def start(self, conv, document_ids: list[str] | None = None) -> str:
        app = self.app
        cards = self.due_cards(conv.scope, document_ids, self.cfg.session_cards)
        if not cards and document_ids:
            # nichts fällig -> zum Üben die am längsten nicht gesehenen Karten
            q = (f"SELECT * FROM cards WHERE scope=? AND status='active' AND document_id IN "
                 f"({','.join('?' * len(document_ids))}) ORDER BY due LIMIT ?")
            cards = [dict(r) for r in app.db.query(q, (conv.scope, *document_ids, self.cfg.session_cards))]
        if not cards:
            total = app.db.one("SELECT COUNT(*) n FROM cards WHERE scope=? AND status='active'", (conv.scope,))["n"]
            if not total:
                return ("Es gibt noch keine Lernkarten. Schick mir ein Skript oder schreib z. B. "
                        "„Erstelle Lernkarten aus D3“.")
            return "Heute ist nichts fällig. Wer trotzdem üben will: „lernen D3“."
        state = {"quiz": {"cards": [c["card_id"] for c in cards], "i": 0, "richtig": 0, "teilweise": 0, "falsch": 0,
                          "await_grade": False, "last": None}}
        app.sessions.set_state(conv.conv_id, state)
        conv.state = state
        intro = (f"Abfrage: {len(cards)} Karten. Antworte frei – „weiß nicht“ zeigt die Lösung, "
                 "„fertig“ beendet, „Karte falsch“ meldet eine fehlerhafte Karte.\n\n")
        return intro + self._ask(cards[0], 1, len(cards))

    def _finish(self, conv, q: dict, prefix: str = "") -> str:
        self.app.sessions.set_state(conv.conv_id, {})
        conv.state = {}
        done = q["richtig"] + q["teilweise"] + q["falsch"]
        nxt = self.app.db.one("SELECT MIN(due) d FROM cards WHERE scope=? AND status='active' AND due>?",
                              (conv.scope, _today().isoformat()))["d"]
        tail = f"\nNächste fällige Karten: {date.fromisoformat(nxt).strftime('%d.%m.')}" if nxt else ""
        return (prefix + f"Runde beendet: {done} Karten – {q['richtig']} richtig, {q['teilweise']} teilweise, {q['falsch']} falsch."
                + tail)

    def _grade_llm(self, card: dict, answer: str) -> tuple[str, str]:
        out = self.app.llm.json([{"role": "system", "content": GRADE_SYSTEM},
                                 {"role": "user", "content": f"Frage: {card['question']}\nMusterlösung: {card['answer']}\n"
                                                             f"Antwort: {answer}"}], GRADE_SCHEMA, max_tokens=160)
        return out["bewertung"], out.get("feedback", "")

    def answer(self, conv, text: str) -> str | None:
        """Nächste Nachricht während einer Abfrage verarbeiten; None = gehört nicht zur Abfrage."""
        state = dict(conv.state or {})
        q = state["quiz"]
        cards = q["cards"]
        from ..agent.intent import meaning
        now = self.get(cards[q["i"]]) if q["i"] < len(cards) else None
        art, _ = meaning(self.app, (f"Karteikarte: {now['question']}" if now else "") + (" (Bewerte dich mit 1–4.)" if q.get("await_grade") else ""),
                         text, MEANINGS, {"fertig": "beenden", "weiß nicht": "weiss_nicht", "doch richtig": "doch_richtig"})
        if art == "anderes":
            return None
        if art == "beenden":
            return self._finish(conv, q)
        if art == "karte_falsch" and q.get("last"):
            self.app.executor.run("learning.flag", {"card_id": q["last"], "reason": text[:150]}, scope=conv.scope,
                                  role="runtime")
            return f"Karte {q['last']} gemeldet und aus der Abfrage genommen.\n\n" + \
                (self._ask(self.get(cards[q['i']]), q["i"] + 1, len(cards)) if q["i"] < len(cards) else self._finish(conv, q))
        if art == "doch_richtig" and q.get("last") and q.get("last_verdict") in ("falsch", "teilweise"):
            self.app.executor.run("learning.review", {"card_id": q["last"], "grade": 3, "verdict": "korrigiert"},
                                  scope=conv.scope, role="runtime")
            q[q["last_verdict"]] -= 1
            q["richtig"] += 1
            q["last_verdict"] = "richtig"
            self.app.sessions.set_state(conv.conv_id, state)
            conv.state = state
            return "Korrigiert: richtig.\n\n" + (self._ask(self.get(cards[q['i']]), q["i"] + 1, len(cards))
                                                     if q["i"] < len(cards) else self._finish(conv, q))
        card = self.get(cards[q["i"]])
        if card is None:
            q["i"] += 1
            return self._finish(conv, q) if q["i"] >= len(cards) else self._ask(self.get(cards[q["i"]]), q["i"] + 1, len(cards))

        if q.get("await_grade"):
            m = re.match(r"^\s*([1-4])\s*$", text)
            if not m:
                return "Bitte bewerte mit 1 (nicht gewusst), 2 (schwer), 3 (gut) oder 4 (leicht)."
            grade = int(m.group(1))
            verdict = {1: "falsch", 2: "teilweise", 3: "richtig", 4: "richtig"}[grade]
            feedback = ""
            q["await_grade"] = False
            answer_text = q.get("pending_answer", "")
        else:
            answer_text = text
            if art == "weiss_nicht":
                verdict, feedback, grade = "falsch", "", 1
            elif self.cfg.llm_grading:
                try:
                    verdict, feedback = self._grade_llm(card, text)
                    grade = {"richtig": 3, "teilweise": 2, "falsch": 1}[verdict]
                except Exception:
                    q["await_grade"] = True
                    q["pending_answer"] = text
                    self.app.sessions.set_state(conv.conv_id, state)
                    conv.state = state
                    return (f"Musterlösung: {card['answer']} [{card['document_id']}@{card['locator']}]\n\n"
                            "Wie gut wusstest du es? 1 nicht · 2 schwer · 3 gut · 4 leicht")
            else:
                q["await_grade"] = True
                q["pending_answer"] = text
                self.app.sessions.set_state(conv.conv_id, state)
                conv.state = state
                return (f"Musterlösung: {card['answer']} [{card['document_id']}@{card['locator']}]\n\n"
                        "Wie gut wusstest du es? 1 nicht · 2 schwer · 3 gut · 4 leicht")

        self.app.executor.run("learning.review", {"card_id": card["card_id"], "grade": grade, "verdict": verdict,
                                                  "answer": answer_text[:1000]}, scope=conv.scope, role="runtime")
        q[verdict] += 1
        q["last"], q["last_verdict"] = card["card_id"], verdict
        q["i"] += 1
        icon = {"richtig": "Richtig.", "teilweise": "Teilweise.", "falsch": "Nicht ganz."}[verdict]
        if art == "weiss_nicht" and verdict == "falsch":
            icon = "Dann zur Auflösung."
        fb = f" {feedback}" if feedback else ""
        msg = f"{icon}{fb}\nMusterlösung: {card['answer']} [{card['document_id']}@{card['locator']}]"
        if verdict == "falsch" and cards.count(card["card_id"]) < 2:
            cards.append(card["card_id"])  # am Ende der Runde noch einmal
        if verdict != "richtig" and self.cfg.llm_grading and art != "weiss_nicht":
            msg += "\n(Falsch bewertet? „doch richtig“)"
        self.app.sessions.set_state(conv.conv_id, state)
        conv.state = state
        if q["i"] >= len(q["cards"]):
            return self._finish(conv, q, msg + "\n\n")
        return msg + "\n\n" + self._ask(self.get(q["cards"][q["i"]]), q["i"] + 1, len(q["cards"]))
