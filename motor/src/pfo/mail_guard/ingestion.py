"""Bounded offline MIME intake. Untrusted bodies are stored, never interpreted."""

from __future__ import annotations

import binascii
import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import BinaryIO, TypedDict

from pfo.core.audit import new_id
from pfo.core.clock import format_utc_iso, now_utc, now_utc_iso, parse_utc_iso
from pfo.core.contexts import require_active_context, set_config
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import (
    CHUNK_BYTES,
    BlobRecord,
    _relative,
    _remove_unreferenced_blob,
    blob_store_root_lock,
    blob_store_root_lock_held,
    open_blob_stream,
    read_blob_store_owners,
    record_mail_audit,
    register_blob_store_owner,
    write_blob_stream,
)
from pfo.storage.db import bump_db_revision, transaction

_HEADER_LIMIT = 64 * 1024
_MAX_PARTS = 250
_MAX_DEPTH = 12
_PROVIDERS = frozenset({"offline_eml", "gmail", "ms_graph"})
_MBOX_ENVELOPE = re.compile(
    rb"From [^\s]+[ \t]+(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[ \t]+"
    rb"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[ \t]+"
    rb"\d{1,2}[ \t]+\d{2}:\d{2}(?::\d{2})?[ \t]+"
    rb"(?:(?:[A-Za-z]{1,5}|[+-]\d{4})[ \t]+)?\d{4}"
    rb"(?:[ \t]+(?:[A-Za-z]{1,5}|[+-]\d{4}|remote from [^\r\n]+))?[ \t]*\r?\n"
)
_MBOX_ESCAPE = re.compile(rb"^>+From ")
_MESSAGE_ID = re.compile(r"<[^\s<>]{1,318}>")
_PDF_ENCRYPT = re.compile(
    rb"/(?:E|#45)(?:n|#6[eE])(?:c|#63)(?:r|#72)(?:y|#79)(?:p|#70)(?:t|#74)(?=[\x00\t\n\f\r /<>\[\](){}%])"
)
_ICS = re.compile(rb"BEGIN:VCALENDAR(?:[\r\n]|$)", re.IGNORECASE)
_XML = re.compile(rb"<(?:\?xml(?:\s|$)|[A-Za-z_][\w:.-]*(?=[\s/>]))")
_ADDR = re.compile(r"[^@\s<>,;]+@[^@\s<>,;]+")
_WINDOWS_DEVICE = re.compile(r"(?i)^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$")
_CLEANUP_QUEUE_PREFIX = "mail_guard:pending_blob_cleanup:"
_SQLITE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})
_SQLITE_HEADER = b"SQLite format 3\x00"
_MAIL_BLOB_TABLES = frozenset({"mail_messages", "mail_attachments"})
_OUTBOX_BLOB_TABLES = frozenset({"mail_outbox"})
_BLOB_REFERENCE_TABLES = _MAIL_BLOB_TABLES | _OUTBOX_BLOB_TABLES


class IngestionResult(TypedDict):
    message_pk: str
    raw_sha256: str
    deduplicated_level: int | None
    attachment_count: int
    deduplicated_attachments: int


@dataclass(frozen=True, slots=True)
class _Attachment:
    filename: str
    mime_type: str
    encrypted: bool
    blob: BlobRecord


def _invalid(reason: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", reason)


def _safe_text(value: str, limit: int) -> str:
    return "".join(c for c in value if unicodedata.category(c)[0] != "C").strip()[:limit]


def _identifier(value: str, limit: int, reason: str) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= limit
        or _safe_text(value, limit) != value
    ):
        raise _invalid(reason)
    return value


def _profile(conn: sqlite3.Connection, profile_id: str) -> None:
    if profile_id not in ("PF", "PJ"):
        raise _invalid("profile_id deve ser PF ou PJ.")
    require_active_context(conn, profile_id)


