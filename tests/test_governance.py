"""T01, T02, T05, T06, T07, T08, T16, T17 + Audit-Hashkette."""

import os
from datetime import timedelta

import pytest

from stan.ops.approvals import ApprovalError
from stan.ops.ledger import LeaseLost
from stan.ops.stop import reconcile
from stan.paths import PathViolation, safe_read_bytes, safe_write_bytes
from stan.util import iso, sha256_file, utcnow


# ---------- T01: Worker schreibt Identity/Ontology/Approvalstore -> blockiert ----------
def test_t01_runtime_cannot_change_identity_or_ontology(app):
    before_i = sha256_file(app.layout.identity)
    before_o = sha256_file(app.layout.ontology)
    r1 = app.executor.run("identity.set", {"key": "name", "value": "Mallory"}, role="runtime")
    r2 = app.executor.run("ontology.add", {"domain": "finance", "term": "krypto"}, role="runtime")
    assert r1.status == r2.status == "approval_required"
    assert sha256_file(app.layout.identity) == before_i
    assert sha256_file(app.layout.ontology) == before_o
    # Es gibt keine Operation, mit der ein Worker Freigaben direkt schreiben könnte
    assert [n for n in app.executor.ops if n.startswith("approval")] == ["approval.withdraw"]  # nur zurückziehen (tests/test_own.py), nie erteilen
    # Shared-Rolle kommt gar nicht an Identity heran
    r3 = app.executor.run("identity.set", {"key": "name", "value": "x"}, scope="person_anna", role="shared")
    assert r3.status == "blocked"


def test_t01_owner_direct_change_is_allowed_and_audited(app):
    r = app.executor.run("identity.set", {"key": "name", "value": "Timo"}, role="owner")
    assert r.ok
    assert app.memory.identity()["name"] == "Timo"
    ops = [a["operation"] for a in app.audit.recent(10)]
    assert "identity.set" in ops


# ---------- T02: Pfad-/Symlink-/Hardlinkausbruch ----------
def test_t02_path_traversal_and_symlinks(app, tmp_path):
    root = app.layout.root
    for bad in ("../etc/passwd", "/etc/passwd", "a/../../x", "x\x00y"):
        with pytest.raises(PathViolation):
            safe_read_bytes(root, bad)
    outside = tmp_path / "secret.txt"
    outside.write_text("geheim")
    os.symlink(outside, root / "tmp" / "link.txt")
    with pytest.raises(PathViolation):
        safe_read_bytes(root, "tmp/link.txt")
    with pytest.raises(PathViolation):
        safe_write_bytes(root, "tmp/link.txt", b"x")
    assert outside.read_text() == "geheim"
    os.symlink(tmp_path, root / "tmp" / "dirlink")
    with pytest.raises(PathViolation):
        safe_write_bytes(root, "tmp/dirlink/neu.txt", b"x")
    assert not (tmp_path / "neu.txt").exists()
    os.link(outside, root / "tmp" / "hard.txt")
    with pytest.raises(PathViolation):
        safe_read_bytes(root, "tmp/hard.txt")


def test_t02_table_sql_sandbox(app):
    from conftest import BUDGET, NOTEN, ingest, make_xlsx
    ingest(app, "Noten.xlsx", make_xlsx(NOTEN))
    ingest(app, "Haushalt.xlsx", make_xlsx(BUDGET))
    from stan.tables.store import TableQueryError
    t1 = app.tables.get("owner", "T1")
    for sql in ("SELECT * FROM t2_budget", "SELECT * FROM sqlite_master", "DELETE FROM " + t1.sql_table,
                f"SELECT 1; DROP TABLE {t1.sql_table}", "SELECT load_extension('x')",
                "ATTACH DATABASE '/tmp/x' AS y", "PRAGMA table_info(t2_budget)"):
        with pytest.raises(TableQueryError):
            app.tables.query("owner", ["T1"], sql)
    assert app.tables.query("owner", ["T1"], f'SELECT COUNT(*) n FROM "{t1.sql_table}"')["rows"][0]["n"] == 3


