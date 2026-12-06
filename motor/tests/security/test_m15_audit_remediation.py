"""M15 negative and positive regression tests. All mail and transports are synthetic."""

from __future__ import annotations

import io
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from email.message import EmailMessage
from email.policy import SMTP
from functools import partial
from pathlib import Path
from threading import Event, get_ident
from typing import Any, BinaryIO

import httpx
import pytest
from pypdf import PdfWriter
from pypdf.annotations import Text
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from pfo.cli import dispatch
from pfo.core.clock import now_utc_iso
from pfo.core.confirmation import (
    HUMAN_APPROVAL_SECRET_ENV,
    compute_human_approval_proof,
    human_approval_secret_fingerprint,
    require_human_approval_proof,
)
from pfo.core.contexts import init_system, set_config
from pfo.core.errors import PfoError
from pfo.mail_guard import blob_store, ingestion
from pfo.mail_guard.blob_store import list_profile_blob_rel_paths, read_blob_path
from pfo.mail_guard.connectors import sync as mail_sync
from pfo.mail_guard.connectors.base import FetchedMessage, SendResult, SentCheckResult, SyncBatch
from pfo.mail_guard.connectors.gmail import GmailConnector
from pfo.mail_guard.connectors.sync import sync_mail_account
from pfo.mail_guard.ingestion import (
    enforce_retention_policy,
    ensure_mail_account,
    ingest_raw_mime_stream,
)
from pfo.mail_guard.outbound_guard import prepare_outbound_draft
from pfo.mail_guard.outbox import (
    commit_outbound_send,
    make_outbox_sent_hash_resolver,
    reconcile_outbox_with_sent,
)
from pfo.mail_guard.reconciler import upsert_local_beneficiary
from pfo.mail_guard.sandbox_worker import run_sandbox_parse_bytes
from pfo.mcp import server as mcp_server
from pfo.portability import exporter, importer
from pfo.portability.crypto import unpack_container
from pfo.portability.exporter import export_pfo_archive
from pfo.portability.importer import restore_pfo_archive
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_TAX_ID = "12ABC34501DE35"
_PASS = "synthetic-archive-passphrase-only"
_TO = ("recipient@example.test",)
_SUBJECT = "Mensagem de conferência"
_BODY = "Conteúdo sintético de conferência"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[Path, sqlite3.Connection, dict[str, str]]]:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        accounts = {
            profile: ensure_mail_account(
                conn,
                profile_id=profile,
                email_address=f"{profile.lower()}@example.test",
                provider="gmail",
                supports_sent_check=True,
            )
            for profile in ("PF", "PJ")
        }
        yield path, conn, accounts


def _draft(conn: sqlite3.Connection, root: Path, account: str, **kwargs: Any) -> dict[str, Any]:
    return dict(
        prepare_outbound_draft(
            conn,
            root,
            profile_id="PF",
            account_id=account,
            to=_TO,
            subject=_SUBJECT,
            body=_BODY,
            **kwargs,
        )
    )


def _send(
    conn: sqlite3.Connection, root: Path, draft: dict[str, Any], gmail: GmailConnector
) -> dict[str, Any]:
    return dict(
        commit_outbound_send(
            conn,
            root,
            connector=gmail,
            profile_id="PF",
            outbox_id=draft["outbox_id"],
            confirm_token=draft["confirm_token"],
            to=_TO,
            subject=_SUBJECT,
            body=_BODY,
        )
    )


def _state(conn: sqlite3.Connection, draft: dict[str, Any]) -> str:
    return str(
        conn.execute(
            "SELECT state FROM mail_outbox WHERE outbox_id=?",
            (draft["outbox_id"],),
        ).fetchone()[0]
    )


def _actions(conn: sqlite3.Connection, draft: dict[str, Any]) -> list[str]:
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT action FROM mail_audit_events WHERE entity_id=? ORDER BY rowid",
            (draft["outbox_id"],),
        )
    ]


def _gmail(account: str, handler: Any, key: Any) -> GmailConnector:
    return GmailConnector(
        key,
        transport=httpx.MockTransport(handler),
        canonical_hash_resolver=make_outbox_sent_hash_resolver(profile_id="PF", account_id=account),
    )


def test_m15_mailbox_mismatch_blocks_send_and_sent_check(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    path, conn, accounts = db
    wrong = _draft(conn, path.parent, accounts["PF"])
    outstanding = _draft(conn, path.parent, accounts["PF"])
    conn.execute(
        "UPDATE mail_outbox SET state='accepted', provider_send_id='accepted-id', confirm_token_hash=NULL WHERE outbox_id=?",
        (outstanding["outbox_id"],),
    )
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.method == "GET" and request.url.path.endswith("/profile")
        return httpx.Response(200, json={"emailAddress": "pj@example.test"})

    with closing(_gmail(accounts["PF"], handler, lambda: "fixture-pj")) as gmail:
        with pytest.raises(PfoError) as sending:
            _send(conn, path.parent, wrong, gmail)
        with pytest.raises(PfoError) as checking:
            reconcile_outbox_with_sent(
                conn,
                profile_id="PF",
                outbox_id=outstanding["outbox_id"],
                connector=gmail,
            )
    for failure in (sending, checking):
        assert failure.value.code == "SECURITY_ERROR"
        assert failure.value.details == {"code": "CONNECTOR_ACCOUNT_MISMATCH"}
    assert len(calls) == 2
    assert _state(conn, wrong) == "aborted"
    assert _state(conn, outstanding) == "accepted"
    assert (
        _actions(conn, wrong)[-1]
        == _actions(conn, outstanding)[-1]
        == "OUTBOX_CONNECTOR_ACCOUNT_BLOCKED"
    )


class _Interruption(BaseException):
    """Inert stand-in for a process stopping between POST and state persistence."""


@pytest.mark.parametrize("provider_received", [True, False])
def test_m15_dispatching_recovery_never_sends_again(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
    provider_received: bool,
) -> None:
    path, conn, accounts = db
    draft = _draft(conn, path.parent, accounts["PF"])
    credentials = iter(("fixture-send", "fixture-recovery"))
    calls: list[tuple[str, str]] = []
    sent_bytes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.headers["Authorization"]))
        endpoint = request.url.path
        if endpoint.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "PF@EXAMPLE.TEST"})
        if request.method == "POST":
            with closing(connect(path)) as observer:
                assert _state(observer, draft) == "dispatching"
                with pytest.raises(PfoError) as in_flight:
                    reconcile_outbox_with_sent(
                        observer,
                        profile_id="PF",
                        outbox_id=draft["outbox_id"],
                        connector=connector,
                    )
                assert in_flight.value.details["code"] == "OUTBOX_DISPATCH_ACTIVE"
            if provider_received:
                sent_bytes.append(json.loads(request.content)["raw"])
            raise _Interruption()
        if endpoint.endswith("/messages"):
            return httpx.Response(
                200, json={"messages": [{"id": "recovered-mail"}]} if sent_bytes else {}
            )
        return httpx.Response(
            200,
            json={
                "id": "recovered-mail",
                "raw": sent_bytes[0],
                "labelIds": ["SENT"],
            },
        )

    with closing(_gmail(accounts["PF"], handler, lambda: next(credentials))) as connector:
        with pytest.raises(_Interruption):
            _send(conn, path.parent, draft, connector)
        assert _state(conn, draft) == "dispatching"
        after = reconcile_outbox_with_sent(
            conn,
            profile_id="PF",
            outbox_id=draft["outbox_id"],
            connector=connector,
        )
        with pytest.raises(PfoError):
            _send(conn, path.parent, draft, connector)
    assert calls[:2] == [("GET", "Bearer fixture-send"), ("POST", "Bearer fixture-send")]
    assert all(
        method == "GET" and token == "Bearer fixture-recovery" for method, token in calls[2:]
    )
    assert after["state"] == ("confirmed-in-sent" if provider_received else "outcome-unknown")
    assert _actions(conn, draft)[-1] in {
        "OUTBOX_RECONCILED_IN_SENT" if provider_received else "OUTBOX_BLIND_RETRY_BLOCKED"
    }
    if not provider_received:
        assert "OUTBOX_DISPATCHING_RECONCILED_UNKNOWN" in _actions(conn, draft)


