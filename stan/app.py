"""Zentraler Container: verbindet Konfiguration, Operationsdienst und Fachdienste."""

from __future__ import annotations

import hashlib
import logging
import threading
from functools import cached_property
from pathlib import Path

from .bootstrap import init_root
from .config import Config, config_file, load_config
from .ops import keep
from .ops.approvals import Approvals
from .ops.audit import Audit
from .ops.db import Database
from .ops.executor import Executor
from .ops.journal import Journal
from .ops.ledger import Ledger
from .ops.outbox import Outbox
from .ops.stop import Stop, reconcile
from .paths import Layout

log = logging.getLogger("stan")


def compute_code_version() -> str:
    h = hashlib.sha256()
    base = Path(__file__).parent
    for p in sorted(base.rglob("*.py")):
        h.update(str(p.relative_to(base)).encode())
        h.update(p.read_bytes())
    return h.hexdigest()


class App:
    # Tests setzen hier einen httpx.MockTransport ein; produktiv None = echtes Netz.
    http_transport = None

    def __init__(self, cfg: Config, *, run_reconcile: bool = True):
        self.cfg = cfg
        self.layout = Layout(cfg.root)
        self.keep = keep.root(self.layout)  # erst heilen, dann öffnen
        init_root(cfg.root)
        self.code_version = compute_code_version()
        self.db = Database(self.layout.ops_db)
        self.audit = Audit(self.db, self.layout.audit_dir, self.code_version)
        self.approvals = Approvals(self.db, self.audit)
        self.ledger = Ledger(self.db)
        self.outbox = Outbox(self.db)
        self.stop = Stop(self.layout.stop_file)
        self.journal = Journal(self)
        self.executor = Executor(self)
        self.ahead = threading.Event()  # im Gespräch ist etwas dazugekommen: vorauslesen

        from .memory.store import MemoryStore
        self.memory = MemoryStore(self.layout)

        from .ops import undo as undo_ops
        from .memory import ops as memory_ops
        from .documents import ops as doc_ops
        from .tables import ops as table_ops
        from .channels import ops as channel_ops
        from .services import ops as service_ops
        from .services import own as own_ops
        from .connectors import ops as connector_ops
        from .connectors import pc as pc_ops
        from .connectors import extensions as extension_ops
        from .connectors import surf as surf_ops
        from .learning import ops as learning_ops
        from .services import skills as skill_ops
        for mod in (undo_ops, memory_ops, doc_ops, table_ops, channel_ops, service_ops, own_ops, connector_ops, pc_ops, extension_ops, surf_ops, learning_ops, skill_ops):
            mod.register(self.executor)

        self.outbox.handlers["index_knowledge"] = lambda scope, ref, rev: self.search(scope).index_knowledge(ref)
        self.outbox.handlers["index_document"] = lambda scope, ref, rev: self.search(scope).index_document(ref)
        self._search: dict = {}
        if run_reconcile:
            rep = reconcile(self)
            if any(rep.values()):
                log.warning("Reconciliation nach Neustart: %s", rep)

    @classmethod
    def from_config(cls, path: str | None = None, root: str | None = None, **kw) -> "App":
        keep.settings(config_file(path))
        return cls(load_config(path, root), **kw)

    def http(self, timeout: float = 20.0, patient: bool = True):
        """HTTP-Client für Connectoren (keine automatischen Redirects, fester User-Agent). patient=False: Der Aufrufer wiederholt selbst."""
        import httpx
        from . import __version__
        from .connectors.net import Client
        how = {"timeout": timeout, "transport": self.http_transport, "follow_redirects": False, "headers": {"User-Agent": f"STAN/{__version__}"}}
        return Client(self, **how) if patient else httpx.Client(**how)

    def offline(self) -> bool:
        from .connectors.net import offline
        return offline() if self.http_transport is None else False

    # -------- Fachdienste (lazy) --------
    @cached_property
    def documents(self):
        from .documents.pipeline import DocumentService
        return DocumentService(self)

    @cached_property
    def undo(self):
        from .ops.undo import Undo
        return Undo(self)

    @cached_property
    def pc(self):
        from .connectors.pc import PC
        return PC(self)

    @cached_property
    def extensions(self):
        from .connectors.extensions import Extensions
        return Extensions(self)

    @cached_property
    def surf(self):
        from .connectors.surf import Surf
        return Surf(self)

    @cached_property
    def tables(self):
        from .tables.store import TableStore
        return TableStore(self)

    def search(self, scope: str = "owner"):
        from .retrieval.search import SearchService
        if scope not in self._search:
            self._search[scope] = SearchService(self, scope)
        return self._search[scope]

    @cached_property
    def llm(self):
        from .llm.client import LLMClient
        return LLMClient(self.cfg.llm, quality=lambda: self.quality)

    @cached_property
    def embedder(self):
        from .llm.embed import Embedder
        return Embedder(self.cfg.embed) if self.cfg.embed.enabled else None

    @cached_property
    def resources(self):
        from .services.resources import Resources
        return Resources(self)

    @cached_property
    def sessions(self):
        from .agent.sessions import SessionStore
        return SessionStore(self.layout.root / "sessions" / "sessions.sqlite")

    @cached_property
    def checks(self):
        from .services.checks import Checks
        return Checks(self)

    @cached_property
    def kairos(self):
        from .kairos.service import KairosService
        return KairosService(self)

    @cached_property
    def finance(self):
        from .finance.service import FinanceService
        return FinanceService(self)

    @cached_property
    def agent(self):
        from .agent.loop import Agent
        return Agent(self)

    @cached_property
    def channels(self):
        from .channels.base import ChannelHub
        return ChannelHub(self)

    @cached_property
    def google(self):
        from .connectors.google import Google
        return Google(self)

    @cached_property
    def web(self):
        from .connectors.web import Web
        return Web(self)

    @cached_property
    def github(self):
        from .connectors.github import GitHub
        return GitHub(self)

    @cached_property
    def skills(self):
        from .services.skills import SkillStore
        return SkillStore(self)

    @cached_property
    def learning(self):
        from .learning.cards import Learning
        return Learning(self)

    @cached_property
    def applications(self):
        from .services.applications import Applications
        return Applications(self)

    @cached_property
    def contracts(self):
        from .services.contracts import Contracts
        return Contracts(self)

    @cached_property
    def quality(self):
        from .services.quality import Quality
        return Quality(self)

    @cached_property
    def control(self):
        from .services.control import Control
        return Control(self)

    @cached_property
    def selfcheck(self):
        from .services.selfcheck import SelfCheck
        return SelfCheck(self)

    @cached_property
    def people(self):
        from .people import People
        return People(self)

    @cached_property
    def courses(self):
        from .learning.course import Courses
        return Courses(self)

    @cached_property
    def reminders(self):
        from .services.reminders import Reminders
        return Reminders(self)

    @cached_property
    def voice(self):
        from .channels.voice import Voice
        return Voice(self)

    @cached_property
    def vision(self):
        from .connectors.vision import Vision
        return Vision(self)

    @cached_property
    def push(self):
        from .channels.push import Push
        return Push(self)
