"""TC-049/050B outbox invariants, with no live mail transport."""

from __future__ import annotations

import base64
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from typing import TypedDict

import httpx
import pytest

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import (
    abort_outbox_draft,
    commit_outbound_send,
    ensure_mail_account,
    get_outbox_entry,
    make_outbox_sent_hash_resolver,
    prepare_outbound_draft,
    reconcile_outbox_with_sent,
    upsert_local_beneficiary,
)
from pfo.mail_guard.connectors.base import Provider, SendResult, SentCheckResult, SyncBatch
from pfo.mail_guard.connectors.gmail import GmailConnector
from pfo.mail_guard.outbound_guard import PreparedOutbound
from pfo.storage.db import connect, transaction
from pfo.storage.migrator import apply_migrations

# These identities and contents are synthetic. MockTransport never opens a socket.
_BODY = "Conteúdo exato e privado\r\nlinha\núltimo byte"
_TO = ("target@example.test",)
_CC = ("copy@example.test",)
_BCC = ("blind@example.test",)
_SUBJECT = "Fechamento de março"
_BYTES = "anexo íntegro de conferência\n".encode()
_MAILBOX = "finance@example.test"
_SENT_ID = "gmail-sent-fixture"
_TEST_ACCESS = "offline-mock-value"


@dataclass(frozen=True)
class _Store:
    conn: sqlite3.Connection
    root: Path
    account: str

    def draft(self, *, attachment: Path | None = None, body: str = _BODY) -> PreparedOutbound:
        return prepare_outbound_draft(
            self.conn,
            self.root,
            profile_id="PF",
            account_id=self.account,
            to=_TO,
            cc=_CC,
            bcc=_BCC,
            subject=_SUBJECT,
            body=body,
            attachments=() if attachment is None else (attachment,),
        )

    def actions(self, draft: PreparedOutbound) -> list[str]:
        return [
            row[0]
            for row in self.conn.execute(
                "SELECT action FROM mail_audit_events WHERE entity_id=? ORDER BY rowid",
                (draft["outbox_id"],),
            )
        ]

    def state(self, draft: PreparedOutbound) -> str:
        return get_outbox_entry(self.conn, profile_id="PF", outbox_id=draft["outbox_id"])["state"]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[_Store]:
    with closing(connect(tmp_path / "pfo.db")) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        account = ensure_mail_account(
            conn,
            profile_id="PF",
            email_address=_MAILBOX,
            provider="gmail",
            supports_sent_check=True,
        )
        yield _Store(conn, tmp_path, account)


class _Connector:
    provider: Provider = "gmail"

    def __init__(self, *, supports: bool = True) -> None:
        self.supports_sent_check = supports
        self.sends = 0
        self.checks = 0
        self.send_error: Exception | None = None
        self.check_error: Exception | None = None
        self.confirmed = False

    def fetch_incremental(self, cursor: str | None, *, max_results: int = 100) -> SyncBatch:
        raise AssertionError("Outbox não sincroniza mensagens")

    def send_raw_mime(self, raw_mime: bytes, *, idempotency_key: str) -> SendResult:
        self.sends += 1
        if self.send_error is not None:
            raise self.send_error
        return SendResult(_SENT_ID)

    def check_sent_message(
        self, *, provider_send_id: str | None, rfc_message_id: str | None, canonical_hash: str
    ) -> SentCheckResult:
        self.checks += 1
        if self.check_error is not None:
            raise self.check_error
        return SentCheckResult(self.confirmed, _SENT_ID if self.confirmed else None)

    def send_for_account(
        self, raw_mime: bytes, *, email_address: str, idempotency_key: str
    ) -> SendResult:
        assert email_address == _MAILBOX
        return self.send_raw_mime(raw_mime, idempotency_key=idempotency_key)

    def check_sent_for_account(
        self,
        *,
        email_address: str,
        provider_send_id: str | None,
        rfc_message_id: str | None,
        canonical_hash: str,
    ) -> SentCheckResult:
        assert email_address == _MAILBOX
        return self.check_sent_message(
            provider_send_id=provider_send_id,
            rfc_message_id=rfc_message_id,
            canonical_hash=canonical_hash,
        )


class _Options(TypedDict):
    profile_id: str
    outbox_id: str
    confirm_token: str | None
    to: tuple[str, ...]
    cc: tuple[str, ...]
    bcc: tuple[str, ...]
    subject: str
    body: str