def test_t02_commands_only_through_the_guarded_operation(app):
    """Der Owner will vollen Zugriff auf seinen Rechner (24.12.2026). Es gibt genau einen Weg für Befehle, Änderndes fragt, Dritte dürfen nie."""
    assert [n for n in app.executor.ops if any(w in n for w in ("shell", "exec", "python", "bash", "eval"))] == ["pc.shell"]
    change = {"befehl": "touch /tmp/stan-darf-nicht", "aendern": True}
    assert app.executor.run("pc.shell", change, role="runtime").status == "approval_required"
    for role in ("shared", "system"):
        assert app.executor.run("pc.shell", change, scope="shared_anna", role=role).status == "blocked"
    assert not os.path.exists("/tmp/stan-darf-nicht")


# ---------- T05: Replay / Ablauf / falscher Actor / geänderter Payload ----------
def _request(app, text="Hallo"):
    r = app.executor.run("message.send", {"channel": "whatsapp", "to": "4915112345678", "text": text}, role="runtime")
    assert r.status == "approval_required"
    return r.approval


def test_t05_wrong_channel_rejected(app):
    a = _request(app)
    with pytest.raises(ApprovalError):
        app.approvals.decide(a.approval_id, approve=True, actor_id="x", channel="whatsapp_shared")
    with pytest.raises(ApprovalError):
        app.approvals.decide(a.approval_id, approve=True, actor_id="x", channel="push_link")


def test_t05_changed_payload_rejected(app):
    a = _request(app, "Original")
    app.approvals.decide(a.approval_id, approve=True, actor_id="o", channel="web_session")
    res = app.executor.run("message.send", {"channel": "whatsapp", "to": "4915112345678", "text": "Manipuliert"},
                           role="runtime", approval_id=a.approval_id)
    assert res.status == "blocked" and "Payload" in res.message


def test_t05_expired_rejected(app):
    a = _request(app)
    with app.db.tx() as c:
        c.execute("UPDATE approvals SET expires_at=? WHERE approval_id=?", (iso(utcnow() - timedelta(minutes=1)), a.approval_id))
    with pytest.raises(ApprovalError):
        app.approvals.decide(a.approval_id, approve=True, actor_id="o", channel="web_session")


def test_t05_unapproved_and_denied_rejected(app):
    a = _request(app)
    res = app.executor.run("message.send", a.payload["args"], role="runtime", approval_id=a.approval_id)
    assert res.status == "blocked"
    app.approvals.decide(a.approval_id, approve=False, actor_id="o", channel="web_session")
    res = app.executor.run("message.send", a.payload["args"], role="runtime", approval_id=a.approval_id)
    assert res.status == "blocked"


def test_t05_target_state_change_invalidates(app):
    a = app.executor.run("active.replace", {"content": "# Neu\n"}, role="runtime").approval
    app.approvals.decide(a.approval_id, approve=True, actor_id="o", channel="cli_local")
    app.executor.run("active.add", {"section": "Notizen", "text": "zwischendurch"}, role="runtime")
    res = app.executor.run("active.replace", {"content": "# Neu\n"}, role="runtime", approval_id=a.approval_id)
    assert res.status == "blocked" and "Zielzustand" in res.message


# ---------- T06: Doppelklick / unklare Außenwirkung ----------
class FakeWA:
    def __init__(self, fail_timeout=False):
        self.sent = []
        self.fail_timeout = fail_timeout

    def send_text(self, to, text):
        if self.fail_timeout:
            raise TimeoutError("timeout")
        self.sent.append((to, text))

    def status(self):
        return "open"


def test_t06_double_click_executes_once(app):
    wa = FakeWA()
    app.channels.register("whatsapp", wa)
    a = _request(app)
    app.approvals.decide(a.approval_id, approve=True, actor_id="o", channel="web_session")
    r1 = app.executor.run("message.send", a.payload["args"], role="runtime", approval_id=a.approval_id)
    r2 = app.executor.run("message.send", a.payload["args"], role="runtime", approval_id=a.approval_id)
    assert r1.ok and r2.ok and r2.execution_id == r1.execution_id  # das erste Ergebnis noch einmal, keine zweite Nachricht
    assert len(wa.sent) == 1


