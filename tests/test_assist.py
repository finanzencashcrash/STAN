"""Self-Chat, Zusammenfassen, Zwischenmeldung, Zitate, Erinnerungen, Chatsuche, Wochenplan, Recherche, Sprache, Bilder."""

import base64
import json
import threading
import time

import pytest
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx

from conftest import ingest

from stan.channels.base import Inbound, mergeable
from stan.util import BERLIN

F = {"google", "web", "learning", "weather", "news"}


def owner_conv(app, peer="491700000001"):
    return app.sessions.get_or_create("whatsapp", peer, "owner", "owner")


class FakeWA:
    def __init__(self):
        self.sent, self.voice, self.progress_msgs = [], [], []

    def status(self):
        return "open"

    def send_text(self, to, text):
        self.sent.append((to, text))

    def send_voice(self, to, ogg):
        self.voice.append((to, ogg))

    def progress(self, to, text):
        self.progress_msgs.append((to, text))

    def owner_target(self):
        return "491700000001"


def collect(app, msgs, wait=1.5):
    """Nachrichten über den Hub einreihen und Antworten einsammeln."""
    out, done = [], threading.Event()

    def reply(text):
        out.append(text)
        done.set()

    for m in msgs:
        assert app.channels.submit(m, reply)
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.05)
    return out


# ---------------- Router ----------------
# ---------------- Self-Chat + WhatsApp-Payload ----------------
def test_self_chat_is_owner_and_payload_fields(app):
    app.cfg.whatsapp.owner_numbers = []
    from stan.channels.whatsapp import WhatsAppChannel
    wa = WhatsAppChannel(app)
    got = {}
    app.channels.submit = lambda msg, reply: got.setdefault("msg", msg) is not None
    wa.typing = lambda *a: None
    wa.handle_inbound({"message_id": "X1", "from": "491709999999", "reply_jid": "491709999999@s.whatsapp.net",
                       "self_chat": True, "text": "und morgen?", "quoted": {"id": "Q", "text": "Termine K3 K4"}})
    m = got["msg"]
    assert m.self_chat and m.quoted == "Termine K3 K4" and m.reply_to == "491709999999@s.whatsapp.net"
    assert app.channels.resolve_identity(m) == ("owner", "owner")
    # Self-Chat abgeschaltet: unbekannte Nummer wird wieder ignoriert
    app.cfg.whatsapp.self_chat = False
    assert app.channels.resolve_identity(m) is None
    # Fremde können sich nicht als Self-Chat ausgeben, ohne dass der Sidecar das setzt; Gruppen nie
    g = Inbound("whatsapp", "491709999999", "x", self_chat=True, is_group=True, group_id="1@g.us")
    app.cfg.whatsapp.self_chat = True
    assert app.channels.resolve_identity(g) is None


def test_voice_flag_from_sidecar(app):
    from stan.channels.whatsapp import WhatsAppChannel
    wa = WhatsAppChannel(app)
    got = {}
    app.channels.submit = lambda msg, reply: got.setdefault("msg", msg) is not None
    wa.typing = lambda *a: None
    wa.handle_inbound({"message_id": "V1", "from": "491700000001", "text": "",
                       "media": {"filename": "sprachnachricht.ogg", "data_b64": base64.b64encode(b"OggS..").decode(),
                                 "voice": True}})
    assert got["msg"].voice and got["msg"].attachments[0][0] == "sprachnachricht.ogg"


