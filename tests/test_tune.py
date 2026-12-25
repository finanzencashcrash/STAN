"""`stan tune`: findet die schnellste Einstellung, übernimmt nur Verbesserungen und lässt das Modell nie ausgeschaltet zurück."""

import os
import stat
import sys
from types import SimpleNamespace

import pytest

from stan.services import tune

FAKE = f"""#!{sys.executable}
import http.server, json, sys
a = sys.argv[1:]
if "--help" in a:
    print("--ubatch-size N --spec-type none,ngram-mod,ngram-map-k"); sys.exit()
v = lambda k, d: a[len(a) - 1 - a[::-1].index(k) + 1] if k in a else d
if v("--spec-type", "") == "ngram-map-k": sys.exit(1)
t, tb, spec = int(v("-t", 8)), int(v("-tb", 8)), v("--spec-type", "")
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *x): pass
    def out(self, d):
        b = json.dumps(d).encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self): self.out({{"status": "ok"}})
    def do_POST(self):
        q = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        w = 14.0 - abs(t - 6) * SLOPE
        self.out({{"timings": {{"prompt_per_second": 100 + tb, "predicted_per_second": w * (2.5 if spec and "Wort für Wort" in q["prompt"] else 1)}}}})
http.server.HTTPServer(("127.0.0.1", int(v("--port", 0))), H).serve_forever()
"""


@pytest.fixture
def pc(tmp_path, monkeypatch):
    def make(slope=1.0):
        exe, model, calls = tmp_path / "llama-server", tmp_path / "m.gguf", []
        exe.write_text(FAKE.replace("SLOPE", str(slope)))
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        model.write_text("x")
        env = tmp_path / "llama.env"
        env.write_text(f'# meins\nLLAMA_BIN={exe}\nLLAMA_MODEL={model}\nLLAMA_THREADS=8\nLLAMA_THREADS_BATCH=16\nLLAMA_PORT=8080\nLLAMA_EXTRA="-ctk q8_0 -ctv q8_0 --mmproj /opt/a.gguf"\n')
        env.chmod(0o600)
        monkeypatch.setattr(tune, "_systemctl", lambda *a: calls.append(a[0]) or 0)
        monkeypatch.setattr(tune, "cores", lambda: 8)
        monkeypatch.setattr(tune.os, "cpu_count", lambda: 16)
        return SimpleNamespace(config_path=tmp_path / "stan.yaml", root=tmp_path), env, calls
    return make


def test_finds_and_keeps_the_fastest_setting(pc):
    cfg, env, calls = pc()
    said = []
    r = tune.tune(cfg, say=said.append)
    now = tune.read_env(env)
    assert now["LLAMA_THREADS"] == "6" and now["LLAMA_THREADS_BATCH"] == "16" and now["LLAMA_PORT"] == "8080"
    assert now["LLAMA_EXTRA"] == "-ctk q8_0 -ctv q8_0 --mmproj /opt/a.gguf --spec-type ngram-mod"  # Eigenes bleibt, die unbekannte Art fiel durch
    assert any("geht mit dieser Version nicht" in x for x in said) and r["nachher"].message < r["vorher"].message
    assert "# meins" in env.read_text() and env.stat().st_mode & 0o777 == 0o600 and 'LLAMA_THREADS=8' in (env.parent / "llama.env.vorher").read_text()
    assert calls == ["is-active", "stop", "start"] and not tune.mark(cfg).exists() and "schnell" in tune.report(r)


def test_changes_nothing_without_a_real_gain(pc):
    cfg, env, calls = pc(0.05)
    old = env.read_text().replace("--mmproj /opt/a.gguf", "--spec-type ngram-mod")
    env.write_text(old)
    r = tune.tune(cfg, say=lambda x: None)
    assert not r["geändert"] and env.read_text() == old and "schon die schnellste" in tune.report(r)


def test_the_model_is_switched_on_again_whatever_happens(pc):
    cfg, env, calls = pc()

    def broken(env, s):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        tune.tune(cfg, say=lambda x: None, server=broken)
    assert calls[-1] == "start" and not tune.running(cfg)
    tune.mark(cfg).write_text("999999999")  # hart beendet: Der Wächter holt es nach
    tune.tidy(cfg)
    assert calls[-1] == "start" and not tune.mark(cfg).exists()
    tune.mark(cfg).write_text(str(os.getpid()))
    n = len(calls)
    tune.tidy(cfg)
    assert tune.running(cfg) and len(calls) == n
