"""Atomic .pfo backup & migration exporter (FR-003, FR-005, BR-009, NFR-003)."""

from __future__ import annotations

import io
import os
import sqlite3
import stat
import tempfile
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from pfo.core.clock import now_utc_iso
from pfo.core.confirmation import require_confirmation
from pfo.core.contexts import get_config
from pfo.core.errors import PfoError
from pfo.portability.crypto import pack_container
from pfo.portability.manifest import PfoManifest, sha256_bytes
from pfo.storage.db import _try_lock_fd
from pfo.storage.migrator import SCHEMA_VERSION

KNOWN_TABLES = (
    "accounts",
    "audit_logs",
    "bills",
    "calendar_events",
    "card_installments",
    "card_invoices",
    "card_purchases",
    "confirmation_tokens",
    "contexts",
    "credit_cards",
    "email_analysis",
    "email_rules",
    "idempotency_keys",
    "investment_movements",
    "investments",
    "loan_installments",
    "loans",
    "mail_accounts",
    "mail_attachments",
    "mail_audit_events",
    "mail_beneficiaries",
    "mail_doc_conflicts",
    "mail_external_bank_refs",
    "mail_extracted_docs",
    "mail_messages",
    "mail_outbox",
    "mail_suppression_rules",
    "mail_trust_assessments",
    "market_cache",
    "staging_drafts",
    "system_config",
    "transactions",
)


def _collect_row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    existing = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = ?", ("table",))
    }
    return {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in KNOWN_TABLES
        if table in existing
    }


