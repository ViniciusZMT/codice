"""Provider-neutral mail sync and the first supported provider, Gmail."""

from pfo.mail_guard.connectors.base import (
    AccountScopedFetch,
    ConnectorRegistry,
    FetchedMessage,
    MailConnector,
    Provider,
    SendResult,
    SentCheckResult,
    SyncBatch,
)
from pfo.mail_guard.connectors.gmail import GmailConnector
from pfo.mail_guard.connectors.sync import SyncResult, sync_mail_account

__all__ = [
    "AccountScopedFetch",
    "ConnectorRegistry",
    "FetchedMessage",
    "GmailConnector",
    "MailConnector",
    "Provider",
    "SendResult",
    "SentCheckResult",
    "SyncBatch",
    "SyncResult",
    "sync_mail_account",
]
