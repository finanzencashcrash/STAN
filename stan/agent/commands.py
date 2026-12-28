"""Schrägstrich-Befehle: feste Wege ohne Modell, auch wenn es gerade nicht läuft. Jeder Befehl ist eine kleine Funktion (app, conv, arg) -> Text."""

from __future__ import annotations

import re
from typing import Callable

from ..util import BERLIN, clip, first, utcnow
from . import broker
from .router import Route

HELP = """STAN-Befehle:
• kurz: / schnell: / detail: – Antwortlänge
• /neu – Unterhaltung zurücksetzen (Wissen bleibt)
• /docs – Dokumentliste · /alias D3 Notenübersicht – Dokument benennen
• /freigaben – offene Freigaben · ok CODE / nein CODE – entscheiden
• /aufgaben – Aufgaben und Merkliste · /briefing – Open-Loop-Briefing
• /zurück – letzte Änderungen · /zurück 12 – diese zurückdrehen
• /mails – neue Mails · /senden ENT3 – Entwurf zum Senden freigeben
• /termine – nächste 7 Tage · /wetter · /news
• /lernen [D3] – Abfrage starten („fertig“ beendet) · /karten – Lernstand
• /erinnerungen – geplante Erinnerungen · /woche – Wochenplan · /recherche THEMA – Hintergrundrecherche
• /kairos – Stand aus Kairos (heute, morgen, aufgaben, warten, fristen, woche) · /eingang TEXT – in den Kairos-Eingang
• /plan – Lebensfinanzplan (Fragen, Ergebnis) · /plan pdf · /plan neu · /plan löschen
• /checks – Prüfaufgaben (wiederkehrend, von STAN ausgeführt) · /checks jetzt|pause|weiter|löschen N
• /skills – eigene Abläufe · /skill NAME – anzeigen · /skill NAME EINGABE – ausführen (z. B. Stellenanzeige)
• „Lern dir aus dem GitHub-Repo besitzer/name … an“ – neue Fähigkeit holen (fragt vorher)
• Antwort per Zitat: „ok“ auf eine Freigabe-Nachricht genügt
• /update – neue Fassung holen · /bericht – Fehlerbericht ohne private Inhalte
• /status – Systemstatus · /stop GRUND – alles anhalten · /weiter – STOP aufheben (nur Owner)
Du kannst mich auch einfach mit „Stan, …“ ansprechen."""

HELP_SHARED = """Schreib mir einfach, was du brauchst. Ich sehe nur, was du mir selbst schickst.
• Bewerbung: Lebenslauf schicken, dann die Stellenanzeige (Text, Link oder Datei)
• Lebensplan: „Mach mit mir einen Lebensplan“ · /plan zeigt ihn · /plan löschen
• Dokumente lesen, zusammenfassen, Briefe und PDFs erstellen, Lernkarten, Erinnerungen
• /docs – deine Dokumente · /neu – Unterhaltung zurücksetzen"""

TABLE: dict[str, tuple[Callable, bool]] = {}  # Name -> Funktion, nur für den Besitzer?


def command(*names: str, shared: bool = False):
    def keep(fn):
        TABLE.update({n: (fn, not shared) for n in names})
        return fn
    return keep


def run(app, conv, r: Route) -> str:
    fn, owner_only = TABLE.get(r.command, (help_text, True))
    if owner_only and conv.role != "owner":
        return "Dieser Befehl ist nur für den Besitzer verfügbar."
    return fn(app, conv, r.command_args)


def split(arg: str) -> tuple[str, str]:
    """Erstes Wort und der Rest, egal ob Leerzeichen oder Zeilenumbruch dazwischen steht."""
    first_word, *rest = arg.split(maxsplit=1) or [""]
    return first_word, rest[0] if rest else ""


def online(fn):
    """Fragt einen Dienst, der gerade nicht erreichbar sein kann."""
    def safe(app, conv, arg):
        try:
            return fn(app, conv, arg)
        except Exception as exc:
            return f"Nicht verfügbar: {exc}"
    return safe


# ---------------- Für alle ----------------
@command("hilfe", "help", shared=True)
def help_text(app, conv, arg):
    return HELP if conv.role == "owner" else HELP_SHARED


@command("neu", "reset", shared=True)
def reset(app, conv, arg):
    app.sessions.reset(conv.conv_id)
    app.finance.store.clear_flow(conv.scope)  # offene Fragen des Lebensplans beenden
    return "Unterhaltung zurückgesetzt. Gespeichertes Wissen bleibt erhalten."


@command("docs", "dokumente", shared=True)
def documents(app, conv, arg):
    docs = [m for m in app.documents.list(conv.scope) if not app.documents.is_log(m)]
    return "\n".join(first([app.documents.catalog_line(m) for m in reversed(docs)], 80)) or "Noch keine Dokumente."


@command("alias", shared=True)
def alias(app, conv, arg):
    doc, name = split(arg)
    if not name:
        return "Nutzung: /alias D3 Notenübersicht"
    res = app.executor.run("document.set_meta", {"document_id": doc.upper(), "aliases": [name]}, scope=conv.scope, role="owner" if conv.role == "owner" else "shared")
    return f"{doc.upper()} heißt jetzt auch „{name}“." if res.ok else res.message


