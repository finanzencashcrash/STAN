"""Handy-Push über ntfy (Blueprint E11).

Auf dem Sperrbildschirm steht nur ein neutraler Hinweis („Freigabe erforderlich“, „Neue Mail“) und eine
opake Referenz. Inhalte, Codes und Empfänger stehen ausschließlich in WhatsApp bzw. auf der
angemeldeten Freigabeseite. Topic und Token liegen in secrets.env (STAN_NTFY_TOPIC, STAN_NTFY_TOKEN).
"""

from __future__ import annotations

import logging
import re

log = logging.getLogger("stan.push")


class Push:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg.notify

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.ntfy_url and self.app.cfg.secrets.get("STAN_NTFY_TOPIC"))

    def send(self, title: str, message: str = "", *, priority: int = 3, tags: str = "", click: str | None = None) -> bool:
        if not self.enabled:
            return False
        topic = self.app.cfg.secrets["STAN_NTFY_TOPIC"]
        headers: dict[str, str | bytes] = {"Title": " ".join(title.split()).encode("utf-8"), "Priority": str(priority)}  # als Bytes: Einen Titel mit Umlaut oder „ lehnt httpx sonst ab, und der Hinweis kommt nie an
        if tags:
            headers["Tags"] = tags
        if click and not re.match(r"https?://(127\.|localhost)", click):  # am Handy führte das ins Leere
            headers["Click"] = click
        tok = self.app.cfg.secrets.get("STAN_NTFY_TOKEN")
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        try:
            with self.app.http(timeout=10) as h:
                r = h.post(f"{self.cfg.ntfy_url.rstrip('/')}/{topic}", content=(message or title).encode("utf-8"),
                           headers=headers)
            return r.status_code < 300
        except Exception as exc:
            log.warning("ntfy fehlgeschlagen: %s", exc)
            return False

    def approval(self, approval) -> bool:
        if not self.cfg.approvals:
            return False
        return self.send("STAN: Freigabe erforderlich", f"Referenz {approval.approval_id[-4:]} – Details in WhatsApp "
                         "oder auf der Freigabeseite.", priority=4, tags="lock", click=self.cfg.review_url)
