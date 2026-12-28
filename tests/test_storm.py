"""Was mitten in der Arbeit alles schiefgehen kann: Absturz, kein Netz, kein Modell, unlesbare Antworten, falsche Firma. Danach muss trotzdem alles genau einmal und richtig dastehen."""

import random
import re

import httpx
import pymupdf
import pytest
from test_letters import LETTER
from test_lists import Clerk, drain, face, letter, newest, old_draft, old_file, start
from test_lists import e as e  # noqa: PLC0414

from stan.app import App
from stan.config import load_config
from stan.documents.ops import unfit
from stan.llm.client import LLMBadOutput, LLMUnavailable
from stan.ops import ledger
from stan.ops.stop import reconcile
from stan.services import worklist
from stan.services.worker import Worker

FIRMS = [f"Firma {a}{b} GmbH" for a in ("Nord", "Süd", "Ost") for b in ("bau", "werk")]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """Pausen vor dem nächsten Versuch kosten im Test nichts."""
    monkeypatch.setattr("time.sleep", lambda s: None)


class Boom(BaseException):
    """Strom weg."""


def firm(text):
    return min((f for f in FIRMS if f in text), key=text.find, default=None)


def ad(n):
    return f"{FIRMS[n]}, jobs{n}@firma{n}.example, Hafenstraße 1, 24143 Kiel: Projektassistenz (m/w/d). " + "Aufgaben: Termine, Budget, Bericht. " * 12


def written(who, n):
    return {"inhalt": LETTER.replace("Werft Kiel AG", who), "name": f"Anschreiben {who}", "befund": "Neu geschrieben.",
            "mail": {"an": f"jobs{n}@firma{n}.example", "betreff": f"Bewerbung bei {FIRMS[n]}", "text": f"Guten Tag,\n\nanbei meine Bewerbung für {FIRMS[n]}.\n\nMax Beispiel"}}


def writes(messages, props):
    who = firm(messages[1]["content"])
    return written(who, FIRMS.index(who))


def wrong_firm(text, messages):
    """Prüft wie jemand, der nur auf die Firma sieht, in Brief, Mail und Dateiname."""
    ask = messages[-1]["content"] if "<eintrag>" in messages[-1]["content"] else messages[1]["content"]
    who = firm(ask.split("<eintrag>")[-1].split("</eintrag>")[0])
    return [{**({"teil": part} if part else {}), "stelle": "Anschrift", "was": "falsche Firma", "schwer": True}
            for part, inside in re.findall(r"<teil (\w+)>\n(.*?)\n</teil>", text, re.S) or [("", text)] if who and (who not in inside or any(f in inside for f in FIRMS if f != who))]


def applications(e, n=3):
    e.app.llm.plan.update(entwurf=True, format="pdf", anhaenge=[e.cv])
    e.app.llm.work, e.app.llm.judge = writes, wrong_firm
    start(e, titel="Bewerbungen", eintraege=[ad(i) for i in range(n)], auftrag="Schreib je Stelle ein Anschreiben und einen Mailentwurf mit Lebenslauf.")
    e.wa.texts.clear()


def all_right(e, n):
    """Je Eintrag eine Datei und ein Entwurf, jeweils die richtigen, in eigener Schrift, und genau ein Bericht."""
    docs = [m for m in e.app.documents.list("owner") if m["title"].startswith("Anschreiben Firma")]
    assert sorted(m["title"] for m in docs) == sorted(f"Anschreiben {f}" for f in FIRMS[:n])
    for m in docs:
        data = e.app.documents.original("owner", m["document_id"])[1]
        assert not unfit(e.app, "owner", m["document_id"]) and len(pymupdf.open("pdf", data)) == 1 and not re.search("times|roman|serif", str(face(data)), re.I)
    mails = [e.g.mail(d) for d in e.g.drafts]
    assert sorted(str(m["Subject"]) for m in mails) == sorted(f"Bewerbung bei {f}" for f in FIRMS[:n])
    for m in mails:
        i, files = FIRMS.index(str(m["Subject"])[14:]), {p.get_filename(): p.get_payload(decode=True) for p in m.iter_attachments()}
        assert str(m["To"]) == f"jobs{i}@firma{i}.example" and set(files) == {f"Anschreiben {FIRMS[i]}.pdf", "Lebenslauf.md"}
        assert FIRMS[i] in pymupdf.open("pdf", files[f"Anschreiben {FIRMS[i]}.pdf"])[0].get_text()
    assert len([t for t in e.wa.texts if "erledigt." in t]) == 1 and f"{n} von {n} erledigt" in e.wa.texts[-1]