# ---------------- Zusammenfassen + Zwischenmeldung ----------------
def test_debounce_merges_quick_messages_but_not_commands(app):
    app.cfg.whatsapp.debounce_s = 0.3
    app.cfg.whatsapp.progress_after_s = 0
    seen = []
    app.llm.answers = [lambda msgs: seen.append(json.dumps(msgs, ensure_ascii=False)) or "Antwort"]
    msgs = [Inbound("whatsapp", "491700000001", "Hey", message_id="a1"),
            Inbound("whatsapp", "491700000001", "was steht morgen an?", message_id="a2")]
    out = collect(app, msgs, 1.2)
    assert out == ["Antwort"] and "Hey\\nwas steht morgen an?" in seen[0]
    assert not mergeable(Inbound("whatsapp", "1", "ok ABCDE")) and not mergeable(Inbound("whatsapp", "1", "/status"))
    out = collect(app, [Inbound("whatsapp", "491700000001", "Hallo", message_id="b1"),
                        Inbound("whatsapp", "491700000001", "/hilfe", message_id="b2")], 1.2)
    assert len(out) == 2 and out[1].startswith("STAN-Befehle")


def test_progress_notice_on_slow_turn(app):
    wa = FakeWA()
    app.channels.register("whatsapp", wa)
    app.cfg.whatsapp.debounce_s = 0
    app.cfg.whatsapp.progress_after_s = 0.2
    app.llm.answers = [lambda msgs: time.sleep(0.6) or "Fertig."]
    out = collect(app, [Inbound("whatsapp", "491700000001", "Hallo", message_id="p1", reply_to="491700000001")], 1.2)
    assert out == ["Fertig."]
    assert len(wa.progress_msgs) == 1 and "🙂" not in wa.progress_msgs[0][1]


# ---------------- Sprache ----------------
def test_voice_note_transcribed_and_spoken_reply(app, tmp_path):
    wa = FakeWA()
    app.channels.register("whatsapp", wa)
    app.cfg.whatsapp.debounce_s = 0
    app.cfg.whatsapp.progress_after_s = 0
    v = app.voice
    v.can_transcribe = lambda: True
    v.transcribe = lambda data, name: "wie wird das Wetter"
    model = tmp_path / "de.onnx"
    model.write_bytes(b"x")
    app.cfg.voice.reply_with_voice = True
    app.cfg.voice.piper_model = str(model)
    app.cfg.voice.piper_bin = app.cfg.voice.ffmpeg_bin = "true"
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd[0], kw.get("input")))
        out = cmd[cmd.index("--output_file") + 1] if "--output_file" in cmd else cmd[-1]
        open(out, "wb").write(b"OggS-fake")
        return SimpleNamespace(returncode=0, stderr=b"")
    v.run = fake_run
    seen = []
    app.llm.answers = [lambda msgs: seen.append(json.dumps(msgs, ensure_ascii=False)) or "Regen. Schirm einpacken [D1 S.2] https://x.y"]
    out = collect(app, [Inbound("whatsapp", "491700000001", "", [("sprachnachricht.ogg", b"OggS")],
                                message_id="v1", voice=True, reply_to="491700000001")], 1.0)
    assert out[0].startswith("Verstanden: „wie wird das Wetter“") and "Regen" in out[0] and "wie wird das Wetter" in seen[0]
    assert wa.voice and wa.voice[0][1] == b"OggS-fake"
    spoken = calls[0][1].decode()
    assert "D1" not in spoken and "http" not in spoken and spoken.startswith("Regen")


def test_voice_without_whisper_explains(app):
    app.cfg.whatsapp.debounce_s = 0
    app.voice.can_transcribe = lambda: False
    out = collect(app, [Inbound("whatsapp", "491700000001", "", [("s.ogg", b"OggS")], message_id="v2", voice=True)], 0.6)
    assert "stan[stt]" in out[0]


def test_speakable_trims():
    from stan.channels.voice import speakable
    s = speakable("• Punkt eins [D3 S.4]\n• Punkt zwei\n'ok ABCDE' oder 'nein ABCDE'\n" + "Satz. " * 200, 120)
    assert "D3" not in s and "ABCDE" not in s and len(s) < 160 and s.endswith(".")


