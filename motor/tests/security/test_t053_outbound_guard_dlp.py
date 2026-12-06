"""TC-049 and TC-050B: offline DLP, exact binding, and safe outbox metadata."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from pfo.core.clock import now_utc_iso
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import (
    OutboundAttachment,
    compute_outbound_canonical_hash,
    ensure_mail_account,
    evaluate_outbound_dlp,
    ingest_raw_mime_stream,
    issue_confirm_token,
    prepare_outbound_draft,
    recompute_current_canonical_hash,
    verify_bound_confirm_token,
)
from pfo.mail_guard.blob_store import write_blob_bytes
from pfo.mail_guard.cnpj import compute_nfe_access_key_dv
from pfo.mail_guard.reconciler import upsert_local_beneficiary
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_DEST = "recipient@example.test"
_SUBJECT = "Conferência"
_BODY = "corpo-exclusivo-de-teste-que-deve-ficar-em-memoria"
_CNPJ = "12ABC34501DE35"
_CNPJ_TEXT = "12.ABC.345/01DE-35"
# Synthetic access key, never used as a real document.
_KEY_BASE = f"352610{_CNPJ}55001000000001112345678"
_KEY = _KEY_BASE + compute_nfe_access_key_dv(_KEY_BASE)


@dataclass
class _Store:
    conn: sqlite3.Connection
    root: Path
    accounts: dict[str, str]

    def row(self, outbox_id: str) -> sqlite3.Row:
        return self.conn.execute(
            "SELECT * FROM mail_outbox WHERE outbox_id=?", (outbox_id,)
        ).fetchone()

    def audit(self, outbox_id: str) -> sqlite3.Row:
        return self.conn.execute(
            "SELECT * FROM mail_audit_events WHERE entity_type='mail_outbox' AND entity_id=?",
            (outbox_id,),
        ).fetchone()


@pytest.fixture
def store(tmp_path: Path) -> Iterator[_Store]:
    with closing(connect(tmp_path / "pfo.db")) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        accounts = {
            profile: ensure_mail_account(
                conn,
                profile_id=profile,
                provider="gmail",
                email_address=f"mailbox-{profile.lower()}@example.test",
                supports_sent_check=True,
            )
            for profile in ("PF", "PJ")
        }
        yield _Store(conn, tmp_path, accounts)


def _ingest(store: _Store, profile: str, attachment: bytes | None = None) -> tuple[str, bytes]:
    mail = EmailMessage(policy=SMTP)
    mail["From"] = "sender@example.test"
    mail["Subject"] = "Documento de teste"
    mail.set_content("MIME isolado para o teste")
    if attachment is not None:
        mail.add_attachment(attachment, maintype="text", subtype="plain", filename="doc.txt")
    wire = mail.as_bytes()
    message = ingest_raw_mime_stream(
        store.conn,
        store.root,
        profile_id=profile,
        account_id=store.accounts[profile],
        stream=io.BytesIO(wire),
    )
    return message["message_pk"], wire


def _assert_redacted(store: _Store, result: dict[str, object], forbidden: str) -> None:
    outbox_id = str(result["outbox_id"])
    row, event = store.row(outbox_id), store.audit(outbox_id)
    assert row["state"] == "aborted"
    assert row["dlp_status"] == result["dlp_status"]
    assert row["confirm_token_hash"] is None
    assert row["subject"] == ""
    assert row["attachments_json"] == "[]"
    assert json.loads(row["recipients_json"]) == {"to": [], "cc": [], "bcc": []}
    assert row["body_sha256"] == hashlib.sha256(b"").hexdigest()
    assert event["action"] == "OUTBOUND_DLP_BLOCKED"
    data = json.loads(event["details_json"])
    assert data["code"] == result["code"]
    assert data["findings"] == list(result["findings"])
    assert forbidden not in repr((dict(row), dict(event), result))


def test_canonical_and_confirm_token_cover_every_outgoing_field(store: _Store) -> None:
    attachment = store.root / "conferencia.txt"
    attachment.write_bytes(b"fixture-A")
    fields = {
        "profile_id": "PF",
        "account_id": store.accounts["PF"],
        "to": ("A@EXAMPLE.TEST", _DEST, _DEST),
        "cc": ("copy@example.test",),
        "bcc": ("blind@example.test",),
        "subject": _SUBJECT,
        "body": _BODY,
        "attachments": (attachment.name,),
    }
    prepared = prepare_outbound_draft(store.conn, store.root, **fields)
    row = store.row(prepared["outbox_id"])
    token = prepared["confirm_token"]
    assert token and len(token) == 43
    assert prepared["state"] == "draft"
    assert prepared["dlp_status"] == "PASS"
    assert row["body_sha256"] == hashlib.sha256(_BODY.encode()).hexdigest()
    assert json.loads(row["attachments_json"]) == [
        {
            "filename": attachment.name,
            "sha256": hashlib.sha256(b"fixture-A").hexdigest(),
            "size_bytes": 9,
        }
    ]
    canonical_fields = {
        "profile_id": "PF",
        "account_id": store.accounts["PF"],
        "recipients_json": {
            "to": ["a@example.test", _DEST],
            "cc": ["copy@example.test"],
            "bcc": ["blind@example.test"],
        },
        "subject": _SUBJECT,
        "body_sha256": hashlib.sha256(_BODY.encode()).hexdigest(),
        "attachments_with_sha256": json.loads(row["attachments_json"]),
    }
    expected = hashlib.sha256(
        json.dumps(canonical_fields, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    baseline = compute_outbound_canonical_hash(base_dir=store.root, **fields)
    assert baseline == prepared["canonical_hash"] == row["canonical_hash"] == expected
    assert (
        compute_outbound_canonical_hash(
            base_dir=store.root, **{**fields, "to": (_DEST, "a@example.test")}
        )
        == baseline
    )
    bound = {
        "outbox_id": prepared["outbox_id"],
        "profile_id": "PF",
        "stored_canonical_hash": row["canonical_hash"],
        "stored_token_hash": row["confirm_token_hash"],
        "confirm_token": token,
    }
    assert (
        row["confirm_token_hash"]
        == hashlib.sha256(f"{prepared['outbox_id']}:PF:{baseline}:{token}".encode()).hexdigest()
    )
    assert verify_bound_confirm_token(current_canonical_hash=baseline, **bound)

    for key, value in (
        ("to", ("other@example.test",)),
        ("cc", ()),
        ("bcc", ()),
        ("subject", _SUBJECT + "!"),
        ("body", _BODY + "!"),
        ("account_id", store.accounts["PJ"]),
        ("profile_id", "PJ"),
    ):
        mutated = recompute_current_canonical_hash(base_dir=store.root, **{**fields, key: value})
        with pytest.raises(PfoError) as exc:
            verify_bound_confirm_token(current_canonical_hash=mutated, **bound)
        assert exc.value.code == "SECURITY_ERROR"
        assert exc.value.details == {"code": "TOKEN_HASH_MISMATCH"}

    attachment.write_bytes(b"fixture-B")
    changed = recompute_current_canonical_hash(base_dir=store.root, **fields)
    with pytest.raises(PfoError) as exc:
        verify_bound_confirm_token(current_canonical_hash=changed, **bound)
    assert exc.value.details == {"code": "TOKEN_HASH_MISMATCH"}

    wrong = issue_confirm_token(
        outbox_id=prepared["outbox_id"], profile_id="PF", canonical_hash=baseline
    )
    for override in (
        {"confirm_token": wrong["confirm_token"]},
        {"stored_token_hash": None},
        {"outbox_id": "other-draft"},
        {"profile_id": "PJ"},
    ):
        with pytest.raises(PfoError) as exc:
            verify_bound_confirm_token(current_canonical_hash=baseline, **{**bound, **override})
        assert exc.value.details == {"code": "INVALID_CONFIRM_TOKEN"}
    assert store.audit(prepared["outbox_id"])["action"] == "OUTBOUND_PREPARED"
    sql = "\n".join(store.conn.iterdump())
    assert token not in sql
    assert _BODY not in sql


@pytest.mark.parametrize(("sender", "opposite"), [("PF", "PJ"), ("PJ", "PF")])
def test_tc049_profile_path_provenance_and_copied_attachment(
    store: _Store, sender: str, opposite: str
) -> None:
    content = b"conteudo-isolado-do-outro-perfil"
    _ingest(store, opposite, content)
    stored = store.conn.execute(
        "SELECT blob_rel_path FROM mail_attachments WHERE profile_id=?", (opposite,)
    ).fetchone()[0]
    copied = store.root / "renamed.txt"
    copied.write_bytes(content)
    cases = (
        (stored, "OTHER_PROFILE_ATTACHMENT_SOURCE"),
        (store.root / stored, "OTHER_PROFILE_ATTACHMENT_SOURCE"),
        (
            OutboundAttachment(copied.name, source_profile_id=opposite),
            "OTHER_PROFILE_ATTACHMENT_SOURCE",
        ),
        (copied.name, "OTHER_PROFILE_ATTACHMENT_HASH"),
    )
    for source, code in cases:
        result = prepare_outbound_draft(
            store.conn,
            store.root,
            profile_id=sender,
            account_id=store.accounts[sender],
            to=[_DEST],
            subject=_SUBJECT,
            body=_BODY,
            attachments=[source],
        )
        assert result["dlp_status"] == "BLOCKED_PROFILE_BOUNDARY"
        assert result["code"] == "DLP_PROFILE_BOUNDARY"
        assert result["findings"] == (code,)
        assert result["state"] == "aborted"
        assert result["confirm_token"] is None
        _assert_redacted(store, dict(result), content.decode())

    # The same bytes authorized in both profiles are not exclusively foreign.
    _ingest(store, sender, content)
    assert (
        evaluate_outbound_dlp(
            store.conn,
            store.root,
            profile_id=sender,
            account_id=store.accounts[sender],
            to=[_DEST],
            subject=_SUBJECT,
            body=_BODY,
            attachments=[copied],
        )["dlp_status"]
        == "PASS"
    )


def test_raw_mime_copy_and_scoped_blob(store: _Store) -> None:
    _, wire = _ingest(store, "PJ")
    local = store.root / "message.eml"
    local.write_bytes(wire)
    passed = write_blob_bytes(store.root, profile_id="PF", data=b"texto-local-de-teste")
    for attachment, expected in (
        (local, "BLOCKED_PROFILE_BOUNDARY"),
        (passed["blob_rel_path"], "PASS"),
    ):
        assert (
            evaluate_outbound_dlp(
                store.conn,
                store.root,
                profile_id="PF",
                account_id=store.accounts["PF"],
                to=[_DEST],
                subject=_SUBJECT,
                body=_BODY,
                attachments=[attachment],
            )["dlp_status"]
            == expected
        )


def test_cnpj_nfe_dte_and_account_markers_stay_in_profile(store: _Store) -> None:
    msg, _ = _ingest(store, "PJ")
    store.conn.executemany(
        """INSERT INTO mail_extracted_docs (
            doc_id, profile_id, message_pk, doc_type, business_key, issuer_cnpj,
            recommended_action, payload_json, created_at
        ) VALUES (?,?,?,?,?,?,?,?,?)""",
        [
            (
                "nf",
                "PJ",
                msg,
                "NFE_XML",
                f"nfe:{_KEY}",
                _CNPJ,
                "manual-triage",
                "{}",
                now_utc_iso(),
            ),
            (
                "dte",
                "PJ",
                msg,
                "DTE_NOTICE",
                f"dte:DET:{msg}",
                None,
                "verify-official-portal",
                "{}",
                now_utc_iso(),
            ),
        ],
    )
    xml = store.root / "doc.xml"
    xml.write_bytes(f'<infNFe Id="NFe{_KEY}"/>'.encode("utf-16"))
    explanations = (
        (_CNPJ_TEXT, _BODY, (), "OTHER_PROFILE_TAX_ID"),
        (_SUBJECT, f"Verificar DTE:DET:{msg}.", (), "OTHER_PROFILE_BUSINESS_KEY"),
        (_SUBJECT, _BODY, (xml,), "OTHER_PROFILE_BUSINESS_KEY"),
        (_SUBJECT, "Referência mailbox-pj@example.test.", (), "OTHER_PROFILE_MAIL_ACCOUNT"),
    )
    for subject, body, attachments, expected in explanations:
        checked = prepare_outbound_draft(
            store.conn,
            store.root,
            profile_id="PF",
            account_id=store.accounts["PF"],
            to=[_DEST],
            subject=subject,
            body=body,
            attachments=attachments,
        )
        assert checked["code"] == "DLP_PROFILE_BOUNDARY"
        assert checked["findings"] == (expected,)
        _assert_redacted(store, dict(checked), _KEY)

    upsert_local_beneficiary(
        store.conn, profile_id="PF", name="Cadastro compartilhado", cnpj_cpf=_CNPJ
    )
    result = evaluate_outbound_dlp(
        store.conn,
        store.root,
        profile_id="PF",
        account_id=store.accounts["PF"],
        to=[_DEST],
        subject=_CNPJ_TEXT,
        body=_BODY,
    )
    assert result["dlp_status"] == "PASS"
    result = evaluate_outbound_dlp(
        store.conn,
        store.root,
        profile_id="PF",
        account_id=store.accounts["PF"],
        to=[_DEST],
        subject=_CNPJ_TEXT,
        body=_BODY,
        attachments=[xml],
    )
    assert result["findings"] == ("OTHER_PROFILE_BUSINESS_KEY",)


@pytest.mark.parametrize(
    ("location", "marker", "finding"),
    [
        ("subject", "-----BEGIN OPENSSH PRIVATE KEY-----", "PRIVATE_KEY_DETECTED"),
        ("attachment", "-----BEGIN PRIVATE KEY-----", "PRIVATE_KEY_DETECTED"),
        ("subject", "sk-fixture_0123456789_example", "API_TOKEN_DETECTED"),
        ("attachment", "ghp_fixture0123456789example", "API_TOKEN_DETECTED"),
        ("body", "AKIA" + "X" * 16, "API_TOKEN_DETECTED"),
        ("body", "AIza" + "x" * 35, "API_TOKEN_DETECTED"),
        ("body", "xoxb-fixture-0123456789", "API_TOKEN_DETECTED"),
        ("body", "Authorization: Bearer simulated-token", "API_TOKEN_DETECTED"),
        ("body", "eyJfixture.eyJexample.simulated", "API_TOKEN_DETECTED"),
        ("attachment", "<password>literal-xml-fixture</password>", "LITERAL_CREDENTIAL_DETECTED"),
        ("body", '"senha": "literal-fixture-not-valid"', "LITERAL_CREDENTIAL_DETECTED"),
    ],
)
def test_redacts_secret_categories(store: _Store, location: str, marker: str, finding: str) -> None:
    path = store.root / "fixture.xml"
    contents = "Inerte"
    if location == "attachment":
        contents = marker if marker.startswith("<password>") else escape(marker)
    path.write_text(f"<document>{contents}</document>", encoding="utf-8")
    result = prepare_outbound_draft(
        store.conn,
        store.root,
        profile_id="PF",
        account_id=store.accounts["PF"],
        to=[_DEST],
        subject=marker if location == "subject" else _SUBJECT,
        body=marker if location == "body" else _BODY,
        attachments=[path],
    )
    assert result["dlp_status"] == "BLOCKED_SENSITIVE"
    assert result["code"] == "DLP_SENSITIVE_DATA"
    assert result["confirm_token"] is None
    assert result["findings"] == (finding,)
    _assert_redacted(store, dict(result), marker)
    assert marker not in "\n".join(store.conn.iterdump())


def test_manual_only_and_scoped_account(store: _Store) -> None:
    manual_account = ensure_mail_account(
        store.conn, profile_id="PF", email_address="offline@example.test"
    )
    for profile, account, status in (
        ("PF", manual_account, "manual_only"),
        ("PF", store.accounts["PF"], "draft"),
    ):
        result = prepare_outbound_draft(
            store.conn,
            store.root,
            profile_id=profile,
            account_id=account,
            to=[_DEST],
            subject=_SUBJECT,
            body=_BODY,
        )
        row = store.row(result["outbox_id"])
        assert result["state"] == row["state"] == status
        assert (result["confirm_token"] is None) == (status == "manual_only")
        assert (row["confirm_token_hash"] is None) == (status == "manual_only")
    with pytest.raises(PfoError) as exc:
        prepare_outbound_draft(
            store.conn,
            store.root,
            profile_id="PF",
            account_id=store.accounts["PJ"],
            to=[_DEST],
            subject=_SUBJECT,
            body=_BODY,
        )
    assert exc.value.code == "NOT_FOUND"
    assert store.conn.execute("SELECT COUNT(*) FROM mail_outbox").fetchone()[0] == 2


def test_scans_later_chunks_and_applies_attachment_budget(store: _Store) -> None:
    fixture = store.root / "many-chunks.txt"
    marker = b"ghp_fixture_only_not_a_real_token"
    fixture.write_bytes(b" " * (2 * 64 * 1024 - 4) + marker)
    options = {
        "profile_id": "PF",
        "account_id": store.accounts["PF"],
        "to": [_DEST],
        "subject": _SUBJECT,
        "body": _BODY,
        "attachments": [fixture],
    }
    result = prepare_outbound_draft(store.conn, store.root, **options)
    assert result["findings"] == ("API_TOKEN_DETECTED",)
    _assert_redacted(store, dict(result), marker.decode())
    with fixture.open("r+b") as stream:
        stream.truncate(16 * 1024 * 1024 + 1)
    with pytest.raises(PfoError) as exc:
        prepare_outbound_draft(store.conn, store.root, **options)
    assert exc.value.code == "VALIDATION_ERROR"
    assert store.conn.execute("SELECT COUNT(*) FROM mail_outbox").fetchone()[0] == 1


def test_reject_header_injection_and_outside_paths(store: _Store) -> None:
    folder = store.root / "controlled"
    folder.mkdir()
    external = store.root / "external.txt"
    external.write_text("não permitido", encoding="utf-8")
    args = {
        "profile_id": "PF",
        "account_id": store.accounts["PF"],
        "to": [_DEST],
        "subject": _SUBJECT,
        "body": _BODY,
    }
    for invalid in (
        {"to": []},
        {"to": [f"{_DEST}\r\nCc: fake@example.test"]},
        {"bcc": [_DEST]},
        {"subject": "oi\r\nBcc: fake@example.test"},
    ):
        with pytest.raises(PfoError) as exc:
            prepare_outbound_draft(store.conn, folder, **{**args, **invalid})
        assert exc.value.code == "VALIDATION_ERROR"
    for reference in (external, Path("..") / external.name):
        with pytest.raises(PfoError) as exc:
            prepare_outbound_draft(store.conn, folder, attachments=[reference], **args)
        assert exc.value.details == {"code": "UNSAFE_ATTACHMENT_PATH"}

    link = folder / "link"
    try:
        link.symlink_to(store.root, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(store.root)],
            check=True,
            capture_output=True,
        )
    with pytest.raises(PfoError) as exc:
        prepare_outbound_draft(
            store.conn,
            folder,
            attachments=[link / external.name],
            **args,
        )
    assert exc.value.details == {"code": "UNSAFE_ATTACHMENT_PATH"}
    assert store.conn.execute("SELECT COUNT(*) FROM mail_outbox").fetchone()[0] == 0


def test_rolls_back_outbox_if_audit_fails(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> str:
        raise PfoError("INTERNAL_ERROR", "falha de teste")

    monkeypatch.setattr("pfo.mail_guard.outbound_guard.record_mail_audit", fail)
    with pytest.raises(PfoError, match="falha de teste"):
        prepare_outbound_draft(
            store.conn,
            store.root,
            profile_id="PF",
            account_id=store.accounts["PF"],
            to=[_DEST],
            subject=_SUBJECT,
            body=_BODY,
        )
    assert store.conn.execute("SELECT COUNT(*) FROM mail_outbox").fetchone()[0] == 0
