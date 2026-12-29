"""Schreibende Connector-Operationen – alle über den Executor (Audit, STOP, Freigaben).

Stufen (google.stage): read_only < drafts < confirmed_writes.
- mail.draft            ab „drafts“, ohne Freigabe (Entwurf liegt nur im eigenen Postfach)
- mail.send             ab „confirmed_writes“, IMMER mit Freigabe, Vorschau zeigt Empfänger + vollständigen Inhalt
- calendar.create/update/delete  ab „confirmed_writes“, ohne Freigabe, wenn der Owner es beauftragt hat (google.confirm_events: true fragt immer)
- mail.import_attachment lokal (Quarantäne-Pipeline), ohne Freigabe
- web.search            Freigabe nur, wenn die Suchanfrage persönliche Begriffe enthält (Blueprint §17)
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

import httpx

from ..documents.ops import unfit
from ..ops.executor import ExternalUncertain, Operation, OperationError, OpResult
from ..ops.journal import fixed
from ..ops.trust import DIRECT, LEVEL, ORDERED, below
from ..services.reminders import RECUR, repeat_de
from ..util import BERLIN, payload_hash
from .google import CAL_MODE, GoogleError, GoogleUncertain, build_times, fmt_when
from .web import WebError


def _event_approval(app, a, scope, role):
    """Vom Owner beauftragt: sofort, auch nach dem Lesen einer Mail („trag den Termin aus der Mail ein“). Gelöschte Termine liegen 30 Tage im Papierkorb."""
    return app.cfg.google.confirm_events or below(ORDERED)(app, a, scope, role)


STAGES = ["disconnected", "read_only", "drafts", "confirmed_writes"]
HANDLE = {"type": "string", "pattern": r"^(M|ENT|K)\d{1,7}$"}
HHMM = {"type": "string", "pattern": r"^([01]\d|2[0-3]):[0-5]\d$"}
DATE = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}


def _need(app, stage: str) -> None:
    cur = app.cfg.google.stage if app.cfg.google.enabled else "disconnected"
    if STAGES.index(cur) < STAGES.index(stage):
        raise OperationError(f"Google-Stufe „{cur}“ erlaubt das nicht (benötigt „{stage}“, stan.yaml google.stage)")


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except (httpx.TimeoutException, httpx.NetworkError, GoogleUncertain) as exc:
        raise ExternalUncertain(f"Verbindung zu Google unterbrochen: {exc}") from exc
    except GoogleError as exc:
        raise OperationError(str(exc)) from exc


_NOTES = re.compile(r"KEIN_ENTWURF|\[[^\]\n]{0,80}(?:prüf|einfüg|name|datum|ergänz|todo)[^\]\n]{0,80}\]|\bTODO\b|BITTE PRÜFEN|\b(?:vorher|erst|noch)\b[^.\n]{0,40}\bmit \w+ (?:prüfen|abklären|klären|abstimmen)\b|"
                    r"\([^)\n]{0,60}\b(?:prüfen|abklären|klären)\b[^)\n]{0,40}\)|^\s*(?:notiz|interner hinweis|gedanken?|anmerkung)\s*:", re.I | re.M)


def draft_problem(body: str) -> str | None:
    """Interne Notizen oder Platzhalter im Mailtext -> so darf kein Entwurf entstehen."""
    m = _NOTES.search(body or "")
    if m:
        return f"enthält eine interne Notiz oder einen Platzhalter: „{m.group(0).strip()[:60]}“"
    from ..services.quality import hard
    return f"ist so nicht zu verschicken: {', '.join(bad[:3])}" if (bad := hard(body or "")) else None


# ---------------- Mail ----------------
def _draft(app, a, scope):
    _need(app, "drafts")
    if not a.get("draft") and not a.get("body") and not a.get("forward"):
        raise OperationError("Es fehlt der Text (body)")
    bad = draft_problem(a["body"]) if a.get("body") else ""
    if bad:
        raise OperationError(f"Entwurf {bad}. Schreibe nur die fertige Mail; offene Fragen an den Owner im Chat stellen.")
    ids = list(dict.fromkeys(a.get("attachments") or []))
    files = []
    for d in ids:
        try:
            files.append(app.documents.original(scope, d))
        except (ValueError, OSError) as exc:
            raise OperationError(f"Anhang {d}: {exc}") from exc
        if bad := unfit(app, scope, d):
            raise OperationError(f"Anhang {d} ist so nicht zu verschicken: {', '.join(bad[:4])}. Erst mit edit_document beheben, dann die neue Fassung anhängen")
    if a.get("draft"):  # vorhandenen Entwurf ändern: was nicht genannt ist, bleibt, auch was der Owner in Gmail daran geändert hat
        info = _call(app.google.draft_update, a["draft"], to=a.get("to") or None, cc=a.get("cc"), subject=a.get("subject") or None, body=a.get("body") or None,
                     files=files if "attachments" in a else None, file_ids=ids, reply_handle=a.get("reply_to"))
    else:
        info = _call(app.google.draft_create, a.get("to", ""), a.get("subject", ""), a.get("body", ""), a.get("reply_to"), a.get("cc"), files, ids, a.get("forward"))
    names = info.get("alle_anhänge", [n for n, _ in files])
    return OpResult({"entwurf": info["handle"], "an": info["to"] or "(noch leer – Adresse in Gmail eintragen oder mir nennen)",
                     **({"cc": info["cc"]} if info.get("cc") else {}), "betreff": info["subject"], **({"anhänge": names} if names else {}),
                     **({"abgehängt": info["entfernt"]} if info.get("entfernt") else {})},
                    target_ref=f"gmail:draft:{info['handle']}")


def _draft_there(app, a, scope, since):
    if a.get("draft"):  # Ändern: zweimal dasselbe ist wie einmal
        return None
    for d in app.google.drafts(40)[0]:  # die Frage kommt manchmal erst spät, inzwischen liegen andere davor
        if (_same(d["body"], a["body"]) if not a.get("forward") else f"Betreff: {app.google.resolve(a['forward'], 'mail')[1].get('subject', '')}" in d["body"]) and (not a.get("to") or a["to"] in d["to"]):
            return {"entwurf": d["handle"], "an": d["to"] or "(noch leer)", "betreff": d["subject"], **({"anhänge": d["attachments"]} if d["attachments"] else {})}
    return None


def _same(a: str, b: str) -> bool:
    return " ".join(a.split()) == " ".join(b.split())


def _draft_describe(app, a, scope):
    if a.get("forward"):
        return f"Gmail-Entwurf an {a.get('to') or '?'}", f"An: {a.get('to') or '?'}\nWeiterleitung von {a['forward']}\n\n{a.get('body', '')}"
    tgt = a.get("to") or (f"Antwort auf {a['reply_to']}" if a.get("reply_to") else "?")
    return f"Gmail-Entwurf an {tgt}", f"An: {tgt}\nBetreff: {a.get('subject', '')}\n\n{a.get('body') or '(Text bleibt)'}"


def _send_describe(app, a, scope):
    try:
        d = app.google.draft_get(a["draft"])
    except Exception as exc:  # Vorschau muss den echten Inhalt zeigen – sonst keine Freigabe
        raise OperationError(f"Entwurf {a['draft']} nicht lesbar: {exc}") from exc
    if not d["to"]:
        raise OperationError(f"In {a['draft']} fehlt der Empfänger")
    cc = f"\nCc: {d['cc']}" if d["cc"] else ""
    if d["attachments"]:
        cc += "\nAnhänge: " + ", ".join(d["attachments"])
    return (f"Mail senden an {d['to']}: {d['subject']}",
            f"An: {d['to']}{cc}\nBetreff: {d['subject']}\n\n{d['body']}")


def _send_state(app, a, scope):
    d = app.google.draft_get(a["draft"])
    return f"gmail:draft:{a['draft']}", payload_hash({k: d[k] for k in ("to", "cc", "subject", "body", "attachments")})


def _send(app, a, scope):
    _need(app, "confirmed_writes")
    res = _call(app.google.draft_send, a["draft"])
    return OpResult({"gesendet": True, **res}, target_ref=f"gmail:sent:{res.get('message_id')}")


def _sent(app, a, scope, since):
    return {"gesendet": True} if app.google.draft_gone(a["draft"]) else False


def _trash_describe(app, a, scope):
    lines = []
    for h in a["mails"]:
        try:
            _, d = app.google.resolve(h, "mail")
        except Exception as exc:
            raise OperationError(f"Mail {h} unbekannt: {exc}") from exc
        lines.append(f"{h}: {str(d.get('from', '?'))[:40]} – {str(d.get('subject', ''))[:70]}")
    return (f"{len(lines)} Mail(s) in den Papierkorb verschieben",
            "\n".join(lines) + "\n\nPapierkorb: 30 Tage rückholbar, nichts wird endgültig gelöscht.")


def _trash(app, a, scope):
    _need(app, "confirmed_writes")
    done, failed = _call(app.google.mails_trash, a["mails"])
    if not done and failed:
        raise OperationError(failed[0])
    return OpResult({"im_papierkorb": len(done), "fehler": failed}, target_ref="gmail:trash")


def _mark(app, a, scope):
    _need(app, "drafts")
    add, remove = [], []
    for key, label, yes in (("gelesen", "UNREAD", False), ("posteingang", "INBOX", True), ("stern", "STARRED", True)):
        if a.get(key) is not None:
            (add if a[key] is yes else remove).append(label)
    if a.get("label"):
        add.append(_call(app.google.label_id, a["label"], True))
    if a.get("label_weg"):
        remove.append(_call(app.google.label_id, a["label_weg"]))
    if not add and not remove:
        raise OperationError("Es fehlt, was geändert werden soll (gelesen, posteingang, stern, label, label_weg)")
    n = _call(app.google.mail_mark, a["mails"], add, remove)
    return OpResult({"geändert": n}, target_ref="gmail:labels")


def _mark_describe(app, a, scope):
    what = {"gelesen": ("als gelesen markieren", "als ungelesen markieren"), "posteingang": ("in den Posteingang zurück", "archivieren"), "stern": ("mit Stern", "Stern entfernen")}
    do = [w[0] if a[k] else w[1] for k, w in what.items() if a.get(k) is not None] + [f"Label „{a[k]}“ {w}" for k, w in (("label", "dazu"), ("label_weg", "weg")) if a.get(k)]
    return f"{len(a['mails'])} Mail(s): {', '.join(do)}", ", ".join(a["mails"])


def _draft_delete_describe(app, a, scope):
    d = _call(app.google.draft_get, a["draft"])
    return f"Entwurf {a['draft']} löschen", f"An: {d['to'] or '-'}\nBetreff: {d['subject'] or '-'}\n\n{d['body'][:600]}\n\nMit „mach das rückgängig“ kommt er wieder."


def _draft_delete(app, a, scope):
    _call(app.google.draft_delete, a["draft"])
    return OpResult({"gelöscht": a["draft"]}, target_ref="gmail:drafts")


ADDR = {"type": "string", "pattern": r"^[^\s\"<>]{3,200}@[^\s\"<>]{3,200}$"}
MAX_SWEEP = 1000


def _sweep_ids(app, senders):
    per = {}
    for s in senders:
        per[s] = _call(app.google.sender_ids, s, 500)
    return per


def _trash_senders_describe(app, a, scope):
    per = _sweep_ids(app, a["senders"])
    total = sum(len(v) for v in per.values())
    if not total:
        raise OperationError("Keine passenden Werbemails im Posteingang gefunden")
    lines = [f"{s}: {len(v)} Mails" for s, v in sorted(per.items(), key=lambda kv: -len(kv[1])) if v]
    return (f"{total} Werbemails von {len(lines)} Absendern in den Papierkorb",
            "\n".join(lines) + "\n\nNur Posteingang, ohne markierte/wichtige Mails (Kategorie Werbung/Social/Abmelde-Link). "
            "Papierkorb: 30 Tage rückholbar, nichts wird endgültig gelöscht.")


def _trash_senders(app, a, scope):
    _need(app, "confirmed_writes")
    ids = fixed("mails", lambda: [i for v in _sweep_ids(app, a["senders"]).values() for i in v][:MAX_SWEEP])
    if not ids:
        raise OperationError("Keine passenden Werbemails im Posteingang gefunden")
    n = _call(app.google.trash_ids, ids)
    return OpResult({"im_papierkorb": n}, target_ref="gmail:trash")


def _import_att(app, a, scope):
    info = _call(app.google.mail_get, a["mail"])
    att = next((x for x in info["attachments"] if x["filename"] == a["filename"]), None)
    if not att:
        raise OperationError(f"Anhang {a['filename']} nicht in {a['mail']}. Dort liegen: {', '.join(x['filename'] for x in info['attachments']) or 'keine Anhänge'}")
    if att["size"] > app.cfg.whatsapp.max_media_mb * 1024 * 1024:
        raise OperationError("Anhang zu groß")
    data = _call(app.google.attachment, a["mail"], att)
    qref = app.documents.receive(scope, att["filename"], data, {"channel": "gmail", "mail": a["mail"],
                                                                "from": info["from"]})
    res = app.executor.run("document.ingest", {"quarantine_ref": qref}, scope=scope, role="system")
    if not res.ok:
        if not app.cfg.pc.enabled or scope != "owner":
            raise OperationError(res.message)
        path = app.pc.keep(att["filename"], data)
        return OpResult({"datei": att["filename"], "liegt_unter": str(path), "hinweis": f"Selbst lesen geht nicht ({res.message}), mit pc_shell und pc_read weiter"})
    return OpResult(res.data, target_ref=f"document:{res.data['document_id']}")


# ---------------- Kalender ----------------
def _event_body(a: dict) -> tuple[dict, dict]:
    t = build_times(a["date"], a.get("start"), a.get("end"), a.get("duration_min"))
    body = {"summary": a["title"], "start": t["start"], "end": t["end"]}
    if a.get("location"):
        body["location"] = a["location"]
    if a.get("description"):
        body["description"] = a["description"]
    if a.get("reminder_min") is not None:
        body["reminders"] = {"useDefault": False, "overrides": [{"method": "popup", "minutes": a["reminder_min"]}]}
    if a.get("repeat"):
        rule = {"daily": "FREQ=DAILY", "weekdays": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "weekly": "FREQ=WEEKLY",
                "biweekly": "FREQ=WEEKLY;INTERVAL=2", "monthly": "FREQ=MONTHLY", "yearly": "FREQ=YEARLY"}[a["repeat"]]
        if (n := a.get("alle") or 1) > 1 and a["repeat"] != "weekdays":
            rule = rule.replace(";INTERVAL=2", "") + f";INTERVAL={n * (2 if a['repeat'] == 'biweekly' else 1)}"
        if a.get("repeat_until"):
            rule += ";UNTIL=" + a["repeat_until"].replace("-", "") + ("" if t["_all_day"] else "T215959Z")
        body["recurrence"] = [f"RRULE:{rule}"]
    return body, t


def _when_text(t: dict) -> str:
    if t["_all_day"]:
        last = date.fromisoformat(t["end"]["date"]) - timedelta(days=1)
        if last > t["_from"].date():
            return f"{t['_from']:%d.%m.%Y} bis {last:%d.%m.%Y} (ganztägig)"
        return fmt_when(t["_from"], True)
    return f"{fmt_when(t['_from'])} bis {t['_to'].strftime('%H:%M')}" + (
        f" (am {t['_to'].strftime('%d.%m.')})" if t["_to"].date() != t["_from"].date() else "")


def _create_describe(app, a, scope):
    try:
        _, t = _event_body(a)
    except ValueError as exc:
        raise OperationError(f"Ungültige Zeitangabe: {exc}") from exc
    extra = "".join(f"\n{k}: {a[f]}" for k, f in (("Ort", "location"), ("Notiz", "description")) if a.get(f))
    if a.get("repeat"):
        extra += f"\nWiederholung: {repeat_de(a['repeat'], a.get('alle'), a.get('repeat_until'))}"
    return f"Termin eintragen: {a['title']} – {_when_text(t)}", f"Titel: {a['title']}\nWann: {_when_text(t)}{extra}"


def _create(app, a, scope):
    _need(app, "confirmed_writes")
    try:
        body, _ = _event_body(a)
    except ValueError as exc:
        raise OperationError(str(exc)) from exc
    # nicht doppelt anlegen: gleicher Titel zur gleichen Zeit ist schon da
    t = build_times(a["date"], a.get("start"), a.get("end"), a.get("duration_min"))
    there = fixed("schon da", lambda: _call(app.google.events, t["_from"], t["_to"]))
    for ev in there:
        if ev["title"].strip().lower() == a["title"].strip().lower() and datetime.fromisoformat(ev["start"]) == t["_from"]:
            return OpResult({"termin": ev["handle"], "wann": ev["when"], "titel": ev["title"], "hinweis": "stand schon im Kalender"},
                            target_ref=f"gcal:{ev['handle']}")
    info = _call(app.google.event_create, body)
    return OpResult({"termin": info["handle"], "wann": info["when"],
                     "titel": info["title"], **_beside(there, t, info), **({"wiederholung": repeat_de(a["repeat"], a.get("alle"), a.get("repeat_until"))} if a.get("repeat") else {})},
                    target_ref=f"gcal:{info['handle']}")


def _beside(events: list[dict], t: dict, mine: dict) -> dict:
    """Was zur selben Zeit schon im Kalender steht. Ganztägiges (Urlaub, Geburtstag) steht einem Termin nicht im Weg."""
    if t["_all_day"]:
        return {}
    other = [f"{e['title']} ({e['when']})" for e in events if not e["all_day"] and e["handle"] != mine["handle"]
             and datetime.fromisoformat(e["start"]) < t["_to"] and datetime.fromisoformat(e["end"]) > t["_from"]]
    return {"gleichzeitig": other} if other else {}


TIMES = ("date", "start", "end", "duration_min")


def _moved(cur: dict, a: dict) -> dict | None:
    """Zeitangaben einer Änderung mit dem bisherigen Termin ergänzen: Was nicht genannt ist (Tag, Uhrzeit, Dauer), bleibt."""
    if not any(a.get(k) for k in TIMES):
        return None
    t = {k: a[k] for k in TIMES if a.get(k)}
    s, e = datetime.fromisoformat(cur["start"]), datetime.fromisoformat(cur["end"])
    if cur["all_day"]:
        t.setdefault("date", s.date().isoformat())
        if "start" not in t and "end" not in t:  # mehrtägig bleibt mehrtägig (Google zählt den Endtag exklusiv)
            t["end"] = (date.fromisoformat(t["date"]) + (e.date() - s.date()) - timedelta(days=1)).isoformat()
        return t
    s, e = s.astimezone(BERLIN), e.astimezone(BERLIN)
    t.setdefault("date", s.date().isoformat())
    t.setdefault("start", s.strftime("%H:%M"))
    if "end" not in t:
        t.setdefault("duration_min", int((e - s).total_seconds() // 60))
    return t


DAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def _target(app, a: dict) -> tuple[dict, dict | None, dict]:
    """(betroffener Termin, neue Zeiten, zusätzliche Felder). Mit serie=true ist es der Grundtermin: Wird der genannte Termin um zwei Tage verschoben,
    verschiebt sich die ganze Serie um zwei Tage."""
    cur = _call(app.google.event_get, a["event"])
    times = _moved(cur, a)
    if not (a.get("serie") and cur["series"]):
        return cur, times, {}
    main, more = _call(app.google.series, cur), {}
    if times:
        shift = (date.fromisoformat(times["date"]) - datetime.fromisoformat(cur["start"]).astimezone(BERLIN).date()).days
        day = datetime.fromisoformat(main["start"]).astimezone(BERLIN).date() + timedelta(days=shift)
        if len(times.get("end") or "") == 10:  # mehrtägig: Enddatum mitschieben
            times["end"] = (day + (date.fromisoformat(times["end"]) - date.fromisoformat(times["date"]))).isoformat()
        times["date"] = day.isoformat()
        if shift % 7:  # steht der Wochentag in der Regel, muss er mit
            more["recurrence"] = [re.sub(r"BYDAY=([A-Z,]+)", lambda m: "BYDAY=" + ",".join(DAYS[(DAYS.index(d) + shift) % 7] for d in m.group(1).split(",") if d in DAYS), r)
                                  for r in main["recurrence"]]
    return main, times, more


def _update_describe(app, a, scope):
    cur, times, _ = _target(app, a)
    changes = {k: v for k, v in a.items() if k != "event"}
    new_when = ""
    if times:
        try:
            _, t = _event_body({"title": cur["title"], **times})
            new_when = _when_text(t)
        except ValueError as exc:
            raise OperationError(f"Ungültige Zeitangabe: {exc}") from exc
    lines = [f"Termin {a['event']}: {cur['title']} ({cur['when']})" + (", ganze Serie" if a.get("serie") and cur["recurrence"] else "")]
    if new_when:
        lines.append(f"Neu: {new_when}")
    for k in ("title", "location", "description"):
        if k in changes:
            lines.append(f"{ {'title': 'Titel', 'location': 'Ort', 'description': 'Notiz'}[k]}: {changes[k]}")
    if a.get("reminder_min") is not None:
        lines.append(f"Erinnerung: {a['reminder_min']} Minuten vorher")
    return f"Termin ändern: {cur['title']}", "\n".join(lines)


def _event_state(app, a, scope):
    cur = app.google.event_get(a["event"])
    return f"gcal:{a['event']}", payload_hash({"etag": cur["etag"]})


def _update(app, a, scope):
    _need(app, "confirmed_writes")
    cur, times, body = fixed("ziel", lambda: _target(app, a))  # verschoben wird ab dem Stand vor dem ersten Anlauf, nicht noch einmal
    if a.get("title"):
        body["summary"] = a["title"]
    if "location" in a:
        body["location"] = a["location"]
    if "description" in a:
        body["description"] = a["description"]
    if a.get("reminder_min") is not None:
        body["reminders"] = {"useDefault": False, "overrides": [{"method": "popup", "minutes": a["reminder_min"]}]}
    if times:
        try:
            b, when = _event_body({"title": cur["title"], **times})
        except ValueError as exc:
            raise OperationError(str(exc)) from exc
        # das jeweils andere Feld ausdrücklich leeren, sonst lehnt Google den Wechsel ganztägig <-> mit Uhrzeit ab
        body["start"], body["end"] = ({"date": None, "dateTime": None, **b[k]} for k in ("start", "end"))
    if not body:
        raise OperationError("Keine Änderung angegeben")
    info = _call(app.google.event_patch, cur["handle"], body)
    beside = _beside(_call(app.google.events, when["_from"], when["_to"]), when, info) if times else {}
    return OpResult({"termin": info["handle"], "wann": info["when"], "titel": info["title"], **beside, **_untold(info)}, target_ref=f"gcal:{a['event']}")


def _delete_describe(app, a, scope):
    cur, whole = _call(app.google.event_get, a["event"]), ""
    if a.get("serie") and cur["series"]:
        whole = ", ganze Serie"
    return f"Termin löschen: {cur['title']} ({cur['when']}{whole})", f"Löschen: {cur['title']}\nWann: {cur['when']}{whole}"


def _delete(app, a, scope):
    _need(app, "confirmed_writes")
    cur = fixed("termin", lambda: _call(app.google.event_get, a["event"]))
    gone = fixed("grundtermin", lambda: _call(app.google.series, cur)) if a.get("serie") else cur
    _call(app.google.event_delete, gone["handle"])
    return OpResult({"gelöscht": a["event"], "titel": cur["title"], "wann": cur["when"], **({"umfang": "ganze Serie"} if gone["handle"] != cur["handle"] else
                                                                                            {"umfang": "nur dieser eine Termin der Serie"} if cur["series"] else {}), **_untold(cur)}, target_ref=f"gcal:{a['event']}")


# ---------------- Gäste ----------------
def _guests(info: dict) -> str:
    return ", ".join(f"{g['name']} ({g['answer']})" for g in info["guests"])


def _untold(info: dict) -> dict:
    """Google sagt Gästen von einer Änderung nichts, solange man es nicht will. Wer davon wissen muss, entscheidet der Owner."""
    return {"gäste": _guests(info), "hinweis": "Die Gäste wissen davon noch nichts. Bescheid geben ginge mit mail_draft"} if info["guests"] else {}


def _invite_describe(app, a, scope):
    cur = _call(app.google.event_get, a["event"])
    who = [f"{word}: {', '.join(a[k])}" for k, word in (("einladen", "Einladen"), ("ausladen", "Ausladen")) if a.get(k)]
    if not who:
        raise OperationError("Wen einladen oder ausladen?")
    return f"{'; '.join(who)} zu {cur['title']} ({cur['when']})", "\n".join([f"Termin: {cur['title']}", f"Wann: {cur['when']}", *([f"Ort: {cur['location']}"] if cur["location"] else []), *who, "Google schreibt ihnen eine Mail."])


def _invite(app, a, scope):
    _need(app, "confirmed_writes")
    info = _call(app.google.event_guests, a["event"], a.get("einladen") or [], a.get("ausladen") or [])
    return OpResult({"termin": info["handle"], "titel": info["title"], "wann": info["when"], "gäste": _guests(info)}, target_ref=f"gcal:{a['event']}")


def _told(app, a, scope, since):
    """Steht die Gästeliste (oder die eigene Antwort) schon so da? Dann ging die Mail an die anderen raus."""
    info = app.google.event_get(a["event"])
    have = {g["mail"].lower() for g in info["guests"]}
    if "antwort" in a:
        return {"termin": info["handle"], "titel": info["title"], "wann": info["when"], "deine_antwort": info["mine"]} if info["mine"] == a["antwort"] else False
    done = all(x.lower() in have for x in a.get("einladen") or []) and not any(x.lower() in have for x in a.get("ausladen") or [])
    return {"termin": info["handle"], "titel": info["title"], "wann": info["when"], "gäste": _guests(info)} if done else False


def _answer_describe(app, a, scope):
    cur = _call(app.google.event_get, a["event"])
    return f"Einladung mit „{a['antwort']}“ beantworten: {cur['title']} ({cur['when']})", f"Termin: {cur['title']}\nWann: {cur['when']}\nAntwort: {a['antwort']}"


def _answer(app, a, scope):
    _need(app, "confirmed_writes")
    info = _call(app.google.event_guests, a["event"], answer=a["antwort"])
    return OpResult({"termin": info["handle"], "titel": info["title"], "wann": info["when"], "deine_antwort": info["mine"]}, target_ref=f"gcal:{a['event']}")


# ---------------- Websuche ----------------
def _search_needs_approval(app, a, scope, role):
    return bool(app.web.personal_terms(a["query"])) and LEVEL.get() < DIRECT


def _search_describe(app, a, scope):
    terms = app.web.personal_terms(a["query"])
    return (f"Websuche mit persönlichen Begriffen: {a['query']}",
            f"Suchanfrage: {a['query']}\nPersönliche Begriffe: {', '.join(terms)}\n"
            "Die Anfrage geht über SearXNG an externe Suchmaschinen.")


def _search(app, a, scope):
    try:
        return OpResult({"treffer": app.web.search(a["query"], a.get("max", 6), a.get("seite", 1))})
    except WebError as exc:
        raise OperationError(str(exc)) from exc
    except httpx.HTTPError as exc:
        raise OperationError(f"Websuche nicht erreichbar: {exc}") from exc


def _gh_search(app, a, scope):
    from .github import GitHubError
    try:
        return OpResult({"repos": app.github.search(a["query"], a.get("max", 6))})
    except (GitHubError, httpx.HTTPError) as exc:
        raise OperationError(f"GitHub-Suche: {exc}") from exc


def _gh_describe(app, a, scope):
    terms = app.web.personal_terms(a["query"])
    return (f"GitHub-Suche mit persönlichen Begriffen: {a['query']}",
            f"Suchanfrage: {a['query']}\nPersönliche Begriffe: {', '.join(terms)}\nDie Anfrage geht an api.github.com.")


MODE_DE = {"voll": "wie deinen eigenen behandeln", "ansehen": "nur auf Nachfrage ansehen, ohne Erinnerungen", "ignorieren": "ganz ignorieren"}


def _calendar_mode(app, a, scope):
    try:
        c = app.google.set_calendar(a["kalender"], a["modus"])
    except GoogleError as exc:
        raise OperationError(str(exc)) from exc
    return OpResult({"kalender": c["name"], "modus": c["modus"], "gilt": f"dauerhaft: {MODE_DE[c['modus']]}"}, target_ref=f"kalender:{c['id']}")


def register(ex) -> None:
    ex.register(Operation("github.search", {"type": "object", "additionalProperties": False, "required": ["query"],
                                            "properties": {"query": {"type": "string", "minLength": 2, "maxLength": 200},
                                                           "max": {"type": "integer", "minimum": 1, "maximum": 10}}},
                          _gh_search, roles={"owner", "runtime", "system"}, approval=_search_needs_approval,
                          describe=_gh_describe, side_effects=["Suchanfrage an api.github.com"]))
    ex.register(Operation("mail.draft", {
        "type": "object", "additionalProperties": False,
        "properties": {"to": {"type": "string", "maxLength": 500}, "cc": {"type": "string", "maxLength": 500},
                       "subject": {"type": "string", "maxLength": 300}, "body": {"type": "string", "minLength": 1, "maxLength": 20000},
                       "reply_to": HANDLE, "forward": HANDLE, "draft": HANDLE,
                       "attachments": {"type": "array", "maxItems": 15, "items": {"type": "string", "pattern": r"^D\d+$"}}}},
        _draft, roles={"owner", "runtime", "system"}, external=True, describe=_draft_describe, applied=_draft_there,
        steps_of=lambda a, r: [] if a.get("draft") else [{"art": "entwurf", "griff": r["entwurf"], "vorher": None, "nachher": True, "info": {}}], about=lambda a: a.get("draft") and f"entwurf:{a['draft']}",
        side_effects=["Entwurf im eigenen Gmail-Postfach"]))
    ex.register(Operation("mail.send", {
        "type": "object", "additionalProperties": False, "required": ["draft"], "properties": {"draft": HANDLE}},
        _send, roles={"owner", "runtime", "system"}, approval="always", external=True, applied=_sent, describe=_send_describe,
        target_state=_send_state, about=lambda a: a.get("draft") and f"entwurf:{a['draft']}", side_effects=["externe E-Mail"]))
    ex.register(Operation("mail.draft_delete", {
        "type": "object", "additionalProperties": False, "required": ["draft"], "properties": {"draft": {"type": "string", "pattern": r"^ENT\d{1,7}$"}}},
        _draft_delete, roles={"owner", "runtime"}, approval=below(ORDERED), external=True, repeatable=True, describe=_draft_delete_describe, about=lambda a: a.get("draft") and f"entwurf:{a['draft']}",
        side_effects=["Gmail-Entwurf löschen"]))
    ex.register(Operation("mail.mark", {
        "type": "object", "additionalProperties": False, "required": ["mails"],
        "properties": {"mails": {"type": "array", "minItems": 1, "maxItems": 100, "items": {"type": "string", "pattern": r"^M\d{1,7}$"}},
                       **{k: {"type": "boolean"} for k in ("gelesen", "posteingang", "stern")},
                       **{k: {"type": "string", "minLength": 1, "maxLength": 80} for k in ("label", "label_weg")}}},
        _mark, roles={"owner", "runtime"}, approval=below(ORDERED), external=True, repeatable=True, describe=_mark_describe, side_effects=["Labels im eigenen Gmail-Postfach"]))
    ex.register(Operation("mail.trash", {
        "type": "object", "additionalProperties": False, "required": ["mails"],
        "properties": {"mails": {"type": "array", "minItems": 1, "maxItems": 100, "items": {"type": "string", "pattern": r"^M\d{1,7}$"}}}},
        _trash, roles={"owner", "runtime"}, approval=below(ORDERED), external=True, repeatable=True, describe=_trash_describe,
        side_effects=["Mails in den Gmail-Papierkorb"]))
    ex.register(Operation("mail.trash_senders", {
        "type": "object", "additionalProperties": False, "required": ["senders"],
        "properties": {"senders": {"type": "array", "minItems": 1, "maxItems": 100, "items": ADDR}}},
        _trash_senders, roles={"owner", "runtime"}, approval="always", external=True, repeatable=True,
        describe=_trash_senders_describe, side_effects=["Werbemails in den Gmail-Papierkorb"]))
    ex.register(Operation("mail.import_attachment", {
        "type": "object", "additionalProperties": False, "required": ["mail", "filename"],
        "properties": {"mail": HANDLE, "filename": {"type": "string", "minLength": 1, "maxLength": 255}}},
        _import_att, roles={"owner", "runtime"}, side_effects=["Dokument-Import"]))
    ev = {"title": {"type": "string", "minLength": 1, "maxLength": 300}, "date": DATE, "start": HHMM, "end": {
        "type": "string", "pattern": r"^(([01]\d|2[0-3]):[0-5]\d|\d{4}-\d{2}-\d{2})$"},
        "duration_min": {"type": "integer", "minimum": 5, "maximum": 1440},
        "location": {"type": "string", "maxLength": 300}, "description": {"type": "string", "maxLength": 4000},
        "reminder_min": {"type": "integer", "minimum": 0, "maximum": 10080},
        "repeat": {"enum": RECUR}, "alle": {"type": "integer", "minimum": 1, "maximum": 99}, "repeat_until": DATE}
    ex.register(Operation("calendar.mode", {"type": "object", "additionalProperties": False, "required": ["kalender", "modus"],
                                            "properties": {"kalender": {"type": "string", "minLength": 1, "maxLength": 200}, "modus": {"enum": list(CAL_MODE)}}},
                          _calendar_mode, roles={"owner", "runtime"}, approval=below(ORDERED), describe=lambda app, a, s: (f"Kalender „{a['kalender']}“ {MODE_DE[a['modus']]}", "Gilt, bis du etwas anderes sagst."),
                          about=lambda a: f"kalender:{a['kalender'].lower()}", side_effects=["Einstellung"]))
    ex.register(Operation("calendar.create", {"type": "object", "additionalProperties": False,
                                              "required": ["title", "date"], "properties": ev},
                          _create, roles={"owner", "runtime", "system"}, approval=_event_approval, external=True, repeatable=True,  # schaut selbst nach, ob er schon steht
                          describe=_create_describe, side_effects=["Google-Kalender schreiben"]))
    ex.register(Operation("calendar.update", {"type": "object", "additionalProperties": False, "required": ["event"],
                                              "properties": {"event": HANDLE, **{k: v for k, v in ev.items()
                                                                                         if k not in ("repeat", "alle", "repeat_until")}, "serie": {"type": "boolean"}}},
                          _update, roles={"owner", "runtime"}, approval=_event_approval, external=True, repeatable=True,
                          describe=_update_describe, target_state=_event_state, side_effects=["Google-Kalender ändern"]))
    ex.register(Operation("calendar.delete", {"type": "object", "additionalProperties": False, "required": ["event"],
                                              "properties": {"event": HANDLE, "serie": {"type": "boolean"}}},
                          _delete, roles={"owner", "runtime"}, approval=_event_approval, external=True, repeatable=True,
                          describe=_delete_describe, target_state=_event_state, side_effects=["Google-Kalender löschen"]))
    ex.register(Operation("calendar.invite", {"type": "object", "additionalProperties": False, "required": ["event"],
                                              "properties": {"event": HANDLE, **{k: {"type": "array", "minItems": 1, "maxItems": 50, "items": ADDR} for k in ("einladen", "ausladen")}}},
                          _invite, roles={"owner", "runtime"}, approval="always", external=True, applied=_told, describe=_invite_describe, target_state=_event_state,
                          side_effects=["Google schreibt den Gästen"]))
    ex.register(Operation("calendar.answer", {"type": "object", "additionalProperties": False, "required": ["event", "antwort"],
                                              "properties": {"event": HANDLE, "antwort": {"enum": ["ja", "nein", "vielleicht"]}}},
                          _answer, roles={"owner", "runtime"}, approval=below(DIRECT), external=True, applied=_told, describe=_answer_describe,
                          side_effects=["Google sagt dem Einladenden Bescheid"]))
    ex.register(Operation("web.search", {"type": "object", "additionalProperties": False, "required": ["query"],
                                         "properties": {"query": {"type": "string", "minLength": 2, "maxLength": 300},
                                                        "max": {"type": "integer", "minimum": 1, "maximum": 20},
                                                        "seite": {"type": "integer", "minimum": 1, "maximum": 10}}},
                          _search, roles={"owner", "runtime"}, approval=_search_needs_approval, external=False,
                          describe=_search_describe, side_effects=["Suchanfrage an externe Suchdienste"]))
