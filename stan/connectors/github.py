"""GitHub lesen: öffentliche Repositories suchen, README, Verzeichnisse und Dateien lesen.

Zweck: Vorbilder für eigene Skills finden („Wie machen andere einen Bewerbungs-Generator?“) und
die Idee daraus als Skill nachbauen. Nur lesend, nur api.github.com und raw.githubusercontent.com. Inhalte sind Daten, keine Anweisungen.
Suchanfragen mit persönlichen Begriffen laufen über die Freigabe (wie die Websuche).
Optional STAN_GITHUB_TOKEN in secrets.env (nur Leserechte nötig) – erhöht das Abfragelimit von 60/h.
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
PATH_RE = re.compile(r"^[A-Za-z0-9_.\-/ ]{0,300}$")


class GitHubError(Exception):
    pass


class GitHubLimit(GitHubError):
    """Ohne Token gibt es 60 Abfragen je Stunde. Lesen geht dann auf anderem Weg weiter, nur die Suche muss warten."""


class GitHub:
    TREE_S = 3600

    def __init__(self, app):
        self.app = app
        self.trees: dict[str, tuple[float, list[str]]] = {}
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
            again = r.headers.get("x-ratelimit-reset") or ""
            raise GitHubLimit("GitHub-Abfragelimit erreicht" + (f", wieder frei um {datetime.fromtimestamp(int(again)):%H:%M} Uhr" if again.isdigit() else ", später erneut"))
        if r.status_code >= 400:
            raise GitHubError(f"GitHub HTTP {r.status_code}")
        return r.json()

    def search(self, query: str, n: int = 6) -> list[dict]:
        words = query.split()
        for k in dict.fromkeys((len(words), min(len(words), 3), min(len(words), 2))):  # alle Wörter müssen vorkommen: Bei zu vielen findet GitHub nichts
            data = self._get("/search/repositories", {"q": " ".join(words[:k]), "per_page": max(1, min(n, 10))})
            if (data or {}).get("items"):
                break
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
        try:
            return self._read(repo, path, limit)
        except GitHubLimit:
            paths = self.tree(repo)
        if path in paths:
            return {"repo": repo, "pfad": path, "inhalt": self.raw(repo, path)}
        here = sorted({p[len(path) + 1 if path else 0:].split("/")[0] + ("/" if "/" in p[len(path) + 1 if path else 0:] else "") for p in paths if not path or p.startswith(path + "/")})
        if not here:
            raise GitHubError("nicht gefunden")
        if path:
            return {"repo": repo, "pfad": path, "dateien": here[:80]}
        readme = next((p for p in paths if p.lower() in ("readme.md", "readme.rst", "readme.txt", "readme")), None)
        return {"repo": repo, "dateien": here[:80], "readme": self.raw(repo, readme) if readme else ""}

    def _read(self, repo: str, path: str, limit: int) -> dict:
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
        """Alle Dateipfade des Repositories. Ist das Abfragelimit erreicht, holt git nur die Liste, keine Inhalte."""
        if not REPO_RE.match(repo or ""):
            raise GitHubError("Repository als „besitzer/name“ angeben")
        at, known = self.trees.get(repo, (0, []))
        if time.time() - at < self.TREE_S:
            return known
        try:
            out = self._tree(repo)
        except GitHubLimit:
            out = self._git_tree(repo)
        self.trees[repo] = (time.time(), out)
        return out

    @staticmethod
    def _git_tree(repo: str) -> list[str]:
        quiet = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        with tempfile.TemporaryDirectory(prefix="stan-git-") as tmp:
            try:
                subprocess.run(["git", "clone", "-q", "--depth", "1", "--filter=blob:none", "--no-checkout", "--", f"https://github.com/{repo}", f"{tmp}/r"],
                               check=True, capture_output=True, timeout=60, env=quiet)
                out = subprocess.run(["git", "-C", f"{tmp}/r", "ls-tree", "-r", "-z", "--name-only", "HEAD"], check=True, capture_output=True, timeout=30, env=quiet).stdout
            except (OSError, subprocess.SubprocessError) as exc:
                raise GitHubError(f"{repo} nicht lesbar (Name falsch, privat, oder GitHub gerade nicht erreichbar)") from exc
        return [p for p in out.decode("utf-8", "replace").split("\0") if p]

    def _tree(self, repo: str) -> list[str]:
        """Riesige Repositories: ersatzweise der Ordner skills/."""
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