def _mime(subject: str, attachment: bytes | None = None) -> bytes:
    message = EmailMessage(policy=SMTP)
    message["From"] = "fixture@example.test"
    message["Subject"] = subject
    message.set_content("corpo sintético")
    if attachment is not None:
        message.add_attachment(attachment, maintype="text", subtype="plain", filename="data.txt")
    return message.as_bytes()


def _ingest(
    conn: sqlite3.Connection,
    root: Path,
    accounts: dict[str, str],
    content: bytes,
    profile: str = "PF",
    provider_id: str | None = None,
) -> str:
    return ingest_raw_mime_stream(
        conn,
        root,
        profile_id=profile,
        account_id=accounts[profile],
        stream=io.BytesIO(content),
        provider_msg_id=provider_id,
    )["message_pk"]


class _SyncFixture:
    provider = "gmail"
    supports_sent_check = True

    def __init__(self, provider_id: str, content: bytes) -> None:
        self.batch = SyncBatch((FetchedMessage(provider_id, content),), "fixture-next-cursor")

    def fetch_incremental(self, cursor: str | None, *, max_results: int = 100) -> SyncBatch:
        return self.batch

    def send_raw_mime(self, raw_mime: bytes, *, idempotency_key: str) -> SendResult:
        raise AssertionError("sync nunca envia")

    def check_sent_message(self, **kwargs: Any) -> SentCheckResult:
        raise AssertionError("sync nunca verifica envio")


@pytest.mark.parametrize("level", [1, 2])
def test_m15_restore_resync_rehydrates_only_exact_blobs(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
    level: int,
) -> None:
    path, conn, accounts = db
    raw = _mime("Documento existente", b"attachment-bytes")
    message = _ingest(conn, path.parent, accounts, raw, provider_id="provider-old")
    old_raw = conn.execute(
        "SELECT blob_rel_path FROM mail_messages WHERE message_pk=?", (message,)
    ).fetchone()[0]
    attachment = conn.execute("SELECT blob_rel_path FROM mail_attachments").fetchone()[0]
    conn.execute(
        "UPDATE mail_accounts SET sync_cursor='previous-cursor' WHERE account_id=?",
        (accounts["PF"],),
    )
    backup = path.with_name("hydrate.pfo")
    export_pfo_archive(conn, output_path=backup, passphrase=_PASS)
    target = path.parent / "fresh" / "pfo.db"
    restore_pfo_archive(target_db_path=target, input_path=backup, passphrase=_PASS)
    assert {entry.name for entry in (target.parent / "blobs").iterdir()} == {
        ".blob_store.lock",
        ".blob_store_owners.json",
    }
    assert blob_store.read_blob_store_owners(target.parent) == {target.resolve()}
    assert not list(list_profile_blob_rel_paths(target.parent, profile_id="PF"))
    with closing(connect(target)) as restored:
        curse = "SELECT sync_cursor FROM mail_accounts WHERE account_id=?"
        assert restored.execute(curse, (accounts["PF"],)).fetchone()[0] is None
        with pytest.raises(PfoError) as mismatch:
            sync_mail_account(
                restored,
                target.parent,
                profile_id="PF",
                account_id=accounts["PF"],
                connector=_SyncFixture("provider-old", _mime("Mensagem diferente")),
            )
        assert mismatch.value.code == "INTEGRITY_ERROR"
        assert restored.execute(curse, (accounts["PF"],)).fetchone()[0] is None
        assert not (target.parent / old_raw).exists()
        counts = sync_mail_account(
            restored,
            target.parent,
            profile_id="PF",
            account_id=accounts["PF"],
            connector=_SyncFixture("provider-old" if level == 1 else "provider-renamed", raw),
        )
        assert counts[f"deduplicated_level_{level}"] == 1
        assert counts["ingested"] == 0
        assert restored.execute("SELECT message_pk FROM mail_messages").fetchone()[0] == message
        assert restored.execute("SELECT COUNT(*) FROM mail_attachments").fetchone()[0] == 1
        assert (
            read_blob_path(target.parent, profile_id="PF", blob_rel_path=old_raw).read_bytes()
            == raw
        )
        assert (
            read_blob_path(target.parent, profile_id="PF", blob_rel_path=attachment).read_bytes()
            == b"attachment-bytes"
        )
        assert restored.execute(curse, (accounts["PF"],)).fetchone()[0] == "fixture-next-cursor"


