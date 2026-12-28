"""Stromausfall an jeder Stelle jeder Aktion: Ist danach alles genau einmal da?

    python bench/absturz.py [--tree andere/fassung] [--teil 0/4] [--nur calendar,mail.send] [--jede 3] [--json datei] [--zeigen]

Jede Aktion wird einmal ungestört ausgeführt, dabei zählt der Prüfstand alle Stellen, an denen sich etwas ändert: jede Änderung in einer Datenbank, jede geschriebene, umbenannte oder
gelöschte Datei, jeder schreibende Aufruf bei Google, jeweils davor und danach. Dann läuft sie für jede dieser Stellen noch einmal, und genau dort ist der Prozess weg. STAN startet auf
denselben Daten neu, der Auftrag wird fortgesetzt. Gut gegangen ist es nur, wenn die Aktion danach „erledigt“ meldet, alles so aussieht wie im ungestörten Lauf (nichts fehlt, nichts
doppelt) und sie sich zurücknehmen lässt, wo das sonst auch geht. Alles andere zählt als Ausfall, auch ein ehrliches „weiß ich nicht“.
"""

from __future__ import annotations

import argparse
import collections
import copy
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--tree", default=str(HERE.parent))
ap.add_argument("--teil", default="0/1")
ap.add_argument("--nur", default="")
ap.add_argument("--jede", type=int, default=1, help="nur jede n-te Stelle")
ap.add_argument("--json")
ap.add_argument("--zeigen", action="store_true")
args = ap.parse_args() if __name__ == "__main__" else ap.parse_known_args()[0]
sys.path[:0] = [args.tree, str(HERE.parent / "tests")]
import stan  # noqa: E402  zuerst: tests/conftest.py stellt sonst die eigene Fassung voran

assert Path(stan.__file__).resolve().is_relative_to(Path(args.tree).resolve()), f"falsche Fassung geladen: {stan.__file__}"
logging.disable(logging.CRITICAL)
from conftest import FakeLLM  # noqa: E402
from stan import evaluate, sandbox  # noqa: E402
from stan import sqlite as db  # noqa: E402
from stan.app import App  # noqa: E402
from stan.config import load_config  # noqa: E402
from stan.ops import trust  # noqa: E402
from test_undo import CASES, _doc, do, state  # noqa: E402

import httpx  # noqa: E402


class Gone(BaseException):
    """Prozess weg: Kein except-Zweig bekommt das mit, und danach schreibt er auch nichts mehr."""


class Bomb:
    def __init__(self):
        self.on, self.at, self.n, self.dead, self.places = False, 0, 0, False, []

    def tick(self, where: str) -> None:
        if not self.on:
            return
        if self.dead:
            raise Gone
        self.n += 1
        self.places.append(where)
        if self.n == self.at:
            self.dead = True
            raise Gone


B = Bomb()
WRITES = re.compile(r"\s*(INSERT|UPDATE|DELETE|REPLACE)", re.I)


def _home(e, folder: Path) -> None:
    """Ein eigenes Benutzerverzeichnis je Lauf."""
    from stan.connectors.pc import PC
    e.home = folder / "heim"
    e.home.mkdir(exist_ok=True)
    PC.home = property(lambda self: e.home)
    e.app.cfg.pc.enabled = True


class Raw:
    """Die echte SQLite-Verbindung, nur dass hier etwas dazwischenkommen kann: unterhalb von allem, was STAN selbst absichert."""

    def __init__(self, conn):
        self.conn, self.seen = conn, conn.total_changes

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def _around(self, sql: str, do):
        last = sql == "COMMIT" and self.conn.total_changes != self.seen
        alone = not self.conn.in_transaction and WRITES.match(sql)
        what = "dem Festschreiben" if last else sql.split()[0] if alone else ""
        if what:
            B.tick("vor " + what)
        out = do()
        if last or alone:
            self.seen = self.conn.total_changes
        if what:
            B.tick("nach " + what)
        return out

    def execute(self, sql, params=()):
        return self._around(sql, lambda: self.conn.execute(sql, params))

    def executemany(self, sql, params):
        return self._around(sql, lambda: self.conn.executemany(sql, params))