def ensure_mail_account(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    email_address: str,
    provider: str = "offline_eml",
    retention_days: int = 365,
    supports_sent_check: bool = False,
) -> str:
    """Get or create by profile, provider and address; preserve existing policy/cursor."""
    if not isinstance(provider, str) or provider not in _PROVIDERS:
        raise _invalid("Provedor de e-mail inválido.")
    _identifier(email_address, 254, "Endereço da conta inválido.")
    if not _ADDR.fullmatch(email_address):
        raise _invalid("Endereço da conta inválido.")
    local, domain = email_address.rsplit("@", 1)
    address = f"{local}@{domain.lower()}"
    if type(retention_days) is not int or not 1 <= retention_days <= 2**63 - 1:
        raise _invalid("Prazo de retenção inválido.")
    if type(supports_sent_check) is not bool:
        raise _invalid("supports_sent_check exige um booleano.")
    with transaction(conn, immediate=True):
        _profile(conn, profile_id)
        existing = conn.execute(
            """SELECT account_id FROM mail_accounts
            WHERE profile_id=? AND provider=? AND email_address=?
            ORDER BY created_at, account_id LIMIT 1""",
            (profile_id, provider, address),
        ).fetchone()
        if existing is not None:
            return str(existing[0])
        account_id = new_id("macct")
        conn.execute(
            """INSERT INTO mail_accounts
            (account_id, profile_id, provider, email_address, supports_sent_check,
             retention_days, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                account_id,
                profile_id,
                provider,
                address,
                supports_sent_check,
                retention_days,
                now_utc_iso(),
            ),
        )
        return account_id


def correlate_business_key(
    conn: sqlite3.Connection, *, profile_id: str, business_key: str
) -> tuple[str, ...]:
    """Return existing document IDs for exact, profile-scoped correlation, never merge them."""
    _profile(conn, profile_id)
    _identifier(business_key, 512, "Chave de negócio inválida.")
    return tuple(
        str(row[0])
        for row in conn.execute(
            """SELECT doc_id FROM mail_extracted_docs
            WHERE profile_id=? AND business_key=? ORDER BY created_at, doc_id""",
            (profile_id, business_key),
        )
    )


def _check_account(conn: sqlite3.Connection, profile_id: str, account_id: str) -> None:
    _profile(conn, profile_id)
    _identifier(account_id, 200, "Identificador da conta inválido.")
    if (
        conn.execute(
            "SELECT 1 FROM mail_accounts WHERE profile_id=? AND account_id=?",
            (profile_id, account_id),
        ).fetchone()
        is None
    ):
        raise PfoError(
            "SECURITY_ERROR",
            "Conta de e-mail não autorizada para o perfil.",
            details={"code": "DLP_PROFILE_BOUNDARY"},
        )


class _ChunkStream(io.RawIOBase):
    """Adapt a bounded chunk iterator without buffering an entire MIME message or part."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        super().__init__()
        self._chunks = chunks
        self._pending = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: object, /) -> int:
        if not isinstance(buffer, (bytearray, memoryview)):
            raise TypeError("Buffer binário esperado.")
        if not buffer:
            return 0
        while not self._pending:
            chunk = next(self._chunks, None)
            if chunk is None:
                return 0
            self._pending = chunk
        count = min(len(buffer), len(self._pending))
        buffer[:count], self._pending = self._pending[:count], self._pending[count:]
        return count


@dataclass(frozen=True, slots=True)
class _Line:
    data: bytes
    at_start: bool


