"""Verified .pfo archive verifier, restorer, and migration importer (FR-004, FR-005, TC-013, TC-017)."""

from __future__ import annotations

import io
import os
import shutil
import sqlite3
import tempfile
import zipfile
import zlib
from contextlib import ExitStack, closing, suppress
from pathlib import Path
from typing import Any, Literal

from pfo.core.clock import now_utc_iso
from pfo.core.confirmation import HUMAN_APPROVAL_FINGERPRINT_KEY, require_confirmation
from pfo.core.errors import PfoError
from pfo.core.logging import apply_secure_permissions
from pfo.mail_guard.blob_store import blob_store_root_lock, register_blob_store_owner
from pfo.portability.crypto import unpack_container
from pfo.portability.manifest import PfoManifest, sha256_bytes
from pfo.storage.db import bump_db_revision, get_db_revision, maintenance_lock, transaction
from pfo.storage.migrator import SCHEMA_VERSION, apply_migrations

MAX_PFO_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED_DB_BYTES = 200 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
SUPPORTED_IMPORT_SCHEMA_VERSIONS = frozenset({"1.0", "1.1", "2.0", "2.1", "3.0", "4.0", "5.0"})


def _extract_and_validate(
    input_path: Path,
    *,
    passphrase: str | None = None,
) -> tuple[PfoManifest, bytes, bool, str, bool]:
    src = input_path.expanduser().resolve()
    if not src.exists() or not src.is_file():
        raise PfoError(
            "NOT_FOUND",
            f"Arquivo .pfo não encontrado: '{src}'.",
            details={"input_path": str(src)},
        )

    with src.open("rb") as stream:
        raw = stream.read(MAX_PFO_ARCHIVE_BYTES + 1)
    if len(raw) > MAX_PFO_ARCHIVE_BYTES:
        raise PfoError("INTEGRITY_ERROR", "Arquivo .pfo excede o limite de 50 MB.")
    inner_zip_bytes, was_encrypted = unpack_container(raw, passphrase=passphrase)

    try:
        with zipfile.ZipFile(io.BytesIO(inner_zip_bytes), mode="r") as zf:
            names = zf.namelist()
            if names.count("manifest.json") != 1 or names.count("pfo.db") != 1:
                raise PfoError(
                    "INTEGRITY_ERROR",
                    "Arquivo .pfo deve conter exatamente um manifesto e um banco.",
                )
            manifest_info = zf.getinfo("manifest.json")
            db_info = zf.getinfo("pfo.db")
            if any(
                info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                for info in (manifest_info, db_info)
            ):
                raise PfoError("INTEGRITY_ERROR", "Método de compactação .pfo não suportado.")
            if manifest_info.file_size > MAX_MANIFEST_BYTES:
                raise PfoError("INTEGRITY_ERROR", "Manifesto .pfo excede o limite de 1 MiB.")
            if db_info.file_size > MAX_UNCOMPRESSED_DB_BYTES:
                raise PfoError("INTEGRITY_ERROR", "Banco descompactado excede o limite de 200 MB.")
            manifest = PfoManifest.model_validate_json(zf.read(manifest_info))
            db_bytes = zf.read(db_info)
    except (zipfile.BadZipFile, RuntimeError, ValueError, zlib.error) as exc:
        raise PfoError(
            "INTEGRITY_ERROR",
            "Conteúdo interno do arquivo .pfo inválido (ZIP ou manifesto).",
        ) from exc

    if manifest.schema_version not in SUPPORTED_IMPORT_SCHEMA_VERSIONS:
        raise PfoError(
            "INTEGRITY_ERROR",
            "Versão de esquema incompatível no pacote .pfo.",
            details={"supported_schema_versions": sorted(SUPPORTED_IMPORT_SCHEMA_VERSIONS)},
        )

    actual_sha = sha256_bytes(db_bytes)
    if actual_sha != manifest.db_sha256:
        raise PfoError(
            "INTEGRITY_ERROR",
            "Checksum SHA-256 do banco no .pfo não confere (arquivo adulterado ou corrompido).",
            details={"expected": manifest.db_sha256, "actual": actual_sha},
        )

    # Validate SQLite integrity in an isolated temp file before touching target DB
    with tempfile.TemporaryDirectory(prefix="pfo_verify_") as tmp_dir:
        tmp_db = Path(tmp_dir) / "verify.db"
        tmp_db.write_bytes(db_bytes)
        try:
            with closing(sqlite3.connect(str(tmp_db))) as check_conn:
                check_conn.execute("PRAGMA trusted_schema = OFF;")
                # PFO's supported schemas have no persistent triggers. Do not install
                # archive-supplied SQL that can rewrite local authority on later writes.
                if (
                    check_conn.execute(
                        "SELECT 1 FROM main.sqlite_schema WHERE type = ? LIMIT 1", ("trigger",)
                    ).fetchone()
                    is not None
                ):
                    raise PfoError(
                        "INTEGRITY_ERROR", "O pacote .pfo contém gatilhos não suportados."
                    )
                _check_integrity(check_conn)
                has_mail_references = _has_mail_references(check_conn)
        except sqlite3.DatabaseError as exc:
            raise PfoError("INTEGRITY_ERROR", "Banco SQLite corrompido no .pfo.") from exc

    return manifest, db_bytes, was_encrypted, sha256_bytes(raw), has_mail_references


