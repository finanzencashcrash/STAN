"""Wie viele Büroaufgaben schafft STAN bis zum Ende, und wie oft muss der Owner selbst ran? 690 fremde Aufgaben mit vorgegebener Lösung.

    git clone https://github.com/olly-styles/WorkBench        (Styles u. a., 2024, MIT-Lizenz)
    python bench/buero.py --daten WorkBench [--tree andere/fassung] [--teil 0/4] [--json datei]

Die Sammlung nennt zu jeder Aufgabe („Sag alle Termine mit Carlos ab“, „Leite die Mail an Nia weiter“, „Zeichne die Besuche seit Montag“) die Handlungen, die am Ende geschehen sein müssen.
Genau diese führt STAN hier aus: mit seinen Werkzeugen, im Sandkasten, samt Freigaben. Danach wird der Kalender, das Postfach, die Tabelle oder das Bild mit der Lösung verglichen.

Gezählt wird je Fassung: gelöst; Handgriffe des Owners (was STAN nicht kann, muss er selbst tun); Freigaben (mehrere derselben Aufgabe beantwortet ein einziges „ja“: nachfragen);
Schritte des Modells; Zeichen, die das Modell schreiben muss.
Nicht gemessen: ob das Modell die richtige Handlung findet. Das Drehbuch kennt sie, es nimmt je Fassung den kürzesten Weg, den die Werkzeuge hergeben. Kundenliste und Aufgabenliste
liegen als Excel-Datei vor, die Besucherzahlen als CSV. Alle Tage sind um volle Wochen nach heute verschoben, weil Kalender und Erinnerungen mit der Vergangenheit nichts anfangen.
"""

from __future__ import annotations

import argparse
import ast
import collections
import csv
import io
import itertools
import json
import re
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--daten", required=True)
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--teil", default="0/1")
ap.add_argument("--json")
args = ap.parse_args()
sys.path[:0] = [args.tree, str(HERE)]

import openpyxl  # noqa: E402
from sim import SimLLM  # noqa: E402

import stan  # noqa: E402

assert Path(stan.__file__).resolve().is_relative_to(Path(args.tree).resolve())
from stan import evaluate  # noqa: E402
from stan.agent.tools import TOOLS, TurnContext, run_tool  # noqa: E402
from stan.util import BERLIN  # noqa: E402

