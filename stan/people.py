"""Andere Personen, die STAN mitbenutzen dürfen oder für die der Owner etwas erledigt.

Jede Person hat einen eigenen Bereich (Scope person_…): eigene Dokumente, Suche, Merkliste, Lebensplan, Karten, Erinnerungen, Gespräche. Der Bereich steht fest,
bevor irgendetwas gelesen wird, und kommt nie vom Modell, sondern von der Nummer, die schreibt, oder von der Person, für die der Owner gerade arbeitet.

- Eine Nummer gehört genau einer Person. Die Nummer des Owners kann keiner anderen gehören, und hier entsteht nie ein zweiter Owner: Es gibt dafür kein Feld.
- Ergebnisse aus einem Bereich gehen nur an die Nummer dieser Person (oder an den Owner, solange er den Bereich führt).
- Hat eine Person STAN selbst geschrieben, gehört der Bereich ihr: Der Owner kann dort noch etwas in Auftrag geben, sieht aber nichts, außer sie erlaubt es.
"""

from __future__ import annotations

import json
import re
import time

from .util import iso, phone

BASIS = {"read_more", "search", "read_document", "list_documents", "name_document", "remove_document", "send_file", "table_query", "describe_table", "calc", "chat_search",
         "create_file", "edit_document", "diagramm", "remember", "forget", "an_owner"}
RIGHTS = {"bewerbungen": {"bewerbung", "job_search"}, "lebensplan": {"lebensplan"}, "lernen": {"make_cards", "quiz_start", "learning_stats"},
          "erinnerungen": {"set_reminder", "list_reminders", "change_reminder", "cancel_reminder"}, "internet": {"web_search", "web_open", "weather", "job_search"}}
FOR_OWNER = {"an_person", "zurueck_zu_mir"}                 # nur, wenn der Owner für die Person arbeitet
NOT_FOR_OWNER = {"an_owner"} | RIGHTS["erinnerungen"]       # nur, wenn sie selbst schreibt: Erinnerungen gingen sonst ungefragt an sie
IDLE_S = 3600


class PersonError(ValueError):
    pass


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower().translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}))).strip()