def _wire():
    init = db.Connection.__init__

    def __init__(self, *a, **kw):
        init(self, *a, **kw)
        self.raw = Raw(self.raw)
    db.Connection.__init__ = __init__

    for name in ("rename", "replace", "link", "unlink"):
        def step(*a, _real=getattr(os, name), _name=name, **kw):
            if str(a[0]).endswith(".tmp") and _name == "unlink":  # Aufräumen der Zwischendatei
                return _real(*a, **kw)
            B.tick(f"vor {_name}")
            out = _real(*a, **kw)
            B.tick(f"nach {_name}")
            return out
        setattr(os, name, step)

    real = sandbox.FakeGoogle.handler

    def handler(self, req):
        if req.method == "GET":
            return real(self, req)
        B.tick(f"vor Google {req.method}")
        out = real(self, req)
        B.tick(f"nach Google {req.method}")
        return out
    sandbox.FakeGoogle.handler = handler


_wire()


# Was sich nicht zurücknehmen lässt, muss trotzdem genau einmal passieren
def _draft(e):
    do(e, "mail.draft", {"to": "kim@example.org", "subject": "Hallo", "body": "Bis Freitag!"})


def _person(e):
    do(e, "person.save", {"was": "anlegen", "name": "Mia Beispiel", "telefon": "491701234567"})


def _both(e):
    _person(e)
    return _doc(e)


def _fact(e):
    r = e.app.executor.run("knowledge.publish", FACT, role="system")
    assert r.ok, r.message


def _invited(e):
    from datetime import datetime, timedelta
    from stan.util import BERLIN
    g, now = e.net.google, datetime.now(BERLIN).replace(hour=15, minute=0, second=0, microsecond=0)
    g.add_event("e9", "Workshop", now + timedelta(days=3))
    g.events["e9"]["attendees"] = [{"email": "ich@example.org", "self": True, "responseStatus": "needsAction"}, {"email": "chef@example.org", "organizer": True}]
    return next(x["handle"] for x in e.app.google.events(now, now + timedelta(days=5)) if x["title"] == "Workshop")


FACT = {"meta": {"knowledge_id": "solar_anlage", "title": "Solaranlage", "domain": "haus", "source_refs": [{"source_type": "document", "source_id": "D1", "locator": "S. 1"}], "source_anchors": [{"document_id": "D1", "locator": "S. 1"}], "pipeline_version": "1", "extraction_model_digest": "non_llm", "claims_status": "extracted", "relations": []}, "sections": {"Kurzfassung": "Läuft seit Mai."}}
MORE = {
    "mail.send": (_draft, lambda x: {"draft": "ENT1"}),
    "calendar.invite": (None, lambda x: {"event": "K1", "einladen": ["kim@example.org"]}),
    "calendar.answer": (_invited, lambda x: {"event": x, "antwort": "ja"}),
    "message.send": (None, lambda x: {"channel": "whatsapp", "to": "4915112345678", "text": "Bin um acht da."}),
    "message.send#datei": (_both, lambda x: {"channel": "whatsapp", "to": "491701234567", "text": "Hier ist es.", "documents": [x]}),
    "person.save": (None, lambda x: {"was": "anlegen", "name": "Mia Beispiel", "telefon": "491701234567"}),
    "person.save#aendern": (_person, lambda x: {"was": "aendern", "name": "Mia Beispiel", "darf": ["bewerbungen"]}),
    "person.access": (_person, lambda x: {"name": "Mia Beispiel"}),
    "person.assign": (_both, lambda x: {"name": "Mia Beispiel", "documents": [x]}),
    "person.send": (_person, lambda x: {"text": "Dein Ergebnis ist da."}),
    "person.auftrag": (_person, lambda x: {"text": "Fasse deine Unterlagen zusammen."}),
    "stop.set": (None, lambda x: {"reason": "Pause"}),
    "stop.clear": (lambda e: do(e, "stop.set", {"reason": "Pause"}), lambda x: {}),
    "knowledge.publish": (None, lambda x: FACT),
    "knowledge.set_status": (_fact, lambda x: {"knowledge_id": "solar_anlage", "claims_status": "user_confirmed"}),
    "learning.make_cards": (_doc, lambda x: {"document_id": x}),
    "search.rebuild": (_doc, lambda x: {}),
    "index.rebuild": (_doc, lambda x: {}),
    "briefing.write": (None, lambda x: {}),
    "pc.write": (None, lambda x: {"pfad": "Dokumente/notiz.md", "inhalt": "eins\nzwei\n"}),
    "pc.shell": (None, lambda x: {"befehl": "echo hallo", "aendern": True}),
    "change.undo": (_draft, lambda x: {"nr": [1]}),
    "change.undo#notiz": (lambda e: do(e, "active.add", {"section": "Notizen", "text": "Reifen wechseln"}), lambda x: {"nr": [1]}),
}
OWNER, SYSTEM = {"stop.clear"}, {"knowledge.publish", "search.rebuild", "index.rebuild", "briefing.write"}  # das ruft STAN selbst auf, nicht das Modell
SCOPE = {"person.send": "person_mia_beispiel", "person.auftrag": "person_mia_beispiel"}