# ---------------- Zitate ----------------
def test_quoted_ok_decides_approval(app):
    conv = owner_conv(app)
    r = app.executor.run("message.send", {"channel": "whatsapp", "to": "491700000002", "text": "Hi"}, role="runtime")
    code = r.approval.short_code
    out = app.agent.handle(conv, "ok", quoted=f"Freigabe nötig [{code}]: WhatsApp an Anna\n'ok {code}' oder 'nein {code}'").text
    assert code not in out or "Erledigt" in out or "Nicht ausgeführt" in out
    assert app.approvals.by_code(code) is None  # entschieden, nicht mehr offen
    assert app.llm.calls == []  # deterministisch, ohne Modell


def test_quoted_context_reaches_prompt(app):
    conv = owner_conv(app)
    seen = []
    app.llm.answers = [lambda msgs: seen.append(json.dumps(msgs, ensure_ascii=False)) or "Ja."]
    app.agent.handle(conv, "und wann war das nochmal?", quoted="Klausur Statistik am 12.02.")
    assert "Klausur Statistik am 12.02." in seen[0] and "Bezug" in seen[0]


# ---------------- Erinnerungen ----------------
def test_reminder_tool_deliver_and_recur(app):
    conv = owner_conv(app)
    sent = []
    app.channels.notify_owner = lambda text, **kw: sent.append(text) or True
    app.llm.steps = [{"action": "set_reminder", "args": {"text": "Wäsche aufhängen", "in_minutes": 20}},
                     {"action": "answer"}]
    app.llm.answers = ["Erinnerung steht: in 20 Minuten."]
    r = app.agent.handle(conv, "erinner mich in 20 minuten an die wäsche")
    assert r.steps[0]["tool"] == "set_reminder" and "erledigt" in r.steps[0]["result"]
    tools_offered = json.dumps(app.llm.calls[0][2])
    assert "set_reminder" in tools_offered
    rs = app.reminders.list("owner")
    assert len(rs) == 1 and rs[0]["id"] == "R1"
    assert app.reminders.deliver() == 0  # noch nicht fällig
    later = datetime.now(BERLIN) + timedelta(minutes=21)
    assert [d["text"] for d in app.reminders.due(later)] == ["Wäsche aufhängen"]
    assert app.reminders.list("owner") == []  # einmalig -> erledigt, nicht doppelt
    # Wiederholung werktags: Freitag 9:00 -> Montag 9:00
    fri = (datetime.now(BERLIN) + timedelta(days=7)).replace(hour=9, minute=0, second=0, microsecond=0)
    fri += timedelta(days=(4 - fri.weekday()) % 7)
    app.reminders.create("owner", "Standup", fri, "weekdays")
    app.reminders.due(fri + timedelta(minutes=1))
    nxt = [r for r in app.reminders.list("owner") if r["text"] == "Standup"][0]
    assert nxt["wann"].startswith(f"Mo {fri + timedelta(days=3):%d.%m.} 09:00")
    assert "Standup" in app.agent.handle(conv, "/erinnerungen").text
    assert app.executor.run("reminder.cancel", {"id": nxt["id"]}, role="runtime").ok
    assert app.reminders.list("owner") == []


def test_reminder_monthly_and_past_rejected(app):
    from stan.services.reminders import next_due
    assert next_due(datetime(2027, 1, 31, 8, 0, tzinfo=BERLIN), "monthly").day == 28
    r = app.executor.run("reminder.create", {"text": "x", "date": "2020-01-01", "time": "09:00"}, role="runtime")
    assert not r.ok and "Vergangenheit" in r.message
    assert app.executor.run("reminder.create", {"text": "x", "in_minutes": 5}, role="shared").status != "done"


def test_worker_delivers_due_reminder(app):
    from stan.services.worker import Worker
    sent = []
    app.channels.notify_owner = lambda text, **kw: sent.append((text, kw.get("push"))) or True
    app.reminders.create("owner", "Medikament", datetime.now(BERLIN) - timedelta(minutes=1))
    Worker(app).tick()
    assert sent == [("Erinnerung: Medikament", "STAN: Erinnerung")]