def _sanitize_mail_snapshot(conn: sqlite3.Connection) -> None:
    """Revoke authorizations and remove physical remnants in the backup copy only."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.execute("PRAGMA secure_delete = ON")
    if "confirmation_tokens" in tables:
        conn.execute("DELETE FROM confirmation_tokens")
    if "system_config" in tables:
        # Cleanup provenance belongs to this local database and its blob root.
        conn.execute("DELETE FROM system_config WHERE key GLOB 'mail_guard:pending_blob_cleanup:*'")
    if "mail_accounts" in tables:
        conn.execute("UPDATE mail_accounts SET sync_cursor = NULL WHERE sync_cursor IS NOT NULL")
    if "mail_outbox" in tables:
        conn.execute("UPDATE mail_outbox SET confirm_token_hash = NULL")
        conn.execute("UPDATE mail_outbox SET state = 'aborted' WHERE state = 'draft'")
        conn.execute(
            "UPDATE mail_outbox SET state = 'outcome-unknown' WHERE state IN ('dispatching', 'accepted')"
        )
    conn.commit()
    conn.execute("VACUUM")  # Remove free pages that could retain previous cursors.


def _snapshot_identity(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _retention_plan(
    backup_dir: Path,
    *,
    keep_last: int,
    output: Path | None = None,
    protected: frozenset[Path] = frozenset(),
) -> dict[Path, tuple[int, ...]]:
    if not backup_dir.exists():
        return {}
    existing: dict[Path, tuple[int, ...]] = {}
    for path in backup_dir.iterdir():
        if path != output and path not in protected and path.suffix.lower() == ".pfo":
            identity = _snapshot_identity(path)
            if identity is not None:
                existing[path] = identity
    old_to_keep = keep_last - int(output is not None and output.suffix.lower() == ".pfo")
    ranked = sorted(existing, key=lambda path: (-existing[path][3], path.name))
    return {path: existing[path] for path in ranked[old_to_keep:]}


def _prune_confirmed(plan: dict[Path, tuple[int, ...]], warnings: list[str]) -> list[str]:
    removed: list[str] = []
    for path, identity in plan.items():
        try:
            if _snapshot_identity(path) != identity:
                warnings.append(
                    f"Snapshot alterado ou ausente após confirmação, preservado: '{path.name}'."
                )
                continue
            path.unlink()
            removed.append(str(path))
        except OSError as exc:
            raise PfoError(
                "INTERNAL_ERROR",
                f"Falha ao remover snapshot antigo '{path.name}'.",
                details={"pruned_snapshots": removed},
            ) from exc
    return removed


def _reject_symlink_path(raw_path: Path) -> None:
    """Reject symlinks on the target path or any parent component BEFORE resolve()."""
    expanded = raw_path.expanduser()
    for part in (expanded, *expanded.parents):
        if part.is_symlink():
            raise PfoError(
                "SECURITY_ERROR",
                "Destino de backup/exportação não pode ser ou atravessar link simbólico.",
                details={"output_path": str(expanded)},
            )


@contextmanager
def _publish_lock(directory: Path, *, timeout_seconds: float = 5.0) -> Iterator[None]:
    """Serialize snapshot publication inside a directory across all PFO writers."""
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / ".pfo.publish.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    deadline = time.monotonic() + timeout_seconds
    try:
        while not _try_lock_fd(fd, exclusive=True):
            if time.monotonic() >= deadline:
                raise PfoError(
                    "INTEGRITY_ERROR",
                    "Publicação concorrente de snapshot em andamento; tente novamente.",
                )
            time.sleep(0.01)
        yield
    finally:
        os.close(fd)


def _protected_paths(conn: sqlite3.Connection) -> frozenset[Path]:
    files = (Path(row[2]).resolve() for row in conn.execute("PRAGMA database_list") if row[2])
    return frozenset(
        Path(f"{db}{suffix}")
        for db in files
        for suffix in ("", "-wal", "-shm", "-journal", ".bak", ".maintenance.lock")
    )


def export_pfo_archive(
    conn: sqlite3.Connection,
    *,
    output_path: Path,
    encrypt: bool = True,
    passphrase: str | None = None,
    unencrypted_consent: bool = False,
    confirm_token: str | None = None,
    operation: Literal["portability.backup", "portability.export"] = "portability.backup",
    keep_last: int | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Create atomic sqlite3.backup() snapshot, compress with manifest, optionally encrypt."""
    if not isinstance(encrypt, bool):
        raise PfoError("VALIDATION_ERROR", "Campo 'encrypt' deve ser booleano.")
    if encrypt and not isinstance(unencrypted_consent, bool):
        raise PfoError("VALIDATION_ERROR", "Campo 'unencrypted_consent' deve ser booleano.")
    if keep_last is not None and (type(keep_last) is not int or keep_last < 1):
        raise PfoError("VALIDATION_ERROR", "Campo 'keep_last' deve ser inteiro positivo.")
    warnings: list[str] = []
    if encrypt is False:
        if unencrypted_consent is not True:
            raise PfoError(
                "CONFIRMATION_REQUIRED",
                "Backup/exportação SEM criptografia exige ciência explícita ('unencrypted_consent': true).",
                details={"requires_field": "unencrypted_consent"},
            )
        warnings.append(
            "AVISO DE SEGURANCA (DEC-008): backup/exportacao gerado SEM criptografia. "
            "Qualquer pessoa com acesso ao arquivo podera ler seus dados financeiros."
        )

    _reject_symlink_path(output_path)
    out = output_path.expanduser().resolve()
    protected = _protected_paths(conn)
    if out in protected:
        raise PfoError(
            "SECURITY_ERROR", "O destino não pode sobrescrever o banco ou seus auxiliares."
        )
    if out.suffix.lower() != ".pfo":
        raise PfoError(
            "VALIDATION_ERROR",
            "O destino de backup/exportação deve usar extensão '.pfo'.",
            details={"output_path": str(out)},
        )
    if out.exists() and confirm_token is None:
        raise PfoError(
            "VALIDATION_ERROR",
            "Snapshot de destino já existe; use um nome versionado único para não sobrescrever backups anteriores (BR-009).",
            details={"output_path": str(out)},
        )
    plan = (
        _retention_plan(out.parent, keep_last=keep_last, output=out, protected=protected)
        if keep_last is not None
        else {}
    )
    if operation == "portability.export" or not encrypt or plan or confirm_token is not None:
        files_to_remove = [str(path) for path in plan]
        require_confirmation(
            conn,
            token=confirm_token,
            operation=operation,
            target_id=str(out),
            params={
                "output_path": str(out),
                "encrypt": encrypt,
                "unencrypted_consent": unencrypted_consent,
                "keep_last": keep_last,
                "prune_files": files_to_remove,
                "prune_file_identities": {str(path): identity for path, identity in plan.items()},
            },
            impact={
                "output_path": str(out),
                "encrypt": encrypt,
                "prune_files": files_to_remove,
            },
        )
    if out.exists():
        raise PfoError(
            "VALIDATION_ERROR",
            "Snapshot de destino já existe; use um nome versionado único para não sobrescrever backups anteriores (BR-009).",
            details={"output_path": str(out)},
        )

    with tempfile.TemporaryDirectory(prefix="pfo_export_") as tmp_dir:
        snap_path = Path(tmp_dir) / "pfo.db"
        dst_conn = sqlite3.connect(str(snap_path))
        try:
            conn.backup(dst_conn)
            # Switch snapshot cleanly to DELETE journal mode so single-file restore is self-contained
            dst_conn.execute("PRAGMA journal_mode = DELETE;")
            _sanitize_mail_snapshot(dst_conn)
            dst_conn.commit()
            row_counts = _collect_row_counts(dst_conn)
        finally:
            dst_conn.close()

        db_bytes = snap_path.read_bytes()

    db_hash = sha256_bytes(db_bytes)
    schema_ver = get_config(conn, "schema_version", SCHEMA_VERSION) or SCHEMA_VERSION
    manifest = PfoManifest(
        schema_version=schema_ver,
        created_at=now_utc_iso(),
        db_sha256=db_hash,
        db_size_bytes=len(db_bytes),
        encrypted=encrypt,
        unencrypted_consent=unencrypted_consent,
        row_counts=row_counts,
    )

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(
        zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        # Never walk the configured data directory: blobs are independent of .pfo portability.
        zf.writestr("manifest.json", manifest.model_dump_json(indent=2))
        zf.writestr("pfo.db", db_bytes)
    inner_bytes = zip_buf.getvalue()

    container = pack_container(inner_bytes, encrypt=encrypt, passphrase=passphrase)

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_out: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=out.parent, prefix=".pfo-export-", delete=False
        ) as stream:
            tmp_out = Path(stream.name)
            if os.name == "posix":
                tmp_out.chmod(0o600)
            stream.write(container)
            stream.flush()
            os.fsync(stream.fileno())
        with _publish_lock(out.parent):
            _reject_symlink_path(output_path)
            if out.exists():
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Snapshot de destino já existe; use um nome versionado único para não sobrescrever backups anteriores (BR-009).",
                    details={"output_path": str(out)},
                )
            try:
                os.link(tmp_out, out)
            except FileExistsError as exc:
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Snapshot de destino já existe; publicação concorrente rejeitada para preservar snapshot existente.",
                    details={"output_path": str(out)},
                ) from exc
    finally:
        if tmp_out is not None:
            tmp_out.unlink(missing_ok=True)

    archive_sha = sha256_bytes(container)
    data: dict[str, Any] = {
        "file_path": str(out),
        "size_bytes": len(container),
        "sha256": archive_sha,
        "db_sha256": db_hash,
        "schema_version": schema_ver,
        "encrypted": encrypt,
        "unencrypted_consent": unencrypted_consent,
        "row_counts": manifest.row_counts,
    }
    if keep_last is not None:
        data["pruned_snapshots"] = _prune_confirmed(plan, warnings)
    return data, warnings


def enforce_backup_retention(
    backup_dir: Path,
    *,
    keep_last: int = 5,
    conn: sqlite3.Connection | None = None,
    confirm_token: str | None = None,
) -> list[str]:
    """Apply standalone retention only to files covered by a persisted confirmation."""
    if type(keep_last) is not int or keep_last < 1:
        raise PfoError("VALIDATION_ERROR", "Campo 'keep_last' deve ser inteiro positivo.")
    base = backup_dir.expanduser().resolve()
    protected = _protected_paths(conn) if conn is not None else frozenset()
    plan = _retention_plan(base, keep_last=keep_last, protected=protected)
    if not plan and confirm_token is None:
        return []
    if conn is None:
        raise PfoError("CONFIRMATION_REQUIRED", "A retenção exige uma confirmação persistida.")
    files_to_remove = [str(path) for path in plan]
    require_confirmation(
        conn,
        token=confirm_token,
        operation="portability.retention",
        target_id=str(base),
        params={
            "keep_last": keep_last,
            "prune_files": files_to_remove,
            "prune_file_identities": {str(path): identity for path, identity in plan.items()},
        },
        impact={"prune_files": files_to_remove},
    )
    return _prune_confirmed(plan, [])
