"""Aufträge zu Ende bringen: STAN arbeitet im Hintergrund an einem Auftrag, bis er fertig ist.

Eine Antwort im Chat hat eine Grenze: Arbeitsspeicher des Modells, Schritte, Zeit. Große Aufträge (viele Seiten sichten, alles
bewerten, ein Dokument daraus pflegen) passen da nicht hinein. Hier läuft der Auftrag in Runden, und der Arbeitsspeicher läuft mit: Jede Runde
sieht noch, was die vorige gelesen und getan hat. Wird der Platz knapp, schreibt das Modell auf, was es herausgefunden hat; Älteres geht, die letzten Schritte
bleiben im Wortlaut, dazu Auftrag, Notizbuch und ein Protokoll aller Aufrufe. Der Stand ist nach jedem Schritt gespeichert:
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
import re
import time
from collections import Counter

from ..llm.client import LLMUnavailable
from ..ops.work import Later
from ..util import addresses, cell, clip
from .round import Kind, NotYet, Round, urls_in

log = logging.getLogger("stan.job")

MANY_FILES = 6  # mehr einzelne PDFs auf einmal liest niemand auf dem Handy
# Es gibt keine Grenze für Zeit, Runden oder Schritte. Angehalten wird nur, wenn so viele Runden lang kein einziger Schritt ausgeführt werden konnte: Dann steht die Arbeit ohnehin
NOTHING_WORKS, IDLE_ROUNDS = 3, 2  # IDLE_ROUNDS: Ein Listeneintrag ohne Fortschritt macht dem nächsten Platz und kommt später noch einmal dran


def new_state(goal: str, *, talk: str = "", private: bool = False, foreign: bool = False, **more) -> dict:
    """Stand eines Laufs. Er wird mitgespeichert, also nur Schlichtes. foreign: Fremder Text (Web, Mail) ist im Spiel oder der Owner hat den Lauf nicht
    selbst gerade beauftragt. Dann gilt für Änderungen dieselbe Vorsicht wie im Gespräch nach dem Lesen einer Mail."""
    return {"goal": goal, "talk": talk, "urls": [], "notes": [], "todo": "", "log": [], "kept": [], "docs": [], "adressen": [], "round": 0, "private": private, "foreign": foreign,
            "started": time.time(), **more}


def start(app, goal: str, conv, *, notes: str = "", kept: list[str] = (), private: bool = False, foreign: bool = True, words: str = "", proof: str = "", later: bool = False, pc_free: bool = False, steps: list[dict] = ()) -> str:
    """Auftrag anlegen. Das Gespräch davor kommt mit: „mach das“ ist ohne es nicht zu verstehen. later: früher bestellt, da geht es inzwischen um anderes.
    words, proof: was der Owner wörtlich geschrieben hat und was bis dahin gelesen wurde. Nur daraus stammen Empfänger.
    steps: was im Gespräch dafür schon geschah, im Wortlaut. Der Auftrag macht damit weiter statt von vorn anzufangen."""
    talk = [f"{'Owner' if h['role'] == 'user' else 'STAN'}: {clip(h['content'], 900)}" for h in app.sessions.history(conv.conv_id, limit=8)] if conv and not later else []
    urls = set()
    for k in kept:  # Links aus dem Gespräch davor sind bekannt, nicht ausgedacht
        if r := app.db.one("SELECT text FROM tool_results WHERE id=? AND scope='owner'", (int(k[1:]),)):
            urls |= urls_in(r["text"])
    return app.ledger.add("job", new_state(goal, talk="\n".join(talk), private=private, foreign=foreign, pc_free=pc_free, urls=sorted(urls)[-1500:], conv_id=conv.conv_id if conv else None,
                                           notes=[notes] if notes else [], kept=list(kept), adressen=addresses(proof), words=words or goal, aufgeschrieben=True, neu=True,
                                           verlauf=[["user", "", "", 0], *([m["role"], m["content"], "", 0] for m in steps)] if steps else []), scope="owner", priority=4)


def add_remark(app, task_id: str, text: str) -> None:
    key = f"zusatz:{task_id}"
    with app.db.tx() as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps((cell(row["value"], []) if row else []) + [text], ensure_ascii=False)))


def go_on(app, approval_ids: list[str], said: str) -> set[str]:
    """Der Owner hat ja gesagt, und darauf hat ein Auftrag gewartet: Er selbst macht weiter, mit allem, was er schon gelesen und getan hat.
    Zurück kommen die Freigaben, um die sich damit ein Auftrag kümmert. Die übrigen kamen aus dem Gespräch, oder ihr Auftrag hatte nichts mehr offen."""
    runs: dict[str, list[str]] = {}
    for i in approval_ids:
        if r := app.db.one("SELECT value FROM meta WHERE key=?", (f"lauf:{i}",)):
            runs.setdefault(r["value"], []).append(i)
    text = f"Der Owner hat ja gesagt. Das kam dabei heraus, nicht noch einmal machen:\n{clip(said, 3000)}\nMach jetzt mit dem weiter, was darauf gewartet hat."
    return {i for task_id, ids in runs.items() if _again(app, task_id, ids, text) for i in ids}


def _again(app, task_id: str, ids: list[str], text: str) -> bool:
    task = app.ledger.get(task_id)
    if not task or "round" not in task.payload:
        return False
    if task.status not in ("done", "cancelled"):  # arbeitet noch, wartet oder hält an
        add_remark(app, task_id, text)
        if task.status == "blocked":
            app.ledger.resolve([task_id], "retry")
        return True
    p = task.payload
    p.update(idle=0, leer=0, checked=False, remarks=0, ansagen_da=0, approvals=[i for i in p.get("approvals") or [] if i not in ids], started=time.time(), said_n=0)
    for k in ("gegengeprüft", "gerügt", "said"):
        p.pop(k, None)
    with app.db.tx() as c:  # neuer Lauf, neue Ansage und die übrigen Freigaben dazu: ganz oder gar nicht
        new = app.ledger.add("job", p, scope="owner", priority=4)
        add_remark(app, new, text)
        c.execute("UPDATE meta SET value=? WHERE key LIKE 'lauf:%' AND value=?", (new, task_id))
    return True


def _remarks(app, task_id: str) -> list[str]:
    row = app.db.one("SELECT value FROM meta WHERE key=?", (f"zusatz:{task_id}",))
    return cell(row["value"], []) if row else []


def title(p: dict) -> str:
    return clip(" ".join(p["goal"].split()), 90, "")


FIRST_WORD_S = 600  # so lange darf es still sein, danach verdoppelt sich der Abstand (10, 20, 40 … Minuten)


def _still_here(app, p: dict) -> None:
    """Zwischenstand: Wer stundenlang nichts hört, hält den Auftrag für abgebrochen."""
    said, n = p.get("said") or p.get("started") or time.time(), p.get("said_n", 0)
    if time.time() - said < FIRST_WORD_S * 2 ** n:
        return
    if sum(e.get("state") in ("erledigt", "zurück") for e in ((p.get("unterlauf") or {}).get("run") or {}).get("stand") or []) >= 2:
        return  # mittendrin läuft eine Liste, die meldet sich selbst, mit „x von y“ und echter Restzeit
    p["said"], p["said_n"] = time.time(), n + 1
    made = [f"{k} {one if k == 1 else many}" for k, one, many in ((len(p["docs"]), "Datei", "Dateien"), (len(drafts_of(p)), "Mailentwurf", "Mailentwürfe")) if k]
    app.channels.notify_owner(f"Zwischenstand zu „{title(p)}“: Ich arbeite noch daran, " + (f"bisher {' und '.join(made)} angelegt oder geändert." if made else f"bisher {len(p['log'])} Schritte." + (f"\nNoch offen: {clip(p['todo'], 300, '')}" if p["todo"] else ""))
                              + (f"\nSeit {p['idle']} Runden kommt allerdings nichts Neues dazu. Ich versuche es weiter anders. Soll ich aufhören, sag „halt den Auftrag an“." if p.get("idle", 0) >= 4 else ""), remember=False)


def drafts_of(p: dict) -> list[str]:
    """Mailentwürfe, die in diesem Auftrag entstanden oder geändert sind."""
    return list(dict.fromkeys(h for x in p.get("did") or [] if x["op"] in ("mail_draft", "skill_run") for h in re.findall(r"\bENT\d+\b", x.get("text") or "")))


def odd_drafts(app, p: dict) -> list[str]:
    """Fehlt einem Entwurf der Anhang, den fast alle anderen aus demselben Auftrag haben, ist er dort vergessen worden."""
    from .flow import latest
    rows = {h: r for h in drafts_of(p) if (r := app.db.one("SELECT data FROM ext_refs WHERE handle=? AND kind='draft'", (h,)))}
    has = {h: {(latest(app, "owner", d) or {}).get("document_id") or d for d in cell(r["data"], {}).get("files") or []} for h, r in rows.items()}
    often = Counter(d for x in has.values() for d in x)
    return [f"{h}: Anhang {d} „{(app.documents.manifest('owner', d) or {}).get('title', d)}“ fehlt, bei den anderen ist er dabei"
            for h, x in has.items() for d, n in often.items() if len(has) >= 4 and n >= 0.75 * len(has) and d not in x]


def step(app, task, lease) -> str:
    """Eine Runde: „weiter“, „fertig“ oder „pause“. Bei pause bleibt der Stand, und „mach weiter“ setzt genau dort fort."""
    p = task.payload

    def heartbeat() -> None:  # vor jedem Schritt, also nie direkt vor dem fertigen Bericht
        app.ledger.heartbeat(lease, 1800)
        _still_here(app, p)

    p["auftrag"] = task.task_id
    if app.ledger.stop_wanted(task.task_id):
        _deliver(app, p, "Angehalten: " + title(p) + ("\n\nBis dahin:\n" + "\n".join(p["notes"]) if p["notes"] else ""), done=False, whole=False)
        return _paused(app, lease, p)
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

    d = round_(app, p, Kind(look=True), heartbeat, save, remarks, news, lambda: app.ledger.waiting(task.task_id))
    if d is None:
        heartbeat()
        app.selfcheck.review(p)
        save()
        return "weiter"
    gap = d.get("mängel") or []
    if not d.get("unfinished") and not p.get("gerügt") and (bad := _faulty(app, p, hard=False)):  # einmal zurück zum Ausbessern, was dann noch kaputt ist, bleibt hier
        p["gerügt"] = True
        gap += [f"{k} geht so nicht raus: {', '.join(x[:4])}. Mit edit_document beheben" for k, x in bad.items()]
    if gap and not d.get("forced"):
        p["notes"].append("Berichtsentwurf:\n" + clip(d["text"], 3000))
        p["todo"] = "Beim Gegencheck mit dem Auftrag fehlte noch: " + "; ".join(gap)
        save()
        return "weiter"
    if d.get("unfinished") or d.get("forced") and (gap or d.get("offen")):  # nicht fertig ist nicht fertig: Halbes geht nicht raus, und nichts davon geht verloren
        p["todo"] = "; ".join([*gap, *(d.get("offen") or [])]) or p["todo"]
        _deliver(app, p, d["text"] + (f"\n\nNoch offen: {clip(p['todo'], 800)}" if p["todo"] else ""), done=False, whole=not d.get("unfinished") and not gap)
        return _paused(app, lease, p)
    if not d.get("offen"):
        p["auftrag"] = ""  # nach dem „ja“ ist nichts mehr zu tun
    text = d["text"] + ("\n\nOffen geblieben:\n" + "\n".join(f"• {o}" for o in d["offen"]) if d.get("offen") else "")
    if len(_remarks(app, task.task_id)) > p.get("remarks", 0):  # kam während der letzten Runde dazu
        p["notes"].append("Berichtsentwurf vor der neuen Ansage:\n" + text)
        save()
        return "weiter"
    _deliver(app, p, text)
    if app.selfcheck.worth_learning(p):
        app.ledger.add("lessons", {"goal": p["goal"], "schritte": [x["z"] for x in p["log"][-90:]]}, priority=8, max_attempts=2, dedupe_key=f"lehren:{task.task_id}")
    return "fertig"


def _paused(app, lease, p: dict) -> str:
    """Beim Weitermachen zählen Runden und Leerlauf von vorn."""
    p.update(idle=0, leer=0, checked=False)
    app.ledger.save_payload(lease, p)
    return "pause"


def round_(app, p: dict, kind: Kind, heartbeat, save, remarks: list[str] = (), news=None, others=None) -> dict | None:
    """Eine Runde mit gesichertem Stand. Fertiger Bericht oder None, wenn es weitergeht. others: Wartet gerade etwas anderes? Dann endet die Runde früher."""
    if not app.llm.health().get("ok"):
        raise LLMUnavailable("Sprachmodell nicht bereit")
    p["round"] += 1
    log.info("Runde %d, bisher %d Schritte: %s", p["round"], len(p["log"]), title(p))
    last, began = p.get("leer", 0) >= NOTHING_WORKS or kind.moves_on and p.get("idle", 0) >= IDLE_ROUNDS, time.monotonic()
    try:
        d = Round(app, p, list(remarks), last, heartbeat, save, kind, news, others).work()
    except NotYet:  # hat nur für anderes Platz gemacht
        d = None
    except (Exception, Later):  # Modell belegt oder weg: Diese Runde zählt nicht, was sie herausgefunden hat, bleibt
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
        if (m := latest(app, "owner", d)) and not m.get("hidden") and m["document_id"] not in out:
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
        if p.get("auftrag"):
            with app.db.tx() as c:
                c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (f"lauf:{a.approval_id}", p["auftrag"]))
    return "\n\n".join([*(approval_text(a, whole(a)) for a in waiting), *([f"Ein einfaches „ja“ oder „nein“ {ALL_AT_ONCE} {len(waiting)}, einzeln geht es mit dem Code."] if len(waiting) > 1 else [])])


def bundled(files: list[tuple[str, bytes, str]], name: str) -> tuple[list[tuple[str, bytes, str]], str]:
    """Viele PDFs als eine Datei zum Durchlesen, und der Satz dazu."""
    from ..documents.pipeline import safe_filename
    pdfs = [f for f in files if f[0].lower().endswith(".pdf")]
    if len(pdfs) <= MANY_FILES:
        return files, ""
    try:
        whole = _bound(pdfs)
    except Exception as exc:  # eine davon ist kaputt oder verschlossen: dann eben einzeln
        log.warning("%s nicht zusammengefasst: %s", name, exc)
        return files, ""
    return [(safe_filename(f"{name} (alle {len(pdfs)}).pdf"), whole, "application/pdf"), *(f for f in files if f not in pdfs)], (
        "Zum Durchlesen hängen alle in einer Datei an, mit Inhaltsverzeichnis. Einzeln schicke ich sie dir auf Zuruf.")


def _bound(files: list[tuple[str, bytes, str]]) -> bytes:
    """Mehrere PDFs hintereinander, jedes mit seinem Namen im Inhaltsverzeichnis."""
    import pymupdf
    whole, marks = pymupdf.open(), []
    for name, data, _ in files:
        marks.append([1, name.rsplit(".", 1)[0], len(whole) + 1])
        whole.insert_pdf(pymupdf.open("pdf", data))
    whole.set_toc(marks)
    return whole.tobytes(garbage=3, deflate=True)


def _faulty(app, p: dict, hard: bool = True) -> dict[str, list[str]]:
    """Dateien dieses Auftrags, die so nicht rausgehen dürfen, egal womit sie gebaut wurden. hard=False: auch, was nur auffällt."""
    from ..documents.ops import unfit
    from .flow import latest
    now = dict.fromkeys(m["document_id"] for d in p["docs"] if (m := latest(app, "owner", d)) and not m.get("hidden"))  # Gelöschtes ist kein Mangel mehr
    return {d: bad for d in now if (bad := unfit(app, "owner", d) if hard else app.quality.file("owner", d))}


def _working_files(app, docs: list[str], report: str) -> list[str]:
    """Rohtexte (md, txt), die nur auf dem Weg zu den fertigen Dateien entstanden sind: Sie bleiben in den Dokumenten, geschickt werden sie nicht. Was der Bericht nennt, ist gemeint."""
    kinds = {d: (app.documents.manifest("owner", d) or {}) for d in docs}
    raw = [d for d, m in kinds.items() if str(m.get("filename") or "").lower().endswith((".md", ".txt"))]
    done = len(docs) > len(raw)
    return [d for d in raw if done and not re.search(rf"\b{d}\b", report) and str(kinds[d].get("title") or d) not in report]


def outgoing(app, p: dict, text: str, name: str, whole: bool = True) -> tuple[str, list, list[str]]:
    """Was von einem Lauf rausgeht, ob Auftrag oder wiederkehrende Aufgabe: der Bericht, die geprüften Dateien und ihre Kennungen. whole: Was daliegt, ist fertig. Halbfertiges geht nie mit, es sähe sonst aus wie das Ergebnis."""
    files, seen = files_of(app, p)
    if not whole:
        text += f"\n\nAngefangen, aber noch nicht fertig und deshalb nicht mitgeschickt: {', '.join(f[0] for f in files)}." if files else ""
        files = []
    elif bad := _faulty(app, p):
        files, seen = files_of(app, {**p, "docs": [d for d in seen if d not in bad]})
        text += "\n\nNicht mitgeschickt, weil so nicht zu gebrauchen:\n" + "\n".join(f"• {(app.documents.manifest('owner', d) or {}).get('title', d)} [{d}]: {', '.join(x[:3])}" for d, x in bad.items())
    if whole and (rough := _working_files(app, seen, text)):
        files, seen = files_of(app, {**p, "docs": [d for d in seen if d not in rough]})
    if whole and (missing := odd_drafts(app, p)):
        text += "\n\nBitte prüfen:\n" + "\n".join(f"• {x}" for x in missing)
    if whole and (odd := {d: x for d, x in _faulty(app, p, hard=False).items() if d in seen}):
        text += "\n\nBitte prüfen:\n" + "\n".join(f"• {(app.documents.manifest('owner', d) or {}).get('title', d)} [{d}]: {', '.join(x[:3])}" for d, x in odd.items())
    files, note = bundled(files, name)
    return "\n\n".join(x for x in (text, note) if x), files, seen


def _deliver(app, p: dict, text: str, done: bool = True, whole: bool = True) -> None:
    """Bericht an den Owner. done: Der Auftrag ist fertig, sonst hält er an."""
    text, files, seen = outgoing(app, p, text, title(p), whole)
    if not done:
        text += "\n\nDer Stand ist gespeichert. „Mach weiter“, und ich setze genau dort fort."
    text = "\n\n".join(x for x in (text, open_approvals(app, p)) if x)
    conv = app.sessions.get(p["conv_id"]) if p.get("conv_id") else None
    if conv:
        app.sessions.add(conv.conv_id, "assistant", text, {"announce": False, "actions": [
            {"op": "keep_working", "status": "erledigt", "text": title(p)}, *({"op": "edit_document", "status": "erledigt", "text": d} for d in seen)]})
    app.channels.notify_owner(text, push="STAN: Auftrag fertig" if done else "STAN: Auftrag angehalten", files=files, remember=conv is None)