# ---------------- Einzelne Unglücke ----------------
@pytest.mark.parametrize("op, args, repeat", [
    ("document.create", {"filename": "Brief", "format": "pdf", "content": LETTER, "eigenes": True}, None),
    ("mail.draft", {"to": "a@b.example", "subject": "Hallo", "body": "Guten Tag,\n\nanbei der Brief."}, None),
    ("document.edit", {"ersetzen": [{"alt": "Termine, Budgets", "neu": "Fristen, Budgets"}]}, "Brief"),
])
def test_a_crash_in_the_middle_of_an_action_leaves_exactly_one_result(e, op, args, repeat):
    """Fertig geschrieben, aber noch nicht vermerkt, dann Strom weg: Beim zweiten Anlauf kommt das Ergebnis vom ersten, und zurückdrehen geht auch."""
    ex = e.app.executor
    if repeat:
        args = {"document_id": ex.run("document.create", {"filename": repeat, "format": "pdf", "content": LETTER}).data["document_id"], **args}
    real, before = ex.ops[op].run, len(e.app.documents.list("owner", include_superseded=True))

    def cut(*a):
        real(*a)
        raise Boom
    ex.ops[op].run = cut
    with pytest.raises(Boom):
        ex.once(op, args, task_id="liste:1")
    ex.ops[op].run = real
    reconcile(e.app)
    r = ex.once(op, args, task_id="liste:1")
    assert r.ok and len(e.app.documents.list("owner", include_superseded=True)) - before + len(e.g.drafts) == 1
    again = ex.once(op, args, task_id="liste:1")
    assert again.data == r.data and again.undo == r.undo
    if not repeat:
        assert r.undo and e.app.undo.back("owner", [r.undo])[1] == ""
        assert not e.g.drafts and not [m for m in e.app.documents.list("owner") if m["title"] == "Brief"]


def test_a_corrected_letter_also_gets_the_right_file_name(e):
    """Regression: Der Text war berichtigt, die Datei hieß weiter nach der falschen Firma und ging so an den Empfänger."""
    applications(e)
    e.app.llm.work = lambda messages, props: writes(messages, props) if len(messages) > 2 else {**writes(messages, props), "inhalt": LETTER.replace("Werft Kiel AG", FIRMS[5]), "name": f"Anschreiben {FIRMS[5]}"}
    drain(e)
    all_right(e, 3)


def test_an_unreadable_check_is_repeated_and_never_counts_as_passed(e):
    """Regression: Kam die Antwort der Endkontrolle kaputt an, galt der Brief als geprüft."""
    applications(e, 1)
    e.app.llm.work = lambda messages, props: written(FIRMS[4], 0) if len(messages) == 2 else writes(messages, props)
    real, n = e.app.llm.json, []

    def flaky(messages, schema, **kw):
        if "maengel" in schema.get("properties", {}) and (n.append(1) or len(n) < 3):
            raise LLMBadOutput("Kauderwelsch")
        return real(messages, schema, **kw)
    e.app.llm.json = flaky
    drain(e)
    all_right(e, 1)
    assert len(n) >= 3
    # Kommt sie nie lesbar an, wird nichts als gut ausgegeben
    e.wa.texts.clear(), e.wa.files.clear()
    e.app.llm.json = lambda messages, schema, **kw: (_ for _ in ()).throw(LLMBadOutput("Kauderwelsch")) if "maengel" in schema.get("properties", {}) else real(messages, schema, **kw)
    e.app.llm.steps = [{"action": "report", "relevant": False, "text": "Geht nicht."}] * 9
    start(e, titel="Noch eine", eintraege=[ad(1)], auftrag="Schreib je Stelle ein Anschreiben und einen Mailentwurf mit Lebenslauf.")
    drain(e)
    assert "0 von 1 erledigt" in e.wa.texts[-1] and not e.wa.files


def test_an_unreadable_plan_is_asked_for_again(e):
    """Regression: Ein kaputter Plan, und die ganze Liste lief ohne Plan: Alte Briefe blieben in Times New Roman."""
    made = [old_file(e, f"Bewerbung {n}", letter(n)) for n in range(2)]
    real, seen = e.app.llm.json, []

    def flaky(messages, schema, **kw):
        if "vorgehen" in schema.get("properties", {}) and (seen.append(schema) or len(seen) < 3):
            raise LLMBadOutput("abgeschnitten")
        return real(messages, schema, **kw)
    e.app.llm.json = flaky
    start(e)
    drain(e)
    assert "2 von 2 erledigt" in e.wa.texts[-1] and len(str(seen[2])) < len(str(seen[0]))
    assert not any(re.search("times|roman", str(face(e.app.documents.original("owner", newest(e, d))[1])), re.I) for d in made)