class WhatsApp(sandbox.FakeWhatsApp):
    """Wie der echte Helfer: Eine Sendung mit derselben Kennung schickt er kein zweites Mal. Das Senden selbst ist auch eine Stelle, an der es enden kann."""
    keyed = True

    def __init__(self):
        super().__init__()
        self.keys = set()

    def _once(self, key, send) -> None:
        B.tick("vor WhatsApp")
        if key is None or key not in self.keys:
            self.keys.add(key)
            send()
        B.tick("nach WhatsApp")

    def send_text(self, to, text, key=None):
        self._once(key, lambda: super(WhatsApp, self).send_text(to, text))

    def send_media(self, to, name, data, mime, caption="", key=None):
        self._once(key, lambda: super(WhatsApp, self).send_media(to, name, data, mime))


def everything(e) -> dict:
    out = state(e)
    g = e.net.google
    out["verschickt"] = [m["subject"] for m in g.sent]
    out["gäste"] = g.told
    out["papierkorb"] = sorted(set(g.trashed))
    out["aufträge"] = sorted((r["kind"], r["status"]) for r in e.app.db.query("SELECT kind, status FROM tasks"))
    out["stop"] = e.app.stop.active()
    out["whatsapp"], out["whatsapp_dateien"] = list(e.wa.texts), [n for n, _ in e.wa.files]
    out["pc"] = {str(p.relative_to(e.home)): p.read_text() for p in sorted(e.home.rglob("*")) if p.is_file() and p.suffix == ".md"} if getattr(e, "home", None) else {}
    out["personen"] = [tuple(r) for r in e.app.db.query("SELECT * FROM people")] if e.app.db.one("SELECT 1 FROM sqlite_master WHERE name='people'") else []
    return out


STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d{6}|\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?(\.\d+)?(Z|[+-]\d\d:\d\d)?|\b\d\d:\d\d(:\d\d)?\b|\b[0-9a-f]{12,}\b|\b(evt?|dec|exe|task|q)_\w+|\b1[789]\d{8}\b|\b(D|K|M|ENT|R|N|C|KU|B|V)\d+\b|\bstan-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d\b|\b\d{4}-\d\d-\d\d\b")


def plain(x) -> str:
    """Ohne Uhrzeiten und Kennungen, die in jedem Lauf anders sind."""
    text = json.dumps(x, ensure_ascii=False, default=lambda o: o.decode("utf-8", "replace") if isinstance(o, bytes) else str(o), sort_keys=True)
    if isinstance(x, dict):  # die Reihenfolge der Kennungen ist Zufall
        return str(sorted(STAMP.sub("~", json.dumps([k, v], ensure_ascii=False, default=str, sort_keys=True)) for k, v in x.items()))
    return STAMP.sub("~", text)


