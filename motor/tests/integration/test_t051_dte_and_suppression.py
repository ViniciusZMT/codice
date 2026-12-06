"""TC-046/047: fiscal hints and list suppression never contact an external service."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import smtplib
import socket
import sqlite3
import urllib.request
from collections.abc import Iterator
from contextlib import closing
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from typing import NoReturn

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import (
    apply_suppression_to_message,
    classify_and_persist_dte_message,
    classify_dte_notice,
    create_suppression_rule,
    delete_suppression_rule,
    ensure_mail_account,
    ingest_raw_mime_stream,
    inspect_list_unsubscribe,
    inspect_message_unsubscribe,
    list_suppression_rules,
    verify_message_auth,
)
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_PORTAL_FIXTURE = "https://aviso.example.invalid/portal?opaque=TC046-synthetic"
_UNSUB_FIXTURE = "https://spam.example/unsub?opaque=TC047-synthetic"


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    attempts: list[bool] = []

    def denied(*args: object, **kwargs: object) -> NoReturn:
        attempts.append(True)
        raise AssertionError("No network or outbound transport is permitted in TC-046/047")

    monkeypatch.setattr(socket, "socket", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(httpx.Client, "request", denied)
    monkeypatch.setattr(httpx.AsyncClient, "request", denied)
    monkeypatch.setattr(urllib.request, "urlopen", denied)
    monkeypatch.setattr(smtplib.SMTP, "sendmail", denied)
    yield
    assert attempts == []


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    with closing(connect(tmp_path / "pfo.db")) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, tmp_path


def _raw(
    from_addr: str, subject: str, *, body: str = "Fixture", list_id: str | None = None
) -> bytes:
    msg = EmailMessage(policy=SMTP)
    msg["From"] = from_addr
    msg["Subject"] = subject
    msg["Date"] = "Fri, 4 Dec 2026 10:00:00 -0300"
    if list_id is not None:
        msg["List-Id"] = list_id
    msg.set_content(body)
    return msg.as_bytes()


def _ingest(db: tuple[sqlite3.Connection, Path], message: bytes, *, profile: str = "PF") -> str:
    conn, base = db
    account = ensure_mail_account(conn, profile_id=profile, email_address="owner@example.invalid")
    return ingest_raw_mime_stream(
        conn, base, profile_id=profile, account_id=account, stream=io.BytesIO(message)
    )["message_pk"]


def _flags(conn: sqlite3.Connection, message_pk: str) -> tuple[int, int, int]:
    row = conn.execute(
        """SELECT has_list_unsub, unsub_dkim_aligned, suppressed_locally
        FROM mail_messages WHERE message_pk=?""",
        (message_pk,),
    ).fetchone()
    return row[0], row[1], row[2]


def test_tc046_dte_pj_labeled_for_manual_check_without_deadline(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = db
    content = (
        f"Nova mensagem na caixa postal. Ciência tácita em 10 dias. 18/12/2026. {_PORTAL_FIXTURE}"
    )
    wire = _raw("avisos@sefaz.sp.gov.br", "DTE — nova intimação", body=content)
    pj, pf = _ingest(db, wire, profile="PJ"), _ingest(db, wire, profile="PF")
    outcome = classify_and_persist_dte_message(
        conn, profile_id="PJ", message_pk=pj, sanitized_text=content
    )
    assert outcome is not None and outcome["created"]
    assert outcome["authority"] == "DTE_SEFAZ"
    assert outcome["recommended_action"] == "verify-official-portal"
    assert outcome["manual_portal_verification_required"] is True
    assert outcome["legal_deadline_recorded"] is outcome["portal_accessed"] is False
    assert outcome["due_date"] is None
    assert outcome["business_key"] == f"dte:DTE_SEFAZ:{pj}"
    again = classify_and_persist_dte_message(conn, profile_id="PJ", message_pk=pj)
    assert again == {**outcome, "created": False}

    with pytest.raises(PfoError) as cross:
        classify_and_persist_dte_message(conn, profile_id="PF", message_pk=pj)
    assert cross.value.details["code"] == "DLP_PROFILE_BOUNDARY"
    (row,) = conn.execute(
        "SELECT profile_id, message_pk, doc_type, due_date, payload_json FROM mail_extracted_docs"
    ).fetchall()
    assert tuple(row)[:4] == ("PJ", pj, "DTE_NOTICE", None)
    payload = json.loads(row["payload_json"])
    assert payload["matched_signals"]
    assert payload["portal_accessed"] is payload["legal_deadline_recorded"] is False
    assert "10 dias" not in row["payload_json"] and "18/12/2026" not in row["payload_json"]
    assert _PORTAL_FIXTURE not in row["payload_json"]
    assert (
        conn.execute(
            "SELECT count(*) FROM mail_extracted_docs WHERE message_pk=?", (pf,)
        ).fetchone()[0]
        == 0
    )
    assert conn.execute("SELECT count(*) FROM calendar_events").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM bills").fetchone()[0] == 0  # financial obligations
    assert conn.execute("SELECT count(*) FROM staging_drafts").fetchone()[0] == 0
    (audit,) = conn.execute(
        "SELECT profile_id, entity_id, details_json FROM mail_audit_events WHERE action='DTE_NOTICE_CLASSIFIED'"
    ).fetchall()
    assert tuple(audit)[:2] == ("PJ", outcome["doc_id"])
    assert json.loads(audit[2]) == payload


@pytest.mark.parametrize(
    ("sender", "subject", "body", "authority"),
    [
        ("avisos@rfb.gov.br", "Nova notificação no e-CAC", None, "ECAC_RFB"),
        ("noreply@domicilio.trabalho.gov.br", "Nova mensagem na sua caixa postal", None, "DET"),
        ("fiscal@prefeitura.sp.gov.br", "ISS - intimação eletrônica", None, "PREFEITURA"),
        ("avisos@estado.gov.br", "Mensagem recebida", "Domicílio Tributário Eletrônico", "DTE"),
        ("notifica@estado.gov.br", "Sua comunicação", "Nova intimação da SEFAZ", "DTE_SEFAZ"),
        ("vendas@example.invalid", "Promoção — nova mensagem", "Cupom DTE", None),
        ("falso@rfb.gov.br.example.invalid", "Nova intimação no e-CAC", None, None),
        ("boletim@prefeitura.sp.gov.br", "Curso sobre o DTE municipal", None, None),
        ("agenda@gov.br", "Sua inscrição para o seminário", None, None),
    ],
)
def test_dte_classification_is_bounded_and_never_a_claim_of_authenticity(
    sender: str, subject: str, body: str | None, authority: str | None
) -> None:
    result = classify_dte_notice(sender, subject, body)
    if authority is None:
        assert result is None
    else:
        assert result is not None and result["authority"] == authority
        assert "government_sender_domain_claim" in result["matched_signals"]
        assert result["due_date"] is None and result["portal_accessed"] is False


class _FixtureDns:
    def __init__(self, public_key: bytes) -> None:
        record = base64.b64encode(public_key).decode("ascii")
        self.records = {
            "local._domainkey.spam.example": (f"v=DKIM1; k=ed25519; p={record}",),
            "_dmarc.spam.example": ("v=DMARC1; p=reject",),
        }

    def resolve_txt(self, domain: str) -> tuple[str, ...]:
        return self.records.get(domain, ())


def _signed_newsletter() -> tuple[bytes, _FixtureDns]:
    key = Ed25519PrivateKey.generate()
    body = b"Local fixture newsletter\r\n"
    fields = [
        b"From: Fixture <newsletter@spam.example>",
        b"Subject: Newsletter fixture",
        f"List-Unsubscribe: <{_UNSUB_FIXTURE}>, <mailto:leave@spam.example>".encode(),
        b"List-Unsubscribe-Post: List-Unsubscribe=One-Click",
    ]
    digest = base64.b64encode(hashlib.sha256(body).digest())
    stub = (
        b"DKIM-Signature: v=1; a=ed25519-sha256; c=simple/simple; d=spam.example; s=local;\r\n"
        b" h=from:subject:list-unsubscribe:list-unsubscribe-post; bh=" + digest + b"; b="
    )
    data = b"".join(field + b"\r\n" for field in fields)
    signature = base64.b64encode(key.sign(hashlib.sha256(data + stub).digest()))
    return (
        stub
        + signature
        + b"\r\n"
        + data
        + b"List-Id: Newsletter <Updates.Spam.Example>\r\n\r\n"
        + body,
        _FixtureDns(key.public_key().public_bytes_raw()),
    )


def test_tc047_dkim_covered_one_click_is_inert_and_can_be_suppressed(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = db
    wire, resolver = _signed_newsletter()
    pf, pj = _ingest(db, wire), _ingest(db, wire, profile="PJ")
    unsigned_signal = inspect_list_unsubscribe(wire)
    assert unsigned_signal["has_rfc8058_one_click"] and not unsigned_signal["unsub_dkim_aligned"]
    proof = verify_message_auth(conn, base, profile_id="PF", message_pk=pf, dns_resolver=resolver)
    assert proof["domain_auth"] == "VERIFIED_PASS" and proof["unsub_dkim_aligned"]
    conn.execute(
        "UPDATE mail_messages SET has_list_unsub=0 WHERE profile_id='PF' AND message_pk=?", (pf,)
    )
    inspected = inspect_message_unsubscribe(conn, base, profile_id="PF", message_pk=pf)
    assert inspected == {
        "has_list_unsub": True,
        "has_rfc8058_one_click": True,
        "unsub_dkim_aligned": True,
        "list_id": "updates.spam.example",
        "mechanisms": ["https", "mailto"],
        "outbound_http_performed": False,
    }
    assert _flags(conn, pf) == (1, 1, 0)
    assert _flags(conn, pj) == (1, 0, 0)
    assert not inspect_message_unsubscribe(
        conn, base, profile_id="PF", message_pk=pf, unsub_dkim_aligned=False
    )["unsub_dkim_aligned"]
    assert _flags(conn, pf) == (1, 0, 0)
    assert inspect_message_unsubscribe(
        conn,
        base,
        profile_id="PF",
        message_pk=pf,
        unsub_dkim_aligned=proof["unsub_dkim_aligned"],
    )["unsub_dkim_aligned"]
    assert "TC047-synthetic" not in repr(inspected)
    with pytest.raises(PfoError) as cross:
        inspect_message_unsubscribe(conn, base, profile_id="PJ", message_pk=pf)
    assert cross.value.details["code"] == "DLP_PROFILE_BOUNDARY"

    rule = create_suppression_rule(
        conn, profile_id="PF", match_type="LIST_ID", match_value="<UPDATES.SPAM.EXAMPLE>"
    )
    assert rule["suppressed_message_count"] == 1 and rule["outbound_http_performed"] is False
    assert _flags(conn, pf) == (1, 1, 1) and _flags(conn, pj) == (1, 0, 0)
    assert conn.execute("SELECT count(*) FROM mail_outbox").fetchone()[0] == 0
    assert all(
        "TC047-synthetic" not in row[0]
        for row in conn.execute("SELECT details_json FROM mail_audit_events")
    )


@pytest.mark.parametrize(
    ("headers", "expected_mechanisms"),
    [
        (b"List-Unsubscribe: <http://example.invalid/off>\r\n", ["http"]),
        (
            b"List-Unsubscribe: <https://example.invalid/a>, <https://example.invalid/b>\r\n",
            ["https"],
        ),
        (
            b"List-Unsubscribe: <https://example.invalid/a>\r\nList-Unsubscribe: <https://example.invalid/b>\r\n",
            [],
        ),
        (
            b"List-Unsubscribe: <https://example.invalid/a>\r\nList-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n",
            ["https"],
        ),
        (b"List-Unsubscribe: <javascript:example>\r\n", []),
        (b"List-Unsubscribe: <https://user:opaque@example.invalid/a>\r\n", []),
        (b"List-Unsubscribe: <https://example.invalid/off>, <https:malformed>\r\n", ["https"]),
    ],
)
def test_malformed_or_ambiguous_headers_do_not_declare_one_click(
    headers: bytes,
    expected_mechanisms: list[str],
) -> None:
    result = inspect_list_unsubscribe(
        b"From: news@example.invalid\r\n"
        + headers
        + b"List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n"
        b"Authentication-Results: evil.example; dkim=pass\r\n"
        b"List-Id: <a.list.example>\r\nList-Id: <b.list.example>\r\n\r\n"
    )
    assert result["has_list_unsub"]
    assert result["mechanisms"] == expected_mechanisms
    assert not result["has_rfc8058_one_click"] and not result["unsub_dkim_aligned"]
    assert result["list_id"] is None


def test_body_is_never_parsed_as_unsubscribe_headers() -> None:
    signal = inspect_list_unsubscribe(
        b"Subject: fixture\r\n\r\nList-Unsubscribe: <https://example.invalid/a>\r\n"
        b"List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\nList-Id: <a.list.example>\r\n"
    )
    assert not signal["has_list_unsub"] and not signal["has_rfc8058_one_click"]
    assert signal["list_id"] is None
    with pytest.raises(PfoError, match="limite"):
        inspect_list_unsubscribe(b"Subject: " + b"x" * 65536)


def test_exact_domain_and_list_rules_apply_locally_and_delete_recomputes(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = db
    exact = _ingest(db, _raw("Sales@EXAMPLE.COM", "exact"))
    sub = _ingest(db, _raw("news@promo.example.com", "subdomain"))
    fake = _ingest(db, _raw("news@notexample.com", "not a subdomain"))
    root = _ingest(db, _raw("other@example.com", "root domain"))
    member = _ingest(db, _raw("news@other.net", "list only", list_id="News <Offers.Example.Com>"))
    pj = _ingest(db, _raw("news@promo.example.com", "subdomain"), profile="PJ")

    sender = create_suppression_rule(
        conn, profile_id="PF", match_type="SENDER_EXACT", match_value="SALES@Example.COM"
    )
    assert sender["created"] and sender["suppressed_message_count"] == 1
    assert _flags(conn, exact)[2] == 1 and _flags(conn, root)[2] == 0
    domain = create_suppression_rule(
        conn, profile_id="PF", match_type="DOMAIN", match_value="EXAMPLE.COM"
    )
    assert domain["suppressed_message_count"] == 2
    assert [_flags(conn, pk)[2] for pk in (exact, sub, fake, root, member, pj)] == [
        1,
        1,
        0,
        1,
        0,
        0,
    ]
    again = create_suppression_rule(
        conn, profile_id="PF", match_type="DOMAIN", match_value="example.com"
    )
    assert again["rule_id"] == domain["rule_id"] and not again["created"]
    assert again["suppressed_message_count"] == 0

    mailing = create_suppression_rule(
        conn, profile_id="PF", match_type="LIST_ID", match_value="offers.example.com"
    )
    assert mailing["suppressed_message_count"] == 1 and not mailing["uninspected_message_count"]
    new_item = _ingest(
        db, _raw("other@other.net", "new item", list_id="Campaign <Offers.Example.Com>")
    )
    applied = apply_suppression_to_message(conn, profile_id="PF", message_pk=new_item)
    assert applied["suppressed_locally"] and applied["changed"]
    assert not apply_suppression_to_message(conn, profile_id="PF", message_pk=new_item)["changed"]
    assert _flags(conn, member)[2] == 1 and _flags(conn, new_item)[2] == 1

    with pytest.raises(PfoError) as cross:
        delete_suppression_rule(conn, profile_id="PJ", rule_id=domain["rule_id"])
    assert cross.value.details["code"] == "DLP_PROFILE_BOUNDARY"
    outcome = delete_suppression_rule(conn, profile_id="PF", rule_id=domain["rule_id"])
    assert outcome["deleted"] and outcome["unsuppressed_message_count"] == 2
    assert [_flags(conn, pk)[2] for pk in (exact, sub, fake, root, member, pj)] == [
        1,
        0,
        0,
        0,
        1,
        0,
    ]

    assert [rule["match_value"] for rule in list_suppression_rules(conn, profile_id="PF")] == [
        "sales@example.com",
        "offers.example.com",
    ]
    assert list_suppression_rules(conn, profile_id="PJ") == []
    assert (
        conn.execute(
            "SELECT count(*) FROM mail_audit_events WHERE action='SUPPRESSION_RULE_CREATED'"
        ).fetchone()[0]
        == 3
    )
    assert (
        conn.execute(
            "SELECT count(*) FROM mail_audit_events WHERE action='MESSAGE_SUPPRESSED_LOCALLY'"
        ).fetchone()[0]
        == 5
    )


def test_list_rules_on_missing_local_blobs_report_incomplete_without_silently_hiding(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = db
    external_root = base / "external-blob-root"
    external_root.mkdir()
    message = _ingest(
        (conn, external_root), _raw("news@example.com", "private list", list_id="<local.example>")
    )
    first = create_suppression_rule(
        conn, profile_id="PF", match_type="LIST_ID", match_value="local.example"
    )
    assert first["uninspected_message_count"] == 1 and first["suppressed_message_count"] == 0
    default = apply_suppression_to_message(conn, profile_id="PF", message_pk=message)
    assert default["inspection_incomplete"] and not default["suppressed_locally"]
    replay = create_suppression_rule(
        conn,
        profile_id="PF",
        match_type="LIST_ID",
        match_value="local.example",
        base_dir=external_root,
    )
    assert not replay["created"] and replay["suppressed_message_count"] == 1
    assert _flags(conn, message)[2] == 1


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("DOMAIN", "example.com/route"),
        ("DOMAIN", "example.com\r\nList-Id: injected.example"),
        ("SENDER_EXACT", "Name <sales@example.com>"),
        ("LIST_ID", " <offers.example.com>"),
        ("LIST_ID", "<offers .example.com>"),
    ],
)
def test_suppression_rules_require_safe_identifiers_and_human_mutations(
    db: tuple[sqlite3.Connection, Path], kind: str, value: str
) -> None:
    conn, _ = db
    with pytest.raises(PfoError) as malformed:
        create_suppression_rule(conn, profile_id="PF", match_type=kind, match_value=value)
    assert malformed.value.code == "VALIDATION_ERROR"
    with pytest.raises(PfoError) as unauthorized:
        create_suppression_rule(
            conn, profile_id="PF", match_type="DOMAIN", match_value="example.com", actor="agent"
        )
    assert unauthorized.value.code == "SECURITY_ERROR"
    assert list_suppression_rules(conn, profile_id="PF") == []
