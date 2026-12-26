"""Ausführen statt Ankündigen: Korrektur bei Ankündigungen, Folge-Nachrichten („ja mach“), Aktionszeilen im
Verlauf, strukturierte Komprimierung und Kontextbudget in der Schrittschleife."""

import json

from stan.agent import broker
from stan.agent.steps import fit_messages


def history_messages(app, conv):
    """Der Verlauf, wie ihn das Modell bekommt: das Protokoll zur letzten Antwort als eigene Nachricht am Ende."""
    out, log = broker.weave(app, conv)
    return [*out, {"role": "user", "content": log}] if log else out


def owner_conv(app):
    return app.sessions.get_or_create("whatsapp", "491700000001", "owner", "owner")


def tool_names(schema):
    return [v["properties"]["action"]["const"] for v in schema["oneOf"]]


def wa(app):
    sent = []

    class WA:
        def send_text(self, to, text):
            sent.append((to, text))

        def status(self):
            return "open"

    app.channels.register("whatsapp", WA())
    return sent


REMIND = {"action": "set_reminder", "args": {"text": "Müll rausbringen", "in_minutes": 60}}


# ---------------- Ankündigung erkennen ----------------
# ---------------- Inline-„answer“ mit Ankündigung → Korrektur → Werkzeug ----------------
def test_inline_announcement_is_corrected_and_tool_runs(app):
    conv = owner_conv(app)
    app.llm.steps = [{"action": "answer", "text": "Ich lege die Erinnerung jetzt an …", "stand": "noch_offen"},
                     lambda msgs: REMIND if "only an announcement" in msgs[-1]["content"] else {"action": "answer", "text": "?"},
                     lambda msgs: {"action": "answer", "text": "Erinnerung gesetzt: in einer Stunde." if '"erledigt"' in msgs[-1]["content"] else "?"}]
    r = app.agent.handle(conv, "Erinnere mich in einer Stunde an den Müll")
    assert r.text == "Erinnerung gesetzt: in einer Stunde."
    assert [s.get("tool") for s in r.steps if s.get("tool")] == ["set_reminder"]
    assert any(s.get("stand") == "noch_offen" for s in r.steps)
    assert len(app.reminders.list(conv.scope)) == 1
    last = app.sessions.history(conv.conv_id)[-1]
    assert last["meta"]["announce"] is False and last["meta"]["actions"][0]["op"] == "set_reminder"


def test_correction_only_once_and_honest_hint(app):
    conv = owner_conv(app)
    app.llm.steps = [{"action": "answer", "text": "Einen Moment, ich prüfe das.", "stand": "noch_offen"},
                     {"action": "answer", "text": "Ich lege die Erinnerung gleich an.", "stand": "noch_offen"}]
    r = app.agent.handle(conv, "Erinnere mich in einer Stunde an den Müll")
    assert sum(1 for c in app.llm.calls if c[0] == "json") == 2  # genau eine Korrektur, keine Endlosschleife
    assert "noch nichts" in r.text
    h = app.sessions.history(conv.conv_id)[-1]
    assert h["meta"]["announce"] is True
    # Im nächsten Prompt ist die Ankündigung als „nichts ausgeführt“ markiert
    msgs = history_messages(app, conv)
    assert "nichts ausgeführt" in msgs[-1]["content"]


def test_question_back_is_not_corrected(app):
    app.llm.steps = [{"action": "answer", "text": "Um wie viel Uhr soll ich dich erinnern?"}]
    r = app.agent.handle(owner_conv(app), "Erinnere mich morgen an den Müll")
    assert r.text.startswith("Um wie viel Uhr") and len(app.llm.calls) == 1


# ---------------- Folge-Nachrichten nach einer Rückfrage ----------------
def test_ja_mach_after_question_runs_tool(app):
    conv = owner_conv(app)
    app.llm.steps = [{"action": "answer", "text": "Morgen früh um 7 oder lieber in einer Stunde?"}]
    app.agent.handle(conv, "Erinnere mich an den Müll")
    app.llm.calls.clear()
    app.llm.steps = [REMIND, {"action": "answer", "text": "Erinnerung gesetzt: in einer Stunde."}]
    r = app.agent.handle(conv, "ja mach, in einer Stunde")
    assert "set_reminder" in tool_names(app.llm.calls[0][2])
    assert r.steps[0]["tool"] == "set_reminder" and len(app.reminders.list(conv.scope)) == 1
    assert any("Müll" in m["content"] for m in app.llm.calls[0][1])  # der Bezug steht im Verlauf


def test_plain_ja_mach_after_announcement(app):
    conv = owner_conv(app)
    app.llm.steps = [{"action": "answer", "text": "Ich lege die Erinnerung an …"},
                     {"action": "answer", "text": "Ich lege die Erinnerung an …"}]
    app.agent.handle(conv, "Erinnere mich in einer Stunde an den Müll")
    app.llm.steps = [REMIND, {"action": "answer", "text": "Erledigt."}]
    r = app.agent.handle(conv, "ja mach")
    assert r.steps[0]["tool"] == "set_reminder"


