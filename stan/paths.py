"""Pfadvertrag und sichere Pfadauflösung.

Alle Projektpfade sind ROOT-relativ. Der Resolver akzeptiert nur relative Pfade ohne '..',
verweigert Symlinks auf jedem Pfadbestandteil (O_NOFOLLOW über dir_fd-Kette, also nicht nur
resolve()+Stringpräfix) und verweigert Hardlinks bei Dateien, die gelesen/überschrieben werden.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path, PurePosixPath

from .util import changing, disk_full, kept

SCOPE_RE = re.compile(r"^(owner|person_[a-z0-9_]{1,40})$")


class PathViolation(Exception):
    pass


def check_scope(scope: str) -> str:
    if not SCOPE_RE.match(scope or ""):
        raise PathViolation(f"ungültiger Scope: {scope!r}")
    return scope


def _clean_parts(rel: str | os.PathLike) -> list[str]:
    p = PurePosixPath(str(rel).replace("\\", "/"))
    if p.is_absolute():
        raise PathViolation("absolute Pfade sind nicht erlaubt")
    parts = [x for x in p.parts if x not in ("", ".")]
    if not parts:
        raise PathViolation("leerer Pfad")
    for x in parts:
        if x == ".." or "\x00" in x:
            raise PathViolation(f"unzulässiger Pfadbestandteil: {x!r}")
    return parts


def _open_dir_chain(base: Path, parts: list[str], create: bool) -> int:
    """Öffnet base/parts[0]/.../parts[-1] als Verzeichnis, jeder Schritt mit O_NOFOLLOW."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(base, flags)
    try:
        for part in parts:
            try:
                nfd = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o750, dir_fd=fd)
                nfd = os.open(part, flags, dir_fd=fd)
            except OSError as exc:  # ELOOP / ENOTDIR => Symlink oder Datei
                raise PathViolation(f"Symlink/kein Verzeichnis in Pfad: {part}") from exc
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def safe_read_bytes(base: Path, rel: str | os.PathLike, max_bytes: int | None = None) -> bytes:
    parts = _clean_parts(rel)
    dfd = _open_dir_chain(base, parts[:-1], create=False)
    try:
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
    except OSError as exc:
        os.close(dfd)
        if isinstance(exc, FileNotFoundError):
            raise
        raise PathViolation(f"Datei nicht sicher lesbar: {rel}") from exc
    os.close(dfd)
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise PathViolation("keine reguläre Datei")
        if st.st_nlink > 1:
            raise PathViolation("Hardlink nicht erlaubt")
        if max_bytes is not None and st.st_size > max_bytes:
            raise PathViolation(f"Datei zu groß ({st.st_size} Bytes)")
        return fh.read()


def safe_write_bytes(base: Path, rel: str | os.PathLike, data: bytes, *, exclusive: bool = False,
                     mode: int = 0o640) -> Path:
    """Atomar schreiben: Temp-Datei im Zielverzeichnis (über dir_fd), dann rename."""
    parts = _clean_parts(rel)
    dfd = _open_dir_chain(base, parts[:-1], create=True)
    changing(base.joinpath(*parts))
    name = parts[-1]
    tmp = f".{name}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    try:
        if exclusive:
            try:
                os.stat(name, dir_fd=dfd, follow_symlinks=False)
                raise FileExistsError(str(rel))
            except FileNotFoundError:
                pass
        else:
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise PathViolation(f"Ziel ist keine reguläre Datei: {rel}")
            except FileNotFoundError:
                pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dfd)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if exclusive:
            # link() schlägt fehl, falls das Ziel inzwischen existiert -> kein Überschreiben.
            os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
            os.unlink(tmp, dir_fd=dfd)
        else:
            os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        os.fsync(dfd)
        kept(base.joinpath(*parts), data)
    except BaseException as exc:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except FileNotFoundError:
            pass
        disk_full(exc)
        raise
    finally:
        os.close(dfd)
    return base.joinpath(*parts)


class Layout:
    """Logischer Pfadvertrag (Blueprint §4)."""

    def __init__(self, root: Path):
        self.root = Path(root)

    # Kern
    @property
    def core(self) -> Path: return self.root / "core"
    @property
    def stop_file(self) -> Path: return self.core / "STOP"
    @property
    def identity(self) -> Path: return self.root / "identity" / "identity.yaml"
    @property
    def ontology(self) -> Path: return self.root / "identity" / "ontology.yaml"
    @property
    def active_context(self) -> Path: return self.root / "active_context.md"
    @property
    def memory_index(self) -> Path: return self.root / "memory" / "index.md"
    @property
    def projects(self) -> Path: return self.root / "projects"
    @property
    def contacts(self) -> Path: return self.root / "contacts"
    @property
    def db(self) -> Path: return self.root / "db"
    @property
    def ops_db(self) -> Path: return self.db / "operations.sqlite"
    @property
    def audit_dir(self) -> Path: return self.root / "audit"
    @property
    def implementation(self) -> Path: return self.root / "implementation"
    @property
    def tmp(self) -> Path: return self.root / "tmp"
    @property
    def inbox(self) -> Path: return self.root / "documents" / "incoming"

    def scope_root(self, scope: str) -> Path:
        check_scope(scope)
        return self.root if scope == "owner" else self.root / "shared" / scope

    def knowledge_dir(self, scope: str) -> Path: return self.scope_root(scope) / "knowledge"
    def events_dir(self, scope: str) -> Path: return self.scope_root(scope) / "events"
    def decisions_dir(self, scope: str) -> Path: return self.scope_root(scope) / "decisions"
    def documents_dir(self, scope: str) -> Path: return self.scope_root(scope) / "documents"
    def manifests_dir(self, scope: str) -> Path: return self.documents_dir(scope) / "manifests"
    def quarantine_dir(self, scope: str) -> Path: return self.documents_dir(scope) / "quarantine"
    def search_db(self, scope: str) -> Path:
        check_scope(scope)
        return self.db / "search" / f"{scope}.sqlite"
    def tables_db(self, scope: str) -> Path:
        check_scope(scope)
        return self.db / "tables" / f"{scope}.sqlite"
    def staging(self, task_id: str) -> Path: return self.root / "staging" / task_id
