"""Provider-independent on-demand synchronization and cursor commit."""

from __future__ import annotations

import contextlib
import io
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import record_mail_audit
from pfo.mail_guard.connectors.base import (
    MAX_BATCH_BYTES,
    MAX_MESSAGE_BYTES,
    AccountScopedFetch,
    FetchedMessage,
    MailConnector,
    SyncBatch,
    require_batch_limit,
    require_provider,
    valid_cursor,
)
from pfo.mail_guard.ingestion import _blob_ingestion_transaction, ingest_raw_mime_stream


class SyncResult(TypedDict):
    fetched: int
    ingested: int
    deduplicated_level_1: int
    deduplicated_level_2: int
    cursor_reset: bool
    has_more: bool
    cursor_advanced: bool
    supports_sent_check: bool


@dataclass(frozen=True, slots=True)
class _Account:
    provider: str
    email_address: str
    cursor: str | None


def _account(conn: sqlite3.Connection, profile_id: str, account_id: str) -> _Account:
    require_active_context(conn, profile_id)
    row = conn.execute(
        "SELECT provider, email_address, sync_cursor FROM mail_accounts WHERE profile_id=? AND account_id=?",
        (profile_id, account_id),
    ).fetchone()
    if row is None:
        raise PfoError(
            "SECURITY_ERROR",
            "Conta de e-mail indisponível no perfil autorizado.",
            details={"code": "DLP_PROFILE_BOUNDARY"},
        )
    provider, email_address, cursor = row
    if not valid_cursor(cursor):
        raise PfoError("INTEGRITY_ERROR", "Checkpoint de sincronização local inválido.")
    return _Account(str(provider), str(email_address), cursor)


def _validate_batch(batch: SyncBatch, account: _Account, limit: int) -> None:
    if (
        not isinstance(batch, SyncBatch)
        or not isinstance(batch.messages, tuple)
        or len(batch.messages) > limit
        or type(batch.has_more) is not bool
        or type(batch.cursor_reset) is not bool
        or not valid_cursor(batch.next_cursor)
        or (batch.has_more and (batch.next_cursor is None or batch.next_cursor == account.cursor))
    ):
        raise PfoError("INTEGRITY_ERROR", "O provedor retornou um lote incremental inválido.")
    size = 0
    for message in batch.messages:
        if (
            not isinstance(message, FetchedMessage)
            or not isinstance(message.provider_msg_id, str)
            or not isinstance(message.raw_mime, bytes)
            or not 1 <= len(message.raw_mime) <= MAX_MESSAGE_BYTES
        ):
            raise PfoError("INTEGRITY_ERROR", "O provedor retornou uma mensagem inválida.")
        size += len(message.raw_mime)
        if size > MAX_BATCH_BYTES:
            raise PfoError("INTEGRITY_ERROR", "O lote excede o limite de bytes da sincronização.")


def sync_mail_account(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    account_id: str,
    connector: MailConnector,
    max_messages: int = 100,
) -> SyncResult:
    """Fetch outside the writer lock; commit SQLite rows, audit and checkpoint together."""
    if profile_id not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    limit = require_batch_limit(max_messages)
    provider = require_provider(connector.provider)
    supports = connector.supports_sent_check
    if type(supports) is not bool:
        raise PfoError("VALIDATION_ERROR", "Capacidade de checagem de Enviados inválida.")
    account = _account(conn, profile_id, account_id)
    if provider != account.provider:
        raise PfoError("SECURITY_ERROR", "O conector não corresponde ao provedor da conta.")

    stage = "FETCH"
    fetched = 0
    try:
        batch = (
            connector.fetch_for_account(
                email_address=account.email_address, cursor=account.cursor, max_results=limit
            )
            if isinstance(connector, AccountScopedFetch)
            else connector.fetch_incremental(account.cursor, max_results=limit)
        )
        _validate_batch(batch, account, limit)
        fetched = len(batch.messages)
        stage = "PERSIST"
        with _blob_ingestion_transaction(conn, base_dir):
            if _account(conn, profile_id, account_id) != account:
                raise PfoError(
                    "INTEGRITY_ERROR",
                    "A conta avançou em outra sincronização; execute novamente.",
                    details={"retryable": True},
                )
            result: SyncResult = {
                "fetched": fetched,
                "ingested": 0,
                "deduplicated_level_1": 0,
                "deduplicated_level_2": 0,
                "cursor_reset": batch.cursor_reset,
                "has_more": batch.has_more,
                "cursor_advanced": batch.next_cursor != account.cursor,
                "supports_sent_check": supports,
            }
            for message in batch.messages:
                with io.BytesIO(message.raw_mime) as stream:
                    imported = ingest_raw_mime_stream(
                        conn,
                        base_dir,
                        profile_id=profile_id,
                        account_id=account_id,
                        stream=stream,
                        provider_msg_id=message.provider_msg_id,
                        max_message_bytes=MAX_MESSAGE_BYTES,
                    )
                level = imported["deduplicated_level"]
                if level == 1:
                    result["deduplicated_level_1"] += 1
                elif level == 2:
                    result["deduplicated_level_2"] += 1
                else:
                    result["ingested"] += 1
            conn.execute(
                "UPDATE mail_accounts SET sync_cursor=?, supports_sent_check=? WHERE profile_id=? AND account_id=?",
                (batch.next_cursor, supports, profile_id, account_id),
            )
            record_mail_audit(
                conn,
                profile_id=profile_id,
                entity_type="mail_account",
                entity_id=account_id,
                action="SYNC_COMPLETED",
                actor="system",
                details=dict(result),
            )
            return result
    except Exception as exc:
        retryable = isinstance(exc, PfoError) and exc.details.get("retryable") is True
        with contextlib.suppress(sqlite3.Error, PfoError):
            record_mail_audit(
                conn,
                profile_id=profile_id,
                entity_type="mail_account",
                entity_id=account_id,
                action="SYNC_FAILED",
                actor="system",
                details={"stage": stage, "fetched": fetched, "retryable": retryable},
            )
        code = (
            exc.code
            if isinstance(exc, PfoError)
            and exc.code
            in {
                "SECURITY_ERROR",
                "NOT_FOUND",
                "INTEGRITY_ERROR",
                "VALIDATION_ERROR",
                "CONTEXT_INACTIVE",
            }
            else "INTEGRITY_ERROR"
        )
        details: dict[str, object] = {"stage": stage, "retryable": retryable}
        if (
            code == "SECURITY_ERROR"
            and isinstance(exc, PfoError)
            and exc.details.get("code") == "DLP_PROFILE_BOUNDARY"
        ):
            details["code"] = "DLP_PROFILE_BOUNDARY"
        raise PfoError(
            code,
            "A sincronização não concluiu. Este lote não avançou o checkpoint.",
            details=details,
        ) from None
