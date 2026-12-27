"""Aufträge zu Ende bringen: STAN arbeitet im Hintergrund an einem Auftrag, bis er fertig ist.

Eine Antwort im Chat hat eine Grenze: Arbeitsspeicher des Modells, Schritte, Zeit. Große Aufträge (viele Seiten sichten, alles
bewerten, ein Dokument daraus pflegen) passen da nicht hinein. Hier läuft der Auftrag in Runden. Jede Runde beginnt mit leerem
Arbeitsspeicher, aber mit dem Auftrag, dem Notizbuch der bisherigen Runden und einem Protokoll aller Aufrufe. Wird der Platz knapp,
schreibt das Modell auf, was es herausgefunden hat, und die nächste Runde macht weiter. Der Stand ist nach jedem Schritt gespeichert:
Neustart, belegtes Modell oder ein Gespräch dazwischen kosten höchstens den angefangenen Schritt.

Es gibt nur diese eine Schleife. Aufträge, wiederkehrende Prüfaufgaben (checks.py) und Listeneinträge (worklist.py) laufen alle hier und können
deshalb dasselbe; sie unterscheiden sich nur in der Beschreibung (Kind).

Sicherheit: Senden geht immer nur über eine Freigabefrage. Was der Owner beauftragt hat und sich zurücknehmen lässt, läuft direkt. Wurde Fremdes (Web, Mail)
gelesen, fragt nur noch, was dauerhaft steuert oder nicht zurückzuholen ist (ops/trust.py), und Befehle laufen im Arbeitsbereich (connectors/pc.py). Sobald Privates gelesen ist, dürfen nur noch Adressen geöffnet werden, die wörtlich in einem Ergebnis standen: So kann keine fremde Seite oder Mail STAN dazu
bringen, Daten in einer selbst gebauten Adresse nach draußen zu tragen.
"""

from __future__ import annotations

import json
import logging
import time

from ..llm.client import LLMUnavailable
from ..util import addresses, clip
from .round import Kind, Round, urls_in

log = logging.getLogger("stan.job")

MAX_HOURS, IDLE_ROUNDS = 5, 2


def new_state(goal: str, *, talk: str = "", private: bool = False, foreign: bool = False, **more) -> dict:
    """Stand eines Laufs. Er wird mitgespeichert, also nur Schlichtes. foreign: Fremder Text (Web, Mail) ist im Spiel oder der Owner hat den Lauf nicht
    selbst gerade beauftragt. Dann gilt für Änderungen dieselbe Vorsicht wie im Gespräch nach dem Lesen einer Mail."""
    return {"goal": goal, "talk": talk, "urls": [], "notes": [], "todo": "", "log": [], "kept": [], "docs": [], "adressen": [], "round": 0, "private": private, "foreign": foreign,
            "started": time.time(), **more}


def start(app, goal: str, conv, *, notes: str = "", kept: list[str] = (), private: bool = False, foreign: bool = True, words: str = "", proof: str = "", later: bool = False, pc_free: bool = False) -> str:
    """Auftrag anlegen. Das Gespräch davor kommt mit: „mach das“ ist ohne es nicht zu verstehen. later: früher bestellt, da geht es inzwischen um anderes.
    words, proof: was der Owner wörtlich geschrieben hat und was bis dahin gelesen wurde. Nur daraus stammen Empfänger."""
    talk = [f"{'Owner' if h['role'] == 'user' else 'STAN'}: {clip(h['content'], 900)}" for h in app.sessions.history(conv.conv_id, limit=8)] if conv and not later else []
    urls = set()
    for k in kept:  # Links aus dem Gespräch davor sind bekannt, nicht ausgedacht
        if r := app.db.one("SELECT text FROM tool_results WHERE id=? AND scope='owner'", (int(k[1:]),)):
            urls |= urls_in(r["text"])
    return app.ledger.add("job", new_state(goal, talk="\n".join(talk), private=private, foreign=foreign, pc_free=pc_free, urls=sorted(urls)[-1500:], conv_id=conv.conv_id if conv else None,
                                           notes=[notes] if notes else [], kept=list(kept), adressen=addresses(proof), words=words or goal), scope="owner", priority=4)