def test_one_entry_the_model_always_breaks_at_does_not_stop_the_rest(e):
    applications(e)
    real = e.app.llm.json

    def breaks(messages, schema, **kw):
        if FIRMS[1] in str(messages) and "vorgehen" not in schema.get("properties", {}):
            raise LLMUnavailable("Verbindung abgerissen")
        return real(messages, schema, **kw)
    e.app.llm.json = breaks
    drain(e)
    assert "2 von 3 erledigt" in e.wa.texts[-1] and FIRMS[1] in e.wa.texts[-1].split("nicht mitgeschickt")[1] and len(e.g.drafts) == 2
    assert not any("hängt" in t for t in e.wa.texts)


def test_many_short_outages_over_a_long_list_never_add_up_to_giving_up(e, monkeypatch):
    """Regression: Drei Ausfälle, über Stunden verteilt, und der ganze Auftrag lag still, obwohl es dazwischen jedes Mal voranging."""
    for n in range(8):
        old_file(e, f"Bewerbung {n}", letter(n))
    start(e)
    e.wa.texts.clear()
    real, cuts = worklist.Batch._progress, []

    def progress(self):  # ein Fehler außerhalb des einzelnen Eintrags, nach jedem zweiten Schritt
        real(self)
        cuts.append(1)
        if len(cuts) % 2:
            raise OSError("Platte kurz weg")
    monkeypatch.setattr(worklist.Batch, "_progress", progress)
    drain(e)
    assert len(cuts) >= 8 and "8 von 8 erledigt" in e.wa.texts[-1] and not any("hängt" in t for t in e.wa.texts)


def test_without_internet_drafts_wait_and_nothing_is_lost_or_doubled(e):
    applications(e)
    real, off = e.net.handler, {"n": 0}

    def net(req):
        off["n"] += 1
        if 2 < off["n"] < 25:
            raise httpx.ConnectError("Temporary failure in name resolution", request=req)
        return real(req)
    e.app.http_transport = httpx.MockTransport(net)
    drain(e)
    all_right(e, 3)
    assert off["n"] > 25


def test_what_a_failed_attempt_left_behind_is_taken_back(e, monkeypatch):
    """Mit Werkzeugen beim falschen Empfänger gelandet, und beim Aufräumen ist auch noch Google weg: Am Ende liegt trotzdem nur das Richtige da."""
    applications(e, 1)
    e.app.llm.plan["art"] = "werkzeuge"

    def tools(who):
        i = FIRMS.index(who)
        return [{"action": "create_file", "args": {"filename": f"Anschreiben {who}", "format": "pdf", "content": LETTER.replace("Werft Kiel AG", who)}},
                lambda m: {"action": "mail_draft", "args": {"to": "jobs0@firma0.example", "subject": f"Bewerbung bei {FIRMS[i]}", "body": f"Guten Tag,\n\nanbei meine Bewerbung für {who}.",
                                                            "attachments": [re.findall(r'"document_id": ?"(D\d+)"', str(m).replace("\\", ""))[-1], e.cv]}},
                {"action": "report", "relevant": True, "text": "Fertig."}]
    e.app.llm.steps = [*tools(FIRMS[3]), *tools(FIRMS[0])]
    real, gone = e.app.google.draft_delete, []

    def delete(handle):
        if not gone:
            gone.append(handle)
            from stan.connectors.google import GoogleUncertain
            raise GoogleUncertain("Google nicht erreichbar: weg")
        return real(handle)
    monkeypatch.setattr(e.app.google, "draft_delete", delete)
    drain(e)
    assert gone
    all_right(e, 1)


def test_ordered_work_comes_back_after_an_hour_and_complains_once(e):
    t = e.app.ledger.add("work_list", worklist.new("Prüfen", ["A"], "Prüf das."), priority=4)
    late = e.app.ledger.add("learn", {}, priority=9)
    for when, n in (("-50 minutes", 0), ("-61 minutes", 1)):
        with e.app.db.tx() as c:
            c.execute("UPDATE tasks SET status='blocked', max_attempts=3, last_error='Platte weg', updated_at=strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", (when,))
        assert e.app.ledger.heal() == n
    assert e.app.ledger.get(t).status == "ready" and e.app.ledger.get(late).status == "blocked"
    w = Worker(e.app)
    e.wa.texts.clear()
    for _ in range(3):
        w._gave_up(e.app.ledger.get(t), "Platte weg")
    assert len(e.wa.texts) == 1 and "in einer Stunde" in e.wa.texts[0]