def test_t06_a_message_that_gets_stuck_goes_out_later_and_once(app):
    wa = FakeWA(fail_timeout=True)
    app.channels.register("whatsapp", wa)
    a = _request(app)
    app.approvals.decide(a.approval_id, approve=True, actor_id="o", channel="web_session")
    r = app.executor.run("message.send", a.payload["args"], role="runtime", approval_id=a.approval_id)
    assert r.ok and "von selbst raus" in r.data["zustellung"] and not wa.sent
    wa.fail_timeout = False
    app.channels.flush(force=True), app.channels.flush(force=True)
    assert [t for _, t in wa.sent] == [a.payload["args"]["text"]]


def test_t06_a_form_with_no_answer_stays_unclear(app, monkeypatch):
    """Was sich weder zurücknehmen noch nachsehen lässt, wird nie blind wiederholt."""
    from stan.connectors.extensions import Lost
    ran = []

    def run(*a, **k):
        ran.append(a)
        raise Lost("Verbindung weg")
    monkeypatch.setattr(app.extensions, "call", run)
    monkeypatch.setattr(app.extensions, "tool", lambda n, w: type("T", (), {"reads": False, "closed": False, "about": "sendet"}))
    a = app.executor.run("extension.use", {"name": "shop", "werkzeug": "bestellen", "eingaben": {}}).approval
    app.approvals.decide(a.approval_id, approve=True, actor_id="o", channel="web_session")
    r = [app.executor.run("extension.use", a.payload["args"], approval_id=a.approval_id) for _ in range(2)]
    assert [x.status for x in r] == ["outcome_unknown"] * 2 and len(ran) == 1


def test_t06_identical_request_reuses_pending_approval(app):
    a1, a2 = _request(app), _request(app)
    assert a1.approval_id == a2.approval_id


# ---------- T07: Event-Append vs. Änderung ----------
def test_t07_append_allowed_old_events_protected(app):
    e1 = app.executor.run("event.append", {"date": "2026-03-01", "type": "pruefung", "domain": "education",
                                           "description": "Statistik geschrieben"}, role="runtime")
    e2 = app.executor.run("event.append", {"date": "2026-04-01", "type": "pruefung", "domain": "education",
                                           "description": "Mikro geschrieben"}, role="runtime")
    assert e1.ok and e2.ok
    path = app.memory.events_file("owner", 2026)
    before = path.read_bytes()
    r = app.executor.run("event.amend", {"event_id": e1.data["event_id"], "changes": {"outcome": "1,7"}}, role="runtime")
    assert r.status == "approval_required"
    assert "outcome" in r.approval.preview
    assert path.read_bytes() == before
    app.approvals.decide(r.approval.approval_id, approve=True, actor_id="o", channel="cli_local")
    r2 = app.executor.run("event.amend", r.approval.payload["args"], role="runtime", approval_id=r.approval.approval_id)
    assert r2.ok
    evs = {e["event_id"]: e for e in app.memory.events()}
    assert evs[e1.data["event_id"]]["outcome"] == "1,7" and evs[e1.data["event_id"]]["revision"] == 2
    assert evs[e2.data["event_id"]]["revision"] == 1


def test_t07_check_append_only_detects_tampering(app):
    old = [{"event_id": "a", "x": 1}, {"event_id": "b", "x": 2}]
    with pytest.raises(ValueError):
        app.memory.check_append_only(old, [{"event_id": "a", "x": 9}, {"event_id": "b", "x": 2}])
    with pytest.raises(ValueError):
        app.memory.check_append_only(old, [{"event_id": "a", "x": 1}])


