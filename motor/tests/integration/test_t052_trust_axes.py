"""TC-050A trust axes, immutable assessment history and sanitized inspection."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pfo.core.audit import new_id
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import (
    assess_message_trust,
    classify_and_persist_dte_message,
    ensure_mail_account,
    ingest_raw_mime_stream,
    inspect_message_report,
    list_doc_conflicts,
    reconcile_doc_with_bank_ref,
    record_human_authorization,
    resolve_doc_conflict,
    upsert_local_beneficiary,
)
from pfo.mail_guard.blob_store import record_mail_audit
from pfo.mail_guard.extractors import PersistedDocument, extract_and_persist_attachment_docs
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_SUPPLIER = "12ABC34501DE35"
_OTHER = "11222333000181"
# Synthetic format test, not a payable instrument.
_BARCODE = "00195168000001234560000000000000000000000001"
_CENTS = 123456
_BODY_MARKER = "undeclared-body-fixture-sentinel"
_META_MARKER = "private-attachment-metadata-sentinel"
_REASON_MARKER = "human-justification-fixture-sentinel"
_FROM = "billing@fixture.example"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    with closing(connect(tmp_path / "pfo.db")) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, tmp_path


class _OfflineDns:
    def __init__(self, public_key: bytes) -> None:
        encoded = base64.b64encode(public_key).decode("ascii")
        self.records = {
            "fixture._domainkey.fixture.example": (f"v=DKIM1; k=ed25519; p={encoded}",),
            "_dmarc.fixture.example": ("v=DMARC1; p=reject",),
        }

    def resolve_txt(self, domain: str) -> tuple[str, ...]:
        return self.records.get(domain, ())


@pytest.fixture
def signer() -> tuple[Ed25519PrivateKey, _OfflineDns]:
    key = Ed25519PrivateKey.generate()
    return key, _OfflineDns(key.public_key().public_bytes_raw())


def _sign(message: bytes, key: Ed25519PrivateKey) -> bytes:
    head, _, body = message.partition(b"\r\n\r\n")
    bh = base64.b64encode(hashlib.sha256(body.rstrip(b"\r\n") + b"\r\n").digest())
    stub = (
        b"DKIM-Signature: v=1; a=ed25519-sha256; c=simple/simple; d=fixture.example; s=fixture;\r\n"
        b" h=from:subject; bh=" + bh + b"; b="
    )
    covered = [
        next(line for line in head.split(b"\r\n") if line.lower().startswith(name + b":"))
        for name in (b"from", b"subject")
    ]
    signed = b"\r\n".join([*covered, stub])
    signature = base64.b64encode(key.sign(hashlib.sha256(signed).digest()))
    return stub + signature + b"\r\n" + message


def _wire(
    subject: str,
    *,
    sender: str = _FROM,
    boleto_for: str | None = _SUPPLIER,
    include_calendar: bool = False,
) -> bytes:
    mail = EmailMessage(policy=SMTP)
    mail["From"], mail["Subject"] = sender, subject
    mail["Date"] = "Fri, 4 Dec 2026 10:00:00 -0300"
    mail["Message-ID"] = "<shared-fixture@example.invalid>"
    mail["Authentication-Results"] = f"mx.fixture.example; dkim=pass reason={_BODY_MARKER}"
    mail.set_content(f"<p>{_BODY_MARKER}</p>", subtype="html")
    if boleto_for is not None:
        mail.add_attachment(
            f"{_BARCODE}\nCedente CNPJ: {boleto_for}\n".encode(),
            maintype="text",
            subtype="plain",
            filename=f"{_META_MARKER}.txt",
        )
    if include_calendar:
        # Benign calendar data only. Its presence must not turn into an agenda write.
        mail.add_attachment(
            b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            b"UID:fixture\r\nDTSTART:20261204T140000Z\r\nSUMMARY:Local fixture\r\n"
            b"END:VEVENT\r\nEND:VCALENDAR\r\n",
            maintype="text",
            subtype="calendar",
            filename="fixture.ics",
        )
    return mail.as_bytes()


def _ingest(
    db: tuple[sqlite3.Connection, Path], mime: bytes, *, profile_id: str = "PF"
) -> tuple[str, list[str]]:
    conn, base = db
    account = ensure_mail_account(
        conn, profile_id=profile_id, email_address="owner@example.invalid"
    )
    msg = ingest_raw_mime_stream(
        conn, base, profile_id=profile_id, account_id=account, stream=io.BytesIO(mime)
    )["message_pk"]
    attachments = [
        str(row[0])
        for row in conn.execute(
            "SELECT attachment_pk FROM mail_attachments WHERE profile_id=? AND message_pk=? ORDER BY rowid",
            (profile_id, msg),
        )
    ]
    return msg, attachments


def _extract(
    db: tuple[sqlite3.Connection, Path], message: str, attachment: str
) -> PersistedDocument:
    conn, base = db
    result = extract_and_persist_attachment_docs(
        conn, base, profile_id="PF", message_pk=message, attachment_pk=attachment
    )
    assert result["parse_status"] == "PARSED"
    (document,) = result["documents"]
    return document


def _confirm(conn: sqlite3.Connection, doc_id: str, *, bank_tax_id: str = _SUPPLIER) -> None:
    upsert_local_beneficiary(
        conn, profile_id="PF", name="Fornecedor sintético", cnpj_cpf=_SUPPLIER, bank_code="001"
    )
    reconcile_doc_with_bank_ref(
        conn,
        profile_id="PF",
        doc_id=doc_id,
        bank_ref="private-bank-reference-fixture",
        bank_beneficiary_cnpj=bank_tax_id,
        bank_amount_cents=_CENTS,
    )


def test_tc050a_dkim_pass_never_masks_beneficiary_mismatch(
    db: tuple[sqlite3.Connection, Path], signer: tuple[Ed25519PrivateKey, _OfflineDns]
) -> None:
    conn, base = db
    key, dns = signer
    message, attachments = _ingest(db, _sign(_wire("Boleto sintético", include_calendar=True), key))
    boleto = _extract(db, message, attachments[0])
    assert boleto["doc_type"] == "BOLETO" and boleto["amount_cents"] == _CENTS
    assert _extract(db, message, attachments[1])["doc_type"] == "TRIAGE_MANUAL"
    _confirm(conn, boleto["doc_id"], bank_tax_id=_OTHER)
    result = assess_message_trust(conn, base, profile_id="PF", message_pk=message, dns_resolver=dns)
    assert result["domain_auth"] == "VERIFIED_PASS"
    assert result["external_confirmation"] == "BENEFICIARY_MISMATCH"
    assert result["promotion_allowed"] is False
    approved = record_human_authorization(
        conn,
        profile_id="PF",
        message_pk=message,
        decision="APPROVED_BOUND",
        bound_hash=result["bound_hash"],
    )
    assert approved["human_authorization"] == "APPROVED_BOUND"
    assert approved["external_confirmation"] == "BENEFICIARY_MISMATCH"
    assert approved["promotion_allowed"] is False
    assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0
    for value in [
        json.dumps(result),
        *(row[0] for row in conn.execute("SELECT evidence_json FROM mail_trust_assessments")),
    ]:
        assert not any(word in value.lower() for word in ("score", "overall_badge", _BODY_MARKER))


def test_document_precedence_and_scope_both_sides_of_conflict(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = db
    first, [first_attachment] = _ingest(db, _wire("Original"))
    second, [second_attachment] = _ingest(db, _wire("Divergente", boleto_for=_OTHER))
    _extract(db, first, first_attachment)
    _extract(db, second, second_attachment)
    [conflict] = list_doc_conflicts(conn, profile_id="PF", message_pk=first)
    conn.execute(
        "UPDATE mail_attachments SET parse_status='SANDBOX_REJECTED' WHERE attachment_pk=?",
        (first_attachment,),
    )
    for msg in (first, second):
        result = assess_message_trust(conn, base, profile_id="PF", message_pk=msg)
        assert result["doc_integrity"] == "CONFLICT_DETECTED" and not result["promotion_allowed"]
        assert (
            inspect_message_report(conn, base, profile_id="PF", message_pk=msg)["open_conflicts"][
                0
            ]["conflict_id"]
            == conflict["conflict_id"]
        )

    resolve_doc_conflict(
        conn,
        profile_id="PF",
        conflict_id=conflict["conflict_id"],
        resolution="RESOLVED_KEEP_EXISTING",
    )
    for status, expected in [
        ("SANDBOX_REJECTED", "MALFORMED"),
        ("LOCKED", "ENCRYPTED_LOCKED"),
        ("PENDING", "UNSUPPORTED_LAYOUT"),
        ("UNSUPPORTED", "UNSUPPORTED_LAYOUT"),
        ("PARSED", "HOMOLOGATED_OK"),
    ]:
        conn.execute(
            "UPDATE mail_attachments SET parse_status=? WHERE attachment_pk=?",
            (status, first_attachment),
        )
        verdict = assess_message_trust(conn, base, profile_id="PF", message_pk=first)
        assert verdict["doc_integrity"] == expected


def test_sandbox_rejection_and_malformed_triage_have_distinct_precedence(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = db
    wire = EmailMessage(policy=SMTP)
    wire["From"], wire["Subject"] = _FROM, "DTD fixture"
    wire.set_content("Fixture inerte")
    # A harmless DTD declaration exercises the parser boundary without any external entity.
    wire.add_attachment(
        b"<!DOCTYPE NFe><NFe/>", maintype="application", subtype="xml", filename="fixture.xml"
    )
    msg, [attachment] = _ingest(db, wire.as_bytes())
    result = extract_and_persist_attachment_docs(
        conn, base, profile_id="PF", message_pk=msg, attachment_pk=attachment
    )
    assert result["parse_status"] == "SANDBOX_REJECTED"
    assert (
        assess_message_trust(conn, base, profile_id="PF", message_pk=msg)["doc_integrity"]
        == "MALFORMED"
    )

    other, [] = _ingest(db, _wire("Só documento desconhecido", boleto_for=None))
    conn.execute(
        """INSERT INTO mail_extracted_docs(doc_id, profile_id, message_pk, doc_type,
            recommended_action, payload_json, created_at)
        VALUES(?, 'PF', ?, 'TRIAGE_MANUAL', 'manual-triage', ?, '2026-12-04T12:00:00Z')""",
        (new_id("mdoc"), other, json.dumps({"reason": "LAYOUT_NOT_HOMOLOGATED"})),
    )
    assert (
        assess_message_trust(conn, base, profile_id="PF", message_pk=other)["doc_integrity"]
        == "UNSUPPORTED_LAYOUT"
    )
    conn.execute(
        "UPDATE mail_extracted_docs SET payload_json=? WHERE message_pk=?",
        (json.dumps({"reason": "NFE_KEY_INVALID"}), other),
    )
    assert (
        assess_message_trust(conn, base, profile_id="PF", message_pk=other)["doc_integrity"]
        == "MALFORMED"
    )


def test_dte_precedes_confirmed_bank_and_mismatch_precedes_dte(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = db
    wire = _wire("Nova notificação do DTE", sender="aviso@sefaz.sp.gov.br")
    message, [attachment] = _ingest(db, wire)
    doc = _extract(db, message, attachment)
    assert classify_and_persist_dte_message(conn, profile_id="PF", message_pk=message) is not None
    missing = assess_message_trust(conn, base, profile_id="PF", message_pk=message)
    assert missing["external_confirmation"] == "BENEFICIARY_UNVERIFIED"
    _confirm(conn, doc["doc_id"])
    outcome = assess_message_trust(conn, base, profile_id="PF", message_pk=message)
    assert outcome["doc_integrity"] == "HOMOLOGATED_OK"
    assert outcome["external_confirmation"] == "PORTAL_VERIFY_REQUIRED"
    assert not outcome["promotion_allowed"]
    _confirm(conn, doc["doc_id"], bank_tax_id=_OTHER)
    assert (
        assess_message_trust(conn, base, profile_id="PF", message_pk=message)[
            "external_confirmation"
        ]
        == "BENEFICIARY_MISMATCH"
    )


def _history(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return [
        tuple(row) for row in conn.execute("SELECT * FROM mail_trust_assessments ORDER BY rowid")
    ]


def test_human_authorization_is_append_only_bound_and_expires(
    db: tuple[sqlite3.Connection, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, base = db
    message, [attachment] = _ingest(db, _wire("Validação humana"))
    doc = _extract(db, message, attachment)
    _confirm(conn, doc["doc_id"])
    now = datetime(2026, 12, 4, 12, tzinfo=UTC)
    monkeypatch.setattr("pfo.mail_guard.trust_axes.now_utc", lambda: now)
    first = assess_message_trust(conn, base, profile_id="PF", message_pk=message)
    assert first["human_authorization"] == "PENDING" and not first["promotion_allowed"]
    old_history = _history(conn)
    for actor in ("agent", "system"):
        with pytest.raises(PfoError) as denied:
            record_human_authorization(
                conn,
                profile_id="PF",
                message_pk=message,
                decision="APPROVED_BOUND",
                bound_hash=first["bound_hash"],
                actor=actor,
            )
        assert denied.value.code == "SECURITY_ERROR"
        assert denied.value.details["code"] == "HUMAN_AUTHORIZATION_BLOCKED"
    with pytest.raises(PfoError) as foreign_binding:
        record_human_authorization(
            conn,
            profile_id="PF",
            message_pk=message,
            decision="APPROVED_BOUND",
            bound_hash="0" * 64,
        )
    assert foreign_binding.value.details["code"] == "BOUND_HASH_MISMATCH"
    assert _history(conn) == old_history
    approved = record_human_authorization(
        conn,
        profile_id="PF",
        message_pk=message,
        decision="APPROVED_BOUND",
        bound_hash=first["bound_hash"],
        expires_at="2026-12-04T09:01:00-03:00",
        reason=_REASON_MARKER,
    )
    assert approved["human_authorization"] == "APPROVED_BOUND" and approved["promotion_allowed"]
    assert _REASON_MARKER not in repr(approved)
    again = assess_message_trust(conn, base, profile_id="PF", message_pk=message)
    assert again["human_authorization"] == "APPROVED_BOUND" and again["promotion_allowed"]
    historical = _history(conn)
    assert historical[:1] == old_history and len(historical) == 3
    now = datetime(2026, 12, 4, 12, 1, tzinfo=UTC)
    read_only = inspect_message_report(conn, base, profile_id="PF", message_pk=message)
    assert read_only["assessment_stale"] and not read_only["promotion_allowed"]
    assert _history(conn) == historical
    expired = assess_message_trust(conn, base, profile_id="PF", message_pk=message)
    assert expired["human_authorization"] == "EXPIRED" and not expired["promotion_allowed"]
    assert _history(conn)[:-1] == historical
    report = inspect_message_report(conn, base, profile_id="PF", message_pk=message)
    assert report["human_authorization"] == "EXPIRED" and not report["assessment_stale"]
    assert any(
        event.get("change")
        == {
            "axis": "human_authorization",
            "previous": "APPROVED_BOUND",
            "current": "EXPIRED",
        }
        for event in report["audit_trail"]
    )
    assert [
        row[0]
        for row in conn.execute(
            "SELECT action FROM mail_audit_events WHERE action LIKE 'HUMAN_AUTHORIZATION_%' ORDER BY rowid"
        )
    ] == [
        "HUMAN_AUTHORIZATION_BLOCKED",
        "HUMAN_AUTHORIZATION_BLOCKED",
        "HUMAN_AUTHORIZATION_RECORDED",
    ]


def test_changes_to_bound_evidence_cannot_inherit_approval(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = db
    message, [attachment] = _ingest(db, _wire("Vínculo do documento"))
    doc = _extract(db, message, attachment)
    _confirm(conn, doc["doc_id"])
    first = assess_message_trust(conn, base, profile_id="PF", message_pk=message)
    approved = record_human_authorization(
        conn,
        profile_id="PF",
        message_pk=message,
        decision="APPROVED_BOUND",
        bound_hash=first["bound_hash"],
    )
    assert approved["promotion_allowed"]
    conn.execute(
        "UPDATE mail_attachments SET filename_sanitized=? WHERE attachment_pk=?",
        ("renamed-fixture.txt", attachment),
    )
    stale = inspect_message_report(conn, base, profile_id="PF", message_pk=message)
    assert stale["assessment_stale"] and not stale["promotion_allowed"]
    assert stale["current_bound_hash"] != approved["bound_hash"]
    with pytest.raises(PfoError) as outdated:
        record_human_authorization(
            conn,
            profile_id="PF",
            message_pk=message,
            decision="APPROVED_BOUND",
            bound_hash=approved["bound_hash"],
        )
    assert outdated.value.details["code"] == "BOUND_HASH_MISMATCH"
    approved = record_human_authorization(
        conn,
        profile_id="PF",
        message_pk=message,
        decision="APPROVED_BOUND",
        bound_hash=stale["current_bound_hash"],
    )
    assert approved["promotion_allowed"]
    # New independent observation agrees but is different evidence.
    reconcile_doc_with_bank_ref(
        conn,
        profile_id="PF",
        doc_id=doc["doc_id"],
        bank_ref="second-independent-observation",
        bank_beneficiary_cnpj=_SUPPLIER,
        bank_amount_cents=_CENTS,
    )
    refreshed = assess_message_trust(conn, base, profile_id="PF", message_pk=message)
    assert refreshed["external_confirmation"] == "BANK_CONFIRMED"
    assert refreshed["bound_hash"] != approved["bound_hash"]
    assert refreshed["human_authorization"] == "PENDING"
    assert not refreshed["promotion_allowed"]
    rejected = record_human_authorization(
        conn,
        profile_id="PF",
        message_pk=message,
        decision="REJECTED",
        bound_hash=refreshed["bound_hash"],
    )
    assert rejected["human_authorization"] == "REJECTED" and not rejected["promotion_allowed"]
    assert (
        assess_message_trust(conn, base, profile_id="PF", message_pk=message)["human_authorization"]
        == "REJECTED"
    )
    conn.execute(
        "UPDATE mail_attachments SET parse_status='LOCKED' WHERE attachment_pk=?", (attachment,)
    )
    assert inspect_message_report(conn, base, profile_id="PF", message_pk=message)[
        "assessment_stale"
    ]


def test_report_is_sanitized_and_strictly_profile_local(
    db: tuple[sqlite3.Connection, Path], signer: tuple[Ed25519PrivateKey, _OfflineDns]
) -> None:
    conn, base = db
    key, dns = signer
    raw = _sign(_wire("Inspeção"), key)
    pf, [attachment] = _ingest(db, raw)
    pj, _ = _ingest(db, raw, profile_id="PJ")
    _extract(db, pf, attachment)
    record_mail_audit(
        conn,
        profile_id="PF",
        entity_type="mail_message",
        entity_id=pf,
        action="INGESTED",
        actor="system",
        details={"unstructured": _BODY_MARKER, "trust_score": 99},
    )
    report = inspect_message_report(
        conn, base, profile_id="PF", message_pk=pf, evaluate=True, dns_resolver=dns
    )
    assert report["profile_id"] == "PF" and report["domain_auth"] == "VERIFIED_PASS"
    assert report["doc_integrity"] == "HOMOLOGATED_OK"
    evidence = report["evidence"]["authentication"]
    assert evidence["cryptographically_verified"]["dkim"][0]["status"] == "PASS"
    assert evidence["cryptographically_verified"]["dmarc"]["policy_domain"] == "fixture.example"
    assert evidence["heuristic"]["author_domain"] == "fixture.example"
    display = json.dumps(report)
    for non_public in (
        _BODY_MARKER,
        _META_MARKER,
        "blob_rel_path",
        "content-transfer-encoding",
        "trust_score",
        "risk_score",
        "<p>",
        "DKIM-Signature:",
    ):
        assert non_public not in display
    assert len(report["attachments"]) == len(report["documents"]) == 1
    assert len(report["audit_trail"]) >= 4

    old_history = _history(conn)
    with pytest.raises(PfoError) as cross:
        inspect_message_report(conn, base, profile_id="PJ", message_pk=pf, evaluate=True)
    assert cross.value.details["code"] == "DLP_PROFILE_BOUNDARY"
    with pytest.raises(PfoError) as crossed_auth:
        record_human_authorization(
            conn,
            profile_id="PF",
            message_pk=pj,
            decision="APPROVED_BOUND",
            bound_hash=report["bound_hash"],
        )
    assert crossed_auth.value.details["code"] == "DLP_PROFILE_BOUNDARY"
    assert _history(conn) == old_history
    other = inspect_message_report(conn, base, profile_id="PJ", message_pk=pj)
    assert other["assessment_id"] is None and other["documents"] == []
    assert other["external_confirmation"] == "NOT_APPLICABLE"
    assert not other["promotion_allowed"] and not other["assessment_stale"]
