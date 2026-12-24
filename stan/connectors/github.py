"""GitHub lesen: öffentliche Repositories suchen, README, Verzeichnisse und Dateien lesen.

Zweck: Vorbilder für eigene Skills finden („Wie machen andere einen Bewerbungs-Generator?“) und
die Idee daraus als Skill nachbauen. Nur lesend, nur api.github.com und raw.githubusercontent.com. Inhalte sind Daten, keine Anweisungen.
Suchanfragen mit persönlichen Begriffen laufen über die Freigabe (wie die Websuche).
Optional STAN_GITHUB_TOKEN in secrets.env (nur Leserechte nötig) – erhöht das Abfragelimit von 60/h.
"""

from __future__ import annotations

import base64
import re

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
PATH_RE = re.compile(r"^[A-Za-z0-9_.\-/ ]{0,300}$")


class GitHubError(Exception):
    pass


class GitHub:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.github

    def _get(self, path: str, params: dict | None = None) -> object:
        if not self.cfg.enabled:
            raise GitHubError("GitHub ist ausgeschaltet (github.enabled in stan.yaml)")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        token = self.app.cfg.secrets.get("STAN_GITHUB_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        with self.app.http(timeout=20) as h:
            r = h.get(self.cfg.api_url.rstrip("/") + path, params=params, headers=headers)
        if r.status_code == 404:
            raise GitHubError("nicht gefunden (Repository oder Pfad falsch, oder privat)")
        if r.status_code in (403, 429):
            raise GitHubError("GitHub-Abfragelimit erreicht – später erneut oder STAN_GITHUB_TOKEN setzen")
        if r.status_code >= 400:
            raise GitHubError(f"GitHub HTTP {r.status_code}")
        return r.json()

    def search(self, query: str, n: int = 6) -> list[dict]:
        data = self._get("/search/repositories", {"q": query, "per_page": max(1, min(n, 10)), "sort": "stars"})
        out = []
        for it in (data or {}).get("items", [])[:n]:
            out.append({"repo": it.get("full_name"), "beschreibung": (it.get("description") or "")[:200],
                        "sterne": it.get("stargazers_count"), "sprache": it.get("language"),
                        "aktualisiert": (it.get("pushed_at") or "")[:10], "url": it.get("html_url")})
        return out

    def read(self, repo: str, path: str = "") -> dict:
        """Ohne Pfad: README + oberste Ebene. Verzeichnis: Liste. Datei: Inhalt (gekürzt)."""
        if not REPO_RE.match(repo or ""):
            raise GitHubError("Repository als „besitzer/name“ angeben")
        path = (path or "").strip("/")
        if not PATH_RE.match(path) or ".." in path.split("/"):
            raise GitHubError("ungültiger Pfad")
        limit = self.cfg.max_file_kb * 1024
        if not path:
            listing = self._get(f"/repos/{repo}/contents")
            readme = ""
            try:
                rd = self._get(f"/repos/{repo}/readme")
                readme = self._decode(rd, limit)
            except GitHubError:
                pass
            return {"repo": repo, "dateien": self._listing(listing), "readme": readme}
        data = self._get(f"/repos/{repo}/contents/{path}")
        if isinstance(data, list):
            return {"repo": repo, "pfad": path, "dateien": self._listing(data)}
        return {"repo": repo, "pfad": path, "inhalt": self._decode(data, limit)}

    def tree(self, repo: str) -> list[str]:
        """Alle Dateipfade des Repositories (eine Abfrage). Riesige Repositories: ersatzweise der Ordner skills/."""
        if not REPO_RE.match(repo or ""):
            raise GitHubError("Repository als „besitzer/name“ angeben")
        d = self._get(f"/repos/{repo}/git/trees/HEAD", {"recursive": "1"})
        out = [i["path"] for i in d.get("tree", []) if i.get("type") == "blob"]
        if d.get("truncated") and not any(p.startswith("skills/") for p in out):
            sha = next((i["sha"] for i in self._get(f"/repos/{repo}/git/trees/HEAD").get("tree", [])
                        if i["path"] == "skills" and i.get("type") == "tree"), None)
            if sha:
                sub = self._get(f"/repos/{repo}/git/trees/{sha}", {"recursive": "1"})
                out += ["skills/" + i["path"] for i in sub.get("tree", []) if i.get("type") == "blob"]
        return out

    def raw(self, repo: str, path: str) -> str:
        """Textdatei ohne API-Limit laden (raw.githubusercontent.com)."""
        if not REPO_RE.match(repo or "") or not PATH_RE.match(path) or ".." in path.split("/"):
            raise GitHubError("ungültiger Pfad")
        if not self.cfg.enabled:
            raise GitHubError("GitHub ist ausgeschaltet (github.enabled in stan.yaml)")
        from urllib.parse import quote
        with self.app.http(timeout=20) as h:
            r = h.get(f"{self.cfg.raw_url.rstrip('/')}/{repo}/HEAD/{quote(path)}")
        if r.status_code != 200:
            raise GitHubError(f"{path} nicht ladbar (HTTP {r.status_code})")
        if len(r.content) > self.cfg.max_file_kb * 1024 or b"\x00" in r.content[:4000]:
            raise GitHubError(f"{path} ist zu groß oder keine Textdatei")
        return r.content.decode("utf-8", "replace")

    @staticmethod
    def _listing(items) -> list[str]:
        if not isinstance(items, list):
            return []
        return [(i.get("path") or i.get("name", "")) + ("/" if i.get("type") == "dir" else "") for i in items[:80]] + ([f"… und {len(items) - 80} weitere"] if len(items) > 80 else [])

    @staticmethod
    def _decode(item: dict, limit: int) -> str:
        if not isinstance(item, dict) or item.get("encoding") != "base64":
            raise GitHubError("Datei nicht als Text lesbar")
        if (item.get("size") or 0) > limit:
            raise GitHubError(f"Datei größer als {limit // 1024} KB")
        raw = base64.b64decode(item.get("content") or "")
        if b"\x00" in raw[:4000]:
            raise GitHubError("Binärdatei – nicht lesbar")
        return raw.decode("utf-8", "replace")