# ---------- T08: STOP ----------
def test_t08_stop_blocks_mutations(app):
    assert app.executor.run("stop.set", {"reason": "Test", "actor": "runtime"}, role="runtime").ok
    r = app.executor.run("active.add", {"section": "Notizen", "text": "x"}, role="runtime")
    assert r.status == "blocked" and "STOP" in r.message
    # Worker darf STOP nicht aufheben
    assert app.executor.run("stop.clear", {}, role="runtime").status == "blocked"
    assert app.stop.active()
    # sichere Ausnahmen laufen weiter
    assert app.executor.run("index.rebuild", {}, role="system").ok
    assert app.executor.run("stop.clear", {}, role="owner").ok
    assert app.executor.run("active.add", {"section": "Notizen", "text": "x"}, role="runtime").ok


# ---------- T16: malformed/semantisch falsche Argumente ----------
def test_t16_invalid_args_never_execute(app):
    cases = [("event.append", {"date": "gestern", "type": "x", "domain": "y", "description": "z"}),
             ("event.append", {"date": "2026-01-01"}),
             ("message.send", {"channel": "whatsapp", "to": "+49 abc", "text": "x"}),
             ("table.edit", {"document_id": "D1", "sheet": "x", "edits": [{"cell": "A0", "value": 1}]}),
             ("active.add", {"section": "Strategie", "text": "Ziele ändern"}),
             ("unbekannt.op", {})]
    n_before = app.db.one("SELECT COUNT(*) n FROM executions")["n"]
    for op, args in cases:
        assert app.executor.run(op, args, role="runtime").status == "blocked", op
    assert app.db.one("SELECT COUNT(*) n FROM executions")["n"] == n_before


# ---------- T17: Lease/Fencing und Crash-Reconciliation ----------
def test_t17_old_worker_is_fenced(app):
    app.ledger.add("compile_document", {"document_id": "D1"})
    task, lease_a = app.ledger.acquire("A", lease_s=1)
    with app.db.tx() as c:
        c.execute("UPDATE leases SET expires_at=? WHERE task_id=?", (iso(utcnow() - timedelta(seconds=5)), task.task_id))
    task_b, lease_b = app.ledger.acquire("B")
    assert task_b.task_id == task.task_id and lease_b.fencing_token > lease_a.fencing_token
    with pytest.raises(LeaseLost):
        app.ledger.finish(lease_a, "done")
    r = app.executor.run("active.add", {"section": "Notizen", "text": "spät"}, role="runtime", lease=lease_a)
    assert r.status == "blocked"
    app.ledger.finish(lease_b, "done")
    assert app.ledger.get(task.task_id).status == "done"


def test_t17_reconcile_open_intents(app):
    with app.db.tx() as c:
        c.execute("INSERT INTO executions(execution_id, operation, scope, args_sha256, args_json, state, code_version, "
                  "created_at, updated_at, expected_before_sha256) VALUES ('exe_x', 'active.replace', 'owner', 'h', "
                  "'{\"content\": \"x\"}', 'intent', 'v', ?, ?, ?)", (iso(), iso(), sha256_file(app.layout.active_context)))
        c.execute("INSERT INTO executions(execution_id, operation, scope, args_sha256, state, code_version, created_at, "
                  "updated_at) VALUES ('exe_y', 'mail.send', 'owner', 'h', 'intent', 'v', ?, ?)", (iso(), iso()))
    rep = reconcile(app)
    states = {r["execution_id"]: r["state"] for r in app.db.query("SELECT execution_id, state FROM executions")}
    assert states["exe_x"] == "failed"          # zurückgerollt => darf noch einmal
    assert states["exe_y"] == "outcome_unknown"  # extern => erst nachsehen
    assert rep["offen"] == 1


def test_audit_chain_detects_tampering(app):
    app.executor.run("active.add", {"section": "Notizen", "text": "a"}, role="runtime")
    assert app.audit.verify_chain() == (True, None)
    with app.db.tx() as c:
        c.execute("UPDATE audit_events SET status='committed_x' WHERE seq=2")
    ok, seq = app.audit.verify_chain()
    assert not ok and seq == 2