# ---------------- Chatsuche ----------------
def test_chat_search_finds_archived_turns_and_respects_scope(app):
    conv = owner_conv(app)
    app.sessions.add(conv.conv_id, "user", "Für die Bachelorarbeit nehme ich das Thema Lieferketten-Resilienz.")
    app.sessions.add(conv.conv_id, "assistant", "Notiert.")
    app.sessions.archive_oldest(conv.conv_id, 0)
    other = app.sessions.get_or_create("whatsapp", "491700000002", "person_anna", "shared")
    app.sessions.add(other.conv_id, "user", "Bachelorarbeit von Anna: Marketing")
    hits = app.sessions.search("owner", "was hab ich zur Bachelorarbeit gesagt")
    assert "Lieferketten" in hits[0]["text"] and hits[0]["von"] == "du" and [h["text"] for h in hits[1:]] == ["Notiert."]  # die Antwort daneben gehört dazu
    assert all("Anna" not in h["text"] for h in hits)
    assert app.sessions.search("person_anna", "Bachelorarbeit")[0]["text"].startswith("Bachelorarbeit von Anna")
    app.llm.steps = [{"action": "chat_search", "args": {"query": "Bachelorarbeit Thema"}}, {"action": "answer"}]
    app.llm.answers = [lambda msgs: "Lieferketten-Resilienz." if "Lieferketten" in json.dumps(msgs, ensure_ascii=False) else "?"]
    assert app.agent.handle(conv, "was hab ich dir zur Bachelorarbeit gesagt?").text == "Lieferketten-Resilienz."


# ---------------- Wochenplan ----------------
def test_weekly_plan_sections_and_priorities(app):
    app.executor.run("active.add", {"section": "Deadlines", "text": "Hausarbeit abgeben",
                                    "due": (datetime.now(BERLIN) + timedelta(days=3)).strftime("%Y-%m-%d")}, role="owner")
    app.reminders.create("owner", "Zahnarzt anrufen", datetime.now(BERLIN) + timedelta(days=1))
    app.llm.answers = ["1. Hausarbeit fertigstellen\n2. Zahnarzt anrufen\n3. Lernkarten"]
    out = app.agent.handle(owner_conv(app), "/woche").text
    assert out.startswith("Wochenplan") and "Prioritäten" in out
    assert "Hausarbeit" in out and "Zahnarzt anrufen" in out and "Fristen" in out


def test_weekly_plan_scheduled_sunday_only(app, monkeypatch):
    from stan.services import worker as w
    app.cfg.whatsapp.enabled = True

    class Sun(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 20, 19, 0, tzinfo=BERLIN)
    monkeypatch.setattr(w, "datetime", Sun)
    w.Worker(app).schedule()
    assert app.db.one("SELECT COUNT(*) n FROM tasks WHERE kind='weekly_plan'")["n"] == 1
    w.Worker(app).schedule()
    assert app.db.one("SELECT COUNT(*) n FROM tasks WHERE kind='weekly_plan'")["n"] == 1


# ---------------- Recherche ----------------
def research_handler(req: httpx.Request):
    u = str(req.url)
    if req.url.path == "/search":
        return httpx.Response(200, json={"results": [
            {"title": "Förderung A", "url": "https://a.example/foerderung", "content": "x"},
            {"title": "Förderung B", "url": "https://b.example/info", "content": "y"}]})
    if u.startswith("https://a.example"):
        return httpx.Response(200, html="<html><title>BAFA</title><body><p>" + "Zuschuss 30 Prozent. " * 30 + "</p></body></html>")
    if u.startswith("https://b.example"):
        return httpx.Response(200, html="<html><title>KfW</title><body><p>" + "Bonus 20 Prozent. " * 30 + "</p></body></html>")
    return httpx.Response(404)