def add_remark(app, task_id: str, text: str) -> None:
    key = f"zusatz:{task_id}"
    with app.db.tx() as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps((json.loads(row["value"]) if row else []) + [text], ensure_ascii=False)))


def _remarks(app, task_id: str) -> list[str]:
    row = app.db.one("SELECT value FROM meta WHERE key=?", (f"zusatz:{task_id}",))
    return json.loads(row["value"]) if row else []


def title(p: dict) -> str:
    return clip(" ".join(p["goal"].split()), 90)


FIRST_WORD_S = 600  # so lange darf es still sein, danach verdoppelt sich der Abstand (10, 20, 40 … Minuten)


def _still_here(app, p: dict) -> None:
    """Zwischenstand: Wer stundenlang nichts hört, hält den Auftrag für abgebrochen."""
    said, n = p.get("said") or p.get("started") or time.time(), p.get("said_n", 0)
    if time.time() - said < FIRST_WORD_S * 2 ** n:
        return
    p["said"], p["said_n"] = time.time(), n + 1
    text = f"Zwischenstand zu „{title(p)}“: Ich arbeite noch daran, bisher {len(p['log'])} Schritte."
    if p["todo"]:
        text += f"\nNoch offen: {clip(p['todo'], 500)}"
    app.channels.notify_owner(text, remember=False)


def step(app, task, lease) -> bool:
    """Eine Runde. True, wenn es weitergeht."""
    p = task.payload

    def heartbeat() -> None:  # vor jedem Schritt, also nie direkt vor dem fertigen Bericht
        app.ledger.heartbeat(lease, 1800)
        _still_here(app, p)

    if app.ledger.stop_wanted(task.task_id):
        _deliver(app, p, "Angehalten: " + title(p) + ("\n\nBis dahin:\n" + "\n".join(p["notes"]) if p["notes"] else ""))
        return False
    remarks = _remarks(app, task.task_id)
    if len(remarks) > p.get("remarks", 0):  # neue Ansage: noch einmal ganz prüfen
        p["checked"], p["idle"], p["remarks"] = False, 0, len(remarks)

    def news() -> tuple[list[str], bool]:
        """Was der Owner inzwischen dazu gesagt hat, und ob er anhalten will."""
        said = _remarks(app, task.task_id)
        new, p["remarks"] = said[p.get("remarks", 0):], len(said)
        return new, app.ledger.stop_wanted(task.task_id)

    def save() -> None:
        app.ledger.save_payload(lease, p)

    d = round_(app, p, Kind(), heartbeat, save, remarks, news)
    if d is None:
        heartbeat()
        app.selfcheck.review(p)
        save()
        return True
    if not d.get("unfinished") and (gap := app.selfcheck.missing(p, d["text"])):
        p["notes"].append("Berichtsentwurf:\n" + clip(d["text"], 3000))
        p["todo"] = "Beim Gegencheck mit dem Auftrag fehlte noch: " + "; ".join(gap)
        save()
        return True
    text = d["text"] + ("\n\nOffen geblieben:\n" + "\n".join(f"• {o}" for o in d["offen"]) if d.get("offen") else "")
    if len(_remarks(app, task.task_id)) > p.get("remarks", 0):  # kam während der letzten Runde dazu
        p["notes"].append("Berichtsentwurf vor der neuen Ansage:\n" + text)
        save()
        return True
    _deliver(app, p, text)
    if app.selfcheck.worth_learning(p):
        app.ledger.add("lessons", {"goal": p["goal"], "schritte": [x["z"] for x in p["log"][-90:]]}, priority=8, max_attempts=2, dedupe_key=f"lehren:{task.task_id}")
    return False


