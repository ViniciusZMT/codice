"""Persisted two-step confirmation tokens (ADR-003, AUD-010)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import struct
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

from pfo.core.clock import format_utc_iso, now_utc, now_utc_iso, parse_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.storage.db import get_db_revision, transaction

DEFAULT_TOKEN_TTL_SECONDS = 300  # 5 minutes
HUMAN_APPROVAL_SECRET_ENV = "PFO_HUMAN_APPROVAL_SECRET"
HUMAN_APPROVER_ANCHOR_FILE_ENV = "PFO_HUMAN_APPROVER_ANCHOR_FILE"
# Only used to remove obsolete enrollments from old portability snapshots.
HUMAN_APPROVAL_FINGERPRINT_KEY = "human_approval_secret_fingerprint"
_PROOF_HEX = re.compile(r"[0-9a-fA-F]{64}")


def get_system_human_approver_anchor_path() -> Path:
    """Fixed OS policy. The CLI caller cannot choose the authority."""
    if sys.platform == "win32":
        return Path("C:/ProgramData/pfo/human_approver.sha256")
    return Path("/etc/pfo/human_approver.sha256")


def compute_params_hash(params: dict[str, Any]) -> str:
    """Compute deterministic SHA-256 hash of operation parameters."""
    canonical = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def human_approval_secret_fingerprint(secret: str) -> str:
    """Fingerprint for enrollment by the trusted host, never by a CLI caller."""
    return hashlib.sha256(b"pfo-human-approval-key-v1\0" + secret.encode("utf-8")).hexdigest()


def compute_human_approval_proof(
    secret: str,
    *,
    token: str,
    context_id: str,
    db_revision: int,
    target_id: str,
    params_hash: str,
) -> str:
    """Sign the exact staging approval challenge from the out-of-band human channel."""
    message = json.dumps(
        ["pfo-staging-approve-v1", token, context_id, db_revision, target_id, params_hash],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _check_windows_anchor_entry(info: os.stat_result) -> None:
    reparse = (getattr(info, "st_file_attributes", 0) or 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if stat.S_ISLNK(info.st_mode) or reparse:
        raise ValueError("Invalid approval anchor entry")


def _require_posix_anchor_custody(info: os.stat_result, *, system_policy: bool) -> None:
    if info.st_mode & 0o022 or (system_policy and info.st_uid != 0):
        raise ValueError("Invalid approval anchor custody")


def _require_windows_anchor_custody(resource: Path | int) -> None:
    """Require a system-owned Windows file or folder with no untrusted write grants."""
    if sys.platform != "win32":
        raise ValueError("Windows custody is unavailable")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    win = ctypes.windll.advapi32
    owner = ctypes.c_void_p()
    acl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    if isinstance(resource, Path):
        status = win.GetNamedSecurityInfoW(
            ctypes.c_wchar_p(str(resource)),
            1,
            0x05,
            ctypes.byref(owner),
            None,
            ctypes.byref(acl),
            None,
            ctypes.byref(descriptor),
        )
    else:
        status = win.GetSecurityInfo(
            ctypes.c_void_p(msvcrt.get_osfhandle(resource)),
            1,
            0x05,
            ctypes.byref(owner),
            None,
            ctypes.byref(acl),
            None,
            ctypes.byref(descriptor),
        )
    try:
        # WinLocalSystemSid / WinBuiltinAdministratorsSid.
        def trusted(sid: ctypes.c_void_p) -> bool:
            return bool(sid and (win.IsWellKnownSid(sid, 22) or win.IsWellKnownSid(sid, 26)))

        sizes = (wintypes.DWORD * 3)()  # ACL_SIZE_INFORMATION
        if (
            status != 0
            or not trusted(owner)
            or not acl
            or not win.GetAclInformation(acl, ctypes.byref(sizes), ctypes.sizeof(sizes), 2)
        ):
            raise ValueError("Invalid approval anchor custody")
        # Write/append data, change attributes/ownership/DACL, delete entry/child,
        # and generic write/all. Only the trusted principals can have those grants.
        write_mask = 0x500D0156
        for index in range(sizes[0]):
            ace = ctypes.c_void_p()
            if not win.GetAce(acl, index, ctypes.byref(ace)) or not ace.value:
                raise ValueError("Invalid approval anchor custody")
            kind, flags, size, mask = struct.unpack("<BBHI", ctypes.string_at(ace, 8))
            if kind == 1 or flags & 0x08:  # deny/inherit-only cannot add effective access
                continue
            if kind != 0 or size < 16:
                raise ValueError("Invalid approval anchor custody")
            if mask & write_mask and not trusted(ctypes.c_void_p(ace.value + 8)):
                raise ValueError("Invalid approval anchor custody")
    finally:
        if descriptor:
            ctypes.windll.kernel32.LocalFree(descriptor)


def _open_approval_anchor(path: Path, *, system_policy: bool) -> int:
    if sys.platform == "win32":
        if path.drive.startswith("\\\\") or ":" in path.name:
            raise ValueError("Invalid approval anchor path")
        for parent in reversed(path.parents):
            _check_windows_anchor_entry(parent.lstat())
        before = path.lstat()
        _check_windows_anchor_entry(before)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Invalid approval anchor entry")
        if system_policy:
            _require_windows_anchor_custody(path.parent)
        fd = os.open(path, os.O_RDONLY | os.O_BINARY)
        try:
            # Do not read a different file if the path changed between lstat and open.
            if not os.path.samestat(before, os.fstat(fd)):
                raise ValueError("Invalid approval anchor entry")
            if system_policy:
                _require_windows_anchor_custody(fd)
        except BaseException:
            os.close(fd)
            raise
        return fd

    # Open relative to each already-checked directory descriptor. O_NOFOLLOW
    # prevents both leaf and parent symlinks, including concurrent replacement.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, directory_flags)
    try:
        for part in path.parts[1:-1]:
            if system_policy:
                _require_posix_anchor_custody(os.fstat(directory), system_policy=True)
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        _require_posix_anchor_custody(os.fstat(directory), system_policy=system_policy)
        return os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)


def _read_human_approver_anchor(anchor_path: Path, *, system_policy: bool = True) -> str | None:
    try:
        if not anchor_path.is_absolute() or not anchor_path.name or ".." in anchor_path.parts:
            return None
        fd = _open_approval_anchor(anchor_path, system_policy=system_policy)
        with os.fdopen(fd, "rb") as anchor:
            info = os.fstat(anchor.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            if sys.platform != "win32":
                _require_posix_anchor_custody(info, system_policy=system_policy)
            fingerprint = anchor.read(65).decode("ascii")
        return fingerprint if _PROOF_HEX.fullmatch(fingerprint) is not None else None
    except (OSError, ValueError, struct.error):
        return None


def require_human_approval_proof(
    conn: sqlite3.Connection,
    *,
    proof: str | None,
    token: str,
    context_id: str,
    db_revision: int,
    target_id: str,
    params_hash: str,
    trust_anchor_path: Path | None = None,
) -> None:
    """Verify against the host file and current scope, never the operational database."""
    del conn  # Retained for callers, not a source of trust.
    error = PfoError(
        "SECURITY_ERROR",
        "Aprovação de rascunho MCP exige prova assinada por um canal humano externo.",
    )
    if not isinstance(proof, str) or _PROOF_HEX.fullmatch(proof) is None:
        raise error
    secret = os.environ.get(HUMAN_APPROVAL_SECRET_ENV, "")
    if len(secret) < 32:
        raise error
    fingerprint = _read_human_approver_anchor(
        get_system_human_approver_anchor_path() if trust_anchor_path is None else trust_anchor_path,
        system_policy=trust_anchor_path is None,
    )
    try:
        matches = fingerprint is not None and hmac.compare_digest(
            fingerprint.lower(), human_approval_secret_fingerprint(secret)
        )
    except UnicodeError:
        raise error from None
    if not matches:
        raise error
    expected = compute_human_approval_proof(
        secret,
        token=token,
        context_id=context_id,
        db_revision=db_revision,
        target_id=target_id,
        params_hash=params_hash,
    )
    if not hmac.compare_digest(proof.lower(), expected):
        raise error


def _require_human_channel(channel: str) -> None:
    if channel != "CLI":
        raise PfoError(
            "SECURITY_ERROR",
            "O canal MCP não pode confirmar. Validação de contexto, canal ou revisão exige a CLI humana.",
        )


def _check_revision_arg(db_revision: int | None) -> None:
    if db_revision is not None and (type(db_revision) is not int or db_revision < 1):
        raise PfoError("VALIDATION_ERROR", "Revisão de confirmação inválida.")


def issue_confirmation_token(
    conn: sqlite3.Connection,
    *,
    operation: str,
    target_id: str,
    params: dict[str, Any],
    ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS,
    context_id: str | None = None,
    db_revision: int | None = None,
    channel: str = "CLI",
) -> dict[str, Any]:
    """Create and persist a single-use confirmation token with TTL (default 5 min)."""
    _require_human_channel(channel)
    _check_revision_arg(db_revision)
    now = now_utc()
    expires = now + timedelta(seconds=ttl_seconds)
    token = f"cnf_{secrets.token_urlsafe(18)}"
    params_hash = compute_params_hash(params)
    created_iso = format_utc_iso(now)
    expires_iso = format_utc_iso(expires)

    with transaction(conn, immediate=True):
        if context_id is not None:
            context_id = require_active_context(conn, context_id)
        if context_id is not None or db_revision is not None:
            current_revision = get_db_revision(conn)
            if db_revision is not None and db_revision != current_revision:
                raise PfoError("CONFIRMATION_REQUIRED", "A revisão do banco não é mais atual.")
            db_revision = current_revision

        if context_id is None and db_revision is None and channel == "CLI":
            # Restore can request confirmation on a legacy target without upgrading it first.
            conn.execute(
                """
                INSERT INTO confirmation_tokens
                    (token, operation, target_id, params_hash, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (token, operation, target_id, params_hash, expires_iso, created_iso),
            )
        else:
            conn.execute(
                """
                INSERT INTO confirmation_tokens
                    (token, operation, target_id, params_hash, expires_at, created_at,
                     context_id, db_revision, channel)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token,
                    operation,
                    target_id,
                    params_hash,
                    expires_iso,
                    created_iso,
                    context_id,
                    db_revision,
                    channel,
                ),
            )

    return {
        "token": token,
        "operation": operation,
        "target_id": target_id,
        "params_hash": params_hash,
        "expires_at": expires_iso,
        "context_id": context_id,
        "db_revision": db_revision,
    }


def require_confirmation(
    conn: sqlite3.Connection,
    *,
    token: str | None,
    operation: str,
    target_id: str,
    params: dict[str, Any],
    impact: dict[str, Any] | None = None,
    ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS,
    context_id: str | None = None,
    db_revision: int | None = None,
    channel: str = "CLI",
) -> None:
    """Validate and atomically consume a persisted confirmation token, or issue one and raise."""
    _require_human_channel(channel)
    _check_revision_arg(db_revision)
    if not token:
        issued = issue_confirmation_token(
            conn,
            operation=operation,
            target_id=target_id,
            params=params,
            ttl_seconds=ttl_seconds,
            context_id=context_id,
            db_revision=db_revision,
            channel=channel,
        )
        raise PfoError(
            "CONFIRMATION_REQUIRED",
            f"Operação '{operation}' exige confirmação explícita via --confirm-token.",
            details={
                "confirm_token": issued["token"],
                "expires_at": issued["expires_at"],
                "operation": operation,
                "target_id": target_id,
                "impact": impact or {},
                **(
                    {
                        "context_id": issued["context_id"],
                        "db_revision": issued["db_revision"],
                        "params_hash": issued["params_hash"],
                    }
                    if issued["db_revision"] is not None
                    else {}
                ),
            },
        )

    expected_hash = compute_params_hash(params)
    if isinstance(context_id, str):
        context_id = context_id.strip().upper()
    now = now_utc()
    with transaction(conn, immediate=True):
        row = conn.execute(
            """
            SELECT *
            FROM confirmation_tokens
            WHERE token = ?
            """,
            (token,),
        ).fetchone()
        if row is None:
            raise PfoError(
                "CONFIRMATION_REQUIRED",
                "Token de confirmação inexistente.",
                details={"operation": operation, "target_id": target_id},
            )
        if row["used_at"] is not None:
            raise PfoError(
                "CONFIRMATION_REQUIRED",
                "Token de confirmação já foi utilizado ou invalidado.",
                details={"operation": operation, "target_id": target_id},
            )
        if (
            str(row["operation"]) != operation
            or str(row["target_id"]) != target_id
            or str(row["params_hash"]) != expected_hash
        ):
            raise PfoError(
                "CONFIRMATION_REQUIRED",
                "Token de confirmação não corresponde à operação, alvo ou parâmetros informados.",
                details={"operation": operation, "target_id": target_id},
            )
        metadata = dict(row)
        stored_context = metadata.get("context_id")
        stored_revision = metadata.get("db_revision")
        stored_channel = metadata.get("channel", "CLI")
        if (
            stored_context != context_id
            or stored_channel != channel
            or (db_revision is not None and stored_revision != db_revision)
            or (stored_revision is not None and stored_revision != get_db_revision(conn))
        ):
            raise PfoError(
                "CONFIRMATION_REQUIRED",
                "Token de confirmação não corresponde ao contexto, canal ou revisão atual.",
            )
        if context_id is not None:
            require_active_context(conn, context_id)
        if parse_utc_iso(str(row["expires_at"])) <= now:
            raise PfoError(
                "CONFIRMATION_REQUIRED",
                "Token de confirmação expirado (TTL 5 minutos). Solicite um novo token.",
                details={"operation": operation, "target_id": target_id},
            )
        cursor = conn.execute(
            """
            UPDATE confirmation_tokens
            SET used_at = ?
            WHERE token = ? AND used_at IS NULL
            """,
            (now_utc_iso(), token),
        )
        if cursor.rowcount != 1:
            raise PfoError(
                "CONFIRMATION_REQUIRED",
                "Falha ao consumir token de confirmação (possível reuso concorrente).",
                details={"operation": operation, "target_id": target_id},
            )