# ---------------- Betrieb ----------------
@command("status")
def status(app, conv, arg):
    from ..services.cockpit import status_text
    return status_text(app)


@command("update")
def update(app, conv, arg):
    res = app.executor.run("self.update", {}, scope="owner", role="owner")
    return res.data["antwort"] if res.ok else f"Update nicht gestartet: {res.message}"


@command("stop")
def stop(app, conv, arg):
    app.executor.run("stop.set", {"reason": arg or "per Befehl", "actor": conv.channel}, role="owner")
    return "STOP aktiv. Ich rühre nichts mehr an, bis du /weiter sagst."


@command("weiter")
def go_on(app, conv, arg):
    app.executor.run("stop.clear", {}, role="owner")
    return "STOP aufgehoben. Betrieb läuft wieder."


@command("freigaben")
def approvals(app, conv, arg):
    return "\n\n".join(f"[{a.short_code}] {a.summary}\n{clip(a.preview, 800, 'Vorschau gekürzt')}" for a in app.approvals.pending()) or "Keine offenen Freigaben."


# ---------------- Überblick ----------------
@command("aufgaben")
def tasks(app, conv, arg):
    facts = "\n".join(f"• {f['id']} {f['text']}" for f in app.memory.facts())
    return app.memory.active_context()[:3500] + (f"\n\nMerkliste\n{facts[:2000]}" if facts else "")


@command("briefing")
def briefing(app, conv, arg):
    from ..services.briefing import build_briefing
    return build_briefing(app)


@command("woche")
def week(app, conv, arg):
    from ..services.weekly import build_week
    return build_week(app)


@command("erinnerungen")
def reminders(app, conv, arg):
    return "\n".join(f"• {r['id']} {r['wann']} ({r['wiederholung']}): {r['text']}" for r in app.reminders.list(conv.scope)) or \
        "Keine Erinnerungen geplant. „Erinnere mich morgen um 9 an …“"


@command("zurueck")
def undo(app, conv, arg):
    nrs = [int(n) for n in re.findall(r"\d+", arg)]
    if nrs:
        res = app.executor.run("change.undo", {"nr": nrs}, role="owner", scope=conv.scope)
        return "Zurückgedreht: " + "; ".join(res.data["zurückgedreht"]) + (f"\nNicht: {x}" if (x := res.data.get("nicht_zurückgedreht")) else "") if res.ok else res.message
    last = app.undo.last(conv.scope, 12)
    return "\n".join(f"{r['nr']} – {r['was']}" for r in last) + f"\n\nZurückdrehen: /zurück {last[0]['nr']}" if last else "Es gibt nichts zurückzudrehen."


@command("mails")
@online
def mails(app, conv, arg):
    return "\n".join(f"• {m['handle']} {m['from_name']}: {m['subject']}" for m in app.google.mail_list(app.cfg.google.mail_query, 10)) or "Keine neuen Mails."


@command("senden")
def send(app, conv, arg):
    m = re.search(r"\bENT\d+\b", arg.upper())
    if not m:
        return "Nutzung: /senden ENT3"
    res = app.executor.run("mail.send", {"draft": m[0]}, role="runtime")
    if res.status != "approval_required":
        return res.message or "Nicht möglich."
    a = res.approval
    return f"Freigabe nötig: {a.summary}\n\n{clip(a.preview, 6000, 'Vorschau gekürzt, gesendet wird alles')}\n\nSenden mit „ok {a.short_code}“, verwerfen mit „nein {a.short_code}“."


@command("termine")
@online
def events(app, conv, arg):
    from datetime import datetime, timedelta
    now = datetime.now(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)
    return "\n".join(f"• {e['handle']} {e['when']}: {e['title']}" for e in app.google.events(now, now + timedelta(days=7))) or "Keine Termine in den nächsten 7 Tagen."


@command("wetter")
@online
def weather(app, conv, arg):
    w = app.web.weather(3)
    return "\n".join([f"{w['ort']} jetzt {w['jetzt']['temp']} °C, {w['jetzt']['lage']}",
                      *(f"• {t['datum'][8:10]}.{t['datum'][5:7]}.: {t['lage']}, {round(t['min'])}–{round(t['max'])} °C, Regen {t['regen_wahrsch']} %" for t in w["tage"])])


@command("news")
@online
def news(app, conv, arg):
    return "\n".join(f"• {n['title']}\n  {n['link']}" for n in app.web.recent_news(hours=48, limit=8, min_score=0)) or "Keine neuen Meldungen."


# ---------------- Lernen und Recherche ----------------
@command("lernen")
def learn(app, conv, arg):
    docs = re.findall(r"\bD\d+\b", arg.upper()) or [d for d in (app.learning.documents(conv.scope) if arg else []) if broker.doc_score(arg, app.documents.manifest(conv.scope, d) or {}) >= 2]
    return app.learning.start(conv, docs or None)


