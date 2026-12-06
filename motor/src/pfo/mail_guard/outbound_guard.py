"""Prepare local mail drafts with profile DLP and content-bound confirmation.

This module never sends mail. A future dispatcher must verify a fresh snapshot and
send those same verified bytes, never reopen unchecked paths after verification.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict

from pfo.core.audit import new_id
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import (
    CHUNK_BYTES,
    _base,
    _directory,
    _open_regular,
    open_blob_stream,
    record_mail_audit,
)
from pfo.storage.db import transaction

_MAX_BODY_BYTES = 1024 * 1024
_MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024
_MAX_TOTAL_BYTES = 25 * 1024 * 1024
_MAX_ATTACHMENTS = 32
_MAX_RECIPIENTS = 100
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_ACCOUNT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_EMAIL = re.compile(
    r"[a-z0-9!#$%&'*+/=?^_\x60{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_\x60{|}~-]+)*"
    r"@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z",
    re.ASCII,
)
_EMAIL_TOKEN = re.compile(
    r"(?<![\w.!#$%&'*+/=?^_\x60{|}~-])[\w.!#$%&'*+/=?^_\x60{|}~-]{1,64}@[\w.-]{1,254}"
    r"(?![\w.-])"
)
_IDS = re.compile(
    r"(?<![a-z0-9])(?:"
    r"[a-z0-9]{2}[. ]?[a-z0-9]{3}[. ]?[a-z0-9]{3}[/ ]?[a-z0-9]{4}[- ]?[0-9]{2}"
    r"|[0-9]{3}[. ]?[0-9]{3}[. ]?[0-9]{3}[- ]?[0-9]{2})(?![a-z0-9])"
)
_SECRETS = (
    (
        "PRIVATE_KEY_DETECTED",
        re.compile(r"-----BEGIN [A-Z0-9 -]{0,48}PRIVATE KEY-----", re.I | re.ASCII),
    ),
    (
        "API_TOKEN_DETECTED",
        re.compile(
            r"(?<![\w-])(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}"
            r"|github_pat_[A-Za-z0-9_]{12,}|AKIA[0-9A-Z]{16}|AIza[A-Za-z0-9_-]{35}"
            r"|xox[baprs]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
            r"(?![\w-])"
            r"|\bAuthorization[\"']?[ \t]*[:=][ \t]*[\"']?Bearer[ \t]+[A-Za-z0-9._~+/\-=]+",
            re.ASCII | re.I,
        ),
    ),
    (
        "LITERAL_CREDENTIAL_DETECTED",
        re.compile(
            r"\b(?:password|passphrase|passwd|pwd|senha|credencial|credential"
            r"|client[_-]?secret|api[_-]?key|access[_-]?token|refresh[_-]?token)"
            r"[\"']?(?:[ \t]*[:=][ \t]*|>)[\"']?[^\s\"'<>;,]+",
            re.ASCII | re.I,
        ),
    ),
)

DlpStatus = Literal["PASS", "BLOCKED_PROFILE_BOUNDARY", "BLOCKED_SENSITIVE"]
OutboxPreparationState = Literal["draft", "manual_only", "aborted"]


@dataclass(frozen=True, slots=True)
class OutboundAttachment:
    """A path under the trusted base and optional upstream profile provenance."""

    path: str | Path
    source_profile_id: str | None = None


AttachmentInput = OutboundAttachment | str | Path


class DlpEvaluation(TypedDict):
    dlp_status: DlpStatus
    code: str | None
    findings: tuple[str, ...]


class PreparedOutbound(DlpEvaluation):
    outbox_id: str
    profile_id: str
    account_id: str
    state: OutboxPreparationState
    canonical_hash: str
    confirm_token: str | None


class IssuedConfirmToken(TypedDict):
    confirm_token: str
    confirm_token_hash: str


class _Recipients(TypedDict):
    to: tuple[str, ...]
    cc: tuple[str, ...]
    bcc: tuple[str, ...]


class _AttachmentDigest(TypedDict):
    filename: str
    sha256: str
    size_bytes: int


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _canonical(
    profile_id: str,
    account_id: str,
    recipients: _Recipients,
    subject: str,
    body_sha256: str,
    attachments: Sequence[_AttachmentDigest],
) -> str:
    return _sha256(
        _json(
            {
                "profile_id": profile_id,
                "account_id": account_id,
                "recipients_json": recipients,
                "subject": subject,
                "body_sha256": body_sha256,
                "attachments_with_sha256": attachments,
            }
        ).encode("ascii")
    )


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _security(code: str, message: str) -> PfoError:
    return PfoError("SECURITY_ERROR", message, details={"code": code})


def _profile(profile_id: str) -> None:
    if profile_id not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "Perfil de saída inválido.")


def _account_id(account_id: str) -> None:
    if not isinstance(account_id, str) or not _ACCOUNT_ID.fullmatch(account_id):
        raise PfoError("VALIDATION_ERROR", "Identificador de conta inválido.")


def _account(conn: sqlite3.Connection, profile_id: str, account_id: str) -> bool:
    _profile(profile_id)
    _account_id(account_id)
    require_active_context(conn, profile_id)
    row = conn.execute(
        "SELECT supports_sent_check FROM mail_accounts WHERE account_id = ? AND profile_id = ?",
        (account_id, profile_id),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Conta de saída não encontrada no perfil.")
    return bool(row[0] == 1)


def _address(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isprintable()
        or len(value) > 254
    ):
        raise PfoError("VALIDATION_ERROR", "Endereço de destinatário inválido.")
    address = value.strip().lower()
    if not _EMAIL.fullmatch(address) or address.index("@") > 64:
        raise PfoError("VALIDATION_ERROR", "Endereço de destinatário inválido.")
    return address


def _addresses(values: Sequence[str]) -> tuple[str, ...]:
    if (
        not isinstance(values, Sequence)
        or isinstance(values, str | bytes)
        or len(values) > _MAX_RECIPIENTS
    ):
        raise PfoError("VALIDATION_ERROR", "Lista de destinatários inválida.")
    return tuple(sorted({_address(value) for value in values}))


@dataclass(frozen=True, slots=True)
class _Message:
    recipients: _Recipients
    subject: str
    body: str
    body_sha256: str


def _message(
    to: Sequence[str], cc: Sequence[str], bcc: Sequence[str], subject: str, body: str
) -> _Message:
    recipients = _Recipients(to=_addresses(to), cc=_addresses(cc), bcc=_addresses(bcc))
    all_addresses = (*recipients["to"], *recipients["cc"], *recipients["bcc"])
    if not 1 <= len(all_addresses) <= _MAX_RECIPIENTS:
        raise PfoError("VALIDATION_ERROR", "Quantidade de destinatários inválida.")
    if len(set(all_addresses)) != len(all_addresses):
        raise PfoError("VALIDATION_ERROR", "Um destinatário não pode ocupar papéis distintos.")
    if (
        not isinstance(subject, str)
        or len(subject) > 998
        or (subject and not subject.isprintable())
    ):
        raise PfoError("VALIDATION_ERROR", "Assunto inválido.")
    if not isinstance(body, str) or len(body) > _MAX_BODY_BYTES:
        raise PfoError("VALIDATION_ERROR", "Corpo inválido ou acima do limite.")
    try:
        body_bytes = body.encode("utf-8")
    except UnicodeError:
        raise PfoError("VALIDATION_ERROR", "Codificação do corpo inválida.") from None
    if len(body_bytes) > _MAX_BODY_BYTES:
        raise PfoError("VALIDATION_ERROR", "Corpo acima do limite.")
    return _Message(recipients, subject, body, _sha256(body_bytes))


def _unsafe_path() -> PfoError:
    return _security("UNSAFE_ATTACHMENT_PATH", "Caminho de anexo local não autorizado.")


def _boundary() -> PfoError:
    return _security("DLP_PROFILE_BOUNDARY", "O anexo cruza a fronteira de perfil.")


def _attachment_path(
    base: Path, profile_id: str, attachment: AttachmentInput
) -> tuple[Path, Path, bool]:
    if isinstance(attachment, OutboundAttachment):
        if attachment.source_profile_id is not None:
            _profile(attachment.source_profile_id)
            if attachment.source_profile_id != profile_id:
                raise _boundary()
        path = attachment.path
    else:
        path = attachment
    if not isinstance(path, str | Path) or not str(path).isprintable():
        raise _unsafe_path()
    candidate = Path(path)
    if ".." in candidate.parts or (candidate.anchor and not candidate.is_absolute()):
        raise _unsafe_path()
    absolute = candidate if candidate.is_absolute() else base / candidate
    try:
        relative = absolute.relative_to(base)
    except ValueError:
        raise _unsafe_path() from None
    if not relative.parts or any(
        ":" in part or "\\" in part or part.endswith((" ", ".")) for part in relative.parts
    ):
        raise _unsafe_path()
    parts = [part.casefold() for part in relative.parts]
    full_parts = tuple(part.casefold() for part in absolute.parts)
    for parent, child in pairwise(full_parts):
        if parent == "blobs" and child in ("pf", "pj") and child != profile_id.lower():
            raise _boundary()
    if parts[0] == "blobs" and relative.parts[0] != "blobs":
        raise _unsafe_path()
    return absolute, relative, parts[0] == "blobs"


@contextmanager
def _local_stream(path: Path) -> Iterator[BinaryIO]:
    with _directory(path.parent, (), create=False) as (directory, fd):
        if sys.platform == "win32":
            with _open_regular(directory, fd, path.name) as stream:
                yield stream
            return
        file_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(file_fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                raise _unsafe_path()
            yield stream


@dataclass(slots=True)
class _DlpScan:
    private_ids: set[str]
    private_keys: tuple[re.Pattern[str], ...]
    private_addresses: set[str]
    boundary: set[str]
    sensitive: set[str]

    def scan(self, value: str) -> None:
        if not value:
            return
        decoded = html.unescape(value) if "&" in value else value
        for code, pattern in _SECRETS:
            if pattern.search(value) or (decoded != value and pattern.search(decoded)):
                self.sensitive.add(code)
        normalized = decoded.casefold()
        if self.private_ids and any(
            re.sub(r"[ ./-]", "", match[0]) in self.private_ids
            for match in _IDS.finditer(normalized)
        ):
            self.boundary.add("OTHER_PROFILE_TAX_ID")
        if any(pattern.search(normalized) for pattern in self.private_keys):
            self.boundary.add("OTHER_PROFILE_BUSINESS_KEY")
        if self.private_addresses and any(
            match[0].rstrip(".") in self.private_addresses
            for match in _EMAIL_TOKEN.finditer(normalized)
        ):
            self.boundary.add("OTHER_PROFILE_MAIL_ACCOUNT")

    def result(self) -> DlpEvaluation:
        findings = tuple(sorted(self.boundary | self.sensitive))
        if self.boundary:
            return {
                "dlp_status": "BLOCKED_PROFILE_BOUNDARY",
                "code": "DLP_PROFILE_BOUNDARY",
                "findings": findings,
            }
        if self.sensitive:
            return {
                "dlp_status": "BLOCKED_SENSITIVE",
                "code": "DLP_SENSITIVE_DATA",
                "findings": findings,
            }
        return {"dlp_status": "PASS", "code": None, "findings": ()}


def _private_markers(conn: sqlite3.Connection, profile_id: str) -> _DlpScan:
    ids: dict[str, set[str]] = {"PF": set(), "PJ": set()}
    keys: dict[str, set[str]] = {"PF": set(), "PJ": set()}
    addresses: dict[str, set[str]] = {"PF": set(), "PJ": set()}
    for profile, issuer, beneficiary, key in conn.execute(
        """SELECT profile_id, issuer_cnpj, beneficiary_cnpj, business_key FROM mail_extracted_docs
        WHERE profile_id IN ('PF','PJ')"""
    ):
        for value in (issuer, beneficiary):
            if isinstance(value, str):
                ids[profile].add(re.sub(r"[ ./-]", "", value.casefold()))
        if isinstance(key, str) and key:
            key = key.casefold()
            keys[profile].add(key)
            kind, _, identifier = key.partition(":")
            if kind in ("nfe", "nfce") and re.fullmatch(r"[a-z0-9]{44}", identifier):
                keys[profile].update((identifier, "nfe" + identifier))
            elif kind == "boleto" and re.fullmatch(r"[0-9]{44}", identifier):
                keys[profile].add(identifier)
    for profile, value in conn.execute(
        "SELECT profile_id, cnpj_cpf FROM mail_beneficiaries WHERE profile_id IN ('PF','PJ')"
    ):
        if isinstance(value, str):
            ids[profile].add(re.sub(r"[ ./-]", "", value.casefold()))
    for profile, value in conn.execute(
        "SELECT profile_id, email_address FROM mail_accounts WHERE profile_id IN ('PF','PJ')"
    ):
        if isinstance(value, str):
            addresses[profile].add(value.strip().casefold())
    other = "PJ" if profile_id == "PF" else "PF"
    # Build bounded regex batches. Escape all stored data before matching literal keys.
    exclusive = sorted(keys[other] - keys[profile_id], key=lambda key: (-len(key), key))
    patterns = tuple(
        re.compile(
            r"(?<![\w])(?:" + "|".join(map(re.escape, exclusive[i : i + 128])) + r")(?![\w])"
        )
        for i in range(0, len(exclusive), 128)
    )
    return _DlpScan(
        ids[other] - ids[profile_id],
        patterns,
        addresses[other] - addresses[profile_id],
        set(),
        set(),
    )


_OPAQUE_ATTACHMENT = "OPAQUE_OR_UNINSPECTABLE_ATTACHMENT"
_MIME_BY_SUFFIX = {
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".xml": "application/xml",
    ".html": "text/html",
    ".htm": "text/html",
    ".ics": "text/calendar",
    ".txt": "text/plain",
    ".text": "text/plain",
    ".csv": "text/plain",
    "": "text/plain",
}


def _attachment_mime(content: bytes, filename: str) -> str | None:
    if content[:8].startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "application/zip"
    head = content[:1024].replace(b"\x00", b"").removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if head.startswith(b"begin:vcalendar"):
        return "text/calendar"
    if head.startswith((b"<!doctype html", b"<html")):
        return "text/html"
    if head.startswith((b"<?xml", b"<!doctype")):
        return "application/xml"
    return _MIME_BY_SUFFIX.get(Path(filename).suffix.lower())


def _scan_sandbox_data(scan: _DlpScan, value: object) -> None:
    if isinstance(value, str):
        scan.scan(value)
    elif isinstance(value, list):
        for item in value:
            _scan_sandbox_data(scan, item)
    elif isinstance(value, dict):
        if value.get("dlp_opaque") is True or value.get("active_content_detected") is True:
            scan.sensitive.add(_OPAQUE_ATTACHMENT)
        if "parse_status" in value:
            data = value.get("data")
            if (
                value["parse_status"] != "PARSED"
                or not isinstance(data, dict)
                or data.get("dlp_opaque") is not False
                or (value.get("mime_type") == "application/pdf" and not data.get("text"))
            ):
                scan.sensitive.add(_OPAQUE_ATTACHMENT)
        tag, text = value.get("tag"), value.get("text")
        if isinstance(tag, str) and isinstance(text, str) and text:
            scan.scan(tag.rsplit("}", 1)[-1] + "=" + text)
        for key, item in value.items():
            if key not in {"parse_status", "mime_type", "reason"}:
                if isinstance(key, str) and isinstance(item, str):
                    scan.scan(key.rsplit("}", 1)[-1] + "=" + item)
                _scan_sandbox_data(scan, item)


def _scan_file(scan: _DlpScan, content: bytes, filename: str) -> None:
    mime = _attachment_mime(content, filename)
    if mime is None:
        scan.sensitive.add(_OPAQUE_ATTACHMENT)
        return
    if mime == "text/plain":
        try:
            text = content.decode("utf-8-sig")
        except UnicodeError:
            scan.sensitive.add(_OPAQUE_ATTACHMENT)
        else:
            scan.scan(text)
            if any(unicodedata.category(char)[0] == "C" and char not in "\t\r\n" for char in text):
                scan.sensitive.add(_OPAQUE_ATTACHMENT)
        return
    from pfo.mail_guard.sandbox_worker import run_sandbox_parse_bytes

    try:
        inspected = run_sandbox_parse_bytes(
            content, mime_type=mime, filename=filename, inspect_dlp=True
        )
    except PfoError:
        scan.sensitive.add(_OPAQUE_ATTACHMENT)
        return
    if inspected["parse_status"] != "PARSED" or inspected["mime_type"] != mime:
        scan.sensitive.add(_OPAQUE_ATTACHMENT)
        return
    _scan_sandbox_data(scan, inspected)


def _read_digest(
    stream: BinaryIO,
    limit: int,
    scan: _DlpScan | None,
    filename: str,
) -> tuple[str, int]:
    before = os.fstat(stream.fileno())
    digest = hashlib.sha256()
    content = bytearray()
    size = 0
    if before.st_size > limit:
        raise PfoError("VALIDATION_ERROR", "Anexos excedem o limite de tamanho.")
    while chunk := stream.read(CHUNK_BYTES):
        size += len(chunk)
        if size > limit:
            raise PfoError("VALIDATION_ERROR", "Anexos excedem o limite de tamanho.")
        digest.update(chunk)
        if scan is not None:
            content.extend(chunk)
    after = os.fstat(stream.fileno())
    if (size, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        after.st_size,
        after.st_size,
        after.st_mtime_ns,
        after.st_ctime_ns,
    ):
        raise _security("ATTACHMENT_CHANGED", "O anexo mudou durante a leitura.")
    if scan is not None:
        _scan_file(scan, bytes(content), filename)
    return digest.hexdigest(), size


def _attachments(
    base_dir: str | Path,
    profile_id: str,
    attachments: Sequence[AttachmentInput],
    scan: _DlpScan | None = None,
) -> list[_AttachmentDigest]:
    if (
        not isinstance(attachments, Sequence)
        or isinstance(attachments, str | bytes)
        or len(attachments) > _MAX_ATTACHMENTS
    ):
        raise PfoError("VALIDATION_ERROR", "Lista de anexos inválida.")
    base = _base(base_dir)
    paths = [_attachment_path(base, profile_id, source) for source in attachments]
    results: list[_AttachmentDigest] = []
    remaining = _MAX_TOTAL_BYTES
    for path, relative, is_blob in paths:
        if len(path.name) > 255:
            raise _unsafe_path()
        try:
            manager = (
                open_blob_stream(base, profile_id=profile_id, blob_rel_path=relative)
                if is_blob
                else _local_stream(path)
            )
            with manager as stream:
                digest, size = _read_digest(
                    stream,
                    min(remaining, _MAX_ATTACHMENT_BYTES),
                    scan,
                    path.name,
                )
        except OSError:
            raise _unsafe_path() from None
        except PfoError as exc:
            if exc.code == "SECURITY_ERROR" and not exc.details:
                raise _unsafe_path() from None
            raise
        if is_blob and not hmac.compare_digest(digest, path.name):
            raise _security("ATTACHMENT_CHANGED", "O conteúdo do blob não corresponde ao hash.")
        remaining -= size
        if scan is not None:
            scan.scan(path.name)
        results.append({"filename": path.name, "sha256": digest, "size_bytes": size})
    return results


def _scan_ownership(
    conn: sqlite3.Connection, profile_id: str, digests: Sequence[_AttachmentDigest], scan: _DlpScan
) -> None:
    hashes = tuple(sorted({item["sha256"] for item in digests}))
    if not hashes:
        return
    # A fixed maximum of 32 hashes, always passed as bound SQL parameters.
    placeholders = ",".join("?" for _ in hashes)
    scopes: dict[str, set[str]] = {digest: set() for digest in hashes}
    for digest, owner in conn.execute(
        f"""SELECT sha256, profile_id FROM mail_attachments WHERE sha256 IN ({placeholders})
        UNION SELECT raw_sha256, profile_id FROM mail_messages WHERE raw_sha256 IN ({placeholders})""",
        (*hashes, *hashes),
    ):
        scopes[digest].add(owner)
    other = "PJ" if profile_id == "PF" else "PF"
    if any(owners == {other} for owners in scopes.values()):
        scan.boundary.add("OTHER_PROFILE_ATTACHMENT_HASH")


def _evaluate(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    profile_id: str,
    message: _Message,
    attachments: Sequence[AttachmentInput],
) -> tuple[DlpEvaluation, list[_AttachmentDigest]]:
    scan = _private_markers(conn, profile_id)
    scan.scan(message.subject)
    scan.scan(message.body)
    for role in ("to", "cc", "bcc"):
        for address in message.recipients[role]:
            scan.scan(address)
    try:
        digests = _attachments(base_dir, profile_id, attachments, scan)
    except PfoError as exc:
        if exc.details.get("code") != "DLP_PROFILE_BOUNDARY":
            raise
        scan.boundary.add("OTHER_PROFILE_ATTACHMENT_SOURCE")
        return scan.result(), []
    _scan_ownership(conn, profile_id, digests, scan)
    return scan.result(), digests


def compute_outbound_canonical_hash(
    *,
    profile_id: str,
    account_id: str,
    subject: str,
    body: str,
    to: Sequence[str] = (),
    cc: Sequence[str] = (),
    bcc: Sequence[str] = (),
    attachments: Sequence[AttachmentInput] = (),
    base_dir: str | Path,
) -> str:
    """Hash the normalized envelope and fresh attachment bytes, without writing."""
    _profile(profile_id)
    _account_id(account_id)
    message = _message(to, cc, bcc, subject, body)
    digests = _attachments(base_dir, profile_id, attachments)
    return _canonical(
        profile_id, account_id, message.recipients, subject, message.body_sha256, digests
    )


# Deliberately the same algorithm and mandatory fresh reads as at preparation.
recompute_current_canonical_hash = compute_outbound_canonical_hash


def evaluate_outbound_dlp(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    account_id: str,
    subject: str,
    body: str,
    to: Sequence[str] = (),
    cc: Sequence[str] = (),
    bcc: Sequence[str] = (),
    attachments: Sequence[AttachmentInput] = (),
) -> DlpEvaluation:
    """Return category codes only, under one consistent database snapshot."""
    with transaction(conn):
        _account(conn, profile_id, account_id)
        result, _ = _evaluate(
            conn, base_dir, profile_id, _message(to, cc, bcc, subject, body), attachments
        )
    return result


def _bound_digest(outbox_id: str, profile_id: str, canonical_hash: str, token: str) -> str:
    return _sha256(f"{outbox_id}:{profile_id}:{canonical_hash}:{token}".encode())


def issue_confirm_token(
    *, outbox_id: str, profile_id: str, canonical_hash: str
) -> IssuedConfirmToken:
    _profile(profile_id)
    _account_id(outbox_id)
    if not isinstance(canonical_hash, str) or not _SHA256.fullmatch(canonical_hash):
        raise PfoError("VALIDATION_ERROR", "Hash canônico inválido.")
    token = secrets.token_urlsafe(32)
    return {
        "confirm_token": token,
        "confirm_token_hash": _bound_digest(outbox_id, profile_id, canonical_hash, token),
    }


def verify_bound_confirm_token(
    *,
    outbox_id: str,
    profile_id: str,
    current_canonical_hash: str,
    stored_canonical_hash: str,
    stored_token_hash: str | None,
    confirm_token: str | None,
) -> bool:
    """Verify binding only. Dispatch callers must also check state and fresh DLP."""
    _profile(profile_id)
    _account_id(outbox_id)
    if (
        not isinstance(current_canonical_hash, str)
        or not isinstance(stored_canonical_hash, str)
        or not _SHA256.fullmatch(current_canonical_hash)
        or not _SHA256.fullmatch(stored_canonical_hash)
        or not hmac.compare_digest(current_canonical_hash, stored_canonical_hash)
    ):
        raise _security("TOKEN_HASH_MISMATCH", "O conteúdo não corresponde ao rascunho confirmado.")
    if (
        not isinstance(confirm_token, str)
        or not _TOKEN.fullmatch(confirm_token)
        or not isinstance(stored_token_hash, str)
        or not _SHA256.fullmatch(stored_token_hash)
        or not hmac.compare_digest(
            _bound_digest(outbox_id, profile_id, current_canonical_hash, confirm_token),
            stored_token_hash,
        )
    ):
        raise _security("INVALID_CONFIRM_TOKEN", "Confirmação ausente ou inválida para o rascunho.")
    return True


def prepare_outbound_draft(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    account_id: str,
    subject: str,
    body: str,
    to: Sequence[str] = (),
    cc: Sequence[str] = (),
    bcc: Sequence[str] = (),
    attachments: Sequence[AttachmentInput] = (),
    actor: Literal["human", "agent", "system"] = "human",
) -> PreparedOutbound:
    """Persist metadata and audit atomically. Blocked drafts retain no user content."""
    message = _message(to, cc, bcc, subject, body)
    outbox_id = new_id("mout")
    with transaction(conn, immediate=True):
        supports_sent_check = _account(conn, profile_id, account_id)
        dlp, digests = _evaluate(conn, base_dir, profile_id, message, attachments)
        state: OutboxPreparationState
        token: str | None = None
        token_hash: str | None = None
        if dlp["dlp_status"] != "PASS":
            state = "aborted"
            audit_action = "OUTBOUND_DLP_BLOCKED"
            # Do not retain even the fingerprint of blocked body/subject data.
            message = _Message(_Recipients(to=(), cc=(), bcc=()), "", "", _sha256(b""))
            digests = []
        else:
            state = "draft" if supports_sent_check else "manual_only"
            audit_action = "OUTBOUND_PREPARED"
        canonical_hash = _canonical(
            profile_id,
            account_id,
            message.recipients,
            message.subject,
            message.body_sha256,
            digests,
        )
        if state == "draft":
            issued = issue_confirm_token(
                outbox_id=outbox_id, profile_id=profile_id, canonical_hash=canonical_hash
            )
            token, token_hash = issued["confirm_token"], issued["confirm_token_hash"]
        now = now_utc_iso()
        conn.execute(
            """INSERT INTO mail_outbox (
                outbox_id, account_id, profile_id, recipients_json, subject, body_sha256,
                attachments_json, canonical_hash, confirm_token_hash, dlp_status, state,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                outbox_id,
                account_id,
                profile_id,
                _json(message.recipients),
                message.subject,
                message.body_sha256,
                _json(digests),
                canonical_hash,
                token_hash,
                dlp["dlp_status"],
                state,
                now,
                now,
            ),
        )
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_outbox",
            entity_id=outbox_id,
            action=audit_action,
            actor=actor,
            details={
                "dlp_status": dlp["dlp_status"],
                "code": dlp["code"],
                "findings": dlp["findings"],
                "state": state,
            },
        )
    return {
        **dlp,
        "outbox_id": outbox_id,
        "account_id": account_id,
        "profile_id": profile_id,
        "state": state,
        "canonical_hash": canonical_hash,
        "confirm_token": token,
    }