def _has_mail_references(conn: sqlite3.Connection) -> bool:
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM main.sqlite_schema WHERE type='table' "
            "AND name IN ('mail_messages', 'mail_attachments')"
        )
    }
    return any(
        table in tables
        and conn.execute(f"SELECT 1 FROM main.{table} LIMIT 1").fetchone() is not None
        for table in ("mail_messages", "mail_attachments")
    )


def _check_integrity(conn: sqlite3.Connection) -> None:
    rows = conn.execute("PRAGMA integrity_check;").fetchall()
    if len(rows) != 1 or str(rows[0][0]).lower() != "ok":
        raise PfoError("INTEGRITY_ERROR", "Banco SQLite falhou na verificação de integridade.")


def _prepare_restore_db(path: Path, *, previous_revision: int | None) -> None:
    with closing(sqlite3.connect(str(path), isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema = OFF;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA secure_delete = ON;")
        with transaction(conn, immediate=True):
            apply_migrations(conn)
            # Retired database enrollment is never installed, even on bootstrap.
            conn.execute(
                "DELETE FROM system_config WHERE key = ?", (HUMAN_APPROVAL_FINGERPRINT_KEY,)
            )
            conn.execute(
                "DELETE FROM system_config WHERE key GLOB 'mail_guard:pending_blob_cleanup:*'"
            )
            now = now_utc_iso()
            snapshot_revision = get_db_revision(conn)
            if previous_revision is not None:
                if snapshot_revision < previous_revision:
                    conn.execute(
                        "UPDATE system_config SET value = ?, updated_at = ? WHERE key = ?",
                        (str(previous_revision), now, "db_revision"),
                    )
                bump_db_revision(conn)
            # A restored snapshot cannot reactivate approvals from another DB state.
            conn.execute("DELETE FROM confirmation_tokens")
            conn.execute(
                "UPDATE mail_accounts SET sync_cursor = NULL WHERE sync_cursor IS NOT NULL"
            )
            conn.execute("UPDATE mail_outbox SET confirm_token_hash = NULL")
            conn.execute("UPDATE mail_outbox SET state = 'aborted' WHERE state = 'draft'")
            conn.execute(
                "UPDATE mail_outbox SET state = 'outcome-unknown' WHERE state IN ('dispatching', 'accepted')"
            )
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise PfoError("INTEGRITY_ERROR", "Referências inválidas no banco do pacote .pfo.")
            _check_integrity(conn)
        conn.execute("VACUUM")
        mode = conn.execute("PRAGMA journal_mode = DELETE;").fetchone()
        if mode is None or str(mode[0]).lower() != "delete":
            raise PfoError("INTEGRITY_ERROR", "Não foi possível preparar uma cópia SQLite isolada.")


def _validate_restored_db(path: Path) -> None:
    with closing(sqlite3.connect(str(path), isolation_level=None)) as conn:
        conn.execute("PRAGMA trusted_schema = OFF;")
        _check_integrity(conn)
        mode = conn.execute("PRAGMA journal_mode = WAL;").fetchone()
        if mode is None or str(mode[0]).lower() != "wal":
            raise PfoError("INTEGRITY_ERROR", "Não foi possível reativar o modo WAL.")


def _backup_before_replace(target: Path, backup: Path) -> bool:
    if target.exists():
        with suppress(sqlite3.Error), closing(sqlite3.connect(str(target), timeout=1.0)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()

    # Never discard sidecars belonging to another process, even if the checkpoint was busy.
    if any(Path(f"{target}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        raise PfoError(
            "INTEGRITY_ERROR",
            "Feche outras conexões SQLite e verifique os arquivos auxiliares antes de restaurar.",
        )
    if not target.exists():
        return False

    with target.open("rb") as src:
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
        except OSError:
            backup.unlink(missing_ok=True)
            raise
    return True


def _restore_database(
    target: Path,
    db_bytes: bytes,
    *,
    previous_revision: int | None,
    has_mail_references: bool,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = target.with_name(f"{target.name}.bak")
    if backup.exists() or backup.is_symlink():
        raise PfoError(
            "INTEGRITY_ERROR",
            "Existe uma cópia .bak de recuperação. Verifique-a antes de restaurar novamente.",
            details={"backup_path": str(backup)},
        )

    # Prepare on the same filesystem for an atomic rename, without opening the live database.
    with tempfile.TemporaryDirectory(prefix=".pfo-restore-", dir=target.parent) as tmp_dir:
        tmp_target = Path(tmp_dir) / "restoring.db"
        tmp_target.write_bytes(db_bytes)
        apply_secure_permissions(tmp_target.parent, tmp_target)
        _prepare_restore_db(tmp_target, previous_revision=previous_revision)
        has_backup = _backup_before_replace(target, backup)

        swapped = False
        try:
            tmp_target.replace(target)
            swapped = True
            apply_secure_permissions(target.parent, target)
            _validate_restored_db(target)
            if has_mail_references:
                register_blob_store_owner(target.parent, target)
        except Exception as exc:
            if swapped:
                try:
                    for suffix in ("-wal", "-shm", "-journal"):
                        Path(f"{target}{suffix}").unlink(missing_ok=True)
                    if has_backup:
                        rollback = Path(tmp_dir) / "rollback.db"
                        shutil.copy2(backup, rollback)
                        rollback.replace(target)
                    else:
                        target.unlink()
                except OSError as rollback_exc:
                    raise PfoError(
                        "INTEGRITY_ERROR",
                        "Falha na recuperação automática. Preserve a cópia .bak, se presente.",
                        details={"backup_path": str(backup)},
                    ) from rollback_exc
            raise PfoError(
                "INTEGRITY_ERROR",
                "Falha ao substituir ou validar o banco restaurado.",
                details={"backup_retained": has_backup},
            ) from exc

        if has_backup:
            try:
                backup.unlink()
            except OSError as exc:
                raise PfoError(
                    "INTEGRITY_ERROR",
                    "Banco restaurado e validado, mas não foi possível remover a cópia .bak.",
                    details={"restored": True, "backup_path": str(backup)},
                ) from exc


def _confirm_restore(
    target: Path,
    *,
    operation: str,
    confirm_token: str | None,
    candidates: list[Path],
    chosen_path: Path,
    archive_sha256: str,
) -> int | None:
    # The caller already holds the maintenance lease. Do not open a shared lease here.
    with closing(
        sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, isolation_level=None)
    ) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema = OFF;")
        conn.execute("PRAGMA foreign_keys = ON;")
        if (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?",
                ("table", "confirmation_tokens"),
            ).fetchone()
            is None
        ):
            apply_migrations(conn)
        params = {
            "target_db_path": str(target),
            "candidate_paths": [str(path) for path in candidates],
            "source_file": str(chosen_path),
            "archive_sha256": archive_sha256,
        }
        require_confirmation(
            conn,
            token=confirm_token,
            operation=operation,
            target_id=str(target),
            params=params,
            impact=params,
        )
        # Legacy targets can predate numbered revisions. The caller keeps the
        # exclusive maintenance lease through the copy and the atomic swap.
        present = conn.execute("SELECT 1 FROM system_config WHERE key = ?", ("db_revision",))
        return get_db_revision(conn) if present.fetchone() is not None else None


def verify_pfo_archive(
    input_path: Path,
    *,
    passphrase: str | None = None,
) -> dict[str, Any]:
    """Verify .pfo archive integrity without modifying any local database."""
    manifest, db_bytes, was_encrypted, _, _ = _extract_and_validate(
        input_path, passphrase=passphrase
    )
    return {
        "valid": True,
        "file_path": str(input_path.expanduser().resolve()),
        "encrypted": was_encrypted,
        "schema_version": manifest.schema_version,
        "format_version": manifest.format_version,
        "created_at": manifest.created_at,
        "db_sha256": manifest.db_sha256,
        "db_size_bytes": len(db_bytes),
        "row_counts": manifest.row_counts,
    }


def restore_pfo_archive(
    *,
    target_db_path: Path,
    input_path: Path | None = None,
    candidate_paths: list[Path] | None = None,
    passphrase: str | None = None,
    confirm_token: str | None = None,
    operation: Literal["portability.restore", "portability.import"] = "portability.restore",
) -> tuple[dict[str, Any], list[str]]:
    """Verify and atomically restore a .pfo archive (supports fallback across candidate versions)."""
    candidates: list[Path] = []
    if input_path is not None:
        candidates.append(input_path)
    if candidate_paths:
        candidates.extend(candidate_paths)
    if not candidates:
        raise PfoError(
            "VALIDATION_ERROR",
            "Informe 'input_path' ou 'candidate_paths' para restauração/importação.",
        )

    warnings: list[str] = []
    failed_attempts: list[dict[str, str]] = []
    chosen_path: Path | None = None
    manifest: PfoManifest | None = None
    db_bytes: bytes | None = None
    was_encrypted = False
    has_mail_references = False

    candidates = [cand.expanduser().resolve() for cand in candidates]
    archive_sha256 = ""
    for cand in candidates:
        try:
            manifest, db_bytes, was_encrypted, archive_sha256, has_mail_references = (
                _extract_and_validate(cand, passphrase=passphrase)
            )
            chosen_path = cand
            break
        except PfoError as exc:
            failed_attempts.append({"file": str(cand), "code": exc.code, "reason": exc.message})
            if len(candidates) == 1:
                raise
            warnings.append(f"Snapshot rejeitado ({cand.name}): {exc.message}")

    if chosen_path is None or manifest is None or db_bytes is None:
        raise PfoError(
            "INTEGRITY_ERROR",
            "Nenhum snapshot .pfo íntegro encontrado nos candidatos informados.",
            details={"failed_attempts": failed_attempts},
        )

    target = target_db_path.expanduser().resolve()
    try:
        # A clean financial-only restore has no blob namespace to coordinate.
        # An existing root (including an unsafe reparse point) must go through
        # the common lock rather than bypassing its path checks.
        blobs_present = True
        try:
            (target.parent / "blobs").lstat()
        except FileNotFoundError:
            blobs_present = False
        with ExitStack() as leases:
            if has_mail_references or blobs_present:
                target.parent.mkdir(parents=True, exist_ok=True)
                leases.enter_context(blob_store_root_lock(target.parent))
            leases.enter_context(maintenance_lock(target, exclusive=True))
            previous_revision: int | None = None
            if target.exists():
                previous_revision = _confirm_restore(
                    target,
                    operation=operation,
                    confirm_token=confirm_token,
                    candidates=candidates,
                    chosen_path=chosen_path,
                    archive_sha256=archive_sha256,
                )
            elif confirm_token is not None:
                # A confirmed overwrite cannot silently become an unconfirmed bootstrap.
                raise PfoError(
                    "CONFIRMATION_REQUIRED", "O banco alvo não existe mais para confirmar."
                )
            _restore_database(
                target,
                db_bytes,
                previous_revision=previous_revision,
                has_mail_references=has_mail_references,
            )
    except (OSError, sqlite3.Error) as exc:
        raise PfoError(
            "INTEGRITY_ERROR", "Falha ao preparar ou concluir a restauração do banco local."
        ) from exc

    return (
        {
            "restored": True,
            "source_file": str(chosen_path),
            "target_db_path": str(target),
            "encrypted": was_encrypted,
            "schema_version": SCHEMA_VERSION,
            "source_schema_version": manifest.schema_version,
            "db_sha256": manifest.db_sha256,
            "row_counts": manifest.row_counts,
            "skipped_corrupted": failed_attempts,
        },
        warnings,
    )