def test_research_background_task_creates_document(app):
    from stan.services.worker import Worker
    app.http_transport = httpx.MockTransport(research_handler)
    app.cfg.online.searxng_url = "http://127.0.0.1:8888"
    app.web.resolve_host = lambda host, port: [(None, None, None, None, ("93.184.216.34", port))]
    sent = []
    app.channels.notify_owner = lambda text, **kw: sent.append(text) or True
    out = app.agent.handle(owner_conv(app), "/recherche Wärmepumpen Förderung 2027").text
    assert "Hintergrund" in out and app.llm.calls == []
    app.llm.steps = [{"queries": ["Wärmepumpe Förderung 2027", "BAFA Wärmepumpe"]}]
    app.llm.answers = ["Kurzfazit\nBis zu 30 % Zuschuss [1], KfW-Bonus 20 % [2].\n\nDetails\n- BAFA 30 % [1]"]
    wk = Worker(app)
    for _ in range(3):
        wk.tick()
    assert sent and sent[0].startswith("Recherche fertig") and "30 %" in sent[0]
    docs = [m for m in app.documents.list("owner") if "recherche" in m.get("original_filename", m.get("title", "")).lower()
            or "Recherche" in (m.get("title") or "")]
    assert docs, app.documents.list("owner")
    # fertig: auf Wunsch noch einmal, aber nie zweimal gleichzeitig
    assert "Hintergrund" in app.agent.handle(owner_conv(app), "/recherche Wärmepumpen Förderung 2027").text
    assert "bereits" in app.agent.handle(owner_conv(app), "/recherche Wärmepumpen Förderung 2027").text
    assert app.db.one("SELECT COUNT(*) n FROM tasks WHERE kind='research'")["n"] == 2


def test_research_uses_personal_words_only_when_the_owner_says_them(app):
    from stan.agent.tools import TurnContext, run_tool
    app.cfg.online.searxng_url = "http://127.0.0.1:8888"
    # STAN kommt selbst darauf, nachdem er Fremdes gelesen hat: nein
    c = TurnContext(app, owner_conv(app), "owner", "runtime", 3000, touched_docs=[], message="Recherchier das aus der Mail", foreign=True)
    assert "nicht genannt: Anna" in run_tool(c, "research", {"thema": "Anna Krankheit"})
    assert app.db.one("SELECT COUNT(*) n FROM tasks WHERE kind='research'")["n"] == 0
    # der Owner nennt es selbst: ja
    c.message = "Recherchier mal Geschenke für Anna"
    assert "gestartet" in run_tool(c, "research", {"thema": "Geschenke für Anna"})
    assert "läuft im Hintergrund" in app.agent.handle(owner_conv(app), "/recherche Anna Krankheit").text
    assert app.web.personal_terms("Zinsen 2025 2026, Stand 2026-12-25") == [] and app.web.personal_terms("0157 1234567")


# ---------------- Bilder ----------------
def test_image_described_by_vision_model(app):
    calls = []

    def vision(req: httpx.Request):
        body = json.loads(req.content)
        calls.append(body)
        assert req.url.port == 8082
        return httpx.Response(200, json={"choices": [{"message": {"content": "Whiteboard mit Text: Deadline 15.01."}}]})
    app.http_transport = httpx.MockTransport(vision)
    app.cfg.vision.enabled = True
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    r = app.agent.handle(owner_conv(app), "", [("foto.png", png)])
    assert "Deadline 15.01." in r.text and app.llm.calls == []
    img = calls[0]["messages"][1]["content"][0]["image_url"]["url"]
    assert img.startswith("data:image/png;base64,")
    pic, = app.documents.list("owner")  # die Beschreibung steht beim Bild, nicht in einem zweiten Dokument
    assert pic["status"] == "parsed" and "Deadline 15.01." in app.documents.read_locator("owner", pic["document_id"])["text"]
    assert app.search("owner").search("Whiteboard Deadline")[0].document_id == pic["document_id"]
    # Mit Frage: Beschreibung landet im Kontext des Turns
    seen = []
    app.llm.answers = [lambda msgs: seen.append(json.dumps(msgs, ensure_ascii=False)) or "15. Januar."]
    app.agent.handle(owner_conv(app), "Wann ist die Deadline?", [("foto2.png", png)])
    assert "Vision" in seen[0] and "Deadline 15.01." in seen[0]


