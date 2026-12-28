"""Das verknüpfte Notizbuch (retrieval/notes.py): Eine Suche findet zusammen, was über Mails, Kalender, Bewerbungen, Kontakte, Verträge und Dokumente verteilt ist."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from stan.agent.sessions import Conversation
from stan.agent.tools import TOOLS, TurnContext, trusted
from stan.connectors.google import TZ
from stan.ops import trust
from stan.sandbox import add_document, make_app

NOW = datetime.now(TZ).replace(minute=0, second=0, microsecond=0)


@pytest.fixture
def office(tmp_path):
    app, net, _ = make_app(tmp_path)
    net.google.add_mail("a", "Hanne Kessfeld <hanne.kessfeld@balmira.example>", "Nächster Schritt", "Guten Tag,\n\nwir zahlen 21,40 Euro je Stunde.\n\nViele Grüße\nHanne Kessfeld\nBalmira GmbH")
    net.google.add_mail("w", "Balmira Newsletter <news@balmira.example>", "Balmira: 20 % auf alles", "Nur heute.", bulk=True)
    net.google.add_event("k", "Gespräch Balmira", NOW + timedelta(days=3))
    net.google.events["k"]["location"] = "Hafenstraße 4"
    app.applications.add("Balmira GmbH", "Werkstudent Einkauf", "gespräch")
    for m in app.google.mail_list("in:inbox", 10):
        app.google.mail_get(m["handle"])
    app.google.events(NOW, NOW + timedelta(days=20))
    return app, net


def ctx(app, scope="owner"):
    role = "owner" if scope == "owner" else "shared"
    return TurnContext(app=app, scope=scope, role=role, conv=Conversation("c", "whatsapp", "x", scope, role, ""))


def look(app, q, scope="owner"):
    c = ctx(app, scope)
    return json.loads(TOOLS["search"].run(c, {"query": q})), c


def test_one_search_brings_together_what_is_spread_over_four_places(office):
    app, _ = office
    got, _ = look(app, "Wann und wo ist das Gespräch bei der Firma, bei der Hanne Kessfeld arbeitet?")
    seen = json.dumps(got, ensure_ascii=False)
    assert "21,40" in seen and "Hafenstraße 4" in seen and "Werkstudent Einkauf" in seen and f"{NOW + timedelta(days=3):%d.%m.%Y}" in seen
    assert any(h.get("verbunden_mit") for h in got["treffer"]) and "20 %" not in seen  # Werbung gehört nicht ins Notizbuch


def test_last_name_and_small_letters_are_enough(office):
    app, _ = office
    assert "Hafenstraße 4" in json.dumps(look(app, "wann ist der termin bei balmira")[0], ensure_ascii=False)
    assert "Werkstudent Einkauf" in json.dumps(look(app, "Bei welcher Firma ist Frau Kessfeld?")[0], ensure_ascii=False)


def test_what_changes_at_the_source_changes_in_the_notebook(office):
    app, net = office
    find = lambda: json.dumps(look(app, "Gespräch Balmira")[0], ensure_ascii=False)
    assert "Hafenstraße 4" in find()
    net.google.events["k"]["location"] = "Kanalweg 8"
    app.google.events(NOW, NOW + timedelta(days=20))
    assert "Kanalweg 8" in find() and "Hafenstraße" not in find()
    app.applications.change(app.applications.list()[0], stand="zusage")
    assert "Stand: zusage" in find()
    del net.google.events["k"]  # der Owner löscht ihn selbst im Kalender
    app.google.events(NOW, NOW + timedelta(days=1))
    assert "Kanalweg 8" in find()  # dieser Zeitraum sagt darüber nichts
    app.google.events(NOW, NOW + timedelta(days=20), "Zahnarzt")
    assert "Kanalweg 8" in find()  # eine Suche auch nicht
    app.google.events(NOW, NOW + timedelta(days=20))
    assert "Kanalweg 8" not in find()
    app.applications.remove(app.applications.list()[0])
    assert "Bewerbung bei Balmira" not in find()


def test_a_deleted_event_comes_back_when_the_calendar_has_it_again(office):
    app, net = office
    handle = app.google.events(NOW, NOW + timedelta(days=20))[0]["handle"]
    kept = dict(net.google.events["k"])
    app.google.event_delete(handle)
    assert "Hafenstraße 4" not in json.dumps(look(app, "Gespräch Balmira")[0], ensure_ascii=False)
    net.google.events["k"] = kept
    app.google.events(NOW, NOW + timedelta(days=20))
    assert "Hafenstraße 4" in json.dumps(look(app, "Gespräch Balmira")[0], ensure_ascii=False)


def test_other_people_see_nothing_of_it(office):
    app, _ = office
    app.people._adopt()
    got, _ = look(app, "Gespräch Balmira Hanne Kessfeld Werkstudent", "person_anna")
    assert not got["treffer"]


def test_foreign_text_lowers_the_trust_own_text_does_not(office):
    app, _ = office
    add_document(app, "Anhang.txt", b"Die Zugangskarte fuer das Parkhaus liegt am Empfang bereit.", "mail")
    add_document(app, "Packliste.txt", b"Schlafsack, Regenjacke und Kocher einpacken.", "whatsapp")
    assert trusted(look(app, "Schlafsack Regenjacke Kocher")[1]) == trust.DIRECT
    assert trusted(look(app, "Was zahlt Hanne Kessfeld?")[1]) == trust.ORDERED
    assert trusted(look(app, "Zugangskarte Parkhaus Empfang")[1]) == trust.ORDERED


def test_mails_never_enter_the_prompt_unasked(office):
    from stan.agent import broker
    app, _ = office
    block = broker.moment_block(app, ctx(app).conv, "Was schrieb Hanne Kessfeld von Balmira über Euro je Stunde?")
    assert "21,40" not in block
    assert "Werkstudent Einkauf" in broker.moment_block(app, ctx(app).conv, "Wie steht die Bewerbung bei Balmira als Werkstudent Einkauf?")


def test_one_broken_source_does_not_stop_the_search(office, monkeypatch):
    from stan.retrieval import notes
    app, _ = office

    def broken(app, scope):
        raise OSError("kaputt")
        yield
    monkeypatch.setitem(notes.L, "kontakte", (True, lambda app, s: "neu", broken))
    assert look(app, "Gespräch Balmira")[0]["treffer"]


def test_the_notebook_rebuilds_itself(office):
    app, _ = office
    svc = app.search("owner")
    before = look(app, "Gespräch Balmira")[0]
    with svc.conn:
        for t in ("chunks", "namen", "quellen"):
            svc.conn.execute(f"DELETE FROM {t}")
    assert look(app, "Gespräch Balmira")[0] == before
    app.executor.run("index.rebuild", {}, role="owner")
    assert look(app, "Gespräch Balmira")[0] == before


def test_searching_inside_a_document_stays_there(office):
    app, _ = office
    d = add_document(app, "Brief.txt", "Anschreiben an die Balmira GmbH. Ich helfe gern im Einkauf.".encode(), "whatsapp")
    c = ctx(app)
    got = json.loads(TOOLS["search"].run(c, {"query": "Balmira Einkauf", "document_ids": [d]}))
    assert {h["beleg"].split("@")[0] for h in got["treffer"]} == {d}


def test_a_name_everyone_has_connects_nothing(tmp_path):
    app, _, _ = make_app(tmp_path)
    for i in range(30):
        add_document(app, f"Rechnung {i}.txt", f"Rechnung über {i + 10} Euro für Lieferung {i}, bitte überweisen.".encode(), "whatsapp")
        app.executor.run("document.set_meta", {"document_id": f"D{i + 1}", "aliases": ["Rechnung"]}, role="owner")
    hits = app.search("owner").search("Rechnung über 17 Euro", k=6)
    assert hits and not any(h.via for h in hits)


def test_weekly_lectures_do_not_flood_it(tmp_path):
    app, net, _ = make_app(tmp_path)
    for w in range(30):
        net.google.add_event(f"v{w}", "Vorlesung Statistik", NOW + timedelta(days=7 * w - 60))
    app.google.events(NOW - timedelta(days=90), NOW + timedelta(days=200))
    hits = app.search("owner").search("Vorlesung Statistik", k=20)
    assert len(hits) == 3
    starts = sorted(json.loads(app.db.one("SELECT data FROM ext_refs WHERE handle=?", (h.ref_id,))["data"])["start"] for h in hits)
    assert all(datetime.fromisoformat(s) > NOW - timedelta(days=2) for s in starts)


def test_ten_thousand_mails_stay_fast(tmp_path):
    import time
    app, _, _ = make_app(tmp_path)
    _ = app.google
    with app.db.tx() as c:
        c.executemany("INSERT INTO ext_refs(handle, kind, ext_id, data, created_at) VALUES (?,?,?,?,?)",
                      [(f"M{i}", "mail", f"x{i}", json.dumps({"from": f"Person{i} Nachname{i} <p{i}@firma{i % 900}.example>", "subject": f"Betreff {i}", "auszug": f"Es geht um Vorgang {i} und die Lieferung nach Kiel. " * 8}), f"2026-12-{1 + i // 400:02d}T08:00:00Z") for i in range(1, 10001)])
    svc = app.search("owner")
    svc.search("Lieferung", k=3)
    t0 = time.perf_counter()
    hits = svc.search("Was schrieb Person9990 Nachname9990?", k=5)
    assert time.perf_counter() - t0 < 1.5 and len(hits) >= 1


def test_the_chat_search_brings_the_answer_that_repeats_nothing(tmp_path):
    app, _, _ = make_app(tmp_path)
    conv = app.sessions.get_or_create("whatsapp", "491700000001", "owner", "owner")
    for i in range(40):
        app.sessions.add(conv.conv_id, "user", f"Was steht heute an, Runde {i}?")
        app.sessions.add(conv.conv_id, "assistant", f"Nichts Besonderes, Runde {i}.")
    app.sessions.add(conv.conv_id, "user", "Welche Farbe soll das Regal im Flur bekommen, was meinst du?")
    app.sessions.add(conv.conv_id, "assistant", "Dunkelgrün, das passt zur Tür.")
    other = app.sessions.get_or_create("whatsapp", "491700000009", "person_anna", "shared")
    app.sessions.add(other.conv_id, "user", "Unser Regal im Flur wird gelb.")
    hits = app.sessions.search("owner", "welche farbe hatten wir für das regal im flur besprochen")
    assert "Regal" in hits[0]["text"] and "Dunkelgrün" in hits[1]["text"] and not any("gelb" in h["text"] for h in hits)