def test_m15_cli_privilege_requires_fresh_human_proof(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, conn, accounts = db
    msg = _ingest(conn, path.parent, accounts, _mime("Documento fiscal"))
    conn.execute(
        """INSERT INTO mail_extracted_docs
           (doc_id, profile_id, message_pk, doc_type, issuer_cnpj, amount_cents, recommended_action,
            payload_json, created_at) VALUES ('doc-pf','PF',?,'NFE_XML',?,100,'manual-triage','{}',?)""",
        (msg, _TAX_ID, now_utc_iso()),
    )
    file = path.parent / "approve.json"
    file.write_text(
        json.dumps(
            {
                "account_id": accounts["PF"],
                "subject": _SUBJECT,
                "body": _BODY,
                "to": _TO,
            }
        ),
        encoding="utf-8",
    )
    commands = [
        ("beneficiary", "add", "--name", "Titular de teste", "--cnpj-cpf", _TAX_ID),
        (
            "reconcile",
            "--doc",
            "doc-pf",
            "--bank-ref",
            "fixture-dda",
            "--bank-beneficiary-cnpj",
            _TAX_ID,
            "--bank-amount-cents",
            "100",
        ),
        ("send", "prepare", "--draft", str(file)),
    ]
    key = secrets.token_hex(32)
    anchor = path.parent / "isolated-fixture.sha256"
    anchor.write_text(human_approval_secret_fingerprint(key), encoding="ascii")
    monkeypatch.setenv(HUMAN_APPROVAL_SECRET_ENV, key)
    monkeypatch.setattr(
        "pfo.core.confirmation.require_human_approval_proof",
        partial(require_human_approval_proof, trust_anchor_path=anchor),
    )
    for command in commands:
        argv = ["mail-guard", *command, "--profile", "PF", "--db", str(path)]
        for flags in ([], ["--human-approval-proof", "0" * 64]):
            denied, rc = dispatch([*argv, *flags])
            assert rc and denied.error and denied.error.code == "SECURITY_ERROR"
            assert not denied.data
    for table in ("mail_beneficiaries", "mail_external_bank_refs", "mail_outbox"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0

    for command in commands:
        argv = ["mail-guard", *command, "--profile", "PF", "--db", str(path)]
        response, rc = dispatch([*argv, "--approval-challenge"])
        assert not rc
        challenge = response.data["approval_challenge"]
        proof = compute_human_approval_proof(
            key,
            token=challenge["challenge_id"],
            context_id=challenge["context_id"],
            db_revision=challenge["db_revision"],
            target_id=challenge["target_id"],
            params_hash=challenge["params_hash"],
        )
        ok, rc = dispatch([*argv, "--human-approval-proof-stdin"], stdin_text=proof)
        assert not rc and ok.ok
        if command[0] == "reconcile":
            assert ok.data["external_confirmation"] == "BANK_CONFIRMED"
        if command[0] == "send":
            assert ok.data["confirm_token"]
        reused, rc = dispatch([*argv, "--human-approval-proof-stdin"], stdin_text=proof)
        assert rc and reused.error and reused.error.code == "SECURITY_ERROR"


@pytest.mark.parametrize("legacy", [False, True])
def test_m15_snapshots_cannot_reactivate_any_pending_send(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
) -> None:
    path, conn, accounts = db
    pending = _draft(conn, path.parent, accounts["PF"])
    dispatching = _draft(conn, path.parent, accounts["PF"])
    accepted = _draft(conn, path.parent, accounts["PF"])
    conn.execute(
        "UPDATE mail_outbox SET state='dispatching' WHERE outbox_id=?", (dispatching["outbox_id"],)
    )
    conn.execute(
        "UPDATE mail_outbox SET state='accepted' WHERE outbox_id=?", (accepted["outbox_id"],)
    )
    token = "cnf_marker_that_must_not_enter_snapshot"
    conn.execute(
        """INSERT INTO confirmation_tokens(token, operation, target_id, params_hash, expires_at, created_at)
           VALUES (?, 'fixture.operation', 'fixture', 'hash', '2099-01-01T00:00:00Z', ?)""",
        (token, now_utc_iso()),
    )
    backup = path.with_name("fixture.pfo")
    if legacy:
        monkeypatch.setattr("pfo.portability.exporter._sanitize_mail_snapshot", lambda _: None)
    export_pfo_archive(conn, output_path=backup, passphrase=_PASS)
    if not legacy:
        payload, _ = unpack_container(backup.read_bytes(), passphrase=_PASS)
        with zipfile.ZipFile(io.BytesIO(payload)) as packed:
            inner = packed.read("pfo.db")
        snapshot = path.with_name("snapshot-copy.sqlite")
        snapshot.write_bytes(inner)
        assert token.encode() not in inner
        with closing(sqlite3.connect(snapshot)) as exported:
            assert exported.execute("SELECT COUNT(*) FROM confirmation_tokens").fetchone()[0] == 0
            assert (
                exported.execute(
                    "SELECT COUNT(*) FROM mail_outbox WHERE confirm_token_hash IS NOT NULL"
                ).fetchone()[0]
                == 0
            )
            assert _state(exported, pending) == "aborted"
            assert _state(exported, dispatching) == _state(exported, accepted) == "outcome-unknown"
    assert _state(conn, pending) == "draft"
    assert conn.execute("SELECT COUNT(*) FROM confirmation_tokens").fetchone()[0] == 1
    target = path.parent / "restored" / "pfo.db"
    restore_pfo_archive(target_db_path=target, input_path=backup, passphrase=_PASS)
    with closing(connect(target)) as restored:
        assert restored.execute("SELECT COUNT(*) FROM confirmation_tokens").fetchone()[0] == 0
        assert (
            restored.execute(
                "SELECT COUNT(*) FROM mail_outbox WHERE confirm_token_hash IS NOT NULL"
            ).fetchone()[0]
            == 0
        )
        assert _state(restored, pending) == "aborted"
        assert _state(restored, dispatching) == _state(restored, accepted) == "outcome-unknown"

        def no_transport(_: httpx.Request) -> httpx.Response:
            raise AssertionError("não transmite sem nova autorização")

        with closing(_gmail(accounts["PF"], no_transport, lambda: "fixture-token")) as gmail:
            for draft, code in (
                (pending, "OUTBOX_NOT_DISPATCHABLE"),
                (dispatching, "OUTBOX_OUTCOME_UNKNOWN_RECONCILE_REQUIRED"),
                (accepted, "OUTBOX_OUTCOME_UNKNOWN_RECONCILE_REQUIRED"),
            ):
                with pytest.raises(PfoError) as rejected:
                    _send(restored, target.parent, draft, gmail)
                assert rejected.value.details["code"] == code


def _pdf(text: str, *, encrypted: bool = False, feature: str = "") -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=400)
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject(
                {
                    NameObject("/F1"): DictionaryObject(
                        {
                            NameObject("/Type"): NameObject("/Font"),
                            NameObject("/Subtype"): NameObject("/Type1"),
                            NameObject("/BaseFont"): NameObject("/Helvetica"),
                        }
                    )
                }
            )
        }
    )
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 14 Tf 20 350 Td ({text}) Tj ET".encode())
    page.replace_contents(stream)
    page.compress_content_streams()
    if feature == "image":
        image = DecodedStreamObject()
        image.set_data(b"\x80")
        image.update(
            {
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(1),
                NameObject("/Height"): NumberObject(1),
                NameObject("/ColorSpace"): NameObject("/DeviceGray"),
                NameObject("/BitsPerComponent"): NumberObject(8),
            }
        )
        page["/Resources"][NameObject("/XObject")] = DictionaryObject(
            {NameObject("/FixtureImage"): writer._add_object(image)}
        )
    elif feature == "embedded":
        writer.add_attachment("text.txt", b"Benign fixture bytes")
    elif feature == "active":
        writer.root_object[NameObject("/OpenAction")] = DictionaryObject(
            {NameObject("/S"): NameObject("/Named"), NameObject("/N"): NameObject("/FirstPage")}
        )
    elif feature == "annotation":
        writer.add_annotation(0, Text(rect=(10, 10, 30, 30), text="Benign annotation"))
    elif feature == "uninspected-stream":
        extra_stream = DecodedStreamObject()
        extra_stream.set_data(b"Opaque fixture bytes")
        writer.root_object[NameObject("/FixtureStream")] = writer._add_object(extra_stream)
    if encrypted:
        writer.encrypt("fixture-only-password")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _zip(content: bytes, name: str = "plain.txt") -> bytes:
    return _zip_members({name: content})


def _zip_members(contents: dict[str | zipfile.ZipInfo, bytes], *, comment: bytes = b"") -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.comment = comment
        for name, content in contents.items():
            archive.writestr(name, content)
    return output.getvalue()


@pytest.mark.parametrize("extension", ["pdf", "zip"])
@pytest.mark.parametrize("kind", ["foreign", "secret", "clean"])
def test_m15_dlp_inspects_internal_pdf_and_zip_text(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
    extension: str,
    kind: str,
) -> None:
    path, conn, accounts = db
    upsert_local_beneficiary(conn, profile_id="PJ", cnpj_cpf=_TAX_ID, name="Beneficiário sintético")
    content, status = {
        "foreign": ("12.ABC.345/01DE-35", "BLOCKED_PROFILE_BOUNDARY"),
        "secret": ("ghp_fixture_0123456789012345_dummy", "BLOCKED_SENSITIVE"),
        "clean": ("Relatorio sem conteudo protegido", "PASS"),
    }[kind]
    target = path.parent / f"attachment.{extension}"
    target.write_bytes(_pdf(content) if extension == "pdf" else _zip(content.encode()))
    assert content.encode() not in target.read_bytes()
    prepared = _draft(conn, path.parent, accounts["PF"], attachments=[target])
    assert prepared["dlp_status"] == status
    if kind != "clean":
        assert prepared["state"] == "aborted" and prepared["confirm_token"] is None
        assert content not in repr(prepared) and content not in "\n".join(conn.iterdump())
    else:
        assert prepared["state"] == "draft" and prepared["confirm_token"]


