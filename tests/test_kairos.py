"""Kairos ↔ STAN: Empfang (Token + Tailnet), getrennter Speicher, Abfragen, Eingang, Planvorschlag, Erinnerungen."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from stan.kairos.server import create_api, ip_allowed
from stan.util import BERLIN

TOKEN = "t" * 40


def conv(app, peer="491700000001", scope="owner", role="owner"):
    return app.sessions.get_or_create("whatsapp", peer, scope, role)


def snapshot():
    today = datetime.now(BERLIN).date().isoformat()
    return {"version": 1, "generatedAt": "x", "timezone": "Europe/Berlin",
            "today": {"date": today, "inbox": 2,
                      "people": [{"kind": "birthday", "name": "Oma Erna", "inDays": 0, "id": "p1"}],
                      "contracts": [{"id": "c1", "title": "Fitnessstudio", "daysToDeadline": 7, "noticeDeadline": today, "level": "soon"}],
                      "invoices": [], "waiting": []},
            "dayPlan": {"date": today, "workStart": "08:00", "workEnd": "17:00",
                        "events": [{"title": "Zahnarzt", "from": "09:00", "to": "10:00"}],
                        "suggestions": [{"title": "Steuererklärung", "from": "10:15", "to": "11:15", "why": "überfällig", "minutes": 60}]},
            "tomorrowPlan": {"date": today, "events": [], "suggestions": []},
            "weekBriefing": "Wochenüberblick\nTermine:\n• Mo Zahnarzt",
            "tasks": [{"id": "t1", "title": "Steuererklärung", "project": "Privat", "kind": "task", "dueDate": "2020-01-01", "status": "todo"},
                      {"id": "t2", "title": "Angebot Handwerker", "project": "Haus", "kind": "waiting", "waitingOn": "Firma Kühl",
                       "remindOn": today, "status": "todo"}],
            "milestones": []}


@pytest.fixture
def kapp(app):
    app.cfg.kairos.enabled = True
    app.cfg.secrets = {**(getattr(app.cfg, "secrets", None) or {}), "STAN_KAIROS_TOKEN": TOKEN}
    return app


def client(app, host="100.101.1.2"):
    return TestClient(create_api(app), client=(host, 50000))


def test_receiver_requires_tailnet_and_token(kapp):
    assert ip_allowed("100.64.0.1") and ip_allowed("127.0.0.1") and ip_allowed("fd7a:115c:a1e0::5")
    assert not ip_allowed("192.168.178.20") and not ip_allowed("100.128.0.1") and not ip_allowed("8.8.8.8")
    h = {"Authorization": f"Bearer {TOKEN}"}
    assert client(kapp, "192.168.178.20").get("/kairos/v1/ping", headers=h).status_code == 403
    assert client(kapp).get("/kairos/v1/ping", headers={"Authorization": "Bearer falsch"}).status_code == 401
    assert client(kapp).get("/kairos/v1/ping").status_code == 401
    assert client(kapp).get("/kairos/v1/ping", headers=h).json()["ok"]
    assert client(kapp).post("/kairos/v1/snapshot", headers=h, json={"version": 9}).status_code == 400


def test_snapshot_outbox_ack_roundtrip(kapp):
    h = {"Authorization": f"Bearer {TOKEN}"}
    c = client(kapp)
    assert c.post("/kairos/v1/snapshot", headers=h, json=snapshot()).json()["ok"]
    me = conv(kapp)
    r = kapp.agent.handle(me, "Kairos: Rückruf Meier morgen 14 Uhr")
    assert "Notiert für Kairos" in r.text
    items = c.get("/kairos/v1/outbox", headers=h).json()["items"]
    assert items and items[0]["kind"] == "capture" and items[0]["text"] == "Rückruf Meier morgen 14 Uhr"
    assert c.post("/kairos/v1/outbox/ack", headers=h, json={"acks": [{"id": items[0]["id"], "inboxIds": ["i1"]}]}).json()["acked"] == 1
    assert c.get("/kairos/v1/outbox", headers=h).json()["items"] == []
    # im eigenen Verlauf, damit Folge-Nachrichten Bezug haben
    assert kapp.sessions.history(me.conv_id, 20)[0]["content"].startswith("Kairos:")


def test_queries_answer_from_snapshot_without_llm(kapp):
    kapp.kairos.store.put_snapshot(snapshot())
    me = conv(kapp)
    r = kapp.agent.handle(me, "Wie sieht mein Tagesplan aus?")
    assert "09:00–10:00 Zahnarzt" in r.text and "10:15–11:15 Steuererklärung (überfällig)" in r.text
    assert "Stand von Kairos: heute" in r.text
    assert "Firma Kühl" in kapp.agent.handle(me, "Worauf warte ich gerade?").text
    assert "Steuererklärung" in kapp.agent.handle(me, "Was ist überfällig?").text
    assert "Fitnessstudio" in kapp.agent.handle(me, "/kairos fristen").text
    assert "Mo Zahnarzt" in kapp.agent.handle(me, "/kairos woche").text
    assert kapp.llm.calls == []


def test_plan_proposal_needs_yes(kapp):
    me = conv(kapp)
    kapp.llm.steps = [{"titel": "Umzug", "schritte": [
        {"text": "Kartons besorgen", "minuten": 30, "fertig": "20 Kartons da"},
        {"text": "Nachsendeauftrag stellen", "minuten": 15, "fertig": "Bestätigung per Mail"}]}]
    r = kapp.agent.handle(me, "Plan mir den Umzug im März")
    assert "Vorschlag für „Umzug“" in r.text and "(ja/nein)" in r.text
    assert kapp.kairos.store.pending_items() == []  # noch nichts in der Warteschlange
    r = kapp.agent.handle(me, "ja")
    assert "Kairos-Eingang" in r.text
    item = kapp.kairos.store.pending_items()[0]
    assert item["kind"] == "plan" and item["steps"][0] == {"text": "Kartons besorgen", "minutes": 30, "done": "20 Kartons da"}


def test_only_owner_and_only_when_enabled(kapp):
    kapp.kairos.store.put_snapshot(snapshot())
    kapp.cfg.whatsapp.shared_contacts = {"4915100000002": "person_anna"}
    anna = conv(kapp, "4915100000002", "person_anna", "shared")
    assert kapp.kairos.handle(anna, "/kairos") is None
    assert kapp.kairos.handle(anna, "Worauf warte ich?") is None
    assert "Steuererklärung" not in kapp.agent.handle(anna, "Was ist überfällig?").text
    kapp.cfg.kairos.enabled = False
    assert kapp.kairos.handle(conv(kapp), "/kairos") is None


def test_reminders_once_and_briefing_section(kapp):
    kapp.kairos.store.put_snapshot(snapshot())
    msg = kapp.kairos.reminders()
    assert "Nachfassen: Angebot Handwerker" in msg and "Kündigungsfrist Fitnessstudio: in 7 Tagen" in msg
    assert "Geburtstag Oma Erna heute" in msg
    assert kapp.kairos.reminders() is None  # nur einmal
    sec = kapp.kairos.briefing_section()
    assert "Tagesplan" in sec and "Zahnarzt" in sec


def test_no_snapshot_gives_helpful_hint(kapp):
    r = kapp.agent.handle(conv(kapp), "/kairos")
    assert "noch kein Stand" in r.text


def test_kairos_store_in_backup():
    from stan.bootstrap import BACKUP
    assert "kairos" in BACKUP["include"]


def test_calendar_requests_are_not_swallowed_by_kairos(kapp):
    kapp.kairos.store.put_snapshot(snapshot())
    me = conv(kapp)
    for t in ["Nimm nen Kalendereintrag vor (nicht in Kairos sondern direkt in meinem Kalender) 15-22 Uhr Weihnachtsmarkt",
              "Du hast die Google API, Kairos hat damit nichts zu tun, pack ihn in meinen Kalender, mit dem Termin von morgen "
              "hat das nichts zu tun check ich nicht",
              "Ja und du sollst jetzt den Termin heute 15-22 Uhr anlegen"]:
        assert kapp.kairos.handle(me, t) is None, t
    assert kapp.kairos.handle(me, "Siehst du mein Kairos Programm?") is not None