DATA = Path(args.daten) / "data" / "processed"
SETS = ("calendar", "email", "analytics", "customer_relationship_manager", "project_management", "multi_domain")
NOW = date(2023, 11, 30)  # der Tag, an dem die Aufgaben spielen
SHIFT = timedelta(days=-(-(datetime.now(BERLIN).date() - NOW).days // 7) * 7)
CHART, GUESTS, SQL = "diagramm" in TOOLS, "calendar_guests" in TOOLS, "sql" in TOOLS["edit_table"].description
BOOK = {"customer_relationship_manager": ("customer_relationship_manager_data.csv", "Kunden.xlsx"), "project_management": ("project_tasks.csv", "Aufgaben.xlsx")}


def rows(name: str) -> list[dict]:
    with open(DATA / name, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def later(text: str) -> str:
    """Jeden Tag im Text um dieselben Wochen verschieben."""
    return re.sub(r"\b20\d\d-\d\d-\d\d\b", lambda m: (date.fromisoformat(m[0]) + SHIFT).isoformat(), text)


def sheet(table: list[dict]) -> bytes:
    wb = openpyxl.Workbook()
    wb.active.title = "Liste"
    wb.active.append(list(table[0]))
    for r in table:
        wb.active.append([v or None for v in r.values()])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


EVENTS, MAILS = rows("calendar_events.csv"), rows("emails.csv")
LISTS = {k: [{a: later(b) for a, b in r.items()} for r in rows(f)] for k, (f, _) in BOOK.items()}
BOOKS = {k: sheet(v) for k, v in LISTS.items()}
VISITS = later((DATA / "analytics_data.csv").read_text(encoding="utf-8"))


class Hand(Exception):
    """Das kann diese Fassung nicht, der Owner muss es selbst tun: Grund, Anzahl der Handgriffe."""


class Case:
    """Eine Aufgabe im Sandkasten."""

    def __init__(self, folder: Path, acts: list[tuple[str, dict]]):
        self.e = evaluate.Env(folder, llm=None)
        self.e.app.__dict__["llm"] = SimLLM(self.e.app.cfg.llm)
        self.e.app.cfg.google.stage = "confirmed_writes"
        self.steps = self.chars = self.hands = self.approvals = 0
        self.seen: list[str] = []
        used = {n.split(".")[0] for n, _ in acts}
        if "calendar" in used:
            ids = {a.get("event_id") for _, a in acts}
            for r in [r for i, r in enumerate(EVENTS) if r["event_id"] in ids or i % 10 == 0]:
                self.e.g.add_event(r["event_id"], r["event_name"], datetime.fromisoformat(later(r["event_start"])).replace(tzinfo=BERLIN), int(r["duration"]))
                self.e.g.events[r["event_id"]]["attendees"] = [{"email": "ich@example.org", "self": True, "organizer": True}, {"email": r["participant_email"]}]
        if "email" in used:
            ids = {a.get("email_id") for _, a in acts}
            for r in [r for i, r in enumerate(MAILS) if r["email_id"] in ids or i % 25 == 0]:
                mine = {"sent_to": r["sender/recipient"]} if r["inbox/outbox"] == "outbox" else {}
                self.e.g.add_mail(r["email_id"], "ich@example.org" if mine else r["sender/recipient"], r["subject"], r["body"].replace("\\n", "\n"), **mine)
        self.data = {k: self.put(BOOK[k][1], BOOKS[k]) for k in BOOK if k in used}
        if "analytics" in used:
            self.data["analytics"] = self.put("besuche.csv", VISITS.encode())

    def put(self, name: str, data: bytes) -> str:
        return self.e.app.documents.process("owner", self.e.app.documents.receive("owner", name, data, {"channel": "whatsapp"})).dataset_ids[0]

    def do(self, tool: str, **a) -> dict:
        """Ein Schritt des Modells: Aufruf schreiben, Ergebnis lesen. Will STAN eine Freigabe, gibt der Owner sie."""
        self.steps += 1
        self.chars += len(json.dumps({"action": tool, "args": a}, ensure_ascii=False))
        c = TurnContext(self.e.app, self.e.conv(), "owner", "runtime", 9000, touched_docs=[], actions=[], ordered=True, message=" ".join(self.seen), seen=" ".join(self.seen))
        r = json.loads(run_tool(c, tool, a))
        self.files = c.files or []
        for p in self.e.app.approvals.pending():
            self.approvals += 1
            self.e.app.agent.handle(self.e.conv(), f"ok {p.short_code}")
        if "fehler" in r:
            raise Hand(f"{tool}: {r['fehler']}")
        return r

    # ---------------- Kalender ----------------
    def event(self, eid: str) -> str:
        """Kennung nachsehen, einmal für alle Termine der Aufgabe."""
        if not hasattr(self, "known"):
            days = sorted(x["start"]["dateTime"][:10] for x in self.e.g.events.values())
            self.do("calendar_list", **{"from": days[0], "to": days[-1]})
            self.known = {r["ext_id"]: r["handle"] for r in self.e.app.db.query("SELECT * FROM ext_refs WHERE kind='event'")}
        return self.known[eid]

    def calendar_delete_event(self, event_id):
        self.do("calendar_delete", event=self.event(event_id))

    def calendar_update_event(self, event_id, field, new_value):
        k = self.event(event_id)
        if field == "event_name":
            self.do("calendar_change", event=k, title=new_value)
        elif field == "event_start":
            self.do("calendar_change", event=k, date=new_value[:10], start=new_value[11:16])
        elif field == "duration":
            self.do("calendar_change", event=k, duration_min=int(new_value))
        else:
            old = [x["email"] for x in self.e.g.events[event_id]["attendees"] if not x.get("self")]
            self.guests(k, einladen=[new_value], ausladen=old)

    def guests(self, k: str, **a):
        if not GUESTS:
            raise Hand("Gäste einladen")
        self.do("calendar_guests", event=k, **a)

    def calendar_create_event(self, event_name, participant_email, event_start, duration):
        r = self.do("calendar_add", title=event_name, date=event_start[:10], start=event_start[11:16], duration_min=int(duration))
        self.guests(r["ergebnis"]["termin"], einladen=[participant_email])

    # ---------------- Mail ----------------
    def mail(self, eid: str) -> str:
        r = next(r for r in MAILS if r["email_id"] == eid)
        self.do("mail_search", query=f"subject:\"{r['subject']}\"", max=50)
        return self.e.app.db.one("SELECT handle FROM ext_refs WHERE kind='mail' AND ext_id=?", (eid,))["handle"]

    def send(self, **a):
        self.do("mail_send", draft=self.do("mail_draft", **a)["ergebnis"]["entwurf"])

    def email_delete_email(self, email_id):
        self.do("mail_trash", mails=[self.mail(email_id)])

    def email_send_email(self, recipient, subject, body):
        self.send(to=recipient, subject=subject, body=body)

    def email_reply_email(self, email_id, body):
        self.send(reply_to=self.mail(email_id), body=body)

    def email_forward_email(self, email_id, recipient):
        m = self.mail(email_id)
        if "forward" in TOOLS["mail_draft"].description:
            return self.send(forward=m, to=recipient)
        r = next(r for r in MAILS if r["email_id"] == email_id)  # abschreiben
        text = self.do("mail_read", mail=m)["text"]
        self.send(to=recipient, subject=f"Fwd: {r['subject']}", body=f"---------- Weitergeleitete Nachricht ----------\nVon: {r['sender/recipient']}\nBetreff: {r['subject']}\n\n{text}")

    # ---------------- Tabellen ----------------
    def change(self, kind: str, sql: str, ids: list[str], new: dict | None):
        """Zeilen ändern (new), löschen (new=None) oder anlegen (ohne ids)."""
        t = self.data[kind]
        if SQL:
            self.do("edit_table", dataset_id=t, sql=sql.format(t=t))
            return
        doc, cols = self.e.app.tables.get("owner", t).document_id, list(LISTS[kind][0])
        if ids:
            at = [r["_row"] for r in self.do("table_query", dataset_id=t, sql=f"SELECT _row FROM {t} WHERE {cols[0]} IN ({', '.join(map(repr, ids))})")["rows"]]
        else:
            at = [r["neu"] for r in self.do("table_query", dataset_id=t, sql=f"SELECT max(_row) + 1 AS neu FROM {t}")["rows"]]
        edits = [{"cell": f"{chr(65 + cols.index(c))}{row}", "value": v} for row in at for c, v in (new or dict.fromkeys(cols)).items()]
        for n in range(0, len(edits), 50):  # mehr nimmt das Werkzeug nicht auf einmal
            r = self.do("edit_table", document_id=doc, sheet="Liste", edits=edits[n:n + 50])
            doc, self.data[kind] = r["ergebnis"]["document_id"], r["ergebnis"]["tabellen"][0]
        if new is None:
            raise Hand("Zeilen löschen: Es bleiben leere Zeilen in der Liste", len(ids))

    def rows_changed(self, kind: str, what: str, acts: list[dict]):
        """Gleiche Handlungen an mehreren Zeilen gehen in einem Aufruf, wie es auch ein Modell schriebe."""
        key = next(iter(LISTS[kind][0]))
        ids = [a[key] for a in acts if key in a]
        some = f"{key} IN ({', '.join(map(repr, ids))})"
        if what.startswith("update"):
            self.change(kind, f"UPDATE {{t}} SET {acts[0]['field']} = {acts[0]['new_value']!r} WHERE {some}", ids, {acts[0]["field"]: acts[0]["new_value"]})
        elif what.startswith("delete"):
            self.change(kind, f"DELETE FROM {{t}} WHERE {some}", ids, None)
        else:
            a = {key: "00000999", **acts[0]}
            self.change(kind, f"INSERT INTO {{t}} ({', '.join(a)}) VALUES ({', '.join(map(repr, a.values()))})", [], a)

    # ---------------- Diagramme ----------------
    def analytics_create_plot(self, time_min, time_max, value_to_plot, plot_type):
        if not CHART:
            raise Hand("Diagramm zeichnen")
        what = {"total_visits": "count(*)", "session_duration_seconds": "avg(session_duration_seconds)", "user_engaged": "sum(user_engaged = 'True')"}.get(
            value_to_plot, f"sum(traffic_source = '{value_to_plot.removeprefix('visits_').replace('_', ' ')}')")
        t = self.data["analytics"]
        self.do("diagramm", titel=value_to_plot, art={"bar": "säulen", "line": "linie", "histogram": "verteilung", "scatter": "punkte"}[plot_type], dataset_id=t,
                sql=f"SELECT date_of_visit, {what} AS wert FROM {t} WHERE date_of_visit BETWEEN '{time_min}' AND '{time_max}' GROUP BY 1 ORDER BY 1")
        name, data, mime = self.files[-1]
        from stan.documents.chart import annotation
        got = [float(x.split(" | ")[1]) for x in annotation(data).splitlines()[2:]]
        assert mime == "image/png" and [round(x, 6) for x in got] == visits(time_min, time_max, value_to_plot)


def visits(lo: str, hi: str, what: str) -> list[float]:
    """Dieselben Tageswerte, unabhängig gerechnet."""
    days = collections.defaultdict(list)
    for r in csv.DictReader(io.StringIO(VISITS)):
        if lo <= r["date_of_visit"] <= hi:
            days[r["date_of_visit"]].append(r)
    how = {"total_visits": len, "session_duration_seconds": lambda x: sum(float(r["session_duration_seconds"]) for r in x) / len(x), "user_engaged": lambda x: sum(r["user_engaged"] == "True" for r in x)}.get(
        what, lambda x: sum(r["traffic_source"] == what.removeprefix("visits_").replace("_", " ") for r in x))
    return [round(float(how(days[d])), 6) for d in sorted(days)]


# ---------------- Lösung ----------------
def expected(case: Case, acts) -> dict:
    """Wie Kalender, Postfach und Listen danach aussehen müssen, ohne STAN ausgerechnet."""
    ev = {k: [v["summary"], v["start"]["dateTime"][:16], minutes(v), guests(v)] for k, v in case.e.g.events.items()}
    lists, sent, trash = {k: [dict(r) for r in LISTS[k]] for k in LISTS}, [], []
    for name, a in acts:
        tool, what = name.split(".")
        if what == "delete_event":
            ev.pop(a["event_id"], None)
        elif what == "update_event":
            e, v = ev[a["event_id"]], a["new_value"]
            i = {"event_name": 0, "event_start": 1, "duration": 2, "participant_email": 3}[a["field"]]
            e[i] = [v, v[:16].replace(" ", "T"), v, [v]][i] if i != 2 else int(v)
        elif what == "create_event":
            ev[f"neu{len(ev)}"] = [a["event_name"], a["event_start"][:16].replace(" ", "T"), int(a["duration"]), [a["participant_email"]]]
        elif what == "delete_email":
            trash.append(a["email_id"])
        elif tool == "email":
            m = next((r for r in MAILS if r["email_id"] == a.get("email_id")), None)
            to = a.get("recipient") or m["sender/recipient"]
            sent.append((to, a.get("subject") or m["subject"], a.get("body") or m["body"].replace("\\n", "\n").split("\n")[-1]))
        elif tool in lists:
            key = "customer_id" if tool in BOOK and tool[0] == "c" else "task_id"
            if what.startswith("update"):
                next(r for r in lists[tool] if r[key] == a[key])[a["field"]] = a["new_value"]
            elif what.startswith("delete"):
                lists[tool] = [r for r in lists[tool] if r[key] != a[key]]
            else:
                lists[tool].append({**dict.fromkeys(lists[tool][0], ""), **a, key: "00000999"})
    return {"termine": sorted(ev.values()), "listen": lists, "gesendet": sent, "papierkorb": sorted(trash)}


def minutes(e: dict) -> int:
    return int((datetime.fromisoformat(e["end"]["dateTime"]) - datetime.fromisoformat(e["start"]["dateTime"])).total_seconds() // 60)


def guests(e: dict) -> list[str]:
    return [x["email"] for x in e.get("attendees") or [] if not x.get("self")]


def reached(case: Case, want: dict) -> bool:
    g = case.e.g
    if sorted([v["summary"], v["start"]["dateTime"][:16], minutes(v), guests(v)] for v in g.events.values()) != want["termine"]:
        return False
    if sorted(set(g.trashed)) != sorted(set(want["papierkorb"])) or len(g.sent) != len(want["gesendet"]):
        return False
    for raw, (to, subject, words) in zip(g.sent, want["gesendet"]):
        m = raw if hasattr(raw, "get_body") else __import__("email").message_from_bytes(raw if isinstance(raw, bytes) else raw.encode(), policy=__import__("email").policy.default)
        if to not in str(m["To"]) or subject not in str(m["Subject"]) or " ".join(words.split()) not in " ".join(m.get_body(("plain",)).get_content().split()):
            return False
    for kind, t in case.data.items():
        if kind in BOOK:
            d = case.e.app.tables.latest("owner", t).document_id if SQL else case.e.app.tables.get("owner", t).document_id
            ws = openpyxl.load_workbook(io.BytesIO(case.e.app.documents.original("owner", d)[1])).active
            head, *body = [["" if v is None else str(v) for v in r] for r in ws.iter_rows(values_only=True)]
            if [dict(zip(head, r)) for r in body] != want["listen"][kind]:
                return False
    return True


def actions(outcome: str) -> list[tuple[str, dict]]:
    """Aus 'calendar.delete_event.func(event_id="00000256")' wird ('calendar.delete_event', {...}). Doppelte Handlungen der Vorlage zählen einmal."""
    out = []
    for call in dict.fromkeys(ast.literal_eval(outcome)):
        node = ast.parse(later(call), mode="eval").body
        out.append((call.split(".func(")[0], {k.arg: str(ast.literal_eval(k.value)) for k in node.keywords}))
    return out


def main() -> None:
    part, parts = map(int, args.teil.split("/"))
    tasks = [(s, r) for s in SETS for r in rows(f"tasks_and_outcomes/{s}_tasks_and_outcomes.csv")]
    total, by, why, began = collections.Counter(), collections.defaultdict(collections.Counter), collections.Counter(), time.time()
    for n, (kind, r) in enumerate(tasks):
        if n % parts != part:
            continue
        acts, c = actions(r["outcome"]), collections.Counter(aufgaben=1)
        if not acts:  # Die Bedingung der Aufgabe trifft nicht zu, zu tun ist nichts
            c["ohne_handlung"] = 1
        else:
            with tempfile.TemporaryDirectory() as d:
                case = Case(Path(d) / "a", acts)
                want = expected(case, acts)
                for (name, *_), group in itertools.groupby(acts, key=lambda x: (x[0], x[1].get("field"), x[1].get("new_value")) if x[0].split(".")[0] in BOOK else (x[0], id(x))):
                    group = [a for _, a in group]
                    try:
                        if name.split(".")[0] in BOOK:
                            case.rows_changed(*name.split("."), group)
                        else:
                            getattr(case, name.replace(".", "_"))(**group[0])
                    except Hand as exc:
                        n_hands = exc.args[1] if len(exc.args) > 1 else 1
                        case.hands += n_hands
                        why[exc.args[0][:80]] += n_hands
                ok = not case.hands and reached(case, want)
                if not ok and not case.hands:
                    why[f"Ergebnis falsch: {acts[0][0]}"] += 1
                c.update(mit_handlung=1, geloest=int(ok), handgriffe=case.hands or int(not ok), freigaben=case.approvals, nachfragen=min(1, case.approvals), schritte=case.steps, zeichen=case.chars, handlungen=len(acts))
        total.update(c)
        by[kind].update(c)
    out = {"fassung": args.tree, "gesamt": dict(total), "bereiche": {k: dict(v) for k, v in by.items()}, "gruende": dict(why.most_common()), "sekunden": round(time.time() - began, 1)}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False))


main()