@pytest.mark.parametrize("kind", ["locked", "binary", "zip-opaque", "corrupt"])
def test_m15_uninspectable_attachments_are_denied(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
    kind: str,
) -> None:
    path, conn, accounts = db
    suffix, raw = {
        "locked": (".pdf", lambda: _pdf("Sem acesso ao texto", encrypted=True)),
        "binary": (".bin", lambda: b"\x00\xff\x00opaque"),
        "zip-opaque": (".zip", lambda: _zip(b"\x00\xff\x00opaque", "opaque.bin")),
        "corrupt": (".pdf", lambda: b"%PDF-1.7\nnot a PDF"),
    }[kind]
    target = path.parent / ("opaque" + suffix)
    target.write_bytes(raw())
    prepared = _draft(conn, path.parent, accounts["PF"], attachments=[target])
    assert prepared["dlp_status"] == "BLOCKED_SENSITIVE"
    assert prepared["state"] == "aborted" and prepared["confirm_token"] is None
    assert "OPAQUE_OR_UNINSPECTABLE_ATTACHMENT" in prepared["findings"]


def test_m15_retention_is_scoped_and_preserves_references_and_audit(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    path, conn, accounts = db
    old = _ingest(conn, path.parent, accounts, _mime("Expirado PF", b"unique bytes"))
    shared_old = _ingest(
        conn, path.parent, accounts, _mime("Expirado compartilhado", b"shared bytes")
    )

    young = _ingest(conn, path.parent, accounts, _mime("Recente PF", b"shared bytes"))
    foreign = _ingest(conn, path.parent, accounts, _mime("Expirado PJ", b"unique bytes"), "PJ")
    conn.execute("UPDATE mail_accounts SET retention_days=15")
    conn.execute(
        "UPDATE mail_messages SET ingested_at='2026-04-01T00:00:00Z' WHERE message_pk IN (?,?,?)",
        (old, shared_old, foreign),
    )
    conn.execute(
        "UPDATE mail_messages SET ingested_at='2026-04-28T00:00:00Z' WHERE message_pk=?", (young,)
    )
    old_blob = conn.execute(
        "SELECT blob_rel_path FROM mail_attachments WHERE message_pk=?",
        (old,),
    ).fetchone()[0]
    shared_blob = conn.execute(
        "SELECT blob_rel_path FROM mail_attachments WHERE message_pk=?",
        (young,),
    ).fetchone()[0]
    foreign_blob = conn.execute(
        "SELECT blob_rel_path FROM mail_attachments WHERE message_pk=?",
        (foreign,),
    ).fetchone()[0]
    before_audit = set(conn.execute("SELECT audit_id FROM mail_audit_events").fetchall())
    result = enforce_retention_policy(
        conn, path.parent, profile_id="PF", as_of_utc="2026-05-01T00:00:00Z"
    )
    assert result == {
        "messages_removed": 2,
        "attachments_removed": 2,
        "blobs_removed": 3,
        "blobs_skipped": 0,
        "failed_blob_deletions": 0,
        "pending_blob_cleanup": 0,
        "shared_blobs_retained": 0,
    }
    assert {row[0] for row in conn.execute("SELECT message_pk FROM mail_messages")} == {
        young,
        foreign,
    }
    assert not (path.parent / old_blob).exists()
    assert (path.parent / shared_blob).is_file() and (path.parent / foreign_blob).is_file()
    assert before_audit <= set(conn.execute("SELECT audit_id FROM mail_audit_events").fetchall())
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert (
        enforce_retention_policy(
            conn, path.parent, profile_id="PF", as_of_utc="2026-05-01T00:00:00Z"
        )["messages_removed"]
        == 0
    )


@pytest.mark.parametrize(
    "feature", ["image", "embedded", "active", "annotation", "uninspected-stream"]
)
def test_final_dlp_pdf_coverage_is_identical_inside_and_outside_zip(
    db: tuple[Path, sqlite3.Connection, dict[str, str]], feature: str
) -> None:
    path, conn, accounts = db
    visible = "Texto benigno preservado"
    data = _pdf(visible, feature=feature)
    parsed = run_sandbox_parse_bytes(data, mime_type="application/pdf", inspect_dlp=True)
    assert parsed["parse_status"] == "PARSED"
    assert parsed["data"]["text"] == visible and parsed["data"]["dlp_opaque"] is True
    for filename, attachment in (("document.pdf", data), ("archive.zip", _zip(data, "doc.pdf"))):
        target = path.parent / filename
        target.write_bytes(attachment)
        result = _draft(conn, path.parent, accounts["PF"], attachments=[target])
        assert result["dlp_status"] == "BLOCKED_SENSITIVE"
        assert result["state"] == "aborted" and result["confirm_token"] is None
        assert "OPAQUE_OR_UNINSPECTABLE_ATTACHMENT" in result["findings"]


def test_final_dlp_zip_clean_members_are_allowed(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    path, conn, accounts = db
    raw = _zip_members(
        {
            "docs/plain.txt": b"Normal document text",
            "docs/fiscal.xml": b"<document><total>1500</total></document>",
            "docs/report.pdf": _pdf("Relatorio comum em texto"),
        }
    )
    target = path.parent / "cleared.zip"
    target.write_bytes(raw)
    prepared = _draft(conn, path.parent, accounts["PF"], attachments=[target])
    assert prepared["dlp_status"] == "PASS"
    assert prepared["state"] == "draft" and prepared["confirm_token"]


@pytest.mark.parametrize("case", ["archive-comment", "member-comment", "extra", "nested", "locked"])
def test_final_dlp_zip_opaque_members_and_metadata_fail_closed(
    db: tuple[Path, sqlite3.Connection, dict[str, str]], case: str
) -> None:
    path, conn, accounts = db
    member = zipfile.ZipInfo("text.txt")
    if case == "member-comment":
        member.comment = b"Uninspected fixture metadata"
    elif case == "extra":
        member.extra = b"\xff\xff\x04\x00data"
    contents: dict[str | zipfile.ZipInfo, bytes] = {member: b"A normal visible paragraph"}
    if case == "nested":
        contents["second.zip"] = _zip(b"nested example")
    elif case == "locked":
        contents["locked.pdf"] = _pdf("Relatorio bloqueado", encrypted=True)
    target = path.parent / "opaque.zip"
    target.write_bytes(
        _zip_members(contents, comment=b"Opaque fixture" if case == "archive-comment" else b"")
    )
    result = _draft(conn, path.parent, accounts["PF"], attachments=[target])
    assert result["dlp_status"] == "BLOCKED_SENSITIVE"
    assert result["state"] == "aborted" and result["confirm_token"] is None
    assert "OPAQUE_OR_UNINSPECTABLE_ATTACHMENT" in result["findings"]


def test_final_dlp_zip_classifies_foreign_member_even_with_opaque_sibling(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    path, conn, accounts = db
    upsert_local_beneficiary(conn, profile_id="PJ", cnpj_cpf=_TAX_ID, name="Beneficiário sintético")
    target = path.parent / "mixed.zip"
    target.write_bytes(
        _zip_members(
            {
                "00-opaque.zip": _zip(b"nested fixture"),
                "01-foreign.pdf": _pdf("PJ 12.ABC.345/01DE-35 exclusivo"),
            },
            comment=b"Opaque fixture",
        )
    )
    result = _draft(conn, path.parent, accounts["PF"], attachments=[target])
    assert result["dlp_status"] == "BLOCKED_PROFILE_BOUNDARY"
    assert result["state"] == "aborted" and result["confirm_token"] is None
    assert {"OTHER_PROFILE_TAX_ID", "OPAQUE_OR_UNINSPECTABLE_ATTACHMENT"} <= set(result["findings"])


_RETENTION_AS_OF = "2026-05-01T00:00:00Z"
_CLEANUP_KEY = "mail_guard:pending_blob_cleanup:PF"


def _queued_blob_paths(conn: sqlite3.Connection, key: str = _CLEANUP_KEY) -> list[str]:
    row = conn.execute("SELECT value FROM system_config WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else []


def _retention_fixture(
    conn: sqlite3.Connection, root: Path, accounts: dict[str, str]
) -> tuple[str, str, set[str], set[str]]:
    old = _ingest(conn, root, accounts, _mime("Expirado para coleta", b"Orphan attachment"))
    live = _ingest(conn, root, accounts, _mime("Preservado", b"Active attachment"))
    conn.execute("UPDATE mail_accounts SET retention_days=15 WHERE profile_id='PF'")
    for message, date in ((old, "2026-04-01T00:00:00Z"), (live, "2026-04-28T00:00:00Z")):
        conn.execute("UPDATE mail_messages SET ingested_at=? WHERE message_pk=?", (date, message))

    def paths(message: str) -> set[str]:
        return {
            row[0]
            for row in conn.execute(
                """SELECT blob_rel_path FROM mail_messages WHERE message_pk=?
                UNION ALL SELECT blob_rel_path FROM mail_attachments WHERE message_pk=?""",
                (message, message),
            )
        }

    return old, live, paths(old), paths(live)


def test_final_retention_retries_after_interrupted_database_commit(
    db: tuple[Path, sqlite3.Connection, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, accounts = db
    root = path.parent
    old, live, expired, active = _retention_fixture(conn, root, accounts)
    foreign = blob_store.write_blob_bytes(root, profile_id="PJ", data=b"Other profile orphan")
    staging = root / "blobs" / "PF" / ".incoming-fixture"
    staging.write_bytes(b"An active upload")

    def lose_process(*_args: object, **_kwargs: object) -> None:
        assert not conn.in_transaction
        with closing(connect(path)) as observer:
            assert (
                observer.execute(
                    "SELECT message_pk FROM mail_messages WHERE message_pk=?", (old,)
                ).fetchone()
                is None
            )
            assert _queued_blob_paths(observer) == sorted(expired)
        raise InterruptedError("simulated stop after durable expiration")

    assert set(list_profile_blob_rel_paths(root, profile_id="PF")) == expired | active
    with monkeypatch.context() as patch:
        patch.setattr(ingestion, "_sweep_mail_retention_blobs", lose_process)
        with pytest.raises(InterruptedError):
            enforce_retention_policy(conn, root, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
    assert all((root / rel).is_file() for rel in expired | active)

    outcome = enforce_retention_policy(conn, root, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
    assert outcome["messages_removed"] == 0 and outcome["blobs_removed"] == len(expired)
    assert outcome["pending_blob_cleanup"] == 0
    assert _queued_blob_paths(conn) == []
    assert set(list_profile_blob_rel_paths(root, profile_id="PF")) == active
    assert staging.is_file() and (root / foreign["blob_rel_path"]).is_file()
    assert conn.execute("SELECT message_pk FROM mail_messages").fetchone()[0] == live


def test_final_retention_retries_transient_unlink_and_counts_pending(
    db: tuple[Path, sqlite3.Connection, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, accounts = db
    root = path.parent
    _, _, expired, active = _retention_fixture(conn, root, accounts)
    pending = min(expired)
    real_unlink = blob_store.os.unlink
    failures = 0

    def transient(name: str, *, dir_fd: int | None = None) -> None:
        nonlocal failures
        if Path(name).name == Path(pending).name and failures == 0:
            failures += 1
            raise PermissionError("fixture transient unlink")
        real_unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(blob_store.os, "unlink", transient)
    first = enforce_retention_policy(conn, root, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
    assert first["messages_removed"] == 1 and first["blobs_removed"] == 1
    assert first["failed_blob_deletions"] == first["pending_blob_cleanup"] == 1
    assert _queued_blob_paths(conn) == [pending]
    assert set(list_profile_blob_rel_paths(root, profile_id="PF")) == active | {pending}
    audit = conn.execute(
        """SELECT details_json FROM mail_audit_events WHERE action='MAIL_RETENTION_BLOBS_CHECKED'
        ORDER BY rowid DESC LIMIT 1"""
    ).fetchone()[0]
    assert json.loads(audit)["failed_blob_deletions"] == 1

    second = enforce_retention_policy(conn, root, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
    assert second["messages_removed"] == 0 and second["blobs_removed"] == 1
    assert second["pending_blob_cleanup"] == second["failed_blob_deletions"] == 0
    assert _queued_blob_paths(conn) == []
    assert set(list_profile_blob_rel_paths(root, profile_id="PF")) == active


def test_final_retention_does_not_follow_linked_blob_shards(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    path, conn, accounts = db
    _, _, expired, active = _retention_fixture(conn, path.parent, accounts)
    target = path.parent / "outside"
    (target / "dd").mkdir(parents=True)
    keep = target / "dd" / ("d" * 64)
    keep.write_bytes(b"Not managed by retention")
    profile = path.parent / "blobs" / "PF"
    valid = blob_store.write_blob_bytes(path.parent, profile_id="PF", data=b"An orphan")
    link = profile / "dd"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True
        )
    untrusted_leaf = f"blobs/PF/dd/dd/{keep.name}"
    set_config(conn, _CLEANUP_KEY, json.dumps([untrusted_leaf]))
    assert set(list_profile_blob_rel_paths(path.parent, profile_id="PF")) == (
        active | expired | {valid["blob_rel_path"]}
    )
    result = enforce_retention_policy(
        conn, path.parent, profile_id="PF", as_of_utc=_RETENTION_AS_OF
    )
    assert result["blobs_removed"] == len(expired) and result["failed_blob_deletions"] == 1
    assert _queued_blob_paths(conn) == [untrusted_leaf]
    assert (path.parent / valid["blob_rel_path"]).is_file()
    assert keep.read_bytes() == b"Not managed by retention"


def test_final_purge_cli_requires_bound_proof_and_preserves_other_messages(
    db: tuple[Path, sqlite3.Connection, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, accounts = db
    old, live, expired, active = _retention_fixture(conn, path.parent, accounts)
    key = secrets.token_hex(32)
    anchor = path.parent / "purge-approval-fixture.sha256"
    anchor.write_text(human_approval_secret_fingerprint(key), encoding="ascii")
    monkeypatch.setenv(HUMAN_APPROVAL_SECRET_ENV, key)
    monkeypatch.setattr(
        "pfo.core.confirmation.require_human_approval_proof",
        partial(require_human_approval_proof, trust_anchor_path=anchor),
    )
    args = ["mail-guard", "purge-expired", "--profile", "PF", "--db", str(path)]
    options = ["--as-of", _RETENTION_AS_OF]
    denied, rc = dispatch([*args, *options])
    assert rc and denied.error and denied.error.code == "SECURITY_ERROR"
    challenge_result, rc = dispatch([*args, *options, "--approval-challenge"])
    assert rc == 0
    challenge = challenge_result.data["approval_challenge"]
    assert challenge["target_id"] == "mail-cli:purge-expired"
    assert set(list_profile_blob_rel_paths(path.parent, profile_id="PF")) == expired | active
    assert {row[0] for row in conn.execute("SELECT message_pk FROM mail_messages")} == {old, live}
    proof = compute_human_approval_proof(
        key,
        token=challenge["challenge_id"],
        context_id=challenge["context_id"],
        db_revision=challenge["db_revision"],
        target_id=challenge["target_id"],
        params_hash=challenge["params_hash"],
    )
    flag = ["--human-approval-proof", proof]
    changed, rc = dispatch([*args, "--as-of", "2026-05-02T00:00:00Z", *flag])
    assert rc and changed.error and changed.error.code == "SECURITY_ERROR"
    outcome, rc = dispatch([*args, *options, *flag])
    assert rc == 0 and outcome.data["messages_removed"] == 1
    assert outcome.data["blobs_removed"] == len(expired)
    assert outcome.data["pending_blob_cleanup"] == 0
    assert set(list_profile_blob_rel_paths(path.parent, profile_id="PF")) == active
    assert conn.execute("SELECT message_pk FROM mail_messages").fetchone()[0] == live
    replay, rc = dispatch([*args, *options, *flag])
    assert rc and replay.error and replay.error.code == "SECURITY_ERROR"


def test_sibling_database_retention_only_removes_exclusive_owned_blobs(tmp_path: Path) -> None:
    with (
        closing(connect(tmp_path / "a.db")) as a,
        closing(connect(tmp_path / "b.db")) as b,
    ):
        for conn in (a, b):
            apply_migrations(conn)
            init_system(conn, contexts=["PF"])
        account_a = {"PF": ensure_mail_account(a, profile_id="PF", email_address="a@example.test")}
        account_b = {"PF": ensure_mail_account(b, profile_id="PF", email_address="b@example.test")}
        _ingest(b, tmp_path, account_b, _mime("Somente B", b"Still in B"))
        only_b = {
            rel: (tmp_path / rel).read_bytes()
            for rel in list_profile_blob_rel_paths(tmp_path, profile_id="PF")
        }
        assert len(only_b) == 2

        def purge(conn: sqlite3.Connection) -> ingestion.MailRetentionResult:
            return enforce_retention_policy(
                conn, tmp_path, profile_id="PF", as_of_utc=_RETENTION_AS_OF
            )

        first = purge(a)
        assert first["messages_removed"] == first["blobs_removed"] == 0
        assert first["pending_blob_cleanup"] == 0
        assert all((tmp_path / rel).read_bytes() == data for rel, data in only_b.items())

        shared_mime = _mime("Compartilhado", b"Shared attachment")
        shared_b = _ingest(b, tmp_path, account_b, shared_mime)
        shared_a = _ingest(a, tmp_path, account_a, shared_mime)
        shared_paths = set(list_profile_blob_rel_paths(tmp_path, profile_id="PF")) - only_b.keys()
        assert len(shared_paths) == 2
        shared_payloads = {rel: (tmp_path / rel).read_bytes() for rel in shared_paths}
        exclusive_a = _ingest(a, tmp_path, account_a, _mime("Somente A", b"Exclusive to A"))
        exclusive_paths = (
            set(list_profile_blob_rel_paths(tmp_path, profile_id="PF"))
            - only_b.keys()
            - shared_paths
        )
        assert len(exclusive_paths) == 2
        for conn in (a, b):
            conn.execute("UPDATE mail_accounts SET retention_days=15")
        a.execute(
            "UPDATE mail_messages SET ingested_at='2026-04-01T00:00:00Z' WHERE message_pk IN (?,?)",
            (shared_a, exclusive_a),
        )
        b.execute("UPDATE mail_messages SET ingested_at='2026-04-28T00:00:00Z'")

        result = purge(a)
        assert result["messages_removed"] == result["attachments_removed"] == 2
        assert result["blobs_removed"] == result["shared_blobs_retained"] == 2
        assert result["pending_blob_cleanup"] == 2 and result["failed_blob_deletions"] == 0
        assert _queued_blob_paths(a) == sorted(shared_paths)
        assert all(not (tmp_path / rel).exists() for rel in exclusive_paths)
        assert all(
            (tmp_path / rel).read_bytes() == data
            for rel, data in (only_b | shared_payloads).items()
        )

        b.execute(
            "UPDATE mail_messages SET ingested_at='2026-04-01T00:00:00Z' WHERE message_pk=?",
            (shared_b,),
        )
        assert purge(b)["blobs_removed"] == 2
        assert purge(a)["pending_blob_cleanup"] == 0  # Missing paths drain A's queue, too.
        assert all((tmp_path / rel).read_bytes() == data for rel, data in only_b.items())


def test_sibling_retention_keeps_unreadable_siblings_and_excludes_queue_from_backup(
    db: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    path, conn, accounts = db
    root = path.parent
    _, _, expired, active = _retention_fixture(conn, root, accounts)
    broken = root / "unreadable.sqlite3"
    broken.write_bytes(b"Not a SQLite database fixture")

    first = enforce_retention_policy(conn, root, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
    assert first["shared_blobs_retained"] == first["pending_blob_cleanup"] == len(expired)
    assert first["blobs_removed"] == first["failed_blob_deletions"] == 0
    assert _queued_blob_paths(conn) == sorted(expired)
    assert all((root / rel).is_file() for rel in active | expired)

    # The extra profile key must also be excluded. Export must not edit the live queue.
    pending_pj = "blobs/PJ/ab/ab/" + "abab" + ("0" * 60)
    key_pj = "mail_guard:pending_blob_cleanup:PJ"
    set_config(conn, key_pj, json.dumps([pending_pj]))
    archive = root / "fixture-cleanup.pfo"
    export_pfo_archive(conn, output_path=archive, encrypt=True, passphrase=_PASS)
    payload, _ = unpack_container(archive.read_bytes(), passphrase=_PASS)
    with zipfile.ZipFile(io.BytesIO(payload)) as packed:
        snapshot = packed.read("pfo.db")
    assert _CLEANUP_KEY.encode() not in snapshot and key_pj.encode() not in snapshot
    with closing(sqlite3.connect(":memory:")) as exported:
        exported.deserialize(snapshot)
        assert _queued_blob_paths(exported) == _queued_blob_paths(exported, key_pj) == []
    assert _queued_blob_paths(conn) == sorted(expired)
    assert _queued_blob_paths(conn, key_pj) == [pending_pj]

    broken.unlink()
    retry = enforce_retention_policy(conn, root, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
    assert retry["messages_removed"] == 0 and retry["blobs_removed"] == len(expired)
    assert retry["shared_blobs_retained"] == retry["pending_blob_cleanup"] == 0
    assert _queued_blob_paths(conn, key_pj) == [pending_pj]
    assert set(list_profile_blob_rel_paths(root, profile_id="PF")) == active


def test_retention_removes_reingested_reference_from_own_pending_queue(
    db: tuple[Path, sqlite3.Connection, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, accounts = db
    root = path.parent
    msg, _, expired, active = _retention_fixture(conn, root, accounts)
    raw_path = conn.execute(
        "SELECT blob_rel_path FROM mail_messages WHERE message_pk=?", (msg,)
    ).fetchone()[0]
    raw = (root / raw_path).read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(ingestion, "_sweep_mail_retention_blobs", lambda *args, **kw: args[3])
        expire = enforce_retention_policy(conn, root, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
        assert expire["pending_blob_cleanup"] == len(expired)
    _ingest(conn, root, accounts, raw)
    after = enforce_retention_policy(conn, root, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
    assert after["pending_blob_cleanup"] == after["blobs_removed"] == 0
    assert _queued_blob_paths(conn) == []
    assert set(list_profile_blob_rel_paths(root, profile_id="PF")) == active | expired


@pytest.mark.parametrize("owner_kind", ["legacy", "registered"])
def test_root_retention_preserves_extensionless_sibling(tmp_path: Path, owner_kind: str) -> None:
    a_path = tmp_path / "a.db"
    b_path = tmp_path / "carteira_sem_extensao"
    if owner_kind == "registered":
        (tmp_path / "separate").mkdir()
        b_path = tmp_path / "separate" / b_path.name
    with closing(connect(a_path)) as a, closing(connect(b_path)) as b:
        apply_migrations(a)
        init_system(a, contexts=["PF"])
        account_a = ensure_mail_account(a, profile_id="PF", email_address="a@example.test")
        body = b"conteudo partilhado entre bancos"
        mime = _mime("Mesma fatura", body)
        _ingest(a, tmp_path, {"PF": account_a}, mime)
        attachment = a.execute("SELECT blob_rel_path FROM mail_attachments").fetchone()[0]
        if owner_kind == "legacy":
            # Simulate a pre-registry database using the same blob root.
            a.backup(b)
            assert blob_store.read_blob_store_owners(tmp_path) == {a_path.resolve()}
        else:
            apply_migrations(b)
            init_system(b, contexts=["PF"])
            account_b = ensure_mail_account(b, profile_id="PF", email_address="b@example.test")
            _ingest(b, tmp_path, {"PF": account_b}, _mime("Outra fatura", body))
            assert blob_store.read_blob_store_owners(tmp_path) == {
                a_path.resolve(),
                b_path.resolve(),
            }
        a.execute("UPDATE mail_accounts SET retention_days=15")
        a.execute("UPDATE mail_messages SET ingested_at='2026-04-01T00:00:00Z'")
        result = enforce_retention_policy(a, tmp_path, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
        assert result["messages_removed"] == result["attachments_removed"] == 1
        assert result["shared_blobs_retained"] == (2 if owner_kind == "legacy" else 1)
        assert b.execute("SELECT blob_rel_path FROM mail_attachments").fetchone()[0] == attachment
        with blob_store.open_blob_stream(tmp_path, profile_id="PF", blob_rel_path=attachment) as f:
            assert f.read() == body


@pytest.mark.parametrize("source", ["direct", "sync"])
def test_root_retention_waits_for_sibling_wal_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    a_path, b_path = tmp_path / "a.db", tmp_path / "b.db"
    body = b"Shared attachment during blocked WAL commit"
    with closing(connect(a_path)) as a, closing(connect(b_path)) as b:
        for conn in (a, b):
            apply_migrations(conn)
            init_system(conn, contexts=["PF"])
        account_a = ensure_mail_account(a, profile_id="PF", email_address="a@example.test")
        account_b = ensure_mail_account(
            b, profile_id="PF", email_address="b@example.test", provider="gmail"
        )
        _ingest(a, tmp_path, {"PF": account_a}, _mime("Expired in A", body))
        attachment = a.execute("SELECT blob_rel_path FROM mail_attachments").fetchone()[0]
        a.execute("UPDATE mail_accounts SET retention_days=15")
        a.execute("UPDATE mail_messages SET ingested_at='2026-04-01T00:00:00Z'")

    published, resume_b = Event(), Event()
    requested, entered = Event(), Event()
    retainer_thread: int | None = None
    original_persist = ingestion._persist_message
    original_root_lock = ingestion.blob_store_root_lock
    original_audit = mail_sync.record_mail_audit

    def pause_before_commit(conn: sqlite3.Connection) -> None:
        assert conn.in_transaction
        assert (
            conn.execute("SELECT blob_rel_path FROM mail_attachments").fetchone()[0] == attachment
        )
        assert (tmp_path / attachment).read_bytes() == body
        published.set()
        assert resume_b.wait(12)

    def persist(conn: sqlite3.Connection, **kwargs: Any) -> ingestion.IngestionResult:
        result = original_persist(conn, **kwargs)
        if source == "direct":
            pause_before_commit(conn)
        return result

    def sync_audit(conn: sqlite3.Connection, **kwargs: Any) -> object:
        result = original_audit(conn, **kwargs)
        if kwargs["action"] == "SYNC_COMPLETED":
            # The ingestion savepoint has already been released at this point.
            pause_before_commit(conn)
        return result

    @contextmanager
    def observe_root_lock(base_dir: str | Path) -> Iterator[None]:
        is_retention = get_ident() == retainer_thread
        if is_retention:
            requested.set()
        with original_root_lock(base_dir):
            if is_retention:
                entered.set()
            yield

    monkeypatch.setattr(ingestion, "_persist_message", persist)
    monkeypatch.setattr(ingestion, "blob_store_root_lock", observe_root_lock)
    if source == "sync":
        monkeypatch.setattr(mail_sync, "record_mail_audit", sync_audit)

    def publish_b() -> object:
        with closing(connect(b_path)) as b:
            raw = _mime("Published in B", body)
            if source == "sync":
                return sync_mail_account(
                    b,
                    tmp_path,
                    profile_id="PF",
                    account_id=account_b,
                    connector=_SyncFixture("fixture-root-lock", raw),
                )
            return _ingest(b, tmp_path, {"PF": account_b}, raw)

    def purge_a() -> ingestion.MailRetentionResult:
        nonlocal retainer_thread
        retainer_thread = get_ident()
        with closing(connect(a_path)) as a:
            return enforce_retention_policy(
                a, tmp_path, profile_id="PF", as_of_utc=_RETENTION_AS_OF
            )

    with ThreadPoolExecutor(max_workers=2) as threads:
        publishing = threads.submit(publish_b)
        try:
            assert published.wait(8), publishing.exception() if publishing.done() else None
            with closing(sqlite3.connect(b_path.as_uri() + "?mode=ro", uri=True)) as observer:
                assert observer.execute("SELECT COUNT(*) FROM mail_attachments").fetchone()[0] == 0
            purging = threads.submit(purge_a)
            assert requested.wait(8), purging.exception() if purging.done() else None
            assert not entered.wait(1)
            assert (tmp_path / attachment).read_bytes() == body
        finally:
            resume_b.set()
        publishing.result(timeout=8)
        result = purging.result(timeout=8)
    assert entered.is_set()
    assert result["blobs_removed"] == result["shared_blobs_retained"] == 1
    assert result["pending_blob_cleanup"] == 1
    with closing(connect(b_path)) as b:
        assert b.execute("SELECT blob_rel_path FROM mail_attachments").fetchone()[0] == attachment
        if source == "sync":
            assert b.execute("SELECT sync_cursor FROM mail_accounts").fetchone()[0] == (
                "fixture-next-cursor"
            )
    with blob_store.open_blob_stream(tmp_path, profile_id="PF", blob_rel_path=attachment) as f:
        assert f.read() == body


def test_blob_root_file_lock_serializes_another_process(tmp_path: Path) -> None:
    script = """
from pathlib import Path
from pfo.mail_guard.blob_store import blob_store_root_lock
import sys
print('waiting', flush=True)
with blob_store_root_lock(Path(sys.argv[1])):
    print('acquired', flush=True)
"""
    worker: subprocess.Popen[str] | None = None
    try:
        with blob_store.blob_store_root_lock(tmp_path):
            worker = subprocess.Popen(
                [sys.executable, "-c", script, str(tmp_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert worker.stdout is not None
            with ThreadPoolExecutor(max_workers=1) as thread:
                ready = thread.submit(worker.stdout.readline)
                try:
                    assert ready.result(timeout=10).strip() == "waiting"
                except BaseException:
                    worker.kill()
                    raise
            with pytest.raises(subprocess.TimeoutExpired):
                worker.communicate(timeout=1)
        out, err = worker.communicate(timeout=10)
        assert worker.returncode == 0, err
        assert out.strip() == "acquired"
    finally:
        if worker is not None:
            if worker.poll() is None:
                worker.kill()
            worker.communicate()


@pytest.mark.parametrize("leaf", [".blob_store.lock", ".blob_store_owners.json"])
def test_blob_root_metadata_refuses_reparse_points(tmp_path: Path, leaf: str) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    control = outside / "control"
    control.write_bytes(b"Unchanged fixture")
    managed = tmp_path / "blobs"
    managed.mkdir(mode=0o700)
    link = managed / leaf
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True
        )
    with pytest.raises((OSError, PfoError)):
        blob_store.read_blob_store_owners(tmp_path)
    assert control.read_bytes() == b"Unchanged fixture"


def test_mcp_authorizer_grants_only_internal_ingest_owner_lookup() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.set_authorizer(mcp_server._authorizer(False, "ingest"))
        assert conn.execute("PRAGMA database_list").fetchone()[1] == "main"
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            conn.execute("PRAGMA journal_mode")
        conn.set_authorizer(mcp_server._authorizer(False, "inspect"))
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            conn.execute("PRAGMA database_list")


def test_retention_treats_sqlite_named_like_wal_as_legacy_owner(tmp_path: Path) -> None:
    a_path = tmp_path / "a.db"
    b_path = tmp_path / "arquivo-wal"
    with closing(connect(a_path)) as a, closing(connect(b_path)) as b:
        apply_migrations(a)
        init_system(a, contexts=["PF"])
        account = ensure_mail_account(a, profile_id="PF", email_address="a@example.test")
        body = b"Arquivo referenciado pelo banco chamado arquivo-wal"
        _ingest(a, tmp_path, {"PF": account}, _mime("Banco legado", body))
        a.backup(b)
        assert blob_store.read_blob_store_owners(tmp_path) == {a_path.resolve()}
        with b_path.open("rb") as binary:
            assert binary.read(16) == b"SQLite format 3\x00"
        attachment = b.execute("SELECT blob_rel_path FROM mail_attachments").fetchone()[0]
        a.execute("UPDATE mail_accounts SET retention_days=15")
        a.execute("UPDATE mail_messages SET ingested_at='2026-04-01T00:00:00Z'")
        result = enforce_retention_policy(a, tmp_path, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
        assert result["messages_removed"] == 1
        assert result["blobs_removed"] == 0
        assert result["shared_blobs_retained"] == result["pending_blob_cleanup"] == 2
        assert (tmp_path / attachment).read_bytes() == body


def test_retention_fails_closed_when_unregistered_legacy_header_is_unreadable(
    db: tuple[Path, sqlite3.Connection, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, accounts = db
    root = path.parent
    _, _, expired, active = _retention_fixture(conn, root, accounts)
    legacy = root / "pending.legacy"
    with closing(sqlite3.connect(legacy)) as sibling:
        sibling.execute("CREATE TABLE fixture (id INTEGER)")
    assert legacy not in blob_store.read_blob_store_owners(root)
    original_open = ingestion._open_local

    class UnreadableHeader(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            assert size == 16
            raise PermissionError("fixture: busy legacy header")

    @contextmanager
    def open_candidate(candidate: str | Path, *, buffering: int = -1) -> Iterator[BinaryIO]:
        if Path(candidate) == legacy:
            assert buffering == 0
            with UnreadableHeader() as f:
                yield f
        else:
            with original_open(candidate, buffering=buffering) as f:
                yield f

    with monkeypatch.context() as patch:
        patch.setattr(ingestion, "_open_local", open_candidate)
        first = enforce_retention_policy(conn, root, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
    assert first["messages_removed"] == 1 and first["blobs_removed"] == 0
    assert first["shared_blobs_retained"] == first["pending_blob_cleanup"] == len(expired)
    assert _queued_blob_paths(conn) == sorted(expired)
    assert set(list_profile_blob_rel_paths(root, profile_id="PF")) == active | expired
    retry = enforce_retention_policy(conn, root, profile_id="PF", as_of_utc=_RETENTION_AS_OF)
    assert retry["messages_removed"] == retry["pending_blob_cleanup"] == 0
    assert retry["blobs_removed"] == len(expired)
    assert set(list_profile_blob_rel_paths(root, profile_id="PF")) == active


def test_restore_installs_blob_references_under_root_lock_and_discards_old_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a_path, b_path = tmp_path / "a.db", tmp_path / "b.db"
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    archive = tmp_path / "restore-race.pfo"
    body = b"Anexo partilhado restaurado durante a retencao"
    with closing(connect(a_path)) as a:
        apply_migrations(a)
        init_system(a, contexts=["PF"])
        account = ensure_mail_account(a, profile_id="PF", email_address="a@example.test")
        _ingest(a, tmp_path, {"PF": account}, _mime("Expirado em A", body))
        attachment = a.execute("SELECT blob_rel_path FROM mail_attachments").fetchone()[0]
        a.execute("UPDATE mail_accounts SET retention_days=15")
        a.execute("UPDATE mail_messages SET ingested_at='2026-04-01T00:00:00Z'")

    original_sanitize = exporter._sanitize_mail_snapshot

    def legacy_export(snapshot: sqlite3.Connection) -> None:
        original_sanitize(snapshot)
        set_config(snapshot, _CLEANUP_KEY, json.dumps([attachment]))
        snapshot.commit()

    with closing(connect(source_dir / "source.db")) as source:
        apply_migrations(source)
        init_system(source, contexts=["PF"])
        account = ensure_mail_account(source, profile_id="PF", email_address="b@example.test")
        _ingest(source, source_dir, {"PF": account}, _mime("Ativo no backup", body))
        with monkeypatch.context() as patch:
            patch.setattr(exporter, "_sanitize_mail_snapshot", legacy_export)
            export_pfo_archive(source, output_path=archive, encrypt=True, passphrase=_PASS)
    payload, _ = unpack_container(archive.read_bytes(), passphrase=_PASS)
    with zipfile.ZipFile(io.BytesIO(payload)) as packed:
        assert _CLEANUP_KEY.encode() in packed.read("pfo.db")

    restoring, resume_restore = Event(), Event()
    sweep_requested, sweep_entered = Event(), Event()
    original_backup = importer._backup_before_replace
    original_maintenance = importer.maintenance_lock
    original_root_lock = ingestion.blob_store_root_lock

    @contextmanager
    def checked_maintenance(path: Path, *, exclusive: bool) -> Iterator[None]:
        assert path == b_path and blob_store.blob_store_root_lock_held(tmp_path)
        with original_maintenance(path, exclusive=exclusive):
            yield

    def pause_before_restore_install(target: Path, backup: Path) -> bool:
        assert target == b_path and blob_store.blob_store_root_lock_held(tmp_path)
        assert not target.exists()
        restoring.set()
        assert resume_restore.wait(12)
        return original_backup(target, backup)

    @contextmanager
    def observe_sweep_lock(base: str | Path) -> Iterator[None]:
        sweep_requested.set()
        with original_root_lock(base):
            sweep_entered.set()
            yield

    monkeypatch.setattr(importer, "maintenance_lock", checked_maintenance)
    monkeypatch.setattr(importer, "_backup_before_replace", pause_before_restore_install)
    monkeypatch.setattr(ingestion, "blob_store_root_lock", observe_sweep_lock)

    def purge_a() -> ingestion.MailRetentionResult:
        with closing(connect(a_path)) as a:
            return enforce_retention_policy(
                a, tmp_path, profile_id="PF", as_of_utc=_RETENTION_AS_OF
            )

    with ThreadPoolExecutor(max_workers=2) as threads:
        restored = threads.submit(
            restore_pfo_archive, target_db_path=b_path, input_path=archive, passphrase=_PASS
        )
        try:
            assert restoring.wait(8), restored.exception() if restored.done() else None
            purging = threads.submit(purge_a)
            assert sweep_requested.wait(8), purging.exception() if purging.done() else None
            assert not sweep_entered.wait(1)
            assert not b_path.exists()
            assert (tmp_path / attachment).read_bytes() == body
        finally:
            resume_restore.set()
        receipt, _ = restored.result(timeout=10)
        result = purging.result(timeout=10)

    assert receipt["restored"] is True and sweep_entered.is_set()
    assert result["blobs_removed"] == result["shared_blobs_retained"] == 1
    assert result["pending_blob_cleanup"] == 1
    assert blob_store.read_blob_store_owners(tmp_path) == {a_path.resolve(), b_path.resolve()}
    with closing(connect(b_path)) as b:
        assert _queued_blob_paths(b) == []
        assert b.execute("SELECT blob_rel_path FROM mail_attachments").fetchone()[0] == attachment
    assert _CLEANUP_KEY.encode() not in b_path.read_bytes()
    assert (tmp_path / attachment).read_bytes() == body
