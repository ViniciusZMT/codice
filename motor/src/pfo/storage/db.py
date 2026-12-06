"""SQLite WAL connection and atomic transaction management (ADR-002)."""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from errno import EACCES, EAGAIN, EDEADLK
from pathlib import Path
from uuid import uuid4

from pfo.core.clock import now_utc_iso
from pfo.core.errors import PfoError
from pfo.core.logging import apply_secure_permissions, resolve_pfo_home

_WINDOWS_READER_SLOTS = 256
_MAX_DB_REVISION = (1 << 63) - 1


@dataclass
class _RevisionScope:
    conn: sqlite3.Connection
    advanced: bool = False


_revision_scopes: ContextVar[tuple[_RevisionScope, ...]] = ContextVar(
    "db_revision_scopes", default=()
)


def _try_lock_fd(fd: int, *, exclusive: bool) -> bool:
    if sys.platform == "win32":
        import msvcrt

        # The CRT has no shared mode. Each connection reserves one byte, and
        # maintenance must reserve the entire range in a single OS call.
        slots = (0,) if exclusive else range(_WINDOWS_READER_SLOTS)
        length = _WINDOWS_READER_SLOTS if exclusive else 1
        for offset in slots:
            os.lseek(fd, offset, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, length)
            except OSError as exc:
                if exc.errno not in (EACCES, EAGAIN, EDEADLK):
                    raise
            else:
                return True
        return False

    import fcntl

    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextmanager
def maintenance_lock(db_path: Path, *, exclusive: bool = True) -> Iterator[None]:
    """Reserve a shared connection lease or exclusive maintenance without waiting."""
    path = db_path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f"{path.name}.maintenance.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not _try_lock_fd(fd, exclusive=exclusive):
            message = (
                "Banco em manutenção ou com conexões abertas. Feche-as e tente novamente."
                if exclusive
                else "Banco em manutenção (restore ativo). Tente novamente."
            )
            raise PfoError("INTEGRITY_ERROR", message)
        yield
    finally:
        # Closing this handle releases its byte range / flock. Keep the inode:
        # removing the file would let new openers acquire a different lock.
        os.close(fd)


class _LockedConnection(sqlite3.Connection):
    _maintenance_lease: ExitStack | None = None

    def close(self) -> None:
        super().close()
        if self._maintenance_lease is not None:
            self._maintenance_lease.close()
            self._maintenance_lease = None


def get_db_path(
    *,
    home_dir: str | Path | None = None,
    db_path: str | Path | None = None,
) -> Path:
    """Resolve SQLite database path with deterministic precedence."""
    if db_path is not None:
        return Path(db_path).expanduser().resolve()
    env_db = os.environ.get("PFO_DB_PATH")
    if env_db:
        return Path(env_db).expanduser().resolve()
    return resolve_pfo_home(home_dir) / "pfo.db"


def connect(db_path: Path) -> sqlite3.Connection:
    """Open SQLite connection with mandatory WAL mode, FK enforcement, and file permissions."""
    db_path = db_path.expanduser().resolve()
    with ExitStack() as stack:
        stack.enter_context(maintenance_lock(db_path, exclusive=False))
        conn = sqlite3.connect(
            str(db_path), timeout=30.0, isolation_level=None, factory=_LockedConnection
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA busy_timeout = 30000;")
            apply_secure_permissions(db_path.parent, db_path)
            conn._maintenance_lease = stack.pop_all()
        except BaseException:
            conn.close()
            raise
    return conn


def _read_db_revision(conn: sqlite3.Connection, *, required: bool) -> int | None:
    row = conn.execute("SELECT value FROM system_config WHERE key = 'db_revision'").fetchone()
    if row is None and not required:
        return None
    if row is not None:
        try:
            value = int(row[0])
        except (TypeError, ValueError):
            pass
        else:
            if 1 <= value <= _MAX_DB_REVISION:
                return value
    raise PfoError("INTEGRITY_ERROR", "Revisão do banco ausente ou inválida.")


def get_db_revision(conn: sqlite3.Connection) -> int:
    """Return the stored revision for the current database snapshot."""
    revision = _read_db_revision(conn, required=True)
    assert revision is not None
    return revision


def _advance_db_revision(conn: sqlite3.Connection, *, required: bool) -> int | None:
    with transaction(conn, immediate=True):
        revision = _read_db_revision(conn, required=required)
        if revision is None:
            return None
        scopes = _revision_scopes.get()
        if any(scope.conn is conn and scope.advanced for scope in scopes):
            return revision
        if revision == _MAX_DB_REVISION:
            raise PfoError("INTEGRITY_ERROR", "A revisão do banco atingiu seu limite.")
        revision += 1
        conn.execute(
            "UPDATE system_config SET value = ?, updated_at = ? WHERE key = 'db_revision'",
            (str(revision), now_utc_iso()),
        )
        scopes[-1].advanced = True
    return revision


def bump_db_revision(conn: sqlite3.Connection) -> int:
    """Advance once per committed write transaction, including nested audited writes."""
    revision = _advance_db_revision(conn, required=True)
    assert revision is not None
    return revision


def bump_db_revision_if_present(conn: sqlite3.Connection) -> None:
    """Advance the write transaction's revision, except on legacy schemas before 012."""
    _advance_db_revision(conn, required=False)


@contextmanager
def transaction(
    conn: sqlite3.Connection,
    *,
    immediate: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Atomic transaction / nested savepoint context manager."""
    # A successful savepoint propagates its bump to its parent. A rollback
    # discards both the SQL update and the marker, allowing a later write to bump.
    ancestors = _revision_scopes.get()
    scope = _RevisionScope(conn)
    context = _revision_scopes.set((*ancestors, scope))
    try:
        if conn.in_transaction:
            sp_name = f"sp_{uuid4().hex[:12]}"
            conn.execute(f"SAVEPOINT {sp_name}")
        else:
            sp_name = None
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield conn
        except BaseException:
            if sp_name is not None:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            elif conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        else:
            if sp_name is not None:
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                if scope.advanced:
                    for parent in reversed(ancestors):
                        if parent.conn is conn:
                            parent.advanced = True
                            break
            elif conn.in_transaction:
                conn.execute("COMMIT")
    finally:
        _revision_scopes.reset(context)