def compare(want: dict, got: dict) -> list[str]:
    out = []
    names = collections.Counter(STAMP.sub("~", k) for k in want), collections.Counter(STAMP.sub("~", k) for k in got)
    if names[0] != names[1]:
        out.append(f"Dateien/Bereiche anders: {[*(names[0] - names[1]).elements()][:3]} fehlt, {[*(names[1] - names[0]).elements()][:3]} zu viel")
    a, b = ({}, {})
    for src, dst in ((want, a), (got, b)):
        for k, v in src.items():
            dst.setdefault(STAMP.sub("~", k), []).append(sorted(plain(x) for x in v) if isinstance(v, list) else plain(v))
    for k in a:
        if k in b and (x := str(sorted(a[k], key=str))) != (y := str(sorted(b[k], key=str))):
            i = max(0, next((i for i, (p, q) in enumerate(zip(x, y)) if p != q), min(len(x), len(y))) - 40)
            out.append(f"{k}: …{x[i:i + 160]} -> …{y[i:i + 160]}")
    return out


class World:
    """Ein vorbereiteter Stand auf der Platte, von dem jeder Versuch eine Kopie bekommt."""

    def __init__(self, name, base: Path):
        self.name, self.op, self.base = name, name.split("#")[0], base
        e = evaluate.Env(base / "vorlage", llm=FakeLLM())
        _home(e, base / "vorlage")
        self._world(e)
        prepare, make = {**CASES, **MORE}[name]
        with trust.level(trust.DIRECT):
            made = prepare(e) if prepare else None
        self.args = make(made)
        self.before = everything(e)
        self.google = copy.deepcopy({k: v for k, v in e.net.google.__dict__.items()})
        self.close(e)

    @staticmethod
    def _world(e):
        from datetime import datetime, timedelta
        from stan.util import BERLIN
        g = e.net.google
        g.messages.clear(), g.events.clear()
        g.add_mail("m1", "Kim <kim@example.org>", "Treffen", "Passt Freitag?")
        g.add_mail("m2", "Shop <shop@example.org>", "Rabatt", "Nur heute", bulk=True)
        g.add_mail("m3", "Alt <alt@example.org>", "Früher", "Lange her")
        g.messages["m3"]["labelIds"] = ["UNREAD"]
        g.labels.append({"id": "L9", "name": "Privat", "type": "user"})
        now = datetime.now(BERLIN)
        g.add_event("e1", "Zahnarzt", now.replace(hour=9, minute=0, second=0, microsecond=0) + timedelta(days=2))
        e.app.google.mail_infos(["m1", "m2", "m3"])
        e.app.google.events(now, now + timedelta(days=5))

    @staticmethod
    def close(e):
        for c in [e.app.db.conn, *(s.conn for s in getattr(e.app, "_search", {}).values())]:
            try:
                c.close()
            except Exception:
                pass

    def copy(self, n) -> Path:
        to = self.base / f"lauf{n}"
        shutil.copytree(self.base / "vorlage", to)
        cfg = to / "cfg" / "stan.yaml"
        cfg.write_text(cfg.read_text().replace(str(self.base / "vorlage"), str(to)))
        return to

    @staticmethod
    def open(folder: Path, google: dict, wa=None):
        """STAN startet auf diesen Daten. Google hat behalten, was dort schon ankam."""
        e = evaluate.Env.__new__(evaluate.Env)
        e.app = App(load_config(folder / "cfg" / "stan.yaml"))
        e.net, e.wa = sandbox.FakeNet(), wa or WhatsApp()
        e.g = e.net.google
        e.g.__dict__.update(google)
        e.app.http_transport = httpx.MockTransport(e.net.handler)
        e.app.web._check_url = lambda url: url
        e.app.channels.register("whatsapp", e.wa)
        e.app.__dict__["llm"] = FakeLLM()
        _home(e, folder)
        return e

    def attempt(self, e, approval: str | None):
        """Wie ein Auftrag die Aktion ausführt, mit Freigabe, wo sie nötig ist. Gezählt wird nur die Ausführung selbst."""
        ex, who = e.app.executor, {"scope": SCOPE.get(self.op, "owner"), "role": "system" if self.op in SYSTEM else "owner" if self.op in OWNER else "runtime"}
        with trust.level(trust.DIRECT):
            if approval is None:
                op = ex.ops[self.op]
                if ex.needs_approval(op, self.args, who["scope"], who["role"]):
                    r = ex.run(self.op, self.args, **who)
                    if r.status != "approval_required":
                        return r, ""
                    e.app.approvals.decide(r.approval.approval_id, approve=True, actor_id="owner", channel="whatsapp_owner")
                    approval = r.approval.approval_id
            self.approval = approval or ""
            B.on = True
            try:
                return (ex.run(self.op, self.args, approval_id=approval, **who) if approval else ex.once(self.op, self.args, task_id="t1", **who)), approval or ""
            finally:
                B.on = False