# ---------------- Alles auf einmal ----------------
@pytest.mark.parametrize("kind, seed", [("neu", 1), ("neu", 2), ("neu", 3), ("alt", 1), ("alt", 2)])
def test_storm(e, kind, seed, monkeypatch):
    """Jeder zehnte Schritt geht schief, dazu Stromausfälle an jeder Stelle, und nach jedem ein frisch gestartetes STAN."""
    R, on = random.Random(seed), [True]
    monkeypatch.setattr(worklist, "time", type("T", (), {"time": staticmethod(lambda: 1e10 * (R.random() + 1)), "monotonic": staticmethod(lambda: 0.0), "sleep": staticmethod(lambda s: None)}))
    monkeypatch.setattr(ledger, "CRASHES", 99)  # hier schlägt der Zufall zu, nicht dreimal dieselbe Stelle (test_work.py)
    e.app.cfg.google.enabled = True

    def hit(p=.06):
        if on[0] and R.random() < p:
            raise Boom

    class Storm(Clerk):
        def json(self, messages, schema, **kw):
            hit()
            if R.random() < .1:
                raise LLMUnavailable("weg")
            if R.random() < .05:
                raise LLMBadOutput("abgeschnitten")
            out = self.free(messages, schema) if "oneOf" in schema else super().json(messages, schema, **kw)
            hit()
            return out

        def free(self, messages, schema):
            text, may = "\n".join(m["content"] for m in messages), str(schema)
            made, who = re.findall(r'"document_id": ?"(D\d+)"', text), firm(text.split("<eintrag>")[-1])
            if kind == "neu" and "create_file" in may and not made:
                return {"action": "create_file", "args": {"filename": f"Anschreiben {who}", "format": "pdf", "content": LETTER.replace("Werft Kiel AG", who)}}
            if kind == "neu" and "mail_draft" in may and '"entwurf"' not in text:
                mail = written(who, FIRMS.index(who))["mail"]
                return {"action": "mail_draft", "args": {"to": mail["an"], "subject": mail["betreff"], "body": mail["text"], "attachments": [made[-1], e.cv]}}
            if kind == "alt" and "edit_document" in may and "Hansa" in text and not re.search(r"Ergebnis von edit_document", text):
                return {"action": "edit_document", "args": {"document_id": re.findall(r"\bD\d+\b", text.split("<eintrag>")[-1])[0], "ersetzen": [{"alt": "halte bei der Hansa Logistik den Kontakt", "neu": "halte den Kontakt"}]}}
            return {"action": "report", "relevant": True, "text": "Fertig."}
    llm, plan = Storm(), e.app.llm.plan
    llm.plan = plan
    net = e.net.handler

    def shaky(req):
        if on[0] and R.random() < .1:
            raise httpx.ConnectError("weg", request=req)
        r = net(req)
        if on[0] and R.random() < .05:
            raise httpx.ReadTimeout("Antwort verloren", request=req)
        return r

    def wire(app):
        app.http_transport, app.warm_done = httpx.MockTransport(shaky), True
        app.channels.register("whatsapp", e.wa)
        app.__dict__["llm"] = llm
        for name in ("document.create", "document.edit", "mail.draft"):
            def cut(*a, _run=app.executor.ops[name].run):
                hit()
                r = _run(*a)
                hit()
                return r
            app.executor.ops[name].run = cut
        return app
    on[0] = False
    if kind == "neu":
        applications(e, 5)
        llm.work, llm.judge = writes, wrong_firm
    else:
        made = [old_file(e, f"Bewerbung {n}", letter(n, ersetzt={"halte den Kontakt": "halte bei der Hansa Logistik den Kontakt"} if n % 2 else {})) for n in range(5)]
        for n, d in enumerate(made):
            old_draft(e, f"Bewerbung {n}", d, e.cv)
        start(e)
        e.wa.texts.clear()
    with e.app.db.tx() as c:
        c.execute("DELETE FROM tasks WHERE kind!='work_list'")
    path, w, booms = e.app.cfg.config_path, Worker(wire(e.app)), 0
    on[0] = True
    for _ in range(900):
        try:
            with e.app.db.tx() as c:
                c.execute("UPDATE tasks SET not_before=NULL")
            if not (got := e.app.ledger.acquire(w.owner, kinds=["work_list"], lease_s=600)):
                break
            w.run_task(*got)
        except Boom:
            booms += 1
            e.app = wire(App(load_config(path)))
            w = Worker(e.app)
            e.app.ledger.release_all()
    on[0] = False
    e.app.channels.flush(force=True)
    assert booms
    if kind == "neu":
        return all_right(e, 5)
    assert len(e.g.drafts) == 5 and "5 von 5 erledigt" in e.wa.texts[-1] and len([m for m in e.app.documents.list("owner") if m["title"].startswith("Bewerbung")]) == 5
    for n, d in enumerate(made):
        data = e.app.documents.original("owner", newest(e, d))[1]
        mail = next(e.g.mail(x) for x in e.g.drafts if str(e.g.mail(x)["Subject"]) == f"Bewerbung {n}")
        assert not re.search("times|roman|serif", str(face(data)), re.I) and "Hansa" not in pymupdf.open("pdf", data)[0].get_text()
        assert next(p.get_payload(decode=True) for p in mail.iter_attachments() if p.get_filename() == f"Bewerbung {n}.pdf") == data
