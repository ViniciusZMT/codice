"""FR-066: local password input, worker-only decryption and no plaintext PDF file."""

from __future__ import annotations

import getpass
import io
import os
import sqlite3
import stat
import sys
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import record_mail_audit
from pfo.mail_guard.extractors import AttachmentExtraction, _persist_parsed_attachment, _source
from pfo.mail_guard.sandbox_worker import _MAX_PASSWORD, parse_attachment_in_sandbox
from pfo.storage.db import transaction

_BLOCKED = "UNLOCK_PDF_MCP_BLOCKED"
_PROMPT = "Senha do PDF (sem eco): "


def _password_error() -> PfoError:
    return PfoError(
        "VALIDATION_ERROR",
        "Use o prompt local sem eco ou um pipe binário para a senha do PDF.",
        details={"code": "PDF_PASSWORD_INPUT_INVALID"},
    )


def _read_into(
    buffer: bytearray,
    stream: BinaryIO | None,
    prompt: Callable[[str], str] | None,
) -> None:
    try:
        if stream is not None:
            if prompt is not None or stream.isatty():
                raise _password_error()
            try:
                fd = stream.fileno()
            except io.UnsupportedOperation:
                # A memory-only stream (e.g. io.BytesIO) has no file descriptor.
                pass
            else:
                if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                    raise _password_error()
            # Room for a CRLF line ending plus one extra byte to detect truncation.
            line = stream.readline(_MAX_PASSWORD + 3)
            if not isinstance(line, bytes) or not 1 <= len(line) <= _MAX_PASSWORD + 2:
                raise _password_error()
            buffer.extend(line)
            if buffer.endswith(b"\n"):
                del buffer[-1]
                if buffer.endswith(b"\r"):
                    del buffer[-1]
        else:
            if prompt is None and (sys.stdin is None or not sys.stdin.isatty()):
                raise _password_error()
            # getpass can normally fall back to echoing when terminal control fails.
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                secret = (prompt if prompt is not None else getpass.getpass)(_PROMPT)
            if not isinstance(secret, str) or len(secret) > _MAX_PASSWORD:
                raise _password_error()
            buffer.extend(secret.encode("utf-8"))
        if not 1 <= len(buffer) <= _MAX_PASSWORD:
            raise _password_error()
    except (AttributeError, TypeError, OSError, ValueError, EOFError, getpass.GetPassWarning):
        raise _password_error() from None


def _pdf_message(conn: sqlite3.Connection, profile_id: str, attachment_pk: str) -> str:
    row = conn.execute(
        """SELECT message_pk, mime_type_detected, is_encrypted_pdf
        FROM mail_attachments WHERE profile_id=? AND attachment_pk=?""",
        (profile_id, attachment_pk),
    ).fetchone()
    if row is None:
        raise PfoError(
            "SECURITY_ERROR",
            "Anexo indisponível no perfil autorizado.",
            details={"code": "DLP_PROFILE_BOUNDARY"},
        )
    if row[1] != "application/pdf" and row[2] != 1:
        raise PfoError("VALIDATION_ERROR", "O anexo selecionado não é um PDF.")
    return str(row[0])


def unlock_pdf_attachment(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    attachment_pk: str,
    password_stream: BinaryIO | None = None,
    prompt_no_echo: Callable[[str], str] | None = None,
    channel: str = "local_cli",
    actor: str = "human",
) -> AttachmentExtraction:
    """Accept only a trusted local human caller. Never pass channel metadata from the input."""
    if profile_id not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    require_active_context(conn, profile_id)
    if channel != "local_cli" or actor != "human":
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_attachment",
            entity_id="pdf-unlock",
            action="PDF_UNLOCK_BLOCKED",
            actor=actor if actor in ("human", "agent", "system") else "system",
            details={"code": _BLOCKED},
        )
        raise PfoError(
            "SECURITY_ERROR",
            "Desbloqueio de PDF disponível apenas pelo canal local humano.",
            details={"code": _BLOCKED},
        )
    if not isinstance(attachment_pk, str) or not 1 <= len(attachment_pk) <= 200:
        raise PfoError("VALIDATION_ERROR", "Identificador de anexo inválido.")
    message_pk = _pdf_message(conn, profile_id, attachment_pk)
    source = _source(conn, profile_id, message_pk, attachment_pk)
    buffer = bytearray()
    try:
        _read_into(buffer, password_stream, prompt_no_echo)
        # Never hold a writer lock during user input. Bind the attempt to the same
        # attachment and commit the sandbox status, extraction, conflict and audit together.
        with transaction(conn, immediate=True):
            if (
                _pdf_message(conn, profile_id, attachment_pk) != message_pk
                or _source(conn, profile_id, message_pk, attachment_pk) != source
            ):
                raise PfoError("INTEGRITY_ERROR", "A origem do anexo mudou durante a leitura.")
            parsed = parse_attachment_in_sandbox(
                conn,
                base_dir,
                profile_id=profile_id,
                attachment_pk=attachment_pk,
                pdf_password=bytes(buffer),
            )
            status = parsed["parse_status"]
            succeeded = status == "PARSED"
            if succeeded and parsed["mime_type"] != "application/pdf":
                raise PfoError("INTEGRITY_ERROR", "O conteúdo do anexo não corresponde a um PDF.")
            result: AttachmentExtraction = {
                "parse_status": status,
                "documents": [],
                "opened_conflict_ids": (),
            }
            if succeeded:
                result = _persist_parsed_attachment(
                    conn,
                    profile_id=profile_id,
                    message_pk=message_pk,
                    attachment_pk=attachment_pk,
                    source=source,
                    parsed=parsed,
                )
            record_mail_audit(
                conn,
                profile_id=profile_id,
                entity_type="mail_attachment",
                entity_id=attachment_pk,
                action="PDF_UNLOCK_SUCCEEDED" if succeeded else "PDF_UNLOCK_FAILED",
                actor="human",
                details={"parse_status": status, "document_count": len(result["documents"])},
            )
            return result
    finally:
        # Erase the mutable buffer owned by this service even if parsing/audit fails.
        # Python immutable stdin/prompt and worker transport copies are not wipeable.
        buffer[:] = b"\0" * len(buffer)