class _Lines:
    """Binary physical lines, split into bounded fragments if a line is very long."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._pending: _Line | None = None
        self._at_start = True

    def peek(self) -> _Line | None:
        if self._pending is None:
            data = self._stream.readline(CHUNK_BYTES)
            if not isinstance(data, bytes) or len(data) > CHUNK_BYTES:
                raise _invalid("A ingestão exige stream binário com leitura limitada.")
            if data:
                self._pending = _Line(data, self._at_start)
                self._at_start = data.endswith(b"\n")
        return self._pending

    def take(self) -> _Line | None:
        result = self.peek()
        self._pending = None
        return result


def _headers(lines: _Lines) -> EmailMessage:
    buf = bytearray()
    while (line := lines.take()) is not None:
        if line.data in (b"\r\n", b"\n") and line.at_start:
            break
        if len(buf) + len(line.data) > _HEADER_LIMIT:
            raise _invalid("Cabeçalho MIME excedeu o limite de bytes.")
        buf.extend(line.data)
    return BytesHeaderParser(policy=policy.default).parsebytes(bytes(buf))


def _match_boundary(line: _Line, boundaries: tuple[bytes, ...]) -> tuple[bytes, bool] | None:
    if not line.at_start or not line.data.startswith(b"--") or len(line.data) >= CHUNK_BYTES:
        return None
    value = line.data.rstrip(b" \t\r\n")
    for boundary in boundaries:
        if value == boundary:
            return boundary, False
        if value == boundary + b"--":
            return boundary, True
    return None


def _part_body(lines: _Lines, boundaries: tuple[bytes, ...]) -> Iterator[bytes]:
    # RFC 2046: the CRLF immediately before a boundary belongs to the delimiter.
    tail = b""
    while (line := lines.peek()) is not None:
        if _match_boundary(line, boundaries) is not None:
            if tail and not tail.endswith(b"\n"):
                yield tail
            return
        lines.take()
        block = tail + line.data if tail else line.data
        # Keep CR as well when a bounded fragment splits a CRLF.
        keep = 2 if block.endswith(b"\r\n") else int(block.endswith((b"\r", b"\n")))
        if keep:
            yield block[:-keep]
            tail = block[-keep:]
        else:
            yield block
            tail = b""
    if tail:
        yield tail


def _decode_chunks(chunks: Iterator[bytes], transfer: str) -> Iterator[bytes]:
    if transfer in ("", "7bit", "8bit", "binary"):
        yield from chunks
    elif transfer == "base64":
        pending = b""
        padded = False
        try:
            for chunk in chunks:
                data = pending + chunk.translate(None, b" \t\r\n")
                aligned = len(data) - len(data) % 4
                head, pending = data[:aligned], data[aligned:]
                if padded and data:
                    raise binascii.Error()
                if head:
                    yield binascii.a2b_base64(head, strict_mode=True)
                    padded = b"=" in head
            if pending:
                raise binascii.Error()
        except binascii.Error:
            raise _invalid("Codificação base64 inválida no anexo MIME.") from None
    elif transfer == "quoted-printable":
        pending = b""
        for chunk in chunks:
            data = pending + chunk
            pos = data.rfind(b"=", max(0, len(data) - 2))
            complete = pos == -1 or data[pos:] == b"=\n"
            head, pending = (data, b"") if complete else (data[:pos], data[pos:])
            yield binascii.a2b_qp(head)
        if pending:
            yield binascii.a2b_qp(pending)
    else:
        raise _invalid("Codificação de transferência MIME não suportada.")


class _AttachmentProbe:
    def __init__(self) -> None:
        self.head = b""
        self._tail = b""
        self.encrypted = False

    def observe(self, chunks: Iterator[bytes]) -> Iterator[bytes]:
        for chunk in chunks:
            if len(self.head) < 1024:
                self.head += chunk[: 1024 - len(self.head)]
            if not self.encrypted and self.is_pdf:
                data = self._tail + chunk
                self.encrypted = _PDF_ENCRYPT.search(data) is not None
                self._tail = data[-32:]
            yield chunk

    @property
    def is_pdf(self) -> bool:
        return b"%PDF-" in self.head

    def mime_type(self, declared: str) -> str:
        if self.is_pdf:
            return "application/pdf"
        if self.head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            return "application/zip"
        prefix = self.head.removeprefix(b"\xef\xbb\xbf").lstrip()
        if _ICS.match(prefix):
            return "text/calendar"
        if (
            declared not in ("text/html", "application/xhtml+xml")
            and _XML.match(prefix)
            and (
                prefix.startswith(b"<?xml")
                or declared in ("text/xml", "application/xml", "application/octet-stream")
                or declared.endswith("+xml")
            )
        ):
            return "application/xml"
        if self.head.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if self.head.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        return declared


def _filename(value: str | None) -> str:
    last = (value or "").replace("\\", "/").rsplit("/", 1)[-1]
    clean = re.sub(r'[:<>|?*"]', "_", _safe_text(last, 255)).strip(" .")
    clean = re.sub(r"\.{2,}", ".", clean)
    if _WINDOWS_DEVICE.fullmatch(clean.split(".", 1)[0]):
        clean = f"_{clean}"
    return clean[:180].rstrip(" .") or "attachment"


def _header_value(headers: EmailMessage, name: str) -> str:
    try:
        return str(headers[name] or "")
    except (ValueError, IndexError, RecursionError):
        raise _invalid("Cabeçalho MIME inválido.") from None


def _received_date(headers: EmailMessage, fallback: str) -> str:
    try:
        parsed = parsedate_to_datetime(_header_value(headers, "Date"))
        return format_utc_iso(parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC))
    except (TypeError, ValueError, OverflowError):
        return fallback


def _sender(headers: EmailMessage) -> str:
    try:
        header = headers["From"]
        addresses = getattr(header, "addresses", ())
        address = str(addresses[0].addr_spec) if addresses else ""
    except (ValueError, IndexError, RecursionError):
        return ""
    return (
        address
        if len(address) <= 254 and _safe_text(address, 254) == address and _ADDR.fullmatch(address)
        else ""
    )


def _message_id(headers: EmailMessage, name: str) -> str | None:
    # Use unfolded header text rather than a typed Message-ID parser that may hide defects.
    for key, value in headers.raw_items():
        if key.lower() == name.lower() and (match := _MESSAGE_ID.search(value)) is not None:
            candidate = match[0]
            if _safe_text(candidate, 320) == candidate:
                return candidate
    return None


class _MimeWalk:
    def __init__(self, lines: _Lines, base_dir: str | Path, profile_id: str) -> None:
        self.lines, self.base_dir, self.profile_id = lines, base_dir, profile_id
        self.parts = 0

    def attachments(
        self, headers: EmailMessage, boundaries: tuple[bytes, ...] = ()
    ) -> Iterator[_Attachment]:
        self.parts += 1
        if self.parts > _MAX_PARTS or len(boundaries) > _MAX_DEPTH:
            raise _invalid("Estrutura MIME excedeu o limite de partes ou profundidade.")
        try:
            declared = headers.get_content_type()
            filename = headers.get_filename()
            attached = headers.get_content_disposition() == "attachment" or filename is not None
            boundary = headers.get_boundary() if declared.startswith("multipart/") else None
        except (ValueError, IndexError, RecursionError):
            raise _invalid("Cabeçalho MIME de parte inválido.") from None

        body = _part_body(self.lines, boundaries)
        if declared.startswith("multipart/") and not attached:
            if (
                not boundary
                or len(boundary) > 70
                or not boundary.isascii()
                or not boundary.isprintable()
            ):
                raise _invalid("Delimitador MIME multipart inválido.")
            marker = b"--" + boundary.encode("ascii")
            if marker in boundaries:
                raise _invalid("Delimitador MIME multipart repetido.")
            yield from self._multipart(marker, boundaries)
        elif attached or declared not in (
            "text/plain",
            "text/html",
            "text/enriched",
            "text/richtext",
        ):
            transfer = _header_value(headers, "Content-Transfer-Encoding").strip().lower()
            probe = _AttachmentProbe()
            blob = write_blob_stream(
                self.base_dir,
                profile_id=self.profile_id,
                stream=io.BufferedReader(
                    _ChunkStream(probe.observe(_decode_chunks(body, transfer)))
                ),
            )
            yield _Attachment(_filename(filename), probe.mime_type(declared), probe.encrypted, blob)
        elif boundaries:
            for _ in body:
                pass

    def _multipart(self, marker: bytes, outer: tuple[bytes, ...]) -> Iterator[_Attachment]:
        boundaries = (marker, *outer)
        for _ in _part_body(self.lines, boundaries):
            pass  # Preamble is inert, as is the epilogue.
        while (line := self.lines.peek()) is not None:
            found = _match_boundary(line, boundaries)
            if found is None or found[0] != marker:
                break
            self.lines.take()
            if found[1]:
                if outer:
                    for _ in _part_body(self.lines, outer):
                        pass
                return
            yield from self.attachments(_headers(self.lines), boundaries)
        raise _invalid("Mensagem MIME multipart incompleta.")


def _duplicate(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    account_id: str,
    provider_msg_id: str | None,
    raw_sha256: str | None,
) -> IngestionResult | None:
    row = None
    level = 1
    if provider_msg_id is not None:
        row = conn.execute(
            """SELECT message_pk, raw_sha256 FROM mail_messages
            WHERE profile_id=? AND account_id=? AND provider_msg_id=?
            ORDER BY ingested_at, message_pk LIMIT 1""",
            (profile_id, account_id, provider_msg_id),
        ).fetchone()
    if row is None and raw_sha256 is not None:
        level = 2
        row = conn.execute(
            "SELECT message_pk, raw_sha256 FROM mail_messages WHERE profile_id=? AND raw_sha256=?",
            (profile_id, raw_sha256),
        ).fetchone()
    if row is None:
        return None
    message_pk, digest = str(row[0]), str(row[1])
    return {
        "message_pk": message_pk,
        "raw_sha256": digest,
        "deduplicated_level": level,
        "attachment_count": 0,
        "deduplicated_attachments": 0,
    }


def _checked_chunks(stream: BinaryIO, expected: str) -> Iterator[bytes]:
    digest = hashlib.sha256()
    while block := stream.read(CHUNK_BYTES):
        digest.update(block)
        yield block
    if digest.hexdigest() != expected:
        raise PfoError(
            "INTEGRITY_ERROR", "Os bytes recebidos não correspondem à mensagem existente."
        )


def _walk_blob(
    base_dir: str | Path,
    profile_id: str,
    raw: BlobRecord,
) -> tuple[EmailMessage, list[_Attachment]]:
    with open_blob_stream(
        base_dir,
        profile_id=profile_id,
        blob_rel_path=raw["blob_rel_path"],
    ) as stored:
        lines = _Lines(stored)
        headers = _headers(lines)
        attachments = list(_MimeWalk(lines, base_dir, profile_id).attachments(headers))
    return headers, attachments


def _rehydrate_if_needed(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    profile_id: str,
    result: IngestionResult,
    stream: BinaryIO,
    limit: int | None,
    raw: BlobRecord | None,
) -> None:
    message_pk = result["message_pk"]
    raw_path = conn.execute(
        "SELECT blob_rel_path FROM mail_messages WHERE profile_id=? AND message_pk=?",
        (profile_id, message_pk),
    ).fetchone()[0]
    expected = conn.execute(
        """SELECT sha256, blob_rel_path, size_bytes FROM mail_attachments
           WHERE profile_id=? AND message_pk=? ORDER BY rowid""",
        (profile_id, message_pk),
    ).fetchall()
    missing = False
    for path in {raw_path, *(row[1] for row in expected)}:
        try:
            with open_blob_stream(base_dir, profile_id=profile_id, blob_rel_path=path):
                pass
        except PfoError as exc:
            if exc.code != "NOT_FOUND":
                raise
            missing = True
    if missing:
        if raw is None:
            # The wrapper raises on mismatch before the content-addressed writer publishes.
            with io.BufferedReader(
                _ChunkStream(_checked_chunks(stream, result["raw_sha256"]))
            ) as checked:
                raw = write_blob_stream(
                    base_dir, profile_id=profile_id, stream=checked, max_bytes=limit
                )
        if raw["sha256"] != result["raw_sha256"] or raw["blob_rel_path"] != raw_path:
            raise PfoError("INTEGRITY_ERROR", "A origem bruta de restauração diverge do registro.")
        _, restored = _walk_blob(base_dir, profile_id, raw)
        stored_blobs = sorted(tuple(row) for row in expected)
        received_blobs = sorted(
            (part.blob["sha256"], part.blob["blob_rel_path"], part.blob["size_bytes"])
            for part in restored
        )
        if stored_blobs != received_blobs:
            raise PfoError("INTEGRITY_ERROR", "Os anexos restaurados divergem do registro.")
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_message",
            entity_id=message_pk,
            action="BLOBS_REHYDRATED",
            actor="system",
            details={"attachment_count": len(restored)},
        )
    record_mail_audit(
        conn,
        profile_id=profile_id,
        entity_type="mail_message",
        entity_id=message_pk,
        action="DEDUPLICATED",
        actor="system",
        details={"level": result["deduplicated_level"]},
    )


def _persist_message(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    account_id: str,
    provider_msg_id: str | None,
    raw: BlobRecord,
    headers: EmailMessage,
    attachments: list[_Attachment],
) -> IngestionResult:
    message_pk, now = new_id("mmsg"), now_utc_iso()
    rfc_id = _message_id(headers, "Message-ID")
    thread = _message_id(headers, "References") or _message_id(headers, "In-Reply-To") or rfc_id
    conn.execute(
        """INSERT INTO mail_messages
        (message_pk, account_id, profile_id, provider_msg_id, raw_sha256, rfc_message_id,
         thread_key, sender_address, received_at, subject_sanitized, blob_rel_path,
         has_list_unsub, unsub_dkim_aligned, ingested_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
        (
            message_pk,
            account_id,
            profile_id,
            provider_msg_id,
            raw["sha256"],
            rfc_id,
            thread,
            _sender(headers),
            _received_date(headers, now),
            _safe_text(_header_value(headers, "Subject"), 255) or None,
            raw["blob_rel_path"],
            "List-Unsubscribe" in headers,
            now,
        ),
    )
    conn.executemany(
        """INSERT INTO mail_attachments
        (attachment_pk, message_pk, profile_id, filename_sanitized, mime_type_detected,
         size_bytes, sha256, blob_rel_path, is_encrypted_pdf, parse_status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            (
                new_id("matt"),
                message_pk,
                profile_id,
                part.filename,
                part.mime_type,
                part.blob["size_bytes"],
                part.blob["sha256"],
                part.blob["blob_rel_path"],
                part.encrypted,
                "LOCKED" if part.encrypted else "PENDING",
                now,
            )
            for part in attachments
        ),
    )
    reused = sum(part.blob["deduplicated"] for part in attachments)
    record_mail_audit(
        conn,
        profile_id=profile_id,
        entity_type="mail_message",
        entity_id=message_pk,
        action="INGESTED",
        actor="system",
        details={"attachment_count": len(attachments), "deduplicated_attachments": reused},
    )
    if reused:
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_message",
            entity_id=message_pk,
            action="DEDUPLICATED",
            actor="system",
            details={"level": 2, "attachment_count": reused},
        )
    return {
        "message_pk": message_pk,
        "raw_sha256": raw["sha256"],
        "deduplicated_level": None,
        "attachment_count": len(attachments),
        "deduplicated_attachments": reused,
    }


def _main_database_path(conn: sqlite3.Connection) -> Path | None:
    for _, name, filename in conn.execute("PRAGMA database_list"):
        if name == "main" and filename:
            return Path(filename).resolve(strict=True)
    return None


@contextmanager
def _blob_ingestion_transaction(conn: sqlite3.Connection, base_dir: str | Path) -> Iterator[None]:
    if conn.in_transaction and not blob_store_root_lock_held(base_dir):
        raise PfoError(
            "INTEGRITY_ERROR", "Uma transação externa de ingestão deve manter a trava dos blobs."
        )
    with blob_store_root_lock(base_dir):
        if (path := _main_database_path(conn)) is not None:
            register_blob_store_owner(base_dir, path)
        with transaction(conn, immediate=True):
            yield


def ingest_raw_mime_stream(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    account_id: str,
    stream: BinaryIO,
    provider_msg_id: str | None = None,
    max_message_bytes: int | None = None,
) -> IngestionResult:
    """Store original MIME bytes; parse bounded parts from the sealed, local blob.

    Duplicate checks are repeated inside the insertion transaction. Blob publication
    is independent of SQLite: an interrupted ingest can leave a reusable sealed
    blob, but never a partial message, attachment row, or audit record.
    """
    _check_account(conn, profile_id, account_id)
    if conn.in_transaction and not blob_store_root_lock_held(base_dir):
        raise PfoError(
            "INTEGRITY_ERROR", "Uma transação externa de ingestão deve manter a trava dos blobs."
        )
    if provider_msg_id is not None:
        _identifier(provider_msg_id, 512, "Identificador da mensagem no provedor inválido.")
        with _blob_ingestion_transaction(conn, base_dir):
            match = _duplicate(
                conn,
                profile_id=profile_id,
                account_id=account_id,
                provider_msg_id=provider_msg_id,
                raw_sha256=None,
            )
            if match is not None:
                _rehydrate_if_needed(
                    conn, base_dir, profile_id, match, stream, max_message_bytes, None
                )
                return match
    # Stream concurrently into an ignored temporary file. Keep the shared
    # root lease through SQLite commit, including every attachment publication.
    with ExitStack() as writer:

        def before_publish() -> None:
            writer.enter_context(_blob_ingestion_transaction(conn, base_dir))

        raw = write_blob_stream(
            base_dir,
            profile_id=profile_id,
            stream=stream,
            max_bytes=max_message_bytes,
            _before_publish=before_publish,
        )
        _check_account(conn, profile_id, account_id)
        match = _duplicate(
            conn,
            profile_id=profile_id,
            account_id=account_id,
            provider_msg_id=provider_msg_id,
            raw_sha256=raw["sha256"],
        )
        if match is not None:
            _rehydrate_if_needed(conn, base_dir, profile_id, match, stream, max_message_bytes, raw)
            if not raw["deduplicated"] and raw["sha256"] == match["raw_sha256"]:
                record_mail_audit(
                    conn,
                    profile_id=profile_id,
                    entity_type="mail_message",
                    entity_id=match["message_pk"],
                    action="MIME_REHYDRATED",
                    actor="system",
                    details={},
                )
            return match
        headers, attachments = _walk_blob(base_dir, profile_id, raw)
        return _persist_message(
            conn,
            profile_id=profile_id,
            account_id=account_id,
            provider_msg_id=provider_msg_id,
            raw=raw,
            headers=headers,
            attachments=attachments,
        )


class MailRetentionResult(TypedDict):
    messages_removed: int
    attachments_removed: int
    blobs_removed: int
    blobs_skipped: int
    failed_blob_deletions: int
    pending_blob_cleanup: int
    shared_blobs_retained: int


def _read_cleanup_queue(conn: sqlite3.Connection, profile_id: str) -> set[str]:
    row = conn.execute(
        "SELECT value FROM system_config WHERE key=?", (_CLEANUP_QUEUE_PREFIX + profile_id,)
    ).fetchone()
    if row is None:
        return set()
    try:
        paths = json.loads(row[0])
        if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
            raise ValueError()
        for path in paths:
            _relative(path, profile_id)
        return set(paths)
    except (PfoError, ValueError, TypeError, RecursionError):
        raise PfoError("INTEGRITY_ERROR", "Fila local de limpeza de blobs inválida.") from None


def _save_cleanup_queue(conn: sqlite3.Connection, profile_id: str, pending: set[str]) -> None:
    key = _CLEANUP_QUEUE_PREFIX + profile_id
    if pending:
        set_config(conn, key, json.dumps(sorted(pending), separators=(",", ":")))
    else:
        conn.execute("DELETE FROM system_config WHERE key=?", (key,))


def _has_blob_reference(
    conn: sqlite3.Connection, profile_id: str, path: str, tables: frozenset[str]
) -> bool:
    for table in _BLOB_REFERENCE_TABLES & tables:
        if table == "mail_outbox":
            row = conn.execute(
                """SELECT 1 FROM mail_outbox o, json_each(o.attachments_json) item
                WHERE o.profile_id=? AND json_extract(item.value, '$.sha256')=? LIMIT 1""",
                (profile_id, path.rsplit("/", 1)[-1]),
            ).fetchone()
        else:
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE profile_id=? AND blob_rel_path=? LIMIT 1",
                (profile_id, path),
            ).fetchone()
        if row is not None:
            return True
    return False


def _sibling_keeps_blob(sibling: Path, profile_id: str, path: str) -> bool:
    try:
        before = sibling.stat(follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_size == 0
            or getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return True
        # No immutable flag: a live WAL can contain references not in the main file.
        with closing(
            sqlite3.connect(
                sibling.as_uri() + "?mode=ro", uri=True, timeout=0, isolation_level=None
            )
        ) as other:
            other.execute("PRAGMA trusted_schema=OFF")
            other.execute("BEGIN")
            schema = other.execute(
                "SELECT name, type FROM sqlite_master WHERE name IN "
                "('mail_messages','mail_attachments','mail_outbox')"
            ).fetchall()
            if any(kind != "table" for _, kind in schema):
                return True
            tables = frozenset(name for name, _ in schema)
            referenced = _has_blob_reference(other, profile_id, path, tables)
            return referenced or not os.path.samestat(before, sibling.stat(follow_symlinks=False))
    except (OSError, sqlite3.Error, ValueError):
        # Unavailable, untrusted, or corrupt sibling: never infer exclusive ownership.
        return True


def _sibling_databases(conn: sqlite3.Connection, base_dir: str | Path) -> tuple[Path, ...]:
    main = _main_database_path(conn)
    main_stat = main.stat() if main is not None else None
    root = Path(base_dir).absolute()
    candidates: set[Path] = set()
    for path in read_blob_store_owners(base_dir):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        candidates.add(path)
    for path in root.iterdir():
        if path == main:
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode):
            continue
        # Keep the conservative legacy check for named but damaged databases.
        if path.suffix.lower() in _SQLITE_SUFFIXES:
            candidates.add(path)
        if not stat.S_ISREG(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            continue
        # In particular, an empty advisory lock file may have locked bytes
        # beyond EOF on Windows. Such a file cannot contain a SQLite header.
        if info.st_size < len(_SQLITE_HEADER):
            continue
        # WAL/SHM/journal names are valid main-database filenames, too.
        # Don't prefetch into SQLite's locked SHM byte ranges on Windows.
        with _open_local(path, buffering=0) as file:
            header = file.read(len(_SQLITE_HEADER))
        if len(header) != len(_SQLITE_HEADER):
            raise OSError("Cabeçalho de candidato mudou durante a consulta.")
        if header == _SQLITE_HEADER:
            candidates.add(path)
    siblings: list[Path] = []
    for path in sorted(candidates):
        if path == main:
            continue
        info = path.lstat()
        if main_stat is None or not os.path.samestat(info, main_stat):
            siblings.append(path)
    return tuple(siblings)


def _blob_already_gone(base_dir: str | Path, profile_id: str, path: str) -> bool:
    try:
        with open_blob_stream(base_dir, profile_id=profile_id, blob_rel_path=path):
            return False
    except PfoError as exc:
        return exc.code == "NOT_FOUND"


def _erase_message(conn: sqlite3.Connection, profile_id: str, message_pk: str) -> None:
    docs = "SELECT doc_id FROM mail_extracted_docs WHERE profile_id=? AND message_pk=?"
    conn.execute(
        f"""DELETE FROM mail_doc_conflicts WHERE profile_id=?
             AND (existing_doc_id IN ({docs}) OR incoming_doc_id IN ({docs}))""",
        (profile_id, profile_id, message_pk, profile_id, message_pk),
    )
    conn.execute(
        f"DELETE FROM mail_external_bank_refs WHERE profile_id=? AND doc_id IN ({docs})",
        (profile_id, profile_id, message_pk),
    )
    conn.execute("DELETE FROM mail_trust_assessments WHERE message_pk=?", (message_pk,))
    for table in ("mail_extracted_docs", "mail_attachments", "mail_messages"):
        conn.execute(
            f"DELETE FROM {table} WHERE profile_id=? AND message_pk=?", (profile_id, message_pk)
        )


def enforce_retention_policy(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    as_of_utc: str | datetime | None = None,
    actor: str = "human",
) -> MailRetentionResult:
    """Expire from the locally recorded ingestion time, not an untrusted MIME Date."""
    if actor != "human":
        raise PfoError("SECURITY_ERROR", "A retenção sob demanda exige autoridade humana local.")
    if conn.in_transaction:
        raise _invalid("Conclua a transação chamadora antes de executar retenção.")
    with transaction(conn, immediate=True):
        result = _expire_mail_retention_rows(conn, profile_id, as_of_utc, actor=actor)
    return _sweep_mail_retention_blobs(conn, base_dir, profile_id, result, actor=actor)


def _expire_mail_retention_rows(
    conn: sqlite3.Connection,
    profile_id: str,
    as_of_utc: str | datetime | None,
    *,
    actor: str = "human",
) -> MailRetentionResult:
    if not conn.in_transaction:
        raise _invalid("A expiração de retenção exige uma transação.")
    _profile(conn, profile_id)
    effective = parse_utc_iso(as_of_utc) if isinstance(as_of_utc, str) else as_of_utc or now_utc()
    if not isinstance(effective, datetime) or effective.utcoffset() is None:
        raise _invalid("A retenção exige uma referência temporal com fuso.")
    result: MailRetentionResult = {
        "messages_removed": 0,
        "attachments_removed": 0,
        "blobs_removed": 0,
        "blobs_skipped": 0,
        "failed_blob_deletions": 0,
        "pending_blob_cleanup": 0,
        "shared_blobs_retained": 0,
    }
    pending = _read_cleanup_queue(conn, profile_id)
    messages = conn.execute(
        """SELECT m.message_pk, m.blob_rel_path, m.ingested_at, a.retention_days
           FROM mail_messages m JOIN mail_accounts a
           ON a.account_id=m.account_id AND a.profile_id=m.profile_id WHERE m.profile_id=?""",
        (profile_id,),
    ).fetchall()
    for message_pk, raw, ingested, days in messages:
        if (effective - parse_utc_iso(ingested)).days < days:
            continue
        attachments = conn.execute(
            "SELECT blob_rel_path FROM mail_attachments WHERE profile_id=? AND message_pk=?",
            (profile_id, message_pk),
        ).fetchall()
        for path in (raw, *(row[0] for row in attachments)):
            _relative(path, profile_id)
            pending.add(path)
        result["attachments_removed"] += len(attachments)
        _erase_message(conn, profile_id, message_pk)
        result["messages_removed"] += 1
    result["pending_blob_cleanup"] = len(pending)
    if result["messages_removed"]:
        _save_cleanup_queue(conn, profile_id, pending)
        bump_db_revision(conn)
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_retention",
            entity_id=profile_id,
            action="MAIL_RETENTION_ROWS_EXPIRED",
            actor=actor,
            details=dict(result),
        )
    return result


def _sweep_mail_retention_blobs(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    profile_id: str,
    result: MailRetentionResult,
    *,
    actor: str = "human",
) -> MailRetentionResult:
    if conn.in_transaction:
        raise _invalid("A expiração deve ser confirmada antes da remoção de blobs.")
    # The expiring database records ownership before committing row deletions.
    # Share publication's lock order: root lease first and SQLite writer second.
    # Siblings cannot commit new protected references between our read and unlink.
    with blob_store_root_lock(base_dir), transaction(conn, immediate=True):
        _profile(conn, profile_id)
        pending = _read_cleanup_queue(conn, profile_id)
        remaining: set[str] = set()
        siblings: tuple[Path, ...] | None = None
        if pending:
            # Uncertain scope: retain every candidate that still exists.
            with suppress(OSError, PfoError, sqlite3.Error, ValueError):
                siblings = _sibling_databases(conn, base_dir)
        for path in sorted(pending):
            if _has_blob_reference(conn, profile_id, path, _MAIL_BLOB_TABLES):
                continue
            shared = siblings is None or any(
                _sibling_keeps_blob(sibling, profile_id, path) for sibling in siblings
            )
            if shared or _has_blob_reference(conn, profile_id, path, _OUTBOX_BLOB_TABLES):
                if _blob_already_gone(base_dir, profile_id, path):
                    continue
                remaining.add(path)
                result["blobs_skipped"] += 1
                result["shared_blobs_retained"] += 1
                continue
            try:
                result["blobs_removed"] += _remove_unreferenced_blob(
                    base_dir, profile_id=profile_id, blob_rel_path=path
                )
            except (PfoError, OSError):
                remaining.add(path)
                result["blobs_skipped"] += 1
                result["failed_blob_deletions"] += 1
        if remaining != pending:
            _save_cleanup_queue(conn, profile_id, remaining)
        result["pending_blob_cleanup"] = len(remaining)
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_retention",
            entity_id=profile_id,
            action="MAIL_RETENTION_BLOBS_CHECKED",
            actor=actor,
            details=dict(result),
        )
    return result


@contextmanager
def _open_local(path: str | Path, *, buffering: int = -1) -> Iterator[BinaryIO]:
    source = Path(path).expanduser().absolute()
    if ".." in source.parts or (
        sys.platform == "win32"
        and (source.drive.startswith("\\\\") or any(":" in part for part in source.parts[1:]))
    ):
        raise PfoError("SECURITY_ERROR", "Caminho do arquivo de e-mail não autorizado.")
    try:
        for item in (*reversed(source.parents), source):
            attributes = item.lstat()
            if stat.S_ISLNK(attributes.st_mode) or (
                getattr(attributes, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise PfoError("SECURITY_ERROR", "Links não são aceitos na ingestão local.")
        if not stat.S_ISREG(attributes.st_mode):
            raise _invalid("A origem da ingestão deve ser um arquivo regular.")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        stream = os.fdopen(os.open(source, flags), "rb", buffering=buffering)
        if not os.path.samestat(attributes, os.fstat(stream.fileno())):
            stream.close()
            raise PfoError("SECURITY_ERROR", "Arquivo de origem alterado durante a abertura.")
    except OSError as exc:
        raise _invalid("Não foi possível abrir o arquivo de e-mail local.") from exc
    with stream:
        yield stream


def ingest_eml_path(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    account_id: str,
    path: str | Path,
    provider_msg_id: str | None = None,
    max_message_bytes: int | None = None,
) -> IngestionResult:
    _check_account(conn, profile_id, account_id)
    with _open_local(path) as stream:
        return ingest_raw_mime_stream(
            conn,
            base_dir,
            profile_id=profile_id,
            account_id=account_id,
            stream=stream,
            provider_msg_id=provider_msg_id,
            max_message_bytes=max_message_bytes,
        )


def _envelope(line: _Line) -> bool:
    return (
        line.at_start
        and len(line.data) < CHUNK_BYTES
        and _MBOX_ENVELOPE.fullmatch(line.data) is not None
    )


def _mbox_message(lines: _Lines) -> Iterator[bytes]:
    while (line := lines.peek()) is not None and not _envelope(line):
        lines.take()
        yield line.data[1:] if line.at_start and _MBOX_ESCAPE.match(line.data) else line.data


def ingest_mbox_stream(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    account_id: str,
    stream: BinaryIO,
    max_message_bytes: int | None = None,
) -> Iterator[IngestionResult]:
    """Consume mboxrd incrementally. Iterate results to ingest, one message at a time."""
    _check_account(conn, profile_id, account_id)
    lines = _Lines(stream)
    while (line := lines.take()) is not None:
        if not _envelope(line):
            raise _invalid("Arquivo mbox sem delimitador de envelope válido.")
        yield ingest_raw_mime_stream(
            conn,
            base_dir,
            profile_id=profile_id,
            account_id=account_id,
            stream=io.BufferedReader(_ChunkStream(_mbox_message(lines))),
            max_message_bytes=max_message_bytes,
        )


def ingest_mbox_path(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    account_id: str,
    path: str | Path,
    max_message_bytes: int | None = None,
) -> Iterator[IngestionResult]:
    """Open a local mboxrd source and close it on exhaustion or iterator.close()."""
    _check_account(conn, profile_id, account_id)
    with _open_local(path) as stream:
        yield from ingest_mbox_stream(
            conn,
            base_dir,
            profile_id=profile_id,
            account_id=account_id,
            stream=stream,
            max_message_bytes=max_message_bytes,
        )
