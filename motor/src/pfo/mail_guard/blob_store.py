"""Profile-scoped content-addressed storage. Raw MIME never enters SQLite."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from errno import EACCES, EAGAIN, EDEADLK
from pathlib import Path
from typing import BinaryIO, TypedDict
from uuid import uuid4
from weakref import WeakValueDictionary

from pfo.core.audit import new_id
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.storage.db import transaction

CHUNK_BYTES = 64 * 1024
_BLOB = re.compile(r"blobs/(PF|PJ)/([0-9a-f]{2})/([0-9a-f]{2})/([0-9a-f]{64})\Z")
_PROFILES = frozenset({"PF", "PJ"})
_ROOT_LOCK = ".blob_store.lock"
_OWNER_FILE = ".blob_store_owners.json"
_MAX_OWNER_BYTES = 1024 * 1024
_AUDIT_DENY = frozenset(
    {
        "body",
        "rawbody",
        "rawmail",
        "rawmime",
        "mime",
        "rawcontent",
        "mailbody",
        "synccursor",
        "historyid",
        "deltalink",
        "credentials",
        "authorization",
        "password",
        "passphrase",
        "secret",
        "token",
        "accesstoken",
        "refreshtoken",
        "confirmtoken",
        "apikey",
    }
)


class BlobRecord(TypedDict):
    sha256: str
    size_bytes: int
    blob_rel_path: str
    deduplicated: bool


def _unsafe(*, boundary: bool = False) -> PfoError:
    return PfoError(
        "SECURITY_ERROR",
        "Caminho de blob não autorizado para o perfil.",
        details={"code": "DLP_PROFILE_BOUNDARY"} if boundary else None,
    )


def _profile(value: str) -> str:
    if not isinstance(value, str) or value not in _PROFILES:
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    return value


def _base(value: str | Path) -> Path:
    if not isinstance(value, str | Path) or not str(value).strip() or "\x00" in str(value):
        raise _unsafe()
    path = Path(value).expanduser()
    if ".." in path.parts or (path.anchor and not path.is_absolute()):
        raise _unsafe()
    if sys.platform == "win32" and (
        path.drive.startswith("\\\\")
        or any(
            ":" in part or part.endswith((" ", ".")) for part in path.parts if part != path.anchor
        )
    ):
        raise _unsafe()
    return path.absolute()


def _relative(value: str | Path, profile: str) -> tuple[str, str, str]:
    raw = value.as_posix() if isinstance(value, Path) else value
    if not isinstance(raw, str) or len(raw) != 79 or (match := _BLOB.fullmatch(raw)) is None:
        raise _unsafe()
    actual, first, second, digest = match.groups()
    if actual != profile:
        raise _unsafe(boundary=True)
    if digest[:4] != first + second:
        raise _unsafe()
    return first, second, digest


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _win_open = _kernel.CreateFileW
    _win_open.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _win_open.restype = wintypes.HANDLE
    _win_close = _kernel.CloseHandle
    _win_close.argtypes = [wintypes.HANDLE]
    _win_close.restype = wintypes.BOOL
    _win_info = _kernel.GetFileInformationByHandleEx
    _win_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _win_info.restype = wintypes.BOOL

    def _windows_handle(path: Path, *, directory: bool, create_lock: bool = False) -> int:
        # Do not follow the last component. With FILE_SHARE_DELETE omitted, a
        # checked directory remains in place while its children are opened.
        access = 0x80 if directory else 0x80000000  # FILE_READ_ATTRIBUTES / GENERIC_READ
        if create_lock:
            access |= 0x40000000  # GENERIC_WRITE
        flags = 0x00200000 | (
            0x02000000 if directory else 0
        )  # OPEN_REPARSE_POINT / BACKUP_SEMANTICS
        handle = _win_open(str(path), access, 0x03, None, 4 if create_lock else 3, flags, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        attributes = (wintypes.DWORD * 2)()
        if not _win_info(handle, 9, ctypes.byref(attributes), ctypes.sizeof(attributes)):
            code = ctypes.get_last_error()
            _win_close(handle)
            raise ctypes.WinError(code)
        if (
            attributes[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or bool(attributes[0] & stat.FILE_ATTRIBUTE_DIRECTORY) != directory
        ):
            _win_close(handle)
            raise _unsafe()
        return int(handle)

    def _windows_mkdir(path: Path) -> None:
        if sys.version_info >= (3, 13):
            path.mkdir(mode=0o700)
            return

        # Before Python 3.13, mkdir(0700) on Windows ignores the mode. Apply a
        # protected, inheritable ACL for the owner, administrators and SYSTEM.
        class SecurityAttributes(ctypes.Structure):
            _fields_ = [
                ("length", wintypes.DWORD),
                ("descriptor", wintypes.LPVOID),
                ("inherit_handle", wintypes.BOOL),
            ]

        convert = ctypes.WinDLL(
            "advapi32", use_last_error=True
        ).ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.LPVOID),
            wintypes.LPVOID,
        ]
        convert.restype = wintypes.BOOL
        descriptor = wintypes.LPVOID()
        if not convert(
            "D:P(A;OICI;FA;;;OW)(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)", 1, ctypes.byref(descriptor), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        create = _kernel.CreateDirectoryW
        create.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(SecurityAttributes)]
        create.restype = wintypes.BOOL
        release = _kernel.LocalFree
        release.argtypes = [wintypes.LPVOID]
        release.restype = wintypes.LPVOID
        attrs = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        try:
            if not create(str(path), ctypes.byref(attrs)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            release(descriptor)

else:
    import fcntl


@contextmanager
def _directory(
    base: Path, parts: tuple[str, ...], *, create: bool
) -> Iterator[tuple[Path, int | None]]:
    """Walk without symlinks from the filesystem anchor, creating only the managed suffix."""
    on_disk = base.joinpath(*parts)
    if sys.platform == "win32":
        with ExitStack() as stack:
            cursor = Path(base.anchor)
            for step, part in enumerate((*base.parts[1:], *parts), start=1):
                cursor /= part
                if create and step >= len(base.parts):
                    with suppress(FileExistsError):
                        _windows_mkdir(cursor)
                handle = _windows_handle(cursor, directory=True)
                stack.callback(_win_close, handle)
            yield on_disk, None
        return

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(base.anchor, flags)
    try:
        for step, part in enumerate((*base.parts[1:], *parts), start=1):
            managed = step >= len(base.parts)
            if create and managed:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(fd)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if managed and os.fstat(fd).st_mode & 0o077:
                raise _unsafe()
        yield on_disk, fd
    finally:
        os.close(fd)


@contextmanager
def _open_regular(directory: Path, directory_fd: int | None, name: str) -> Iterator[BinaryIO]:
    if sys.platform == "win32":
        handle = _windows_handle(directory / name, directory=False)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except OSError:
            _win_close(handle)
            raise
    else:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and info.st_mode & 0o077):
            raise _unsafe()
        yield stream


class _RootThreadLock:
    def __init__(self) -> None:
        self.lock = threading.RLock()


class _HeldRoots(threading.local):
    def __init__(self) -> None:
        self.paths: set[Path] = set()


_ROOT_LOCKS: WeakValueDictionary[Path, _RootThreadLock] = WeakValueDictionary()
_ROOT_LOCKS_GUARD = threading.Lock()
_HELD_ROOTS = _HeldRoots()


def _root_lock_fd(root: Path, fd: int | None) -> int:
    if sys.platform == "win32":
        handle = _windows_handle(root / _ROOT_LOCK, directory=False, create_lock=True)
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except OSError:
            _win_close(handle)
            raise
    return os.open(
        _ROOT_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd
    )


def _lock_root_fd(fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or (sys.platform != "win32" and info.st_mode & 0o077)
    ):
        raise _unsafe()
    if sys.platform == "win32":
        deadline = time.monotonic_ns() + 30_000_000_000
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in (EACCES, EAGAIN, EDEADLK):
                    raise
                if time.monotonic_ns() >= deadline:
                    raise PfoError("INTEGRITY_ERROR", "Armazenamento de blobs em uso.") from None
                time.sleep(1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX)


@contextmanager
def blob_store_root_lock(base_dir: str | Path) -> Iterator[None]:
    """Serialize blob publication and retention across SQLite owners of one root."""
    base = _base(base_dir)
    with _directory(base, ("blobs",), create=True) as (root, parent_fd):
        key = root.resolve(strict=True)
        with _ROOT_LOCKS_GUARD:
            lease = _ROOT_LOCKS.get(key)
            if lease is None:
                lease = _RootThreadLock()
                _ROOT_LOCKS[key] = lease
        with lease.lock:
            if key in _HELD_ROOTS.paths:
                yield
                return
            lock_fd = _root_lock_fd(root, parent_fd)
            try:
                _lock_root_fd(lock_fd)
                _HELD_ROOTS.paths.add(key)
                try:
                    yield
                finally:
                    _HELD_ROOTS.paths.remove(key)
            finally:
                os.close(lock_fd)


def blob_store_root_lock_held(base_dir: str | Path) -> bool:
    return (_base(base_dir) / "blobs").resolve() in _HELD_ROOTS.paths


def _read_root_owners(root: Path, fd: int | None) -> set[Path]:
    try:
        with _open_regular(root, fd, _OWNER_FILE) as stream:
            data = stream.read(_MAX_OWNER_BYTES + 1)
    except FileNotFoundError:
        return set()
    try:
        if len(data) > _MAX_OWNER_BYTES:
            raise ValueError()
        owners = json.loads(data)
        if not isinstance(owners, list):
            raise ValueError()
        paths: set[Path] = set()
        for owner in owners:
            if not isinstance(owner, str) or not Path(owner).is_absolute():
                raise ValueError()
            paths.add(_base(owner))
        return paths
    except (UnicodeError, ValueError, RecursionError, PfoError):
        raise PfoError("INTEGRITY_ERROR", "Registro de donos de blobs inválido.") from None


def read_blob_store_owners(base_dir: str | Path) -> set[Path]:
    base = _base(base_dir)
    with blob_store_root_lock(base), _directory(base, ("blobs",), create=False) as (root, fd):
        return _read_root_owners(root, fd)


def register_blob_store_owner(base_dir: str | Path, db_path: str | Path) -> None:
    """Persist the canonical database path with an atomic replacement under the root lease."""
    base, owner = _base(base_dir), _base(db_path).resolve(strict=True)
    with blob_store_root_lock(base), _directory(base, ("blobs",), create=False) as (root, fd):
        owners = _read_root_owners(root, fd)
        if owner in owners:
            return
        payload = json.dumps(sorted(str(path) for path in owners | {owner})).encode()
        if len(payload) > _MAX_OWNER_BYTES:
            raise PfoError("INTEGRITY_ERROR", "Registro de donos de blobs excedeu o limite.")
        temp = f".blob_store_owners-{uuid4().hex}.tmp"
        source, target = (
            (str(root / temp), str(root / _OWNER_FILE)) if fd is None else (temp, _OWNER_FILE)
        )
        mode = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        temp_fd = os.open(source, mode, 0o600, dir_fd=fd)
        try:
            with os.fdopen(temp_fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(source, target, src_dir_fd=fd, dst_dir_fd=fd)
            if fd is not None:
                os.fsync(fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(source, dir_fd=fd)


def _write_content(stream: BinaryIO, output: BinaryIO, limit: int | None) -> tuple[str, int]:
    digest = hashlib.sha256()
    count = 0
    while True:
        size = CHUNK_BYTES if limit is None else min(CHUNK_BYTES, limit - count + 1)
        block = stream.read(size)
        if not isinstance(block, bytes) or len(block) > size:
            raise PfoError("VALIDATION_ERROR", "Blob exige um stream binário com leitura limitada.")
        if not block:
            break
        count += len(block)
        if limit is not None and count > limit:
            raise PfoError("VALIDATION_ERROR", "Blob excedeu o limite de bytes.")
        digest.update(block)
        output.write(block)
    output.flush()
    os.fsync(output.fileno())
    return digest.hexdigest(), count


def _validate_duplicate(directory: Path, fd: int | None, name: str, count: int) -> None:
    with _open_regular(directory, fd, name) as existing:
        invalid = PfoError(
            "INTEGRITY_ERROR", "Blob existente não corresponde ao conteúdo endereçado."
        )
        if os.fstat(existing.fileno()).st_size != count:
            raise invalid
        digest, remaining = hashlib.sha256(), count
        while remaining:
            block = existing.read(min(CHUNK_BYTES, remaining))
            if not block:
                raise invalid
            digest.update(block)
            remaining -= len(block)
        if existing.read(1) or digest.hexdigest() != name:
            raise invalid


def write_blob_stream(
    base_dir: str | Path,
    *,
    profile_id: str,
    stream: BinaryIO,
    max_bytes: int | None = None,
    _before_publish: Callable[[], None] | None = None,
) -> BlobRecord:
    """Write bounded chunks, then publish by content hash without replacing an existing blob."""
    profile, base = _profile(profile_id), _base(base_dir)
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise PfoError("VALIDATION_ERROR", "max_bytes deve ser um inteiro não negativo.")
    parts = ("blobs", profile)
    temporary = f".incoming-{uuid4().hex}"
    try:
        with _directory(base, parts, create=True) as (root, root_fd):
            staging_name = str(root / temporary) if root_fd is None else temporary
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = os.open(staging_name, flags, 0o600, dir_fd=root_fd)
            try:
                with os.fdopen(fd, "wb") as output:
                    if sys.platform != "win32":
                        os.fchmod(fd, 0o600)
                    digest, count = _write_content(stream, output, max_bytes)
                if _before_publish is not None:
                    _before_publish()
                first, second = digest[:2], digest[2:4]
                with _directory(base, (*parts, first, second), create=True) as (shard, shard_fd):
                    try:
                        if shard_fd is None:
                            os.link(root / temporary, shard / digest)
                        else:
                            os.link(
                                temporary,
                                digest,
                                src_dir_fd=root_fd,
                                dst_dir_fd=shard_fd,
                                follow_symlinks=False,
                            )
                    except FileExistsError:
                        _validate_duplicate(shard, shard_fd, digest, count)
                        deduplicated = True
                    else:
                        if shard_fd is not None:
                            os.fsync(shard_fd)
                        deduplicated = False
            finally:
                os.unlink(staging_name, dir_fd=root_fd)
                if root_fd is not None:
                    os.fsync(root_fd)
    except OSError as exc:
        raise _unsafe() from exc
    return {
        "sha256": digest,
        "size_bytes": count,
        "blob_rel_path": "/".join((*parts, first, second, digest)),
        "deduplicated": deduplicated,
    }


def write_blob_bytes(
    base_dir: str | Path,
    *,
    profile_id: str,
    data: bytes,
    max_bytes: int | None = None,
) -> BlobRecord:
    """Convenience entry point for already-buffered content."""
    if not isinstance(data, bytes):
        raise PfoError("VALIDATION_ERROR", "Blob deve conter bytes.")
    return write_blob_stream(
        base_dir, profile_id=profile_id, stream=io.BytesIO(data), max_bytes=max_bytes
    )


@contextmanager
def open_blob_stream(
    base_dir: str | Path,
    *,
    profile_id: str,
    blob_rel_path: str | Path,
) -> Iterator[BinaryIO]:
    """Keep the checked file open; never follow a symlink or reparse point."""
    base, profile = _base(base_dir), _profile(profile_id)
    first, second, digest = _relative(blob_rel_path, profile)
    with ExitStack() as stack:
        try:
            directory, fd = stack.enter_context(
                _directory(base, ("blobs", profile, first, second), create=False)
            )
            stream = stack.enter_context(_open_regular(directory, fd, digest))
        except FileNotFoundError as exc:
            raise PfoError("NOT_FOUND", "Blob não encontrado no armazenamento local.") from exc
        except OSError as exc:
            raise _unsafe() from exc
        yield stream


def read_blob_path(base_dir: str | Path, *, profile_id: str, blob_rel_path: str | Path) -> Path:
    """Validate and return the local path. Prefer open_blob_stream for actual reads."""
    base, profile = _base(base_dir), _profile(profile_id)
    first, second, digest = _relative(blob_rel_path, profile)
    with open_blob_stream(base, profile_id=profile, blob_rel_path=blob_rel_path):
        return base.joinpath("blobs", profile, first, second, digest)


def _blob_entries(
    base: Path, parts: tuple[str, ...], name_pattern: re.Pattern[str], *, directories: bool
) -> Iterator[str]:
    try:
        with (
            _directory(base, parts, create=False) as (path, fd),
            os.scandir(path if fd is None else fd) as entries,
        ):
            for entry in entries:
                if name_pattern.fullmatch(entry.name) is None:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                if (stat.S_ISDIR if directories else stat.S_ISREG)(info.st_mode):
                    yield entry.name
    except FileNotFoundError:
        return


def list_profile_blob_rel_paths(base_dir: str | Path, *, profile_id: str) -> Iterator[str]:
    """Yield only sealed, canonical blobs from the chosen profile without following links."""
    base, profile = _base(base_dir), _profile(profile_id)
    parts = ("blobs", profile)
    shard = re.compile(r"[0-9a-f]{2}")
    digest_name = re.compile(r"[0-9a-f]{64}")
    for first in _blob_entries(base, parts, shard, directories=True):
        for second in _blob_entries(base, (*parts, first), shard, directories=True):
            leaf = (*parts, first, second)
            for digest in tuple(_blob_entries(base, leaf, digest_name, directories=False)):
                if digest.startswith(first + second):
                    yield "/".join((*leaf, digest))


def _remove_unreferenced_blob(
    base_dir: str | Path,
    *,
    profile_id: str,
    blob_rel_path: str,
) -> bool:
    """Remove a regular local blob using the same no-symlink directory walk as reads."""
    base, profile = _base(base_dir), _profile(profile_id)
    first, second, digest = _relative(blob_rel_path, profile)
    try:
        with _directory(base, ("blobs", profile, first, second), create=False) as (directory, fd):
            name = str(directory / digest) if fd is None else digest
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise _unsafe()
            # Unlink never follows the leaf. The directory walk prevents ancestor substitution.
            os.unlink(name, dir_fd=fd)
            if fd is not None:
                os.fsync(fd)
    except FileNotFoundError:
        return False
    return True


def _audit_data(value: object, depth: int = 0) -> object:
    if depth > 12:
        raise PfoError("VALIDATION_ERROR", "Detalhes de auditoria excessivamente aninhados.")
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for key, child in value.items():
            if not isinstance(key, str) or not 1 <= len(key) <= 128:
                raise PfoError("VALIDATION_ERROR", "Chave de auditoria inválida.")
            if re.sub(r"[^a-z0-9]", "", key.casefold()) in _AUDIT_DENY:
                raise PfoError("SECURITY_ERROR", "A auditoria não aceita corpo bruto ou segredos.")
            result[key] = _audit_data(child, depth + 1)
        return result
    if isinstance(value, list | tuple):
        return [_audit_data(item, depth + 1) for item in value]
    if value is None or type(value) in (str, bool, int):
        return value
    raise PfoError("VALIDATION_ERROR", "Detalhes de auditoria exigem valores JSON exatos.")


def record_mail_audit(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    entity_type: str,
    entity_id: str,
    action: str,
    actor: str,
    details: Mapping[str, object],
) -> str:
    """Append one event inside the caller's transaction, without rewriting history."""
    profile = _profile(profile_id)
    if not isinstance(actor, str) or actor not in ("system", "human", "agent"):
        raise PfoError("VALIDATION_ERROR", "Ator de auditoria inválido.")
    if not all(
        isinstance(text, str) and 1 <= len(text.strip()) <= 200 and text.isprintable()
        for text in (entity_type, entity_id, action)
    ) or not isinstance(details, Mapping):
        raise PfoError("VALIDATION_ERROR", "Metadados de auditoria inválidos.")
    encoded = json.dumps(_audit_data(details), ensure_ascii=True, sort_keys=True, allow_nan=False)
    if len(encoded) > 32_768:
        raise PfoError("VALIDATION_ERROR", "Detalhes de auditoria excedem o limite.")
    with transaction(conn, immediate=True):
        require_active_context(conn, profile)
        audit_id = new_id("maud")
        conn.execute(
            "INSERT INTO mail_audit_events (audit_id, profile_id, entity_type, entity_id, action, actor, details_json, occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (audit_id, profile, entity_type, entity_id, action, actor, encoded, now_utc_iso()),
        )
    return audit_id
