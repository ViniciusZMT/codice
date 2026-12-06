"""Gmail API adapter. Authentication is supplied in memory by the caller."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import threading
from collections.abc import Callable
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Literal
from urllib.parse import quote

import httpx

from pfo.core.errors import PfoError
from pfo.mail_guard.connectors.base import (
    MAX_BATCH_BYTES,
    MAX_CURSOR_CHARS,
    MAX_MESSAGE_BYTES,
    FetchedMessage,
    Provider,
    SendResult,
    SentCheckResult,
    SyncBatch,
    require_batch_limit,
    valid_cursor,
)

_API = "https://gmail.googleapis.com/gmail/v1/users"
_PAGE_SIZE = 100
_MAX_PAGES_PER_CALL = 20
_MAX_SENT_PAGES = 5
_MAX_SENT_CANDIDATES = 20
_MAX_SEND_KEYS = 1024
_JSON_MAX = 4 * 1024 * 1024
_RAW_JSON_MAX = ((MAX_MESSAGE_BYTES + 2) // 3) * 4 + 8192
_CURSOR_PREFIX = "gmail:v1:"
_ID = re.compile(r"[A-Za-z0-9_-]{1,256}", re.ASCII)
_HISTORY_ID = re.compile(r"[1-9][0-9]{0,19}", re.ASCII)
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+?^_=-]+@[A-Za-z0-9.-]+", re.ASCII)
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*", re.ASCII)
_RAW_ENCODING = re.compile(rb"[A-Za-z0-9_-]+={0,2}")
_DIGEST = re.compile(r"[0-9A-Fa-f]{64}", re.ASCII)
_QUIET = ContextVar("pfo_gmail_private_request", default=False)
_Mode = Literal["bootstrap", "history"]


class _MailHttpLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Stock HTTPX logs the entire query string, including cursor tokens.
        return not _QUIET.get()


_MAIL_HTTP_FILTER = _MailHttpLogFilter()


@dataclass(frozen=True, slots=True)
class _Checkpoint:
    mode: _Mode
    anchor: str
    page: str | None = field(default=None, repr=False)
    offset: int = 0
    prefix_digest: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _Page:
    message_ids: tuple[str, ...]
    next_page: str | None = field(repr=False)
    history_id: str | None = field(repr=False)


@dataclass(slots=True)
class _SendAttempt:
    digest: str
    accepted: SendResult | None = None


class _HistoryExpired(Exception):
    pass


class _SafeGmailError(PfoError):
    """Sanitized adapter errors, distinct from exceptions from a transport hook."""


def _invalid() -> _SafeGmailError:
    return _SafeGmailError(
        "INTEGRITY_ERROR", "O Gmail retornou dados inconsistentes para a operação."
    )


def _provider_error(*, status: int | None = None, retryable: bool = False) -> _SafeGmailError:
    details: dict[str, object] = {"retryable": retryable}
    if status is not None:
        details["http_status"] = status
    return _SafeGmailError(
        "INTEGRITY_ERROR", "Não foi possível concluir a operação no Gmail.", details=details
    )


def _send_unknown() -> PfoError:
    return PfoError(
        "INTEGRITY_ERROR",
        "Resultado do envio indeterminado. Confira Enviados antes de tentar novamente.",
        details={"outcome_unknown": True, "retryable": False},
    )


def _record(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _invalid()
    return value


def _list(value: object, *, limit: int) -> list[object]:
    if not isinstance(value, list) or len(value) > limit:
        raise _invalid()
    return value


def _id(value: object) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise _invalid()
    return value


def _history_id(value: object) -> str:
    if not isinstance(value, str) or not _HISTORY_ID.fullmatch(value) or int(value) > 2**64 - 1:
        raise _invalid()
    return value


def _page_token(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= 4096 or not value.isprintable():
        raise _invalid()
    return value


def _encode(state: _Checkpoint) -> str:
    compact = json.dumps(
        [state.mode, state.anchor, state.page, state.offset, state.prefix_digest],
        separators=(",", ":"),
    )
    cursor = _CURSOR_PREFIX + base64.urlsafe_b64encode(compact.encode()).decode("ascii")
    if len(cursor) > MAX_CURSOR_CHARS:
        raise _invalid()
    return cursor


def _decode(cursor: str) -> _Checkpoint:
    try:
        if not valid_cursor(cursor):
            raise ValueError()
        if not cursor.startswith(_CURSOR_PREFIX):
            return _Checkpoint("history", _history_id(cursor))
        encoded = cursor[len(_CURSOR_PREFIX) :].encode("ascii")
        parts = json.loads(base64.b64decode(encoded, altchars=b"-_", validate=True))
        if not isinstance(parts, list) or len(parts) != 5:
            raise ValueError()
        mode, anchor, page, offset, prefix = parts
        if (
            mode not in ("bootstrap", "history")
            or type(offset) is not int
            or not 0 <= offset <= 50_000
            or (offset == 0 and prefix is not None)
            or (offset != 0 and (not isinstance(prefix, str) or not _DIGEST.fullmatch(prefix)))
        ):
            raise ValueError()
        return _Checkpoint(mode, _history_id(anchor), _page_token(page), offset, prefix)
    except (PfoError, ValueError, TypeError, RecursionError, binascii.Error):
        raise PfoError("VALIDATION_ERROR", "Checkpoint do conector Gmail inválido.") from None


def _decode_raw(value: object) -> bytes:
    if not isinstance(value, str) or not 1 <= len(value) <= _RAW_JSON_MAX:
        raise _invalid()
    try:
        val = value.encode("ascii")
        if not _RAW_ENCODING.fullmatch(val):
            raise ValueError()
        padding = (-len(val)) % 4
        if val.endswith(b"=") and padding:
            raise ValueError()
        raw = base64.b64decode(val + b"=" * padding, altchars=b"-_", validate=True)
    except (UnicodeError, ValueError, binascii.Error):
        raise _invalid() from None
    if not 1 <= len(raw) <= MAX_MESSAGE_BYTES:
        raise _invalid()
    return raw


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _prefix(ids: tuple[str, ...], offset: int) -> str | None:
    if not offset:
        return None
    digest = hashlib.sha256()
    for index in range(offset):
        digest.update(ids[index].encode("ascii"))
        digest.update(b"\x00")
    return digest.hexdigest()


class GmailConnector:
    provider: Provider = "gmail"
    supports_sent_check = True

    def __init__(
        self,
        access_token_provider: Callable[[], str],
        *,
        user_id: str = "me",
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
        canonical_hash_resolver: Callable[[bytes], str] | None = None,
    ) -> None:
        if (
            not isinstance(user_id, str)
            or len(user_id) > 254
            or (user_id != "me" and not _EMAIL.fullmatch(user_id))
            or (client is not None and transport is not None)
        ):
            raise PfoError("VALIDATION_ERROR", "Configuração do conector Gmail inválida.")
        self._token_provider = access_token_provider
        self._url = f"{_API}/{quote(user_id, safe='')}"
        self._owns_client = client is None
        self._client = (
            client
            if client is not None
            else httpx.Client(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=15,
            )
        )
        # T-053 can inject its semantic canonicalizer. With none supplied, only
        # an exact wire SHA-256 is accepted; a rewritten copy is never confirmed.
        self._canonical_hash = canonical_hash_resolver or _digest
        self._sends: dict[str, _SendAttempt] = {}
        self._send_lock = threading.Lock()
        for name in (
            "httpx",
            "httpcore.connection",
            "httpcore.http11",
            "httpcore.http2",
            "httpcore.proxy",
        ):
            logging.getLogger(name).addFilter(_MAIL_HTTP_FILTER)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _token(self) -> str:
        try:
            token = self._token_provider()
            if (
                not isinstance(token, str)
                or not 1 <= len(token) <= 8192
                or not _BEARER.fullmatch(token)
            ):
                raise ValueError()
        except Exception:
            raise PfoError("SECURITY_ERROR", "Credencial Gmail indisponível ou inválida.") from None
        return token

    def _request(
        self,
        path: str,
        token: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, str] | None = None,
        allow_missing: bool = False,
        max_bytes: int = _JSON_MAX,
    ) -> dict[str, object] | None:
        request = httpx.Request(
            "POST" if body is not None else "GET",
            self._url + path,
            params=params,
            json=body,
            headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
        )
        private = _QUIET.set(True)
        try:
            with closing(
                self._client.send(request, stream=True, auth=None, follow_redirects=False)
            ) as response:
                if allow_missing and response.status_code == 404:
                    return None
                if not response.is_success:
                    status = response.status_code
                    raise _provider_error(
                        status=status, retryable=status in (408, 429) or status >= 500
                    )
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise _invalid()
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=65_536):
                    if len(data) + len(chunk) > max_bytes:
                        raise _invalid()
                    data.extend(chunk)
                return _record(json.loads(data))
        except _SafeGmailError:
            raise
        except httpx.RequestError:
            raise _provider_error(retryable=True) from None
        except Exception:
            raise _provider_error() from None
        finally:
            _QUIET.reset(private)

    def _profile(self, token: str) -> dict[str, object]:
        return self._required("/profile", token)

    def _verify_mailbox(self, token: str, expected_email: str) -> None:
        remote = self._profile(token).get("emailAddress")
        if (
            not isinstance(remote, str)
            or remote.strip().casefold() != expected_email.strip().casefold()
        ):
            raise PfoError(
                "SECURITY_ERROR",
                "A credencial Gmail não corresponde à caixa autorizada.",
                details={"code": "CONNECTOR_ACCOUNT_MISMATCH"},
            )

    def _required(
        self, path: str, token: str, *, params: dict[str, str] | None = None
    ) -> dict[str, object]:
        result = self._request(path, token, params=params)
        if result is None:
            raise _invalid()
        return result

    def _page(self, state: _Checkpoint, token: str) -> _Page:
        params = {"maxResults": str(_PAGE_SIZE)}
        if state.page is not None:
            params["pageToken"] = state.page
        if state.mode == "bootstrap":
            params["includeSpamTrash"] = "true"
            listing = self._required("/messages", token, params=params)
            ids = tuple(
                _id(_record(item).get("id"))
                for item in _list(listing.get("messages", []), limit=_PAGE_SIZE)
            )
            return _Page(ids, _page_token(listing.get("nextPageToken")), state.anchor)

        params.update(startHistoryId=state.anchor, historyTypes="messageAdded")
        response = self._request("/history", token, params=params, allow_missing=True)
        if response is None:
            raise _HistoryExpired()
        ids_list: list[str] = []
        previous = int(state.anchor)
        latest = _history_id(response.get("historyId"))
        for item in _list(response.get("history", []), limit=_PAGE_SIZE):
            record = _record(item)
            record_id = int(_history_id(record.get("id")))
            if not previous < record_id <= int(latest):
                raise _invalid()
            previous = record_id
            added = _list(record.get("messagesAdded", []), limit=50_000)
            if len(ids_list) + len(added) > 50_000:
                raise _invalid()
            ids_list.extend(
                _id(_record(_record(event).get("message")).get("id")) for event in added
            )
        if int(latest) < int(state.anchor):
            raise _invalid()
        return _Page(tuple(ids_list), _page_token(response.get("nextPageToken")), latest)

    def _raw(
        self,
        message_id: str,
        token: str,
        *,
        allow_missing: bool = False,
    ) -> tuple[bytes, tuple[str, ...]] | None:
        payload = self._request(
            f"/messages/{_id(message_id)}",
            token,
            params={"format": "raw", "fields": "id,raw,labelIds"},
            allow_missing=allow_missing,
            max_bytes=_RAW_JSON_MAX,
        )
        if payload is None:
            return None
        if _id(payload.get("id")) != message_id:
            raise _invalid()
        labels = tuple(_id(label) for label in _list(payload.get("labelIds", []), limit=1000))
        return _decode_raw(payload.get("raw")), labels

    def _fetch(self, state: _Checkpoint, token: str, limit: int, *, reset: bool) -> SyncBatch:
        messages: list[FetchedMessage] = []
        seen_ids: set[str] = set()
        seen_pages: set[str | None] = {state.page}
        total = 0

        def another(checkpoint: _Checkpoint) -> SyncBatch:
            return SyncBatch(
                tuple(messages), _encode(checkpoint), cursor_reset=reset, has_more=True
            )

        for _ in range(_MAX_PAGES_PER_CALL):
            page = self._page(state, token)
            offset = state.offset
            if (
                offset > len(page.message_ids)
                or _prefix(page.message_ids, offset) != state.prefix_digest
            ):
                # The page changed since the previous read. Replay it instead
                # of applying a stale offset; ingestion deduplicates the prefix.
                offset = 0
            for at in range(offset, len(page.message_ids)):
                message_id = page.message_ids[at]
                if message_id in seen_ids:
                    continue
                if len(messages) >= limit:
                    return another(
                        replace(state, offset=at, prefix_digest=_prefix(page.message_ids, at))
                    )
                fetched = self._raw(message_id, token)
                if fetched is None:
                    raise _invalid()
                raw, _labels = fetched
                if total + len(raw) > MAX_BATCH_BYTES:
                    return another(
                        replace(state, offset=at, prefix_digest=_prefix(page.message_ids, at))
                    )
                total += len(raw)
                messages.append(FetchedMessage(message_id, raw))
                seen_ids.add(message_id)
            if page.next_page is None:
                return SyncBatch(tuple(messages), page.history_id, cursor_reset=reset)
            if page.next_page in seen_pages:
                raise _invalid()
            seen_pages.add(page.next_page)
            state = replace(state, page=page.next_page, offset=0, prefix_digest=None)
            if len(messages) >= limit:
                return another(state)
        return another(state)

    def _fetch_for(
        self,
        cursor: str | None,
        *,
        max_results: int,
        expected_email: str | None,
    ) -> SyncBatch:
        limit = require_batch_limit(max_results)
        state = _decode(cursor) if cursor is not None else None
        # Read one credential per operation; the profile check and message
        # fetches cannot silently switch to a different account midway.
        token = self._token()
        profile = self._profile(token) if expected_email is not None or state is None else None
        if expected_email is not None:
            remote = profile.get("emailAddress") if profile is not None else None
            if not isinstance(remote, str) or remote.casefold() != expected_email.casefold():
                raise PfoError(
                    "SECURITY_ERROR",
                    "A credencial Gmail não corresponde à conta autorizada.",
                    details={"code": "DLP_PROFILE_BOUNDARY"},
                )
        if state is None:
            if profile is None:
                raise _invalid()
            state = _Checkpoint("bootstrap", _history_id(profile.get("historyId")))
        try:
            return self._fetch(state, token, limit, reset=False)
        except _HistoryExpired:
            # Re-anchor before listing. Changes during any paged full sync are
            # picked up from this anchor after its last page is committed.
            fresh = self._profile(token)
            if expected_email is not None and fresh.get("emailAddress", "") != (
                profile.get("emailAddress") if profile is not None else None
            ):
                raise PfoError(
                    "SECURITY_ERROR", "A conta Gmail mudou durante a sincronização."
                ) from None
            state = _Checkpoint("bootstrap", _history_id(fresh.get("historyId")))
            return self._fetch(state, token, limit, reset=True)

    def fetch_incremental(self, cursor: str | None, *, max_results: int = 100) -> SyncBatch:
        return self._fetch_for(cursor, max_results=max_results, expected_email=None)

    def fetch_for_account(
        self,
        *,
        email_address: str,
        cursor: str | None,
        max_results: int = 100,
    ) -> SyncBatch:
        return self._fetch_for(cursor, max_results=max_results, expected_email=email_address)

    def send_raw_mime(self, raw_mime: bytes, *, idempotency_key: str) -> SendResult:
        """Low-level transport; Outbox uses the account-scoped entry point."""
        return self._send(raw_mime, idempotency_key=idempotency_key, expected_email=None)

    def send_for_account(
        self, raw_mime: bytes, *, email_address: str, idempotency_key: str
    ) -> SendResult:
        return self._send(raw_mime, idempotency_key=idempotency_key, expected_email=email_address)

    def _send(
        self,
        raw_mime: bytes,
        *,
        idempotency_key: str,
        expected_email: str | None,
    ) -> SendResult:
        if not isinstance(raw_mime, bytes) or not 1 <= len(raw_mime) <= MAX_MESSAGE_BYTES:
            raise PfoError("VALIDATION_ERROR", "MIME bruto fora dos limites de envio.")
        if (
            not isinstance(idempotency_key, str)
            or not 1 <= len(idempotency_key) <= 256
            or not idempotency_key.isprintable()
        ):
            raise PfoError("VALIDATION_ERROR", "Chave de idempotência inválida.")
        key = _digest(idempotency_key.encode())
        wanted = _digest(raw_mime)
        token = None
        if expected_email is not None:
            token = self._token()
            self._verify_mailbox(token, expected_email)
            key = _digest((expected_email.strip().casefold() + ":" + key).encode())
        with self._send_lock:
            if attempt := self._sends.get(key):
                if not hmac.compare_digest(attempt.digest, wanted):
                    raise PfoError(
                        "SECURITY_ERROR", "A chave de envio já está vinculada a outro MIME."
                    )
                if attempt.accepted is not None:
                    return attempt.accepted
                raise _send_unknown()
            if len(self._sends) >= _MAX_SEND_KEYS:
                raise PfoError("INTEGRITY_ERROR", "Limite de estados locais de envio atingido.")
            attempt = self._sends[key] = _SendAttempt(wanted)

        try:
            if token is None:
                token = self._token()
        except PfoError:
            with self._send_lock:
                del self._sends[key]
            raise
        try:
            body = {"raw": base64.urlsafe_b64encode(raw_mime).rstrip(b"=").decode("ascii")}
            response = self._request("/messages/send", token, body=body)
            if response is None:
                raise _invalid()
            sent = SendResult(_id(response.get("id")))
        except PfoError as exc:
            if exc.details.get("http_status") in (400, 401, 403, 404, 413, 422, 429):
                with self._send_lock:
                    del self._sends[key]
                raise
            # Gmail does not provide a deduplication key for POST /messages/send.
            # A transport timeout or unclear response must never trigger a retry.
            raise _send_unknown() from None
        with self._send_lock:
            attempt.accepted = sent
        return sent

    def _sent_matches(self, raw: tuple[bytes, tuple[str, ...]], expected: str) -> bool:
        payload, labels = raw
        if "SENT" not in labels:
            return False
        try:
            digest = self._canonical_hash(payload)
            return (
                isinstance(digest, str)
                and bool(_DIGEST.fullmatch(digest))
                and hmac.compare_digest(digest.lower(), expected)
            )
        except Exception:
            raise PfoError(
                "INTEGRITY_ERROR", "A cópia em Enviados não pôde ser validada."
            ) from None

    def check_sent_message(
        self,
        *,
        provider_send_id: str | None,
        rfc_message_id: str | None,
        canonical_hash: str,
    ) -> SentCheckResult:
        return self._check_sent(
            provider_send_id=provider_send_id,
            rfc_message_id=rfc_message_id,
            canonical_hash=canonical_hash,
            expected_email=None,
        )

    def check_sent_for_account(
        self,
        *,
        email_address: str,
        provider_send_id: str | None,
        rfc_message_id: str | None,
        canonical_hash: str,
    ) -> SentCheckResult:
        return self._check_sent(
            provider_send_id=provider_send_id,
            rfc_message_id=rfc_message_id,
            canonical_hash=canonical_hash,
            expected_email=email_address,
        )

    def _check_sent(
        self,
        *,
        expected_email: str | None,
        provider_send_id: str | None,
        rfc_message_id: str | None,
        canonical_hash: str,
    ) -> SentCheckResult:
        if not isinstance(canonical_hash, str) or not _DIGEST.fullmatch(canonical_hash):
            raise PfoError("VALIDATION_ERROR", "Hash de conferência em Enviados inválido.")
        if provider_send_id is None and rfc_message_id is None:
            return SentCheckResult(False)
        expected = canonical_hash.lower()
        token = self._token()
        if expected_email is not None:
            self._verify_mailbox(token, expected_email)
        if provider_send_id is not None:
            raw = self._raw(provider_send_id, token, allow_missing=True)
            if raw is not None:
                return (
                    SentCheckResult(True, provider_send_id)
                    if self._sent_matches(raw, expected)
                    else SentCheckResult(False)
                )
        if rfc_message_id is None:
            return SentCheckResult(False)
        if not isinstance(rfc_message_id, str) or len(rfc_message_id) > 254:
            raise PfoError("VALIDATION_ERROR", "Message-ID inválido para consulta de Enviados.")
        candidate = rfc_message_id.removeprefix("<").removesuffix(">")
        if not _EMAIL.fullmatch(candidate):
            raise PfoError("VALIDATION_ERROR", "Message-ID inválido para consulta de Enviados.")

        params = {
            "labelIds": "SENT",
            "q": f"rfc822msgid:<{candidate}>",
            "maxResults": str(_MAX_SENT_CANDIDATES),
        }
        checked: set[str] = set()
        pages: set[str] = set()
        match = None
        for _ in range(_MAX_SENT_PAGES):
            response = self._required("/messages", token, params=params)
            for item in _list(response.get("messages", []), limit=_MAX_SENT_CANDIDATES):
                message_id = _id(_record(item).get("id"))
                if message_id in checked:
                    continue
                checked.add(message_id)
                if len(checked) > _MAX_SENT_CANDIDATES:
                    return SentCheckResult(False)
                raw = self._raw(message_id, token, allow_missing=True)
                if raw is not None and self._sent_matches(raw, expected):
                    if match is not None:
                        return SentCheckResult(False)
                    match = message_id
            page = _page_token(response.get("nextPageToken"))
            if page is None:
                return SentCheckResult(match is not None, match)
            if page in pages:
                raise _invalid()
            pages.add(page)
            params["pageToken"] = page
        return SentCheckResult(False)
