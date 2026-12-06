"""Durable, at-most-once automatic dispatch of approved local drafts.

Provider I/O always runs outside SQLite transactions. The caller supplies a
trusted connector bound to the selected account, never to an email-supplied
endpoint. An uncertain provider outcome can only be queried, not retried.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.policy import SMTP, default
from email.utils import format_datetime
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Literal, TypedDict, cast

from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import CHUNK_BYTES, _base, open_blob_stream, record_mail_audit
from pfo.mail_guard.connectors.base import (
    MAX_MESSAGE_BYTES,
    AccountScopedDelivery,
    MailConnector,
    SendResult,
    SentCheckResult,
    require_provider,
)
from pfo.mail_guard.outbound_guard import (
    _MAX_ATTACHMENT_BYTES,
    _MAX_ATTACHMENTS,
    _MAX_BODY_BYTES,
    _MAX_TOTAL_BYTES,
    AttachmentInput,
    DlpStatus,
    _account_id,
    _address,
    _attachment_path,
    _AttachmentDigest,
    _canonical,
    _local_stream,
    _Message,
    _message,
    _private_markers,
    _profile,
    _scan_file,
    _scan_ownership,
    _unsafe_path,
    verify_bound_confirm_token,
)
from pfo.storage.db import maintenance_lock, transaction

OutboxState = Literal[
    "draft",
    "manual_only",
    "dispatching",
    "accepted",
    "confirmed-in-sent",
    "outcome-unknown",
    "aborted",
]
_DLP_STATUSES = frozenset(("PASS", "BLOCKED_PROFILE_BOUNDARY", "BLOCKED_SENSITIVE"))
_STATES = frozenset(
    (
        "draft",
        "manual_only",
        "dispatching",
        "accepted",
        "confirmed-in-sent",
        "outcome-unknown",
        "aborted",
    )
)
_PROVIDER_ID = re.compile(r"[A-Za-z0-9_.+/=:-]{1,256}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_RECONCILABLE = ("dispatching", "accepted", "outcome-unknown")
_IDENTITY_ERRORS = frozenset({"CONNECTOR_ACCOUNT_MISMATCH", "CONNECTOR_ACCOUNT_UNVERIFIED"})
_IN_MEMORY_DISPATCH = Lock()


class OutboxEntry(TypedDict):
    outbox_id: str
    profile_id: str
    account_id: str
    state: OutboxState
    dlp_status: DlpStatus
    provider_send_id: str | None
    canonical_hash: str
    rfc_message_id: str
    created_at: str
    updated_at: str


class OutboxResult(OutboxEntry):
    reconcile_required: bool
    human_decision_required: bool


@dataclass(frozen=True, slots=True)
class _Stored:
    public: OutboxEntry
    token_hash: str | None = field(repr=False)
    provider: str
    sender: str
    supports_sent_check: bool


@dataclass(frozen=True, slots=True)
class _Captured:
    metadata: _AttachmentDigest
    content: bytes = field(repr=False)


def _error(code: str, reason: str, message: str) -> PfoError:
    return PfoError(code, message, details={"code": reason})


def _hash_mismatch() -> PfoError:
    return _error(
        "SECURITY_ERROR", "TOKEN_HASH_MISMATCH", "O conteúdo difere do rascunho confirmado."
    )


def _actor(actor: str) -> None:
    if actor != "human":
        raise _error("SECURITY_ERROR", "OUTBOX_HUMAN_REQUIRED", "A operação exige decisão humana.")


def _outside_transaction(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise _error(
            "VALIDATION_ERROR",
            "OUTBOX_OPEN_TRANSACTION",
            "Conclua a transação chamadora antes de operar a fila de saída.",
        )


@contextmanager
def _dispatch_lease(conn: sqlite3.Connection, base_dir: str | Path | None) -> Iterator[None]:
    """Distinguish a live network attempt from an abandoned durable claim."""
    try:
        filename = next(
            (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), ""
        )
    except sqlite3.DatabaseError:
        if base_dir is None:
            raise PfoError(
                "INTEGRITY_ERROR", "O conector não dispõe da raiz local de saída."
            ) from None
        # The MCP authorizer denies PRAGMA. Its trusted adapter supplies the DB directory.
        directory: Path | None = _base(base_dir)
    else:
        directory = Path(filename).parent if filename else None
    with ExitStack() as stack:
        if directory is not None:
            try:
                stack.enter_context(maintenance_lock(directory / ".pfo-mail-dispatch"))
            except PfoError:
                raise _error(
                    "CONFLICT_ERROR", "OUTBOX_DISPATCH_ACTIVE", "Há uma tentativa ativa de saída."
                ) from None
        else:
            if not _IN_MEMORY_DISPATCH.acquire(blocking=False):
                raise _error(
                    "CONFLICT_ERROR", "OUTBOX_DISPATCH_ACTIVE", "Há uma tentativa ativa de saída."
                )
            stack.callback(_IN_MEMORY_DISPATCH.release)
        yield


def _load(conn: sqlite3.Connection, profile_id: str, outbox_id: str) -> _Stored:
    _profile(profile_id)
    _account_id(outbox_id)
    require_active_context(conn, profile_id)
    row = conn.execute(
        """SELECT o.account_id, o.state, o.dlp_status, o.canonical_hash, o.confirm_token_hash,
                  o.provider_send_id, o.created_at, o.updated_at, a.provider, a.email_address,
                  a.supports_sent_check
           FROM mail_outbox o JOIN mail_accounts a
             ON a.account_id=o.account_id AND a.profile_id=o.profile_id
           WHERE o.profile_id=? AND o.outbox_id=?""",
        (profile_id, outbox_id),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Rascunho indisponível no perfil autorizado.")
    account_id, state, dlp, digest, token, sent_id, created, updated, provider, sender, supports = (
        row
    )
    if (
        state not in _STATES
        or dlp not in _DLP_STATUSES
        or not isinstance(digest, str)
        or not _HASH.fullmatch(digest)
        or (sent_id is not None and not _valid_provider_id(sent_id))
    ):
        raise PfoError("INTEGRITY_ERROR", "Estado de saída inválido.")
    public: OutboxEntry = {
        "outbox_id": outbox_id,
        "profile_id": profile_id,
        "account_id": str(account_id),
        "state": cast(OutboxState, state),
        "dlp_status": cast(DlpStatus, dlp),
        "provider_send_id": sent_id,
        "canonical_hash": digest,
        "rfc_message_id": f"<pfo.{outbox_id}.{digest[:16]}@outbox.pfo.invalid>",
        "created_at": str(created),
        "updated_at": str(updated),
    }
    return _Stored(
        public, token if isinstance(token, str) else None, str(provider), str(sender), supports == 1
    )


def get_outbox_entry(conn: sqlite3.Connection, *, profile_id: str, outbox_id: str) -> OutboxEntry:
    """Return state metadata without credentials, body, recipients or confirmation digest."""
    return _load(conn, profile_id, outbox_id).public


def _audit(
    conn: sqlite3.Connection,
    entry: OutboxEntry,
    action: str,
    actor: str,
    *,
    code: str | None = None,
) -> None:
    details: dict[str, object] = {"state": entry["state"], "dlp_status": entry["dlp_status"]}
    if code is not None:
        details["code"] = code
    record_mail_audit(
        conn,
        profile_id=entry["profile_id"],
        entity_type="mail_outbox",
        entity_id=entry["outbox_id"],
        action=action,
        actor=actor,
        details=details,
    )


def _transition(
    conn: sqlite3.Connection,
    entry: OutboxEntry,
    target: OutboxState,
    action: str,
    *,
    actor: str = "system",
    sent_id: str | None = None,
    dlp: DlpStatus | None = None,
    code: str | None = None,
) -> OutboxEntry:
    updated = now_utc_iso()
    next_dlp = dlp if dlp is not None else entry["dlp_status"]
    final_id = sent_id if sent_id is not None else entry["provider_send_id"]
    changed = conn.execute(
        """UPDATE mail_outbox SET state=?, confirm_token_hash=NULL, provider_send_id=?,
                  dlp_status=?, updated_at=?
           WHERE outbox_id=? AND profile_id=? AND state=?""",
        (
            target,
            final_id,
            next_dlp,
            updated,
            entry["outbox_id"],
            entry["profile_id"],
            entry["state"],
        ),
    ).rowcount
    if changed != 1:
        raise PfoError("CONFLICT_ERROR", "O estado do rascunho mudou.")
    result: OutboxEntry = {
        **entry,
        "state": target,
        "dlp_status": next_dlp,
        "provider_send_id": final_id,
        "updated_at": updated,
    }
    _audit(conn, result, action, actor, code=code)
    return result


def _connector(account: _Stored, connector: MailConnector) -> bool:
    provider = require_provider(connector.provider)
    if provider != account.provider:
        raise _error(
            "SECURITY_ERROR", "OUTBOX_PROVIDER_MISMATCH", "O conector não pertence à conta."
        )
    supports = connector.supports_sent_check
    if type(supports) is not bool:
        raise PfoError("VALIDATION_ERROR", "Capacidade de verificação de Enviados inválida.")
    return account.supports_sent_check and supports


def _scoped(connector: MailConnector) -> AccountScopedDelivery:
    if not isinstance(connector, AccountScopedDelivery):
        raise _error(
            "SECURITY_ERROR",
            "CONNECTOR_ACCOUNT_UNVERIFIED",
            "O conector não comprova a caixa autenticada na operação.",
        )
    return connector


def _valid_provider_id(value: object) -> bool:
    return isinstance(value, str) and _PROVIDER_ID.fullmatch(value) is not None


def _capture(
    base_dir: str | Path,
    profile_id: str,
    attachments: Sequence[AttachmentInput],
) -> tuple[_Captured, ...]:
    """Reuse T-053 path validation and secure opens; retain immutable bytes for dispatch."""
    if (
        not isinstance(attachments, Sequence)
        or isinstance(attachments, str | bytes)
        or len(attachments) > _MAX_ATTACHMENTS
    ):
        raise PfoError("VALIDATION_ERROR", "Lista de anexos inválida.")
    base = _base(base_dir)
    paths = [_attachment_path(base, profile_id, item) for item in attachments]
    remaining = _MAX_TOTAL_BYTES
    captured = []
    for path, relative, is_blob in paths:
        if len(path.name) > 255:
            raise _unsafe_path()
        limit = min(remaining, _MAX_ATTACHMENT_BYTES)
        data = bytearray()
        sha = hashlib.sha256()
        manager = (
            open_blob_stream(base, profile_id=profile_id, blob_rel_path=relative)
            if is_blob
            else _local_stream(path)
        )
        try:
            with manager as stream:
                before = os.fstat(stream.fileno())
                if before.st_size > limit:
                    raise _hash_mismatch()
                while chunk := stream.read(CHUNK_BYTES):
                    if len(data) + len(chunk) > limit:
                        raise _hash_mismatch()
                    data.extend(chunk)
                    sha.update(chunk)
                after = os.fstat(stream.fileno())
        except OSError:
            raise _hash_mismatch() from None
        if (len(data), before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise _hash_mismatch()
        digest = sha.hexdigest()
        if is_blob and not hmac.compare_digest(digest, path.name):
            raise _hash_mismatch()
        size = len(data)
        remaining -= size
        captured.append(
            _Captured({"filename": path.name, "sha256": digest, "size_bytes": size}, bytes(data))
        )
    return tuple(captured)


def _build_mime(
    stored: _Stored,
    message: _Message,
    attachments: Sequence[_Captured],
) -> bytes:
    entry = stored.public
    mime = EmailMessage(policy=SMTP)
    mime["From"] = _address(stored.sender)
    for header, recipients in (
        ("To", message.recipients["to"]),
        ("Cc", message.recipients["cc"]),
        ("Bcc", message.recipients["bcc"]),
    ):
        if recipients:
            mime[header] = ", ".join(recipients)
    mime["Subject"] = message.subject
    mime["Message-ID"] = entry["rfc_message_id"]
    try:
        mime["Date"] = format_datetime(datetime.fromisoformat(entry["created_at"]))
    except ValueError:
        raise PfoError("INTEGRITY_ERROR", "Data de criação da saída inválida.") from None
    # Bytes plus base64 preserve the exact UTF-8 body, including CR/LF and its
    # final byte. Using the string set_content overload would normalize it.
    mime.set_content(
        message.body.encode(),
        maintype="text",
        subtype="plain",
        cte="base64",
        params={"charset": "utf-8"},
    )
    for attachment in attachments:
        mime.add_attachment(
            attachment.content,
            maintype="application",
            subtype="octet-stream",
            cte="base64",
            filename=attachment.metadata["filename"],
        )
    if attachments:
        mime.set_boundary("pfo-" + entry["canonical_hash"])
    raw = mime.as_bytes()
    if not 0 < len(raw) <= MAX_MESSAGE_BYTES:
        raise PfoError("VALIDATION_ERROR", "MIME de saída excede o limite permitido.")
    return raw


def _sent_invalid() -> PfoError:
    return PfoError(
        "INTEGRITY_ERROR", "A cópia em Enviados não pode ser correlacionada com segurança."
    )


def _sent_recipients(message: EmailMessage, role: Literal["to", "cc", "bcc"]) -> tuple[str, ...]:
    values = message.get_all(role, [])
    if not values:
        return ()
    if len(values) != 1:
        raise _sent_invalid()
    header = values[0]
    addresses = getattr(header, "addresses", None)
    groups = getattr(header, "groups", ())
    if (
        addresses is None
        or getattr(header, "defects", False)
        or any(group.display_name is not None for group in groups)
    ):
        raise _sent_invalid()
    return tuple(address.addr_spec for address in addresses)


def _payload(part: Message, limit: int) -> bytes:
    if part.defects or part.is_multipart():
        raise _sent_invalid()
    value = part.get_payload(decode=True)
    if not isinstance(value, bytes) or len(value) > limit or part.defects:
        raise _sent_invalid()
    return value


def _sent_digest(raw: bytes, *, profile_id: str, account_id: str) -> str:
    # Recompute from actual provider bytes. A header asserting the hash is
    # not evidence; stripped Bcc or rewritten body cannot confirm this draft.
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_MESSAGE_BYTES:
        raise _sent_invalid()
    mime = BytesParser(policy=default).parsebytes(raw)
    if not isinstance(mime, EmailMessage) or mime.defects:
        raise _sent_invalid()
    subjects = mime.get_all("Subject", [])
    if len(subjects) != 1 or getattr(subjects[0], "defects", False):
        raise _sent_invalid()
    if mime.is_multipart() and mime.get_content_type() != "multipart/mixed":
        raise _sent_invalid()
    parts = tuple(mime.iter_parts()) if mime.is_multipart() else (mime,)
    if not parts or len(parts) > _MAX_ATTACHMENTS + 1:
        raise _sent_invalid()
    if (
        parts[0].get_content_type() != "text/plain"
        or parts[0].get_content_disposition() == "attachment"
    ):
        raise _sent_invalid()
    body_bytes = _payload(parts[0], _MAX_BODY_BYTES)
    try:
        body = body_bytes.decode("utf-8")
    except UnicodeError:
        raise _sent_invalid() from None
    message = _message(
        _sent_recipients(mime, "to"),
        _sent_recipients(mime, "cc"),
        _sent_recipients(mime, "bcc"),
        str(subjects[0]),
        body,
    )
    metadata: list[_AttachmentDigest] = []
    remaining = _MAX_TOTAL_BYTES
    for part in parts[1:]:
        name = part.get_filename()
        if part.get_content_disposition() != "attachment" or not isinstance(name, str) or not name:
            raise _sent_invalid()
        attachment = _payload(part, min(_MAX_ATTACHMENT_BYTES, remaining))
        remaining -= len(attachment)
        metadata.append(
            {
                "filename": name,
                "sha256": hashlib.sha256(attachment).hexdigest(),
                "size_bytes": len(attachment),
            }
        )
    return _canonical(
        profile_id, account_id, message.recipients, message.subject, message.body_sha256, metadata
    )


def make_outbox_sent_hash_resolver(*, profile_id: str, account_id: str) -> Callable[[bytes], str]:
    """Supply as GmailConnector(canonical_hash_resolver=...) for this trusted account."""
    _profile(profile_id)
    _account_id(account_id)
    return partial(_sent_digest, profile_id=profile_id, account_id=account_id)


def _manual_error() -> PfoError:
    return _error(
        "VALIDATION_ERROR",
        "OUTBOX_MANUAL_ONLY",
        "A conta permite apenas despacho manual, sem checagem de Enviados.",
    )


def _retry_error() -> PfoError:
    return PfoError(
        "CONFLICT_ERROR",
        "Reconcilie a saída em Enviados antes de decidir sobre novo envio.",
        details={
            "code": "OUTBOX_OUTCOME_UNKNOWN_RECONCILE_REQUIRED",
            "state": "outcome-unknown",
            "reconcile_required": True,
        },
    )


def _verify_draft(stored: _Stored, confirm_token: str | None, current: str) -> None:
    entry = stored.public
    verify_bound_confirm_token(
        outbox_id=entry["outbox_id"],
        profile_id=entry["profile_id"],
        current_canonical_hash=current,
        stored_canonical_hash=entry["canonical_hash"],
        stored_token_hash=stored.token_hash,
        confirm_token=confirm_token,
    )


def _authorize_snapshot(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    stored: _Stored,
    confirm_token: str | None,
    message: _Message,
    attachments: Sequence[AttachmentInput],
) -> bytes:
    entry = stored.public
    profile_id = entry["profile_id"]
    captured = _capture(base_dir, profile_id, attachments)
    metadata = [item.metadata for item in captured]
    digest = _canonical(
        profile_id,
        entry["account_id"],
        message.recipients,
        message.subject,
        message.body_sha256,
        metadata,
    )
    _verify_draft(stored, confirm_token, digest)
    scan = _private_markers(conn, profile_id)
    scan.scan(message.subject)
    scan.scan(message.body)
    for role in ("to", "cc", "bcc"):
        for address in message.recipients[role]:
            scan.scan(address)
    for item in captured:
        scan.scan(item.metadata["filename"])
        _scan_file(scan, item.content, item.metadata["filename"])
    _scan_ownership(conn, profile_id, metadata, scan)
    result = scan.result()
    if result["dlp_status"] != "PASS":
        raise PfoError(
            "SECURITY_ERROR",
            "O conteúdo viola a política local de saída.",
            details={"code": result["code"], "findings": result["findings"]},
        )
    raw = _build_mime(stored, message, captured)
    # Serialization itself can normalize email headers. Refuse before using
    # the token if serialized data cannot represent the authorized content.
    if not hmac.compare_digest(
        _sent_digest(raw, profile_id=profile_id, account_id=entry["account_id"]), digest
    ):
        raise _hash_mismatch()
    return raw


def _claim(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    outbox_id: str,
    confirm_token: str | None,
    message_payload: Callable[[], _Message],
    attachments: Sequence[AttachmentInput],
    connector: MailConnector,
    actor: str,
) -> tuple[OutboxEntry, bytes, str]:
    rejection: PfoError | None = None
    raw = b""
    with transaction(conn, immediate=True):
        stored = _load(conn, profile_id, outbox_id)
        entry = stored.public
        state = entry["state"]
        if state == "outcome-unknown":
            rejection = _retry_error()
            _audit(conn, entry, "OUTBOX_BLIND_RETRY_BLOCKED", actor, code=rejection.details["code"])
        elif state not in ("draft", "manual_only"):
            rejection = _error(
                "CONFLICT_ERROR", "OUTBOX_NOT_DISPATCHABLE", "A saída não aceita outro envio."
            )
        elif (
            state == "manual_only"
            or not stored.supports_sent_check
            or not _connector(stored, connector)
        ):
            rejection = _manual_error()
            if state == "draft":
                entry = _transition(
                    conn,
                    entry,
                    "manual_only",
                    "OUTBOX_MANUAL_ONLY_BLOCKED",
                    actor=actor,
                    code="OUTBOX_MANUAL_ONLY",
                )
            else:
                _audit(conn, entry, "OUTBOX_MANUAL_ONLY_BLOCKED", actor, code="OUTBOX_MANUAL_ONLY")
        elif entry["dlp_status"] != "PASS":
            raise _error(
                "SECURITY_ERROR", "OUTBOX_DLP_BLOCKED", "Rascunho bloqueado pela política local."
            )
        else:
            # Authenticate the holder before accepting a mismatched payload
            # as a reason to destroy the draft's one-time authorization.
            _verify_draft(stored, confirm_token, entry["canonical_hash"])
            try:
                raw = _authorize_snapshot(
                    conn,
                    base_dir,
                    stored,
                    confirm_token,
                    message_payload(),
                    attachments,
                )
            except PfoError as exc:
                reason = exc.details.get("code")
                if reason in ("DLP_PROFILE_BOUNDARY", "DLP_SENSITIVE_DATA"):
                    _transition(
                        conn,
                        entry,
                        "aborted",
                        "OUTBOUND_DLP_BLOCKED",
                        actor=actor,
                        code=reason,
                        dlp="BLOCKED_PROFILE_BOUNDARY"
                        if reason == "DLP_PROFILE_BOUNDARY"
                        else "BLOCKED_SENSITIVE",
                    )
                    rejection = exc
                elif reason == "TOKEN_HASH_MISMATCH" or exc.code in {
                    "SECURITY_ERROR",
                    "VALIDATION_ERROR",
                    "NOT_FOUND",
                }:
                    rejection = _hash_mismatch()
                    _transition(
                        conn,
                        entry,
                        "aborted",
                        "OUTBOX_ABORTED_HASH_MISMATCH",
                        actor=actor,
                        code="TOKEN_HASH_MISMATCH",
                    )
                else:
                    raise
            else:
                try:
                    _scoped(connector)
                except PfoError as exc:
                    rejection = exc
                    _audit(
                        conn,
                        entry,
                        "OUTBOX_CONNECTOR_ACCOUNT_BLOCKED",
                        actor,
                        code=exc.details["code"],
                    )
                else:
                    entry = _transition(
                        conn, entry, "dispatching", "OUTBOX_DISPATCHING", actor=actor
                    )
    if rejection is not None:
        raise rejection
    return entry, raw, stored.sender


def _sent_result(
    connector: MailConnector,
    entry: OutboxEntry,
    sender: str,
) -> tuple[SentCheckResult | None, bool]:
    """Return evidence plus whether a completed check found nothing."""
    prior_id = entry["provider_send_id"]
    try:
        response = _scoped(connector).check_sent_for_account(
            email_address=sender,
            provider_send_id=prior_id,
            rfc_message_id=entry["rfc_message_id"],
            canonical_hash=entry["canonical_hash"],
        )
        if not isinstance(response, SentCheckResult) or type(response.confirmed) is not bool:
            return None, False
        if not response.confirmed:
            return None, True
        confirmed_id = (
            response.provider_send_id if response.provider_send_id is not None else prior_id
        )
        if not _valid_provider_id(confirmed_id) or (
            prior_id is not None and prior_id != confirmed_id
        ):
            return None, False
        return SentCheckResult(True, confirmed_id), False
    except PfoError as exc:
        if exc.details.get("code") in _IDENTITY_ERRORS:
            raise
        return None, False
    except Exception:
        # Provider errors can contain remote headers or bytes. Do not echo them.
        return None, False


def _result(entry: OutboxEntry, *, not_found: bool = False) -> OutboxResult:
    pending = entry["state"] in _RECONCILABLE
    return {
        **entry,
        "reconcile_required": pending,
        "human_decision_required": pending and not_found,
    }


def _finish_check(
    conn: sqlite3.Connection,
    connector: MailConnector,
    entry: OutboxEntry,
    sender: str,
    *,
    reconciled: bool,
) -> OutboxResult:
    try:
        confirmed, not_found = _sent_result(connector, entry, sender)
    except PfoError as exc:
        with transaction(conn, immediate=True):
            _audit(
                conn, entry, "OUTBOX_CONNECTOR_ACCOUNT_BLOCKED", "system", code=exc.details["code"]
            )
        raise
    with transaction(conn, immediate=True):
        stored = _load(conn, entry["profile_id"], entry["outbox_id"])
        current = stored.public
        if current["state"] not in _RECONCILABLE:
            return _result(current)
        if (
            current["canonical_hash"] != entry["canonical_hash"]
            or current["provider_send_id"] != entry["provider_send_id"]
            or stored.sender.casefold() != sender.casefold()
        ):
            raise PfoError("INTEGRITY_ERROR", "O vínculo da saída mudou durante a checagem.")
        if confirmed is None:
            if reconciled:
                if current["state"] == "dispatching" and not_found:
                    unknown = _transition(
                        conn, current, "outcome-unknown", "OUTBOX_DISPATCHING_RECONCILED_UNKNOWN"
                    )
                    return _result(unknown, not_found=True)
                action = (
                    "OUTBOX_RECONCILE_NOT_FOUND" if not_found else "OUTBOX_RECONCILE_UNAVAILABLE"
                )
                _audit(conn, current, action, "system")
            return _result(current, not_found=reconciled and not_found)
        action = "OUTBOX_RECONCILED_IN_SENT" if reconciled else "OUTBOX_CONFIRMED_IN_SENT"
        result = _transition(
            conn, current, "confirmed-in-sent", action, sent_id=confirmed.provider_send_id
        )
        return _result(result)


def commit_outbound_send(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    outbox_id: str,
    confirm_token: str | None,
    body: str,
    subject: str,
    connector: MailConnector,
    to: Sequence[str] = (),
    cc: Sequence[str] = (),
    bcc: Sequence[str] = (),
    attachments: Sequence[AttachmentInput] = (),
    actor: str = "human",
) -> OutboxResult:
    """Consume one human token, then perform at most one transport send."""
    _actor(actor)
    _outside_transaction(conn)
    initial = _load(conn, profile_id, outbox_id)
    with ExitStack() as stack:
        if initial.public["state"] == "draft":
            stack.enter_context(_dispatch_lease(conn, base_dir))
        entry, raw, sender = _claim(
            conn,
            base_dir,
            profile_id=profile_id,
            outbox_id=outbox_id,
            confirm_token=confirm_token,
            message_payload=lambda: _message(to, cc, bcc, subject, body),
            attachments=attachments,
            connector=connector,
            actor=actor,
        )
        try:
            sent = _scoped(connector).send_for_account(
                raw,
                email_address=sender,
                idempotency_key=f"{outbox_id}:{entry['canonical_hash']}",
            )
            if not isinstance(sent, SendResult) or not _valid_provider_id(sent.provider_send_id):
                raise PfoError("INTEGRITY_ERROR", "Aceite do provedor sem identificador válido.")
        except (Exception, KeyboardInterrupt) as exc:
            if isinstance(exc, PfoError) and exc.details.get("code") in _IDENTITY_ERRORS:
                with transaction(conn, immediate=True):
                    _transition(
                        conn,
                        entry,
                        "aborted",
                        "OUTBOX_CONNECTOR_ACCOUNT_BLOCKED",
                        code=exc.details["code"],
                    )
                raise
            with transaction(conn, immediate=True):
                _transition(conn, entry, "outcome-unknown", "OUTBOX_OUTCOME_UNKNOWN")
            raise _retry_error() from None
        with transaction(conn, immediate=True):
            accepted = _transition(
                conn, entry, "accepted", "OUTBOX_ACCEPTED", sent_id=sent.provider_send_id
            )
    return _finish_check(conn, connector, accepted, sender, reconciled=False)


def reconcile_outbox_with_sent(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    outbox_id: str,
    connector: MailConnector,
    base_dir: str | Path | None = None,
) -> OutboxResult:
    """Query Enviados only. No result or a provider error can trigger a send."""
    _outside_transaction(conn)
    with ExitStack() as stack:
        stored = _load(conn, profile_id, outbox_id)
        if stored.public["state"] == "dispatching":
            stack.enter_context(_dispatch_lease(conn, base_dir))
            stored = _load(conn, profile_id, outbox_id)
        entry = stored.public
        if entry["state"] == "confirmed-in-sent":
            return _result(entry)
        if entry["state"] not in _RECONCILABLE:
            raise _error(
                "CONFLICT_ERROR", "OUTBOX_NOT_RECONCILABLE", "O estado não permite reconciliação."
            )
        if not _connector(stored, connector):
            raise _manual_error()
        return _finish_check(conn, connector, entry, stored.sender, reconciled=True)


def abort_outbox_draft(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    outbox_id: str,
    actor: str = "human",
) -> OutboxEntry:
    """Explicitly archive a draft or uncertain attempt; this never unsends a message."""
    _actor(actor)
    with transaction(conn, immediate=True):
        entry = _load(conn, profile_id, outbox_id).public
        if entry["state"] not in ("draft", "manual_only", "outcome-unknown"):
            raise _error(
                "CONFLICT_ERROR", "OUTBOX_NOT_ABORTABLE", "O estado não permite cancelamento."
            )
        return _transition(conn, entry, "aborted", "OUTBOX_ABORTED", actor=actor)