def trial(w: World, n: int, at: int):
    """Ein Lauf, der an der at-ten Stelle endet (0: läuft durch). Gibt den Grund zurück, falls es danach nicht stimmt."""
    folder = w.copy(n)
    try:
        google = copy.deepcopy(w.google)
        e = w.open(folder, google)
        B.at, B.n, B.dead, B.places = at, 0, False, []
        try:
            r, _ = w.attempt(e, None)
        except Gone:
            r = None
        if at == 0:
            if not r or not r.ok:
                raise RuntimeError(f"{w.name} geht schon ungestört nicht: {r and r.message}")
            w.want, w.undo, w.places = everything(e), r.undo, list(B.places)
            if w.undo:
                do(e, "change.undo", {"nr": [r.undo]})
                w.back = everything(e)
            w.close(e)
            return ""
        place = B.places[-1] if B.places else "?"
        approval = w.approval
        google, wa = {k: v for k, v in e.g.__dict__.items()}, e.wa
        w.close(e)
        if r is not None:
            return ""  # diese Stelle kam in dem Lauf nicht vor
        B.dead = False
        e = w.open(folder, google, wa)
        try:
            r, _ = w.attempt(e, approval or None)
            e.app.channels.flush(force=True)  # das macht der Kanal beim Start von selbst
            if not r.ok:
                return f"{place}: „{r.status}: {r.message[:120]}“"
            if odd := compare(w.want, everything(e)):
                return f"{place}: danach anders: {odd[0][:300]}"
            if w.undo:
                if not r.undo:
                    return f"{place}: lässt sich nicht mehr zurücknehmen"
                do(e, "change.undo", {"nr": [r.undo]})
                if odd := compare(w.back, everything(e)):
                    return f"{place}: Zurücknehmen unvollständig: {odd[0][:300]}"
        except Exception as exc:
            return f"{place}: {type(exc).__name__}: {str(exc)[:160]}"
        finally:
            w.close(e)
        return ""
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main() -> None:
    part, of = map(int, args.teil.split("/"))
    names = [n for i, n in enumerate(sorted({**CASES, **{k: v for k, v in MORE.items() if v[1]}})) if i % of == part and (not args.nur or any(x in n for x in args.nur.split(",")))]
    out, t0 = {}, time.time()
    for name in names:
        base = Path(tempfile.mkdtemp(prefix="absturz"))
        try:
            w = World(name, base)
            trial(w, 0, 0)
            bad = [x for at in range(1, len(w.places) + 1, args.jede) if (x := trial(w, at, at))]
            out[name] = {"stellen": len(range(0, len(w.places), args.jede)), "ausfälle": len(bad), "gründe": bad}
        except Exception as exc:
            out[name] = {"stellen": 0, "ausfälle": 0, "prüfstand": f"{type(exc).__name__}: {str(exc)[:300]}"}
        finally:
            shutil.rmtree(base, ignore_errors=True)
        x = out[name]
        print(f"{name:28s} {x['stellen']:3d} Stellen {x['ausfälle']:3d} Ausfälle  {x.get('prüfstand', '')}", flush=True)
        if args.zeigen:
            for g in x.get("gründe", []):
                print("    ", g, flush=True)
    n, bad = sum(x["stellen"] for x in out.values()), sum(x["ausfälle"] for x in out.values())
    print(f"\nzusammen: {len(out)} Aktionen, {n} Abstürze, {bad} Ausfälle = {100 * bad / max(1, n):.1f} %  ({time.time() - t0:.0f} s)")
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
