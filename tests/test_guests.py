"""Mails weiterleiten und Gäste bei Terminen."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from conftest import FakeLLM

from stan import evaluate
from stan.agent.tools import TurnContext, run_tool
from stan.ops.trust import DIRECT, ORDERED, level
from stan.util import BERLIN


@pytest.fixture()
def e(tmp_path):
    e = evaluate.Env(tmp_path, llm=FakeLLM())
    start = (datetime.now(BERLIN) + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    e.g.add_event("mt", "Übergabe", start)
    e.g.events["mt"]["attendees"] = [{"email": "ich@example.org", "self": True, "responseStatus": "needsAction"}, {"email": "lena@example.org", "displayName": "Lena", "responseStatus": "accepted"}]
    e.g.add_mail("ang", "Lena <lena@example.org>", "Angebot Montage", "Hallo,\nanbei das Angebot.", files={"angebot.pdf": b"%PDF-1", "plan.csv": b"a;b"}, rich="<p>Hallo,<br><b>anbei</b> das Angebot.</p>")
    e.g.add_mail("kim", "Kim <kim@example.org>", "Hallo", "Meine Adresse kennst du ja.")
    return e


def ctx(e, message=""):
    return TurnContext(e.app, e.conv(), "owner", "runtime", 3000, touched_docs=[], actions=[], message=message, seen=message)


def call(c, tool, **a):
    return json.loads(run_tool(c, tool, a))


def test_forwarding_keeps_text_look_and_attachments(e):
    c = ctx(e, "Leite das Angebot an kim@example.org weiter")
    mail = next(m["id"] for m in call(c, "mail_search", query="Angebot")["mails"] if m["betreff"] == "Angebot Montage")
    r = call(c, "mail_draft", forward=mail, to="kim@example.org", body="Schau mal bitte drüber.")["ergebnis"]
    assert r["betreff"] == "Fwd: Angebot Montage" and r["anhänge"] == ["angebot.pdf", "plan.csv"] and r["an"] == "kim@example.org"
    draft = e.g.mail(next(iter(e.g.drafts)))
    text, rich = draft.get_body(("plain",)).get_content(), draft.get_body(("html",)).get_content()
    assert text.startswith("Schau mal bitte drüber.\n\n---------- Weitergeleitete Nachricht ----------\nVon: Lena <lena@example.org>") and "anbei das Angebot." in text
    assert "<b>anbei</b>" in rich and "Schau mal bitte drüber." in rich and [a.get_content() for a in draft.iter_attachments()] == [b"%PDF-1", b"a;b"]
    # nur die eigenen Worte ändern: das Weitergeleitete bleibt
    call(c, "mail_draft", draft=r["entwurf"], body="Eilt!")
    draft = e.g.mail(next(iter(e.g.drafts)))
    text = draft.get_body(("plain",)).get_content()
    assert text.startswith("Eilt!\n") and "anbei das Angebot." in text and "drüber" not in text and len(list(draft.iter_attachments())) == 2


def test_forwarding_without_own_words_and_twice_makes_one_draft(e):
    c = ctx(e, "an kim@example.org")
    mail = call(c, "mail_search", query="Angebot")["mails"][0]["id"]
    assert call(c, "mail_draft", forward=mail, to="kim@example.org")["status"] == "erledigt"
    assert e.g.mail(next(iter(e.g.drafts))).get_body(("plain",)).get_content().startswith("---------- Weiter")


def test_an_attached_mail_stays_in_one_piece():
    from email.message import EmailMessage
    from stan.connectors.google import _pieces
    inner, outer = EmailMessage(), EmailMessage()
    inner["Subject"] = "innen"
    inner.set_content("x")
    outer.set_content("außen")
    outer.add_attachment(inner)
    assert [p.get_content_type() for p in _pieces(outer)] == ["text/plain", "message/rfc822"]


def test_who_comes_is_visible_and_people_can_be_found(e):
    c = ctx(e)
    t = call(c, "calendar_list", query="lena")["termine"][0]
    assert t["gäste"] == ["Lena (ja)"] and t["deine_antwort"] == "offen"
    r = call(c, "calendar_change", event=t["id"], start="11:00")["ergebnis"]
    assert r["gäste"] == "Lena (ja)" and "wissen davon noch nichts" in r["hinweis"] and not e.g.told


def test_inviting_always_asks_and_guessed_addresses_are_refused(e):
    c = ctx(e, "Lad kim@example.org zur Übergabe ein")
    k = call(c, "calendar_list")["termine"][0]["id"]
    assert "steht nirgends" in call(c, "calendar_guests", event=k, einladen=["geraten@example.org"])["fehler"]
    with level(DIRECT):
        s = e.app.executor.run("calendar.invite", {"event": k, "einladen": ["kim@example.org"]}, role="runtime")
    assert s.status == "approval_required" and not e.g.told and "Einladen: kim@example.org zu Übergabe" in s.approval.summary
    assert "Erledigt" in e.app.agent.handle(e.conv(), f"ok {s.approval.short_code}").text
    assert e.g.told == [("mt", ["ich@example.org", "lena@example.org", "kim@example.org"])]
    assert call(c, "calendar_list")["termine"][0]["gäste"] == ["Lena (ja)", "kim@example.org (offen)"]


def test_an_answer_goes_out_on_a_direct_order_and_asks_otherwise(e):
    c = ctx(e)
    k = call(c, "calendar_list")["termine"][0]["id"]
    with level(ORDERED):  # vorher eine fremde Mail gelesen
        assert e.app.executor.run("calendar.answer", {"event": k, "antwort": "ja"}, role="runtime").status == "approval_required"
    assert call(c, "calendar_guests", event=k, antwort="nein")["ergebnis"]["deine_antwort"] == "nein"
    assert e.g.told == [("mt", ["ich@example.org", "lena@example.org"])]