@command("karten")
def cards(app, conv, arg):
    if app.courses.list(conv.scope):
        return "Lernkurse:\n" + app.courses.text(conv.scope)
    st = app.learning.stats(conv.scope)
    if not st["stapel"]:
        return "Noch keine Lernkarten. „Erstelle Lernkarten aus D3“."
    return "\n".join(["Lernstand:", *(f"• {s['deck']} ({s['document_id']}): {s['n']} Karten, {s['faellig'] or 0} fällig, {s['sitzt'] or 0} sitzen" for s in st["stapel"]),
                      f"Letzte 7 Tage: {st['wiederholungen_7_tage']} Wiederholungen, {st['davon_gewusst']} gewusst."])


@command("recherche")
def research(app, conv, arg):
    if not arg:
        return "Nutzung: /recherche THEMA"
    if conv.role != "owner":
        return "Recherchen nur für den Besitzer."
    if not app.cfg.online.searxng_url:
        return "Recherche braucht die Websuche (online.searxng_url, siehe deploy/searxng)."
    topic = arg.strip(" :.?")
    key = f"research:{conv.scope}:{utcnow().astimezone(BERLIN).date()}:{topic.lower()[:200]}"
    if app.ledger.under_way(key):
        return f"Recherche zu „{topic}“ läuft bereits. Geduld ist auch eine Tugend."
    app.ledger.add("research", {"topic": topic[:300]}, scope=conv.scope, priority=5, dedupe_key=key)
    long = app.control.when("research", {}).get("dauert")
    return f"Recherche zu „{topic}“ läuft im Hintergrund{f', dauert {long}' if long else ''}. Bericht kommt hierher, sobald fertig."


# ---------------- Prüfaufgaben und Abläufe ----------------
CHECK_ACTIONS = {"pause": ("pause", "pausiert"), "weiter": ("resume", "läuft wieder"), "löschen": ("delete", "gelöscht"), "loeschen": ("delete", "gelöscht")}


@command("checks", "check")
def checks(app, conv, arg):
    what, nr = split(arg.lower())
    if not what:
        cs = app.checks.list()
        return "\n".join(app.checks.line(c) for c in cs) + "\n\n/checks jetzt 1 · pause 1 · weiter 1 · löschen 1" if cs else \
            "Noch keine Prüfaufgaben. Sag zum Beispiel: „Prüf jeden Freitag, ob Mails unbeantwortet sind.“"
    if what == "ja":
        return _accept_check(app, conv)
    nr = split(nr)[0].lstrip("#")
    if not nr.isdigit():
        return "Nutzung: /checks · /checks jetzt 1 · /checks pause 1 · /checks weiter 1 · /checks löschen 1"
    if what in ("jetzt", "run", "test"):
        from ..services.checks import CheckError
        try:
            app.checks.run_now(int(nr))
        except CheckError as exc:
            return str(exc)
        return f"Prüfung #{int(nr)} läuft. Das Ergebnis kommt hierher."
    if what not in CHECK_ACTIONS:
        return "Kenne ich nicht: jetzt, pause, weiter, löschen."
    action, done = CHECK_ACTIONS[what]
    r = app.executor.run("check.update", {"id": int(nr), "action": action}, role="owner")
    return f"#{int(nr)} „{r.data['title']}“: {done}" if r.ok else r.message


def _accept_check(app, conv) -> str:
    p = app.checks.proposal()
    if not p:
        return "Es liegt kein Vorschlag vor."
    r = app.executor.run("check.create", {**p, "conv_id": conv.conv_id}, role="owner")
    if not r.ok:
        return r.message
    app.checks.clear_proposal()
    return f"Angelegt: {r.data['wann']}"


@command("skills", "skill")
def skills(app, conv, arg):
    from ..services.skills import KIND_NAMES, render
    name, text = split(arg)
    if not name:
        return "\n".join(f"• {s['name']}: {s['title']} ({KIND_NAMES.get(s.get('kind'), str(len(s['steps'])) + ' Schritte')}, Eingabe: {s['input'] or 'keine'}, v{s.get('version')})"
                         for s in app.skills.list()) or \
            "Noch keine Skills. „Erstelle eine Automatisierung für …“ genügt."
    sk = app.skills.get(name.lower()) if re.match(r"^[a-z][a-z0-9_-]{1,39}$", name.lower()) else None
    if not sk:
        return f"Skill {name.lower()} gibt es nicht. /skills zeigt alle."
    if not text:
        return render(sk)
    if app.stop.active():
        return "STOP aktiv – kein neuer Ablauf."
    docs = [d for d in re.findall(r"\bD\d{1,6}\b", text.upper()) if app.documents.manifest(conv.scope, d)]
    app.ledger.add("skill_run", {"name": name.lower(), "input": text, "documents": docs, "conv_id": conv.conv_id}, scope=conv.scope, priority=4)
    return f"„{sk['title']}“ läuft ({len(sk['steps'])} Schritte). Das Ergebnis kommt hierher."