def round_(app, p: dict, kind: Kind, heartbeat, save, remarks: list[str] = (), news=None) -> dict | None:
    """Eine Runde mit gesichertem Stand. Fertiger Bericht oder None, wenn es weitergeht."""
    if not app.llm.health().get("ok"):
        raise LLMUnavailable("Sprachmodell nicht bereit")
    p["round"] += 1
    log.info("Runde %d, bisher %d Schritte: %s", p["round"], len(p["log"]), title(p))
    # gezählt wird Arbeitszeit: Über Nacht ausgeschaltet oder auf das Modell gewartet ist nicht gearbeitet
    last, began = p["round"] >= kind.rounds or p.get("worked", 0) > MAX_HOURS * 3600 or p.get("idle", 0) >= IDLE_ROUNDS, time.monotonic()
    try:
        d = Round(app, p, list(remarks), last, heartbeat, save, kind, news).work()
    except Exception:  # Modell belegt oder weg: Diese Runde zählt nicht, was sie herausgefunden hat, bleibt
        p["round"] -= 1
        p["worked"] = p.get("worked", 0) + int(time.monotonic() - began)
        save()
        raise
    p["worked"] = p.get("worked", 0) + int(time.monotonic() - began)
    save()
    return d


def run(app, p: dict, kind: Kind, heartbeat=None, save=None) -> dict:
    """Alle Runden am Stück, für Läufe, auf deren Ergebnis der Aufrufer wartet."""
    while True:
        if d := round_(app, p, kind, heartbeat or (lambda: None), save or (lambda: None)):
            return d


def files_of(app, p: dict) -> tuple[list[tuple[str, bytes, str]], list[str]]:
    """In diesem Lauf Angelegtes und Geändertes, in der jeweils letzten Fassung."""
    from ..documents.make import mime_of
    from .flow import latest
    out: dict[str, tuple[str, bytes, str]] = {}
    for d in p["docs"]:
        if (m := latest(app, "owner", d)) and m["document_id"] not in out:
            name, data = app.documents.original("owner", m["document_id"])
            out[m["document_id"]] = (name, data, mime_of(name))
    for path in dict.fromkeys(p.get("sent") or []):
        try:
            f = app.pc.path(path)
            out[path] = (f.name, app.pc.bytes(f), mime_of(f.name))
        except Exception as exc:
            log.warning("%s nicht mitgeschickt: %s", path, exc)
    return list(out.values()), sorted(k for k in out if k.startswith("D") and k[1:].isdigit())


def open_approvals(app, p: dict) -> str:
    """Freigabefragen aus diesem Lauf. Nach dem „ja“ geht die Arbeit daran weiter."""
    from ..ops.approvals import ALL_AT_ONCE, approval_text
    waiting = [a for i in p.get("approvals") or [] if (a := app.approvals.get(i)) and a.decision == "pending"]

    def whole(a) -> bool:
        return a.operation.startswith("pc.") and not app.cfg.pc.ask
    for a in waiting:
        app.approvals.resume_after(a.approval_id, foreign=p.get("foreign", True), pc=whole(a))
    return "\n\n".join([*(approval_text(a, whole(a)) for a in waiting), *([f"Ein einfaches „ja“ oder „nein“ {ALL_AT_ONCE} {len(waiting)}, einzeln geht es mit dem Code."] if len(waiting) > 1 else [])])


def _deliver(app, p: dict, text: str) -> None:
    files, seen = files_of(app, p)
    text = "\n\n".join(x for x in (text, open_approvals(app, p)) if x)
    conv = app.sessions.get(p["conv_id"]) if p.get("conv_id") else None
    if conv:
        app.sessions.add(conv.conv_id, "assistant", text, {"announce": False, "actions": [
            {"op": "keep_working", "status": "erledigt", "text": title(p)}, *({"op": "edit_document", "status": "erledigt", "text": d} for d in seen)]})
    app.channels.notify_owner(text, push="STAN: Auftrag fertig", files=files, remember=conv is None)