class People:
    def __init__(self, app):
        self.app = app
        with app.db.tx() as c:
            c.execute("CREATE TABLE IF NOT EXISTS people (pid TEXT PRIMARY KEY, name TEXT NOT NULL, phones TEXT NOT NULL DEFAULT '[]', darf TEXT NOT NULL DEFAULT '[]', "
                      "aktiv INTEGER NOT NULL DEFAULT 1, teilt INTEGER NOT NULL DEFAULT 0, schrieb TEXT, created_at TEXT NOT NULL)")

    # ---------------- Nachsehen ----------------
    def _adopt(self) -> None:
        """Wer noch in stan.yaml steht (shared_contacts), kommt einmal herüber. Danach gilt nur noch, was hier steht."""
        old: dict[str, list[str]] = {}
        for nr, who in self.app.cfg.whatsapp.shared_contacts.items():
            old.setdefault(who if who.startswith("person_") else f"person_{who}", []).append(phone(nr))
        for pid, numbers in old.items():
            if not self.app.db.one("SELECT 1 FROM people WHERE pid=?", (pid,)):
                with self.app.db.tx() as c:
                    c.execute("INSERT INTO people(pid, name, phones, darf, schrieb, created_at) VALUES (?,?,?,?,?,?)",
                              (pid, pid[7:].replace("_", " ").title(), json.dumps(numbers), json.dumps(list(RIGHTS)), iso(), iso()))

    @staticmethod
    def _row(r) -> dict:
        return {**dict(r), "phones": json.loads(r["phones"]), "darf": json.loads(r["darf"]), "aktiv": bool(r["aktiv"]), "teilt": bool(r["teilt"])}

    def all(self, everyone: bool = False) -> list[dict]:
        self._adopt()
        return [self._row(r) for r in self.app.db.query("SELECT * FROM people" + ("" if everyone else " WHERE aktiv=1") + " ORDER BY name, pid")]

    def get(self, pid: str) -> dict | None:
        self._adopt()
        r = self.app.db.one("SELECT * FROM people WHERE pid=?", (pid,))
        return self._row(r) if r else None

    def by_phone(self, nr: str) -> dict | None:
        n = phone(nr)
        return next((p for p in self.all() if n and n in p["phones"]), None)

    def name(self, pid: str) -> str:
        return (self.get(pid) or {}).get("name") or pid.removeprefix("person_")

    def one(self, name: str, everyone: bool = False) -> dict:
        """Genau eine Person oder ein Fehler, der sagt, wer gemeint sein könnte. Geraten wird nie."""
        every, want = self.all(everyone), _norm(name)
        hits = [p for p in every if want and want == _norm(p["name"])] or [p for p in every if want and set(want.split()) <= set(_norm(p["name"]).split())]
        if len(hits) == 1:
            return hits[0]
        known = ", ".join(f"{p['name']} (…{p['phones'][0][-4:]})" if p["phones"] else f"{p['name']} (ohne Nummer)" for p in hits or every)
        raise PersonError(f"„{name}“ ist nicht eindeutig: {known}. Frag nach, wer gemeint ist, und nimm den vollen Namen." if hits else
                          f"„{name}“ ist nicht angelegt." + (f" Angelegt sind: {known}." if known else " Es ist noch niemand angelegt."))

    def own_area(self, p: dict) -> bool:
        """Führt der Owner den Bereich (sie hat STAN noch nie selbst geschrieben) oder hat sie ihn freigegeben?"""
        return p["teilt"] or not p["schrieb"]

    def tools(self, pid: str, for_owner: bool) -> set[str]:
        p = self.get(pid)
        if not p or not p["aktiv"]:
            return set()
        have = BASIS | {t for r in p["darf"] for t in RIGHTS.get(r, ())}
        return (have - NOT_FOR_OWNER) | FOR_OWNER if for_owner else have

    # ---------------- Ändern ----------------
    def save(self, name: str, *, nr: str = "", may: list[str] | None = None, who: str = "") -> dict:
        """Neu anlegen oder (who) ändern. Jede Person bekommt einen neuen Bereich, auch bei gleichem Namen."""
        n = phone(nr) if nr else ""
        if nr and not 8 <= len(n) <= 15:
            raise PersonError(f"„{nr}“ ist keine vollständige Telefonnummer")
        if n and self.app.channels.is_owner(n):
            raise PersonError("Das ist die Nummer des Owners. Sie kann keiner anderen Person gehören")
        if n and (other := self.by_phone(n)) and other["pid"] != who:
            raise PersonError(f"Diese Nummer gehört schon {other['name']}")
        if not who:
            if same := next((p for p in self.all() if _norm(p["name"]) == _norm(name)), None):
                raise PersonError(f"{same['name']} gibt es schon. Ändern: was=aendern. Ist es jemand anderes mit gleichem Namen: mit Nachnamen anlegen")
            base = "person_" + ("_".join(_norm(name).split())[:40] or "neu")
            who, k = base, 2
            while self.app.db.one("SELECT 1 FROM people WHERE pid=?", (who,)):  # auch wer entfernt ist, behält seinen Bereich
                who, k = f"{base}_{k}", k + 1
            with self.app.db.tx() as c:
                c.execute("INSERT INTO people(pid, name, phones, darf, created_at) VALUES (?,?,?,?,?)", (who, name.strip(), json.dumps([n] if n else []), json.dumps(may or list(RIGHTS)), iso()))
            return self.get(who)
        new = {"name": name.strip() or None, "phones": json.dumps([n]) if n else None, "darf": json.dumps(may) if may is not None else None}
        with self.app.db.tx() as c:
            for k, v in new.items():
                if v is not None:
                    c.execute(f"UPDATE people SET {k}=? WHERE pid=?", (v, who))
        return self.get(who)

    def _set(self, pid: str, field: str, value) -> None:
        with self.app.db.tx() as c:
            c.execute(f"UPDATE people SET {field}=? WHERE pid=?", (value, pid))

    def remove(self, pid: str) -> None:
        """Der Zugang ist sofort weg, der Bereich bleibt auf der Platte liegen und gehört nie jemand anderem."""
        self._set(pid, "aktiv", 0)

    def back(self, pid: str) -> None:
        p = self.get(pid)
        if p["phones"] and (other := self.by_phone(p["phones"][0])):
            raise PersonError(f"Die Nummer gehört inzwischen {other['name']}")
        self._set(pid, "aktiv", 1)

    def wrote(self, pid: str) -> None:
        if (p := self.get(pid)) and not p["schrieb"]:
            self._set(pid, "schrieb", iso())

    def share(self, pid: str, on: bool) -> None:
        self._set(pid, "teilt", int(on))

    # ---------------- Der Owner arbeitet für jemanden ----------------
    def _meta(self, key: str, value=None):
        with self.app.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))

    def _read(self, key: str):
        r = self.app.db.one("SELECT value FROM meta WHERE key=?", (key,))
        return json.loads(r["value"]) if r else None

    def work_for(self, conv_id: str, pid: str | None, order: str = "") -> None:
        self._meta(f"fuer:{conv_id}", {"pid": pid, "ts": time.time(), "auftrag": order} if pid else None)

    def working_for(self, conv_id: str) -> dict | None:
        """{pid, auftrag} oder None. Nach einer Stunde Ruhe ist Schluss: Sonst landet morgen etwas im falschen Bereich."""
        st = self._read(f"fuer:{conv_id}")
        if not st:
            return None
        p = self.get(st["pid"])
        if not p or not p["aktiv"] or not self.own_area(p) or time.time() - st["ts"] > IDLE_S:
            self.work_for(conv_id, None)
            return {"pid": st["pid"], "vorbei": True}
        return st

    # ---------------- Verwechslungen erkennen ----------------
    def names(self) -> dict[str, str]:
        """Vorname -> Bereich, soweit eindeutig."""
        app, out = self.app, {}
        for scope, name in [("owner", str((app.memory.identity() or {}).get("name") or app.cfg.owner_name)), *((p["pid"], p["name"]) for p in self.all())]:
            if (first := (_norm(name).split() or [""])[0]) and first != "owner":
                out[first] = scope if first not in out else ""
        return {k: v for k, v in out.items() if v}

    @staticmethod
    def _head(text: str) -> set[str]:
        return set(_norm(" ".join([x for x in text.splitlines() if x.strip()][:8])).split())

    def is_in(self, scope: str, text: str) -> bool:
        """Steht der Name, dem dieser Bereich gehört, oben im Text?"""
        name = str((self.app.memory.identity() or {}).get("name") or self.app.cfg.owner_name) if scope == "owner" else self.name(scope)
        first = (_norm(name).split() or [""])[0]
        return bool(first) and first in self._head(text)

    def belongs_to(self, text: str, scope: str) -> str | None:
        """Steht oben in einem Lebenslauf der Name einer anderen bekannten Person und nicht der eigene? Dann deren Bereich."""
        head = self._head(text)
        found = {s for n, s in self.names().items() if n in head}
        return found.pop() if len(found) == 1 and scope not in found else None

    # ---------------- Zustellen ----------------
    def deliver(self, pid: str, conv, text: str, files=None) -> None:
        """Ergebnis aus einem Bereich: dorthin, wo es bestellt wurde. Nie an eine dritte Stelle."""
        hub = self.app.channels
        if conv is not None and conv.by_owner:
            return hub.notify_owner(f"Für {self.name(pid)}:\n{text}", files=files, remember=False) and None
        p = self.get(pid)
        if not p or not p["aktiv"] or not p["phones"]:
            return None
        hub.to_person(p, text, files)