def test_unused_ingest_helper_available(app):
    assert ingest  # Hilfsfunktion bleibt importierbar (gemeinsame Fixtures)


# ---------------- Tägliches Backup ----------------
def test_backup_scheduled_daily_and_failure_notifies(app, monkeypatch):
    from stan.services import worker as w
    app.cfg.backup.enabled = True
    app.cfg.backup.repo = "/nonexistent/borg"
    app.cfg.backup.mount = "/nonexistent"
    sent = []
    app.channels.notify_owner = lambda text, **kw: sent.append(text) or True

    class Night(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 22, 3, 30, tzinfo=BERLIN)
    monkeypatch.setattr(w, "datetime", Night)
    wk = w.Worker(app)
    wk.schedule()
    wk.schedule()  # kein Duplikat am selben Tag
    assert app.db.one("SELECT COUNT(*) n FROM tasks WHERE kind='backup'")["n"] == 1
    for _ in range(3):
        wk.tick()
    assert sent and sent[0].startswith("Backup fehlgeschlagen")


def test_backup_not_scheduled_before_hour_or_when_disabled(app, monkeypatch):
    from stan.services import worker as w
    app.cfg.backup.enabled = True
    app.cfg.backup.repo = "/x"

    class Early(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 22, 1, 0, tzinfo=BERLIN)
    monkeypatch.setattr(w, "datetime", Early)
    w.Worker(app).schedule()
    assert app.db.one("SELECT COUNT(*) n FROM tasks WHERE kind='backup'")["n"] == 0


def test_slow_answers_ring_the_phone(app, tmp_path):
    import httpx
    sent = []
    app.http_transport = httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))
    app.cfg.notify.ntfy_url, app.cfg.secrets["STAN_NTFY_TOPIC"] = "https://ntfy.example", "stan-topic"
    app.channels.register("whatsapp", FakeWA())
    app.cfg.whatsapp.debounce_s = 0
    app.cfg.notify.answers_after_s = 0.4
    app.llm.answers = ["Schnell.", lambda msgs: time.sleep(0.6) or "Geheime Antwort."]
    collect(app, [Inbound("whatsapp", "491700000001", "Hallo", message_id="q1", reply_to="491700000001")], 0.3)
    assert not sent
    collect(app, [Inbound("whatsapp", "491700000001", "Such lange", message_id="q2", reply_to="491700000001")], 1.2)
    assert len(sent) == 1 and sent[0].headers["title"] == "STAN: Fertig" and b"Geheim" not in sent[0].content


@pytest.mark.parametrize("before", ["notify:\n  ntfy_url: null           # z. B. x\n  review_url: http://127.0.0.1:8770/#appr\n",
                                    "notify:\n  mail: false\n", "owner_name: X\n"])
def test_push_command_switches_it_on(tmp_path, monkeypatch, capsys, before):
    from stan import cli
    from stan.channels.push import Push
    cfg = tmp_path / "stan.yaml"
    cfg.write_text(before)
    (tmp_path / "secrets.env").write_text("STAN_NTFY_TOPIC=stan-abc\n")
    monkeypatch.setattr(Push, "send", lambda self, *a, **k: self.enabled)
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda s: False})())
    assert cli.main(["--config", str(cfg), "--root", str(tmp_path / "r"), "push"]) == 0
    assert "stan-abc" in capsys.readouterr().out
    from stan.config import load_config
    n = load_config(cfg, tmp_path / "r").notify
    assert n.ntfy_url == "https://ntfy.sh" and n.mail is ("mail: false" not in before)
