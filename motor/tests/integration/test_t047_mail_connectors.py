"""Mocked Gmail, plugin compatibility and transactional checkpoints for T-047."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import sqlite3
import zipfile
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
import pytest

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import ConnectorRegistry, GmailConnector, ensure_mail_account, sync_mail_account
from pfo.mail_guard.blob_store import open_blob_stream
from pfo.mail_guard.connectors import FetchedMessage, SendResult, SentCheckResult, SyncBatch
from pfo.portability.crypto import unpack_container
from pfo.portability.exporter import export_pfo_archive
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_OWNER = "owner@fixture.invalid"
_TEST_ACCESS = "mock-bearer-never-persist-1574"
_PREFIX = "/gmail/v1/users/me"
_MESSAGE_ID = "thread@fixture.invalid"


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    with closing(connect(tmp_path / "pfo.db")) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, tmp_path


def _wire(body: str) -> bytes:
    return (
        f"From: Local fixture <sender@fixture.invalid>\r\nTo: {_OWNER}\r\n"
        f"Message-ID: <{_MESSAGE_ID}>\r\nSubject: Fixture\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n\r\n"
        f"{body}\r\n"
    ).encode()


def _raw(message_id: str, data: bytes, labels: list[str] | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": message_id,
            "raw": base64.urlsafe_b64encode(data).rstrip(b"=").decode(),
            "labelIds": labels or [],
        },
    )


@dataclass
class _MailboxFixture:
    head: str = "100"
    email: str = _OWNER
    list_response: Callable[[httpx.QueryParams], dict[str, object]] = lambda _: {
        "messages": [{"id": "a"}]
    }
    history_response: Callable[[httpx.QueryParams], httpx.Response] = lambda _: httpx.Response(
        200, json={"historyId": "100"}
    )
    status_by_message: dict[str, int] | None = None
    messages: dict[str, bytes] | None = None
    calls: list[tuple[str, httpx.QueryParams]] | None = None

    def __call__(self, req: httpx.Request) -> httpx.Response:
        assert req.url.scheme == "https" and req.url.host == "gmail.googleapis.com"
        assert req.headers["Authorization"] == "Bearer " + _TEST_ACCESS
        assert req.url.path.startswith(_PREFIX + "/")
        path = req.url.path.removeprefix(_PREFIX)
        query = req.url.params
        if self.calls is not None:
            self.calls.append((path, query))
        if path == "/profile":
            return httpx.Response(200, json={"emailAddress": self.email, "historyId": self.head})
        if path == "/messages":
            return httpx.Response(200, json=self.list_response(query))
        if path == "/history":
            return self.history_response(query)
        assert path.startswith("/messages/") and query["format"] == "raw"
        message_id = path.rsplit("/", 1)[-1]
        statuses = self.status_by_message or {}
        if message_id in statuses:
            return httpx.Response(
                statuses[message_id], json={"error": _TEST_ACCESS + " secret body"}
            )
        assert self.messages is not None
        return _raw(message_id, self.messages[message_id])


def _account(conn: sqlite3.Connection, profile: str = "PF", *, provider: str = "gmail") -> str:
    return ensure_mail_account(conn, profile_id=profile, provider=provider, email_address=_OWNER)


def _cursor(conn: sqlite3.Connection, account: str) -> str | None:
    result = conn.execute(
        "SELECT sync_cursor FROM mail_accounts WHERE account_id=?", (account,)
    ).fetchone()
    return result[0]


def _snapshot_cursor(conn: sqlite3.Connection, base: Path) -> str | None:
    archive = base / "verification.pfo"
    password = "synthetic-export-password"
    export_pfo_archive(conn, output_path=archive, passphrase=password)
    zipped, encrypted = unpack_container(archive.read_bytes(), passphrase=password)
    assert encrypted is True
    with zipfile.ZipFile(io.BytesIO(zipped)) as zf:
        assert zf.namelist() == ["manifest.json", "pfo.db"]
        manifest = json.loads(zf.read("manifest.json"))
        assert "mail_sync_cursors" in manifest["excluded_secrets"]
        db = base / "snapshot-inspection.db"
        db.write_bytes(zf.read("pfo.db"))
    with closing(sqlite3.connect(db)) as inspected:
        return inspected.execute("SELECT sync_cursor FROM mail_accounts").fetchone()[0]


def test_initial_incremental_expired_cursor_and_portability(
    bank: tuple[sqlite3.Connection, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn, base = bank
    account = _account(conn)
    prior = _wire("Mensagem original com UTF-8")
    later = _wire("Nova mensagem na mesma thread")
    calls: list[tuple[str, httpx.QueryParams]] = []
    gmail = _MailboxFixture(
        messages={"a": prior, "duplicate-content": prior, "b": later}, calls=calls
    )
    caplog.set_level(logging.DEBUG, logger="httpx")
    with closing(
        GmailConnector(lambda: _TEST_ACCESS, transport=httpx.MockTransport(gmail))
    ) as connector:
        first = sync_mail_account(
            conn, base, profile_id="PF", account_id=account, connector=connector
        )
        assert first["ingested"] == 1 and _cursor(conn, account) == "100"
        assert first["supports_sent_check"] is True and first["has_more"] is False
        assert [call[0] for call in calls] == ["/profile", "/messages", "/messages/a"]
        row = conn.execute("SELECT blob_rel_path, raw_sha256 FROM mail_messages").fetchone()
        with open_blob_stream(base, profile_id="PF", blob_rel_path=row["blob_rel_path"]) as stream:
            assert stream.read() == prior
        assert row["raw_sha256"] == hashlib.sha256(prior).hexdigest()

        def incremental(query: httpx.QueryParams) -> httpx.Response:
            assert query["startHistoryId"] == "100"
            assert query["historyTypes"] == "messageAdded"
            return httpx.Response(
                200,
                json={
                    "historyId": "145",
                    "history": [
                        {
                            "id": "125",
                            "messagesAdded": [
                                {"message": {"id": value}}
                                for value in ("a", "duplicate-content", "b")
                            ],
                            "messages": [{"id": "metadata-not-new"}],
                        }
                    ],
                },
            )

        gmail.history_response = incremental
        calls.clear()
        update = sync_mail_account(
            conn, base, profile_id="PF", account_id=account, connector=connector
        )
        assert (
            update["ingested"]
            == update["deduplicated_level_1"]
            == update["deduplicated_level_2"]
            == 1
        )
        assert update["fetched"] == 3 and _cursor(conn, account) == "145"
        assert "/messages" not in [call[0] for call in calls]
        assert conn.execute(
            "SELECT COUNT(DISTINCT rfc_message_id), COUNT(*) FROM mail_messages"
        ).fetchone()[:2] == (1, 2)

        gmail.head = "205"
        gmail.list_response = lambda _: {"messages": [{"id": "a"}, {"id": "b"}]}
        gmail.history_response = lambda _: httpx.Response(404, json={"secret": _TEST_ACCESS})
        reset = sync_mail_account(
            conn, base, profile_id="PF", account_id=account, connector=connector
        )
        assert reset["cursor_reset"] and reset["deduplicated_level_1"] == 2
        assert not reset["has_more"] and reset["ingested"] == 0
        assert _cursor(conn, account) == "205"

    assert _snapshot_cursor(conn, base) is None
    assert _cursor(conn, account) == "205"
    completed = conn.execute(
        "SELECT details_json FROM mail_audit_events WHERE action='SYNC_COMPLETED' ORDER BY rowid"
    ).fetchall()
    assert len(completed) == 3
    assert all(
        "sync_cursor" not in row[0] and "historyId" not in row[0] and _TEST_ACCESS not in row[0]
        for row in completed
    )
    assert all(value not in caplog.text for value in (_TEST_ACCESS, "startHistoryId", _MESSAGE_ID))
    for suffix in ("", "-wal"):
        db = base / ("pfo.db" + suffix)
        if db.exists():
            assert _TEST_ACCESS.encode() not in db.read_bytes()


def test_resume_bootstrap_and_history_without_skipping_page_remainder(
    bank: tuple[sqlite3.Connection, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn, base = bank
    account = _account(conn)
    ids = ("a", "b", "c", "d", "e", "f")
    calls: list[tuple[str, httpx.QueryParams]] = []

    def mailbox_list(query: httpx.QueryParams) -> dict[str, object]:
        assert query["maxResults"] == "100"
        assert query["includeSpamTrash"] == "true"
        if "pageToken" not in query:
            return {"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "page-private-A"}
        assert query["pageToken"] == "page-private-A"
        return {"messages": [{"id": "c"}]}

    def history(query: httpx.QueryParams) -> httpx.Response:
        assert query["startHistoryId"] == "100"
        if "pageToken" not in query:
            return httpx.Response(
                200,
                json={
                    "historyId": "220",
                    "nextPageToken": "page-private-B",
                    "history": [
                        {
                            "id": "140",
                            "messagesAdded": [{"message": {"id": "d"}}, {"message": {"id": "e"}}],
                        }
                    ],
                },
            )
        assert query["pageToken"] == "page-private-B"
        return httpx.Response(
            200,
            json={
                "historyId": "220",
                "history": [{"id": "200", "messagesAdded": [{"message": {"id": "f"}}]}],
            },
        )

    server = _MailboxFixture(
        messages={each: _wire(each) for each in ids},
        list_response=mailbox_list,
        history_response=history,
        calls=calls,
    )
    caplog.set_level(logging.INFO, logger="httpx")
    results = []
    cursors = []
    # A fresh connector for each call proves continuation is persisted in SQLite.
    for limit in (1, 2, 1, 1, 1):
        with closing(
            GmailConnector(lambda: _TEST_ACCESS, transport=httpx.MockTransport(server))
        ) as connector:
            results.append(
                sync_mail_account(
                    conn,
                    base,
                    profile_id="PF",
                    account_id=account,
                    connector=connector,
                    max_messages=limit,
                )
            )
        cursors.append(_cursor(conn, account))
    assert [r["ingested"] for r in results] == [1, 2, 1, 1, 1]
    assert [r["has_more"] for r in results] == [True, False, True, True, False]
    assert cursors[1] == "100" and cursors[-1] == "220"
    assert all(cursors[i] and cursors[i].startswith("gmail:v1:") for i in (0, 2, 3))
    assert [path for path, _ in calls if path.startswith("/messages/")] == [
        f"/messages/{message_id}" for message_id in ids
    ]
    assert "page-private" not in caplog.text
    assert conn.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == len(ids)


def test_network_failure_preserves_checkpoint_and_retries_safely(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = bank
    account = _account(conn)
    conn.execute("UPDATE mail_accounts SET sync_cursor='100' WHERE account_id=?", (account,))

    def incremental(_: httpx.QueryParams) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "historyId": "200",
                "history": [
                    {
                        "id": "190",
                        "messagesAdded": [{"message": {"id": "a"}}, {"message": {"id": "b"}}],
                    }
                ],
            },
        )

    server = _MailboxFixture(
        messages={"a": _wire("a"), "b": _wire("b")},
        status_by_message={"b": 503},
        history_response=incremental,
    )
    with closing(
        GmailConnector(lambda: _TEST_ACCESS, transport=httpx.MockTransport(server))
    ) as connector:
        with pytest.raises(PfoError) as unavailable:
            sync_mail_account(conn, base, profile_id="PF", account_id=account, connector=connector)
        assert unavailable.value.details == {"stage": "FETCH", "retryable": True}
        assert _TEST_ACCESS not in str(unavailable.value)
        assert _cursor(conn, account) == "100"
        assert conn.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == 0
        failed = conn.execute(
            "SELECT details_json FROM mail_audit_events WHERE action='SYNC_FAILED'"
        ).fetchone()[0]
        assert json.loads(failed) == {"fetched": 0, "retryable": True, "stage": "FETCH"}
        server.status_by_message = None
        retried = sync_mail_account(
            conn, base, profile_id="PF", account_id=account, connector=connector
        )
        assert retried["ingested"] == 2 and _cursor(conn, account) == "200"


def test_changed_message_page_replays_prefix_without_skipping(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = bank
    account = _account(conn)
    server = _MailboxFixture(
        messages={each: _wire(each) for each in ("a", "b", "new")},
        list_response=lambda _: {"messages": [{"id": "a"}, {"id": "b"}]},
    )
    with closing(
        GmailConnector(lambda: _TEST_ACCESS, transport=httpx.MockTransport(server))
    ) as connector:
        first = sync_mail_account(
            conn, base, profile_id="PF", account_id=account, connector=connector, max_messages=1
        )
        assert first["ingested"] == 1 and first["has_more"]
        server.list_response = lambda _: {"messages": [{"id": "new"}, {"id": "a"}, {"id": "b"}]}
        continued = sync_mail_account(
            conn, base, profile_id="PF", account_id=account, connector=connector
        )
        assert continued["ingested"] == 2 and continued["deduplicated_level_1"] == 1
    assert _cursor(conn, account) == "100"
    assert {row[0] for row in conn.execute("SELECT provider_msg_id FROM mail_messages")} == {
        "a",
        "b",
        "new",
    }


def test_bad_mime_rolls_back_message_rows_and_cursor(bank: tuple[sqlite3.Connection, Path]) -> None:
    conn, base = bank
    account = _account(conn)
    invalid = b"Content-Type: multipart/mixed; boundary=missing\r\n\r\nno delimiter\r\n"
    server = _MailboxFixture(
        messages={"a": _wire("a"), "b": invalid},
        list_response=lambda _: {"messages": [{"id": "a"}, {"id": "b"}]},
    )
    with (
        closing(
            GmailConnector(lambda: _TEST_ACCESS, transport=httpx.MockTransport(server))
        ) as connector,
        pytest.raises(PfoError) as bad,
    ):
        sync_mail_account(conn, base, profile_id="PF", account_id=account, connector=connector)
    assert bad.value.details == {"stage": "PERSIST", "retryable": False}
    assert _cursor(conn, account) is None
    assert conn.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == 0
    assert conn.execute("SELECT action FROM mail_audit_events").fetchall()[0][0] == "SYNC_FAILED"
    assert conn.execute("SELECT COUNT(*) FROM mail_audit_events").fetchone()[0] == 1


class _GraphStub:
    provider: Literal["ms_graph"] = "ms_graph"
    supports_sent_check = False

    def __init__(self, fetch: Callable[[str | None], SyncBatch]) -> None:
        self.fetch = fetch

    def fetch_incremental(self, cursor: str | None, *, max_results: int = 100) -> SyncBatch:
        return self.fetch(cursor)

    def send_raw_mime(self, raw_mime: bytes, *, idempotency_key: str) -> SendResult:
        raise AssertionError("sync may not call send")

    def check_sent_message(
        self,
        *,
        provider_send_id: str | None,
        rfc_message_id: str | None,
        canonical_hash: str,
    ) -> SentCheckResult:
        raise AssertionError("sync may not call check_sent_message")


def test_registry_plug_in_graph_and_dlp_boundary(bank: tuple[sqlite3.Connection, Path]) -> None:
    conn, base = bank
    account = _account(conn, "PJ", provider="ms_graph")
    delta = "https://graph.microsoft.com/v1.0/me/messages/delta?fixture-token=delta-test"
    graph = _GraphStub(
        lambda _: SyncBatch((FetchedMessage("ImmutableId-1", _wire("graph")),), delta)
    )
    gmail_fixture = _MailboxFixture(email="other@fixture.invalid", calls=[])
    with closing(
        GmailConnector(
            lambda: _TEST_ACCESS,
            transport=httpx.MockTransport(gmail_fixture),
        )
    ) as gmail:
        registry = ConnectorRegistry(gmail=gmail)
        registry.register(graph)
        assert registry.get("gmail") is gmail
        with pytest.raises(PfoError) as imap:
            registry.get("imap")
        assert imap.value.code == "VALIDATION_ERROR"
        imap_stub = _GraphStub(lambda _: SyncBatch((), None))
        imap_stub.provider = "imap"
        with pytest.raises(PfoError) as register_imap:
            registry.register(imap_stub)
        assert register_imap.value.code == "VALIDATION_ERROR"

        with pytest.raises(PfoError) as cross:
            sync_mail_account(conn, base, profile_id="PF", account_id=account, connector=graph)
        assert cross.value.details == {"code": "DLP_PROFILE_BOUNDARY"}
        wrong = _account(conn)
        with pytest.raises(PfoError) as wrong_mailbox:
            sync_mail_account(conn, base, profile_id="PF", account_id=wrong, connector=gmail)
        assert wrong_mailbox.value.code == "SECURITY_ERROR"
        assert wrong_mailbox.value.details["code"] == "DLP_PROFILE_BOUNDARY"
        assert [path for path, _ in gmail_fixture.calls or []] == ["/profile"]
        assert _cursor(conn, wrong) is None
        with pytest.raises(PfoError) as wrong_connector:
            sync_mail_account(conn, base, profile_id="PJ", account_id=account, connector=gmail)
        assert wrong_connector.value.code == "SECURITY_ERROR"

        result = sync_mail_account(
            conn, base, profile_id="PJ", account_id=account, connector=registry.get("ms_graph")
        )
        assert result["ingested"] == 1 and result["supports_sent_check"] is False
        assert _cursor(conn, account) == delta
        assert conn.execute("SELECT profile_id, provider_msg_id FROM mail_messages").fetchone()[
            :2
        ] == (
            "PJ",
            "ImmutableId-1",
        )
        assert all(
            "delta-test" not in entry[0]
            for entry in conn.execute("SELECT details_json FROM mail_audit_events")
        )


def test_concurrent_checkpoint_cannot_be_rewound(bank: tuple[sqlite3.Connection, Path]) -> None:
    conn, base = bank
    account = _account(conn, provider="ms_graph")

    def competing(old: str | None) -> SyncBatch:
        assert old is None
        with closing(connect(base / "pfo.db")) as rival:
            rival.execute(
                "UPDATE mail_accounts SET sync_cursor='winner' WHERE account_id=?", (account,)
            )
        return SyncBatch((FetchedMessage("stale-mail", _wire("stale")),), "older-result")

    with pytest.raises(PfoError) as stale:
        sync_mail_account(
            conn, base, profile_id="PF", account_id=account, connector=_GraphStub(competing)
        )
    assert stale.value.details["retryable"] is True
    assert _cursor(conn, account) == "winner"
    assert conn.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0] == 0


def test_sent_checks_require_hash_and_sent_label_and_send_is_not_replayed() -> None:
    original = _wire("outbound")
    candidate_digest = hashlib.sha256(original).hexdigest()
    sent_requests = 0
    sent_payload = original
    sent_labels = ["SENT"]
    fallback_match = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent_requests
        if request.url.path == _PREFIX + "/messages/send":
            sent_requests += 1
            post = json.loads(request.content)
            encoded = post["raw"].encode()
            assert base64.urlsafe_b64decode(encoded + b"=" * ((-len(encoded)) % 4)) == original
            assert "idempotency-key" not in request.headers
            return httpx.Response(200, json={"id": "accepted-1", "labelIds": ["SENT"]})
        if request.url.path == _PREFIX + "/messages":
            assert request.url.params["labelIds"] == "SENT"
            assert request.url.params["q"] == f"rfc822msgid:<{_MESSAGE_ID}>"
            ids = ["collision", "accepted-1"] if fallback_match else ["collision"]
            return httpx.Response(200, json={"messages": [{"id": each} for each in ids]})
        if request.url.path == _PREFIX + "/messages/collision":
            return _raw("collision", _wire("other message in same thread"), ["SENT"])
        assert request.url.path == _PREFIX + "/messages/accepted-1"
        return _raw("accepted-1", sent_payload, sent_labels)

    with closing(
        GmailConnector(lambda: _TEST_ACCESS, transport=httpx.MockTransport(handler))
    ) as connector:
        sent = connector.send_raw_mime(original, idempotency_key="outbox-1")
        assert sent.provider_send_id == "accepted-1"
        assert connector.send_raw_mime(original, idempotency_key="outbox-1") == sent
        assert sent_requests == 1
        with pytest.raises(PfoError) as changed:
            connector.send_raw_mime(_wire("changed"), idempotency_key="outbox-1")
        assert changed.value.code == "SECURITY_ERROR"
        assert sent_requests == 1

        def check(prov: str | None) -> SentCheckResult:
            return connector.check_sent_message(
                provider_send_id=prov,
                rfc_message_id=_MESSAGE_ID,
                canonical_hash=candidate_digest,
            )

        assert check(sent.provider_send_id).confirmed
        assert not check(None).confirmed
        fallback_match = True
        assert check(None) == SentCheckResult(True, sent.provider_send_id)
        sent_labels = ["INBOX"]
        assert not check(sent.provider_send_id).confirmed
        sent_labels = ["SENT"]
        sent_payload = _wire("different wire")
        assert not check(sent.provider_send_id).confirmed


def test_send_timeout_is_not_retried_and_errors_do_not_disclose_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    attempts = 0

    def timeout(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout(_TEST_ACCESS + " unwanted raw MIME", request=request)

    with closing(
        GmailConnector(lambda: _TEST_ACCESS, transport=httpx.MockTransport(timeout))
    ) as connector:
        for _ in range(2):
            with pytest.raises(PfoError) as unknown:
                connector.send_raw_mime(_wire("msg"), idempotency_key="unknown")
            assert unknown.value.details == {"outcome_unknown": True, "retryable": False}
            assert _TEST_ACCESS not in str(unknown.value) and unknown.value.__cause__ is None
    assert attempts == 1
    assert _TEST_ACCESS not in caplog.text


def test_redirect_is_not_followed_even_with_injected_client() -> None:
    hosts: list[str] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://outside.fixture.invalid/"})

    with (
        httpx.Client(transport=httpx.MockTransport(redirect), follow_redirects=True) as client,
        closing(GmailConnector(lambda: _TEST_ACCESS, client=client)) as connector,
        pytest.raises(PfoError) as refused,
    ):
        connector.fetch_incremental(None)
    assert hosts == ["gmail.googleapis.com"]
    assert refused.value.details["http_status"] == 302
    assert "outside.fixture.invalid" not in str(refused.value)


def test_canonical_hash_resolver_supports_semantic_comparison_without_relaxing_sent_check() -> None:
    original = _wire("confirmed body")
    with_added_header = b"Received: by test.fixture.invalid\r\n" + original

    def digest_payload(raw: bytes) -> str:
        return hashlib.sha256(raw.partition(b"\r\n\r\n")[2]).hexdigest()

    transport = httpx.MockTransport(lambda _: _raw("sent-fixture", with_added_header, ["SENT"]))
    with closing(
        GmailConnector(
            lambda: _TEST_ACCESS, transport=transport, canonical_hash_resolver=digest_payload
        )
    ) as connector:
        result = connector.check_sent_message(
            provider_send_id="sent-fixture",
            rfc_message_id=None,
            canonical_hash=digest_payload(original),
        )
    assert result == SentCheckResult(True, "sent-fixture")