# ---------------- Aktions- und Freigabezeile im Verlauf ----------------
def test_history_contains_action_and_approval_line(app):
    sent = wa(app)
    conv = owner_conv(app)
    app.llm.steps = [{"action": "send_message", "args": {"to": "4915112345678", "text": "Bin gleich da"}},
                     {"action": "answer", "text": "Nachricht vorbereitet, wartet auf Freigabe."}]
    r = app.agent.handle(conv, "Schreib Anna per WhatsApp an 4915112345678: Bin gleich da")
    code = r.approvals[0].short_code
    msgs = history_messages(app, conv)
    assert msgs[-1] == {"role": "user", "content": f"[Aktionen: send_message: Freigabe {code} offen]"}  # nie in STANs eigener Antwort
    assert "Aktionen" not in msgs[-2]["content"]
    # Freigabe per Code landet ebenfalls im Verlauf – das Modell weiß danach, dass sie erledigt ist
    assert app.agent.handle(conv, f"ok {code}").text.startswith("Erledigt") and sent
    msgs = history_messages(app, conv)
    assert msgs[-3]["content"].endswith(f"ok {code}") and "message.send: erledigt" in msgs[-1]["content"]


def test_action_line_is_prefix_stable(app):
    conv = owner_conv(app)
    app.llm.steps = [REMIND, {"action": "answer", "text": "Erinnerung gesetzt."}]
    app.agent.handle(conv, "Erinnere mich in einer Stunde an den Müll")
    first = history_messages(app, conv)
    app.llm.answers = ["Gern."]
    app.agent.handle(conv, "Danke")
    second = history_messages(app, conv)
    assert second[:len(first) - 1] == first[:-1] and second[len(first) - 1]["content"].startswith(first[-1]["content"])
    assert "set_reminder: erledigt" in first[-1]["content"]


# ---------------- Komprimierung ----------------
def test_compaction_keeps_done_and_open_and_drops_announcements(app):
    sent = wa(app)
    conv = owner_conv(app)
    app.llm.steps = [REMIND, {"action": "answer", "text": "Erinnerung gesetzt."}]
    app.agent.handle(conv, "Erinnere mich in einer Stunde an den Müll")
    app.llm.steps = [{"action": "send_message", "args": {"to": "4915112345678", "text": "Bin gleich da"}},
                     {"action": "answer", "text": "Wartet auf Freigabe."}]
    code = app.agent.handle(conv, "Schreib Anna per WhatsApp an 4915112345678: Bin gleich da").approvals[0].short_code
    app.llm.steps = [{"action": "answer", "text": "Einen Moment, ich schaue nach.", "stand": "noch_offen"}] * 2
    app.agent.handle(conv, "Erinnere mich an die Steuererklärung")
    for i in range(3):
        app.llm.answers = ["Gern geschehen."]
        app.agent.handle(conv, "Danke")
    app.cfg.agent.history_tokens = 60
    assert broker.compact_history(app, conv, app.cfg.agent.history_tokens)
    s = app.sessions.get(conv.conv_id).summary
    assert "Erledigt:" in s and "set_reminder: erledigt" in s
    assert "Offen:" in s and f"Freigabe {code}" in s
    assert "Steuererklärung" in s           # der Auftrag selbst bleibt
    assert "ich schaue nach" not in s       # die Ankündigung nicht
    assert "Gern geschehen" in s or "Danke" not in s
    assert not sent


def test_summary_drops_decided_approvals_and_respects_limit(app):
    prev = "Offen:\n- Freigabe ZZZZZ: alt (wartet auf ok ZZZZZ)\nVerlauf:\n" + "\n".join(f"- Nutzer: Zeile {i}" for i in range(50))
    out = broker.summarize(app, prev, [{"role": "user", "content": "Neue Frage " + "x" * 300, "meta": {}}])
    assert "ZZZZZ" not in out              # nicht mehr offen
    assert len(out) <= broker.SUMMARY_CHARS and "Neue Frage" in out
    assert all(line.startswith(("- ", "Erledigt:", "Offen:", "Verlauf:")) for line in out.splitlines())


def test_old_unstructured_summary_is_migrated(app):
    out = broker.summarize(app, "- Nutzer: alte Frage\n- STAN: alte Antwort", [])
    assert out.startswith("Verlauf:") and "alte Frage" in out


# ---------------- Schleife und Budget ----------------
def test_three_invalid_steps_stop_early(app):
    app.llm.steps = [{"action": "set_reminder", "args": {}}, {"action": "set_reminder", "args": {"x": 1}}, {"action": "set_reminder", "args": {}}, REMIND]
    app.llm.answers = ["Das hat nicht geklappt."]
    r = app.agent.handle(owner_conv(app), "Erinnere mich in einer Stunde an den Müll")
    assert [s for s in r.steps if s.get("invalid")] and not any(s.get("tool") for s in r.steps)
    assert "set_reminder" in r.steps[0]["invalid"]  # verständliche Meldung statt „not valid under any“
    assert sum(1 for c in app.llm.calls if c[0] == "json") == 3


def test_fit_messages_shrinks_old_tool_results():
    msgs = [{"role": "system", "content": "s" * 300}]
    for i in range(4):
        msgs += [{"role": "assistant", "content": "{}"}, {"role": "user", "content": f"Ergebnis von search {i}:" + "x" * 6000}]
    assert fit_messages(msgs, 3500)
    assert len(msgs[-1]["content"]) > 6000 and "gekürzt" in msgs[2]["content"]
    assert not fit_messages([{"role": "user", "content": "y" * 30000}], 1000)


def test_inline_text_length_matches_step_tokens(app):
    app.llm.steps = [{"action": "answer", "text": "Ok."}]
    app.agent.handle(owner_conv(app), "kurz: Erinnere mich morgen an den Müll")
    schema = app.llm.calls[0][2]
    assert schema["oneOf"][0]["properties"]["text"]["maxLength"] <= 300 * 3


def test_step_instruction_forbids_announcing():
    assert "Never announce" in broker.STEP_INSTRUCTION_INLINE and "Call it NOW" in broker.STEP_INSTRUCTION_INLINE
    assert json.dumps(broker.NUDGE_INSTRUCTION)
