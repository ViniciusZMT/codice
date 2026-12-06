"""Small provider-neutral contracts for on-demand mail sync and sent checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol, cast, runtime_checkable

from pfo.core.errors import PfoError

Provider = Literal["gmail", "ms_graph", "offline_eml"]
MAX_PAGE_RESULTS = 500
MAX_MESSAGE_BYTES = 50 * 1024 * 1024
MAX_BATCH_BYTES = 64 * 1024 * 1024
MAX_CURSOR_CHARS = 8192
_PROVIDERS = frozenset({"gmail", "ms_graph", "offline_eml"})


@dataclass(frozen=True, slots=True)
class FetchedMessage:
    provider_msg_id: str
    raw_mime: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class SyncBatch:
    messages: tuple[FetchedMessage, ...]
    next_cursor: str | None = field(repr=False)
    cursor_reset: bool = False
    has_more: bool = False


@dataclass(frozen=True, slots=True)
class SendResult:
    provider_send_id: str


@dataclass(frozen=True, slots=True)
class SentCheckResult:
    confirmed: bool
    provider_send_id: str | None = None


class MailConnector(Protocol):
    @property
    def provider(self) -> Provider: ...

    @property
    def supports_sent_check(self) -> bool: ...

    def fetch_incremental(self, cursor: str | None, *, max_results: int = 100) -> SyncBatch: ...

    def send_raw_mime(self, raw_mime: bytes, *, idempotency_key: str) -> SendResult: ...

    def check_sent_message(
        self, *, provider_send_id: str | None, rfc_message_id: str | None, canonical_hash: str
    ) -> SentCheckResult: ...


@runtime_checkable
class AccountScopedFetch(Protocol):
    """Optional capability: verify the remote mailbox using the same credential as the fetch."""

    def fetch_for_account(
        self, *, email_address: str, cursor: str | None, max_results: int = 100
    ) -> SyncBatch: ...


@runtime_checkable
class AccountScopedDelivery(Protocol):
    """Bind the provider call and authenticated mailbox check to one credential."""

    def send_for_account(
        self, raw_mime: bytes, *, email_address: str, idempotency_key: str
    ) -> SendResult: ...

    def check_sent_for_account(
        self,
        *,
        email_address: str,
        provider_send_id: str | None,
        rfc_message_id: str | None,
        canonical_hash: str,
    ) -> SentCheckResult: ...


def require_provider(provider: object) -> Provider:
    if isinstance(provider, str) and provider.lower() == "imap":
        raise PfoError("VALIDATION_ERROR", "IMAP não é suportado pelo Mail Guard v4.0.")
    if not isinstance(provider, str) or provider not in _PROVIDERS:
        raise PfoError("VALIDATION_ERROR", "Provedor de e-mail inválido.")
    return cast(Provider, provider)


def require_batch_limit(value: int) -> int:
    if type(value) is not int or not 1 <= value <= MAX_PAGE_RESULTS:
        raise PfoError("VALIDATION_ERROR", "O limite de mensagens deve ser um inteiro de 1 a 500.")
    return value


def valid_cursor(cursor: object) -> bool:
    return cursor is None or (
        isinstance(cursor, str) and 1 <= len(cursor) <= MAX_CURSOR_CHARS and cursor.isprintable()
    )


class ConnectorRegistry:
    """Register configured connector instances without introducing provider branches in sync."""

    def __init__(self, *, gmail: MailConnector | None = None) -> None:
        self._connectors: dict[Provider, MailConnector] = {}
        if gmail is not None:
            if require_provider(gmail.provider) != "gmail":
                raise PfoError("VALIDATION_ERROR", "O conector padrão deve ser Gmail.")
            self.register(gmail)

    def register(self, connector: MailConnector) -> None:
        provider = require_provider(connector.provider)
        if type(connector.supports_sent_check) is not bool:
            raise PfoError("VALIDATION_ERROR", "Capacidade de checagem de Enviados inválida.")
        if provider in self._connectors:
            raise PfoError("VALIDATION_ERROR", "Provedor já registrado nesta instância.")
        self._connectors[provider] = connector

    def get(self, provider: str) -> MailConnector:
        key = require_provider(provider)
        connector = self._connectors.get(key)
        if connector is None:
            raise PfoError("NOT_FOUND", "Não há conector configurado para este provedor.")
        return connector