def _options(draft: PreparedOutbound) -> _Options:
    return {
        "profile_id": "PF",
        "outbox_id": draft["outbox_id"],
        "confirm_token": draft["confirm_token"],
        "to": _TO,
        "cc": _CC,
        "bcc": _BCC,
        "subject": _SUBJECT,
        "body": _BODY,
    }


def _encoded(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _mime(raw: bytes) -> EmailMessage:
    parsed = BytesParser(policy=default).parsebytes(raw)
    assert isinstance(parsed, EmailMessage)
    return parsed


def test_gmail_end_to_end_uses_committed_claim_and_exact_memory_snapshot(
    store: _Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pfo.mail_guard import outbox

    attachment = store.root / "comprovante março.txt"
    attachment.write_bytes(_BYTES)
    draft = store.draft(attachment=attachment)
    canonical_hash = draft["canonical_hash"]
    resolver = make_outbox_sent_hash_resolver(profile_id="PF", account_id=store.account)
    network: list[str] = []
    sent: list[bytes] = []
    openings = []
    original_open = outbox._local_stream

    def counted_open(path: Path) -> object:
        openings.append(path)
        return original_open(path)

    monkeypatch.setattr(outbox, "_local_stream", counted_open)

    def handler(request: httpx.Request) -> httpx.Response:
        assert not store.conn.in_transaction
        if request.url.path.endswith("/profile"):
            assert request.method == "GET"
            return httpx.Response(200, json={"emailAddress": _MAILBOX})
        network.append(request.method)
        with closing(connect(store.root / "pfo.db")) as observer:
            entry = get_outbox_entry(observer, profile_id="PF", outbox_id=draft["outbox_id"])
            assert entry["state"] == ("dispatching" if request.method == "POST" else "accepted")
            assert (
                observer.execute(
                    "SELECT confirm_token_hash FROM mail_outbox WHERE outbox_id=?",
                    (draft["outbox_id"],),
                ).fetchone()[0]
                is None
            )
            if request.method == "POST":
                # Concurrent/re-entrant submit sees a committed state even on
                # another connection, without calling the provider a second time.
                with pytest.raises(PfoError) as replay:
                    commit_outbound_send(
                        observer,
                        store.root,
                        connector=gmail,
                        attachments=[attachment],
                        **_options(draft),
                    )
                assert replay.value.details["code"] == "OUTBOX_NOT_DISPATCHABLE"
                attachment.write_bytes(b"replaced-after-authorization")
                assert request.url.path.endswith("/messages/send")
                wire = json.loads(request.content)["raw"]
                raw = base64.urlsafe_b64decode(wire + "=" * (-len(wire) % 4))
                sent.append(raw)
                mime = _mime(raw)
                assert mime["Message-ID"] == entry["rfc_message_id"]
                assert entry["outbox_id"] in mime["Message-ID"]
                assert canonical_hash[:16] in mime["Message-ID"]
                assert mime["From"] == "finance@example.test"
                assert mime["To"] == _TO[0]
                assert mime["Cc"] == _CC[0]
                assert mime["Bcc"] == _BCC[0]
                body = mime.get_body(preferencelist=("plain",))
                assert body is not None
                assert body.get_payload(decode=True) == _BODY.encode()
                part = next(mime.iter_attachments())
                assert part.get_filename() == attachment.name
                assert part.get_payload(decode=True) == _BYTES
                assert resolver(raw) == canonical_hash
                return httpx.Response(200, json={"id": _SENT_ID})
        assert request.url.path.endswith("/" + _SENT_ID)
        assert request.url.params["format"] == "raw"
        return httpx.Response(
            200,
            json={
                "id": _SENT_ID,
                "labelIds": ["SENT"],
                "raw": _encoded(b"X-Provider-Fixture: added\r\n" + sent[0]),
            },
        )

    with closing(
        GmailConnector(
            lambda: _TEST_ACCESS,
            transport=httpx.MockTransport(handler),
            canonical_hash_resolver=resolver,
        )
    ) as gmail:
        result = commit_outbound_send(
            store.conn,
            store.root,
            connector=gmail,
            attachments=[attachment],
            **_options(draft),
        )
        assert result["state"] == "confirmed-in-sent"
        assert not result["reconcile_required"]
        assert result["provider_send_id"] == _SENT_ID
        with pytest.raises(PfoError) as replay:
            commit_outbound_send(store.conn, store.root, connector=gmail, **_options(draft))
        assert replay.value.details["code"] == "OUTBOX_NOT_DISPATCHABLE"
        assert (
            reconcile_outbox_with_sent(
                store.conn,
                profile_id="PF",
                outbox_id=draft["outbox_id"],
                connector=gmail,
            )["state"]
            == "confirmed-in-sent"
        )
    assert network == ["POST", "GET"]
    assert openings == [attachment]
    assert store.actions(draft) == [
        "OUTBOUND_PREPARED",
        "OUTBOX_DISPATCHING",
        "OUTBOX_ACCEPTED",
        "OUTBOX_CONFIRMED_IN_SENT",
    ]
    assert draft["confirm_token"] is not None
    sql = "\n".join(store.conn.iterdump())
    assert draft["confirm_token"] not in sql and _BODY not in sql and _TEST_ACCESS not in sql


def test_changed_attachment_aborts_without_network_and_bad_token_preserves_draft(
    store: _Store,
) -> None:
    path = store.root / "bound.txt"
    path.write_bytes(b"abcdef")
    draft = store.draft(attachment=path)
    connector = _Connector()
    path.write_bytes(b"abcdeX")
    args = _options(draft)
    args["confirm_token"] = "A" * 43
    with pytest.raises(PfoError) as wrong:
        commit_outbound_send(
            store.conn, store.root, connector=connector, attachments=[path], **args
        )
    assert wrong.value.details == {"code": "INVALID_CONFIRM_TOKEN"}
    assert store.state(draft) == "draft"

    with pytest.raises(PfoError) as changed:
        commit_outbound_send(
            store.conn,
            store.root,
            connector=connector,
            attachments=[path],
            **_options(draft),
        )
    assert changed.value.code == "SECURITY_ERROR"
    assert changed.value.details == {"code": "TOKEN_HASH_MISMATCH"}
    assert store.state(draft) == "aborted"
    assert store.conn.execute("SELECT confirm_token_hash FROM mail_outbox").fetchone()[0] is None
    assert store.actions(draft) == ["OUTBOUND_PREPARED", "OUTBOX_ABORTED_HASH_MISMATCH"]
    assert (connector.sends, connector.checks) == (0, 0)


@pytest.mark.parametrize("capability", ["account", "connector", "disabled-after-prepare"])
def test_tc049_manual_only_is_persisted_and_never_reaches_transport(
    store: _Store, capability: str
) -> None:
    if capability == "account":
        store.conn.execute("UPDATE mail_accounts SET supports_sent_check=0")
    draft = store.draft()
    if capability == "disabled-after-prepare":
        store.conn.execute("UPDATE mail_accounts SET supports_sent_check=0")
    connector = _Connector(supports=capability != "connector")
    with pytest.raises(PfoError) as failure:
        commit_outbound_send(store.conn, store.root, connector=connector, **_options(draft))
    assert failure.value.details == {"code": "OUTBOX_MANUAL_ONLY"}
    assert store.state(draft) == "manual_only"
    assert store.conn.execute("SELECT confirm_token_hash FROM mail_outbox").fetchone()[0] is None
    assert store.actions(draft) == ["OUTBOUND_PREPARED", "OUTBOX_MANUAL_ONLY_BLOCKED"]
    assert (connector.sends, connector.checks) == (0, 0)
    assert (
        abort_outbox_draft(
            store.conn,
            profile_id="PF",
            outbox_id=draft["outbox_id"],
        )["state"]
        == "aborted"
    )


def test_gmail_timeout_then_correlation_in_sent_never_reposts(store: _Store) -> None:
    draft = store.draft()
    entry = get_outbox_entry(store.conn, profile_id="PF", outbox_id=draft["outbox_id"])
    resolver = make_outbox_sent_hash_resolver(profile_id="PF", account_id=store.account)
    calls: list[str] = []
    provider_copy: list[str] = []
    exists_in_sent = False

    def handler(request: httpx.Request) -> httpx.Response:
        assert not store.conn.in_transaction
        if request.url.path.endswith("/profile"):
            assert request.method == "GET"
            return httpx.Response(200, json={"emailAddress": _MAILBOX})
        if request.method == "POST":
            calls.append("POST")
            assert store.state(draft) == "dispatching"
            provider_copy.append(json.loads(request.content)["raw"])
            raise httpx.ReadTimeout("private-provider-response-fixture", request=request)
        if request.url.path.endswith("/messages"):
            calls.append("FIND")
            assert request.url.params["labelIds"] == "SENT"
            assert request.url.params["q"] == f"rfc822msgid:{entry['rfc_message_id']}"
            return httpx.Response(
                200, json={"messages": [{"id": _SENT_ID}] if exists_in_sent else []}
            )
        calls.append("READ")
        return httpx.Response(
            200, json={"id": _SENT_ID, "labelIds": ["SENT"], "raw": provider_copy[0]}
        )

    for phase in ("timeout", "reconcile"):
        # Simulate restart: durable SQLite state, no connector process-local cache.
        with closing(
            GmailConnector(
                lambda: _TEST_ACCESS,
                transport=httpx.MockTransport(handler),
                canonical_hash_resolver=resolver,
            )
        ) as gmail:
            if phase == "timeout":
                with pytest.raises(PfoError) as uncertain:
                    commit_outbound_send(store.conn, store.root, connector=gmail, **_options(draft))
                assert uncertain.value.details == {
                    "code": "OUTBOX_OUTCOME_UNKNOWN_RECONCILE_REQUIRED",
                    "state": "outcome-unknown",
                    "reconcile_required": True,
                }
                assert "private-provider-response-fixture" not in str(uncertain.value)
                assert store.state(draft) == "outcome-unknown"
                assert calls == ["POST"]
                continue
            with pytest.raises(PfoError) as blocked:
                commit_outbound_send(store.conn, store.root, connector=gmail, **_options(draft))
            assert blocked.value.code == "CONFLICT_ERROR"
            assert blocked.value.details["code"] == "OUTBOX_OUTCOME_UNKNOWN_RECONCILE_REQUIRED"
            assert calls == ["POST"]
            not_found = reconcile_outbox_with_sent(
                store.conn,
                profile_id="PF",
                outbox_id=draft["outbox_id"],
                connector=gmail,
            )
            assert not_found["state"] == "outcome-unknown"
            assert not_found["human_decision_required"] and not_found["reconcile_required"]
            exists_in_sent = True
            found = reconcile_outbox_with_sent(
                store.conn,
                profile_id="PF",
                outbox_id=draft["outbox_id"],
                connector=gmail,
            )
            assert found["state"] == "confirmed-in-sent"
            assert found["provider_send_id"] == _SENT_ID
    assert calls == ["POST", "FIND", "FIND", "READ"]
    assert store.actions(draft) == [
        "OUTBOUND_PREPARED",
        "OUTBOX_DISPATCHING",
        "OUTBOX_OUTCOME_UNKNOWN",
        "OUTBOX_BLIND_RETRY_BLOCKED",
        "OUTBOX_RECONCILE_NOT_FOUND",
        "OUTBOX_RECONCILED_IN_SENT",
    ]


def test_scoped_and_human_only_operations_reject_before_transport(store: _Store) -> None:
    draft = store.draft()
    connector = _Connector()
    options = _options(draft)
    with pytest.raises(PfoError) as err:
        commit_outbound_send(
            store.conn,
            store.root,
            connector=connector,
            **{**options, "profile_id": "PJ"},
        )
    assert err.value.code == "NOT_FOUND"
    for action in (get_outbox_entry, abort_outbox_draft):
        with pytest.raises(PfoError) as err:
            action(store.conn, profile_id="PJ", outbox_id=draft["outbox_id"])
        assert err.value.code == "NOT_FOUND"
    with pytest.raises(PfoError) as err:
        reconcile_outbox_with_sent(
            store.conn,
            profile_id="PJ",
            outbox_id=draft["outbox_id"],
            connector=connector,
        )
    assert err.value.code == "NOT_FOUND"
    with pytest.raises(PfoError) as err:
        commit_outbound_send(store.conn, store.root, connector=connector, actor="agent", **options)
    assert err.value.details["code"] == "OUTBOX_HUMAN_REQUIRED"
    with pytest.raises(PfoError) as err:
        abort_outbox_draft(store.conn, profile_id="PF", outbox_id=draft["outbox_id"], actor="agent")
    assert err.value.details["code"] == "OUTBOX_HUMAN_REQUIRED"
    connector.provider = "ms_graph"
    with pytest.raises(PfoError) as err:
        commit_outbound_send(store.conn, store.root, connector=connector, **options)
    assert err.value.details["code"] == "OUTBOX_PROVIDER_MISMATCH"
    assert store.state(draft) == "draft"
    assert (connector.sends, connector.checks) == (0, 0)


def test_outer_transaction_refused_before_claim(store: _Store) -> None:
    draft = store.draft()
    connector = _Connector()
    with transaction(store.conn):
        with pytest.raises(PfoError) as err:
            commit_outbound_send(store.conn, store.root, connector=connector, **_options(draft))
        assert err.value.details["code"] == "OUTBOX_OPEN_TRANSACTION"
    assert store.state(draft) == "draft"
    assert (connector.sends, connector.checks) == (0, 0)


def test_rechecks_dlp_for_unchanged_bytes_when_registry_changes(store: _Store) -> None:
    alpha_id = "12.ABC.345/01DE-35"
    path = store.root / "referencia.xml"
    path.write_text(f"<CNPJ>{alpha_id}</CNPJ>", encoding="utf-8")
    draft = store.draft(attachment=path)
    assert draft["dlp_status"] == "PASS"
    upsert_local_beneficiary(store.conn, profile_id="PJ", name="Exclusivo PJ", cnpj_cpf=alpha_id)
    connector = _Connector()
    with pytest.raises(PfoError) as err:
        commit_outbound_send(
            store.conn,
            store.root,
            connector=connector,
            attachments=[path],
            **_options(draft),
        )
    assert err.value.details["code"] == "DLP_PROFILE_BOUNDARY"
    assert alpha_id not in str(err.value)
    assert store.state(draft) == "aborted"
    assert store.actions(draft) == ["OUTBOUND_PREPARED", "OUTBOUND_DLP_BLOCKED"]
    assert (connector.sends, connector.checks) == (0, 0)


def test_bad_sent_copy_and_get_failure_never_resend(store: _Store) -> None:
    draft = store.draft()
    sent: list[bytes] = []
    attempts: list[str] = []
    use_original = False
    get_down = False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/profile"):
            assert request.method == "GET"
            return httpx.Response(200, json={"emailAddress": _MAILBOX})
        attempts.append(request.method)
        if request.method == "POST":
            wire = json.loads(request.content)["raw"]
            sent.append(base64.urlsafe_b64decode(wire + "=" * (-len(wire) % 4)))
            return httpx.Response(200, json={"id": _SENT_ID})
        if get_down:
            return httpx.Response(503)
        raw = sent[0]
        if not use_original:
            mail = _mime(raw)
            del mail["Bcc"]
            raw = mail.as_bytes()
        return httpx.Response(
            200, json={"id": _SENT_ID, "labelIds": ["SENT"], "raw": _encoded(raw)}
        )

    resolver = make_outbox_sent_hash_resolver(profile_id="PF", account_id=store.account)
    with closing(
        GmailConnector(
            lambda: _TEST_ACCESS,
            canonical_hash_resolver=resolver,
            transport=httpx.MockTransport(handler),
        )
    ) as gmail:
        result = commit_outbound_send(store.conn, store.root, connector=gmail, **_options(draft))
        assert result["state"] == "accepted"
        assert result["reconcile_required"]
        get_down = True
        outcome = reconcile_outbox_with_sent(
            store.conn,
            profile_id="PF",
            outbox_id=draft["outbox_id"],
            connector=gmail,
        )
        assert outcome["state"] == "accepted"
        assert not outcome["human_decision_required"]
        get_down = False
        use_original = True
        assert (
            reconcile_outbox_with_sent(
                store.conn,
                profile_id="PF",
                outbox_id=draft["outbox_id"],
                connector=gmail,
            )["state"]
            == "confirmed-in-sent"
        )
    assert attempts == ["POST", "GET", "GET", "GET"]
    assert "OUTBOX_RECONCILE_UNAVAILABLE" in store.actions(draft)


def test_human_can_archive_uncertainty_without_transport_retry(store: _Store) -> None:
    draft = store.draft()
    connector = _Connector()
    connector.send_error = TimeoutError("synthetic-network-timeout")
    with pytest.raises(PfoError):
        commit_outbound_send(store.conn, store.root, connector=connector, **_options(draft))
    assert store.state(draft) == "outcome-unknown"
    result = abort_outbox_draft(store.conn, profile_id="PF", outbox_id=draft["outbox_id"])
    assert result["state"] == "aborted"
    assert store.actions(draft)[-1] == "OUTBOX_ABORTED"
    with pytest.raises(PfoError) as err:
        commit_outbound_send(store.conn, store.root, connector=connector, **_options(draft))
    assert err.value.details["code"] == "OUTBOX_NOT_DISPATCHABLE"
    assert (connector.sends, connector.checks) == (1, 0)
