"""T-056: End-to-end integration matrix for TC-041 through TC-049."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import smtplib
import socket
import sqlite3
import subprocess
import sys
import tracemalloc
import urllib.request
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import closing
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from typing import Any, NoReturn

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.mail_guard import (
    classify_and_persist_dte_message,
    compute_nfe_access_key_dv,
    ensure_mail_account,
    ingest_mbox_stream,
    ingest_raw_mime_stream,
    normalize_cnpj,
    prepare_outbound_draft,
    upsert_local_beneficiary,
    validate_cnpj,
    validate_nfe_access_key,
    verify_raw_mime_auth,
)
from pfo.mail_guard.extractors import extract_and_persist_attachment_docs
from pfo.mail_guard.sandbox_worker import run_sandbox_parse_bytes
from pfo.portability.crypto import unpack_container
from pfo.portability.exporter import export_pfo_archive
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_CNPJ_ALPHA = "12ABC34501DE35"
_CNPJ_ALPHA_FMT = "12.ABC.345/01DE-35"
_NFE_BASE = f"352610{_CNPJ_ALPHA}55001000000001112345678"
_NFE_KEY = _NFE_BASE + compute_nfe_access_key_dv(_NFE_BASE)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[Path, sqlite3.Connection, dict[str, str]]]:
    bank = tmp_path / "pfo.db"
    with closing(connect(bank)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        accounts = {
            profile: ensure_mail_account(
                conn,
                profile_id=profile,
                email_address=f"owner-{profile.lower()}@example.invalid",
                provider="gmail",
                supports_sent_check=True,
            )
            for profile in ("PF", "PJ")
        }
        yield bank, conn, accounts


def _clean_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "PFO_HUMAN_APPROVAL_SECRET",
            "PFO_HUMAN_APPROVER_ANCHOR_FILE",
            "PFO_PASSPHRASE",
            "PFO_MAIL_GMAIL_ACCESS_TOKEN",
            "PFO_MAIL_GMAIL_ACCOUNT_ID",
        }
    }


def _cli_json(bank: Path, *args: str, profile: str = "PF") -> dict[str, Any]:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pfo.cli",
            "mail-guard",
            *args,
            "--profile",
            profile,
            "--db",
            str(bank),
        ],
        capture_output=True,
        env=_clean_env(),
        timeout=45,
        check=False,
    )
    reply: dict[str, Any] = json.loads(proc.stdout)
    assert reply["contract_version"] == "5.0"
    assert reply["ok"] is (proc.returncode == 0)
    return reply


def _mcp_calls(bank: Path, *calls: dict[str, Any], profile: str = "PF") -> dict[int, Any]:
    init_req = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    lines = "".join(json.dumps(req) + "\n" for req in (init_req, *calls))
    proc = subprocess.run(
        [sys.executable, "-m", "pfo.mcp.server", "--db", str(bank), "--context", profile],
        input=lines.encode(),
        capture_output=True,
        env=_clean_env(),
        timeout=45,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return {item["id"]: item["result"] for item in map(json.loads, proc.stdout.splitlines())}


def _mcp_call(req_id: int, tool: str, **arguments: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }


class _OfflineDns:
    def __init__(self, records: dict[str, tuple[str, ...]]) -> None:
        self._records = records

    def resolve_txt(self, domain: str) -> Sequence[str]:
        return self._records.get(domain, ())


def _sign_ed25519(
    raw: bytes,
    key: ed25519.Ed25519PrivateKey,
    *,
    signer: str,
    selector: str = "sel1",
    length: int | None = None,
) -> bytes:
    headers, _, body = raw.partition(b"\r\n\r\n")
    canon_body = body.rstrip(b"\r\n") + b"\r\n"
    if length is not None:
        canon_body = canon_body[:length]
    bh = base64.b64encode(hashlib.sha256(canon_body).digest())
    l_tag = f" l={length};".encode() if length is not None else b""
    stub = (
        b"DKIM-Signature: v=1; a=ed25519-sha256; c=simple/simple; d="
        + signer.encode("ascii")
        + b"; s="
        + selector.encode("ascii")
        + b";"
        + l_tag
        + b" h=from:subject; bh="
        + bh
        + b"; b="
    )
    covered = [
        next(line for line in headers.split(b"\r\n") if line.lower().startswith(name + b":"))
        for name in (b"from", b"subject")
    ]
    signed = b"\r\n".join([*covered, stub])
    sig = base64.b64encode(key.sign(hashlib.sha256(signed).digest()))
    return stub + sig + b"\r\n" + raw


def test_tc041_mbox_streaming_bounded_ram_and_three_level_dedupe(
    env: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    bank, conn, accounts = env
    base = bank.parent
    msg_id = "<shared-msg-id@example.invalid>"
    payload_a = (
        b"From: a@example.invalid\r\n"
        b"Date: Fri, 4 Dec 2026 09:00:00 -0300\r\n"
        + f"Message-ID: {msg_id}\r\n".encode("ascii")
        + b"Subject: Streaming A\r\n\r\n"
        + (b"X" * 4096)
    )
    payload_b = (
        b"From: b@example.invalid\r\n"
        b"Date: Fri, 4 Dec 2026 09:05:00 -0300\r\n"
        + f"Message-ID: {msg_id}\r\n".encode("ascii")
        + b"Subject: Streaming B distinct bytes\r\n\r\n"
        + (b"Y" * 4096)
    )
    envelope = b"From sender@example.invalid Fri Dec  4 09:00:00 2026\n"
    mbox_bytes = (
        envelope + payload_a + b"\n" + envelope + payload_a + b"\n" + envelope + payload_b + b"\n"
    )

    tracemalloc.start()
    try:
        results = list(
            ingest_mbox_stream(
                conn,
                base,
                profile_id="PF",
                account_id=accounts["PF"],
                stream=io.BytesIO(mbox_bytes),
            )
        )
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(results) == 3
    assert sum(1 for r in results if r["deduplicated_level"] is None) == 2
    assert sum(1 for r in results if r["deduplicated_level"] == 2) == 1
    assert peak_bytes < 25 * 1024 * 1024

    rows = conn.execute(
        "SELECT message_pk, rfc_message_id FROM mail_messages WHERE profile_id='PF' ORDER BY rowid"
    ).fetchall()
    assert len(rows) == 2
    assert rows[0][1] == msg_id and rows[1][1] == msg_id

    # L1 provider_msg_id dedupe
    l1_first = ingest_raw_mime_stream(
        conn,
        base,
        profile_id="PF",
        account_id=accounts["PF"],
        stream=io.BytesIO(b"From: c@example.invalid\r\nSubject: X\r\n\r\nNew"),
        provider_msg_id="prov-new",
    )
    assert l1_first["deduplicated_level"] is None
    l1_repeat = ingest_raw_mime_stream(
        conn,
        base,
        profile_id="PF",
        account_id=accounts["PF"],
        stream=io.BytesIO(b"From: c@example.invalid\r\nSubject: X\r\n\r\nNew2"),
        provider_msg_id="prov-new",
    )
    assert l1_repeat["deduplicated_level"] == 1


def test_tc042_forged_authentication_results_returns_claim_unverified(
    env: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    bank, _, accounts = env
    eml = bank.parent / "forged.eml"
    msg = EmailMessage(policy=SMTP)
    msg["From"] = "spoof@corp.example.invalid"
    msg["Subject"] = "Spoofed Auth Header"
    msg["Authentication-Results"] = "mx.attacker.invalid; dkim=pass; dmarc=pass; spf=pass"
    msg.set_content("Alegacao forjada no cabecalho.")
    eml.write_bytes(msg.as_bytes())

    ingested = _cli_json(
        bank, "ingest", "--source", "eml", "--file", str(eml), "--account-id", accounts["PF"]
    )["data"]
    assert ingested["ingested"] == 1
    [message_pk] = ingested["message_pks"]

    cli_inspected = _cli_json(bank, "inspect", "--message", message_pk)["data"]
    assert cli_inspected["domain_auth"] == "CLAIM_UNVERIFIED"
    assert cli_inspected["domain_auth"] != "VERIFIED_PASS"

    mcp_res = _mcp_calls(bank, _mcp_call(2, "mail_guard_inspect", message_pk=message_pk))
    mcp_inspected = mcp_res[2]["structuredContent"]["data"]
    assert mcp_inspected["domain_auth"] == "CLAIM_UNVERIFIED"


def test_tc043_dkim_partial_l_tag_idn_confusable_and_rfc9989_dmarc_tree_walk() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(key.public_key().public_bytes_raw()).decode("ascii")
    dns = _OfflineDns(
        {
            "sel1._domainkey.sub.corp.example": (f"v=DKIM1; k=ed25519; p={pub_b64}",),
            "_dmarc.corp.example": ("v=DMARC1; p=reject",),
        }
    )

    raw_valid = b"From: Billing <b@sub.corp.example>\r\nSubject: Invoice\r\n\r\nFull body\r\n"
    signed_full = _sign_ed25519(raw_valid, key, signer="sub.corp.example")
    res_full = verify_raw_mime_auth(signed_full, dns_resolver=dns)
    assert res_full["domain_auth"] == "VERIFIED_PASS"

    # DKIM with partial l= tag must be rejected as full proof
    signed_partial = _sign_ed25519(raw_valid, key, signer="sub.corp.example", length=4)
    res_partial = verify_raw_mime_auth(signed_partial, dns_resolver=dns)
    assert res_partial["domain_auth"] != "VERIFIED_PASS"
    assert (
        res_partial["cryptographically_verified"]["dkim"][0]["partial_body_length_rejected"] is True
    )

    # IDN confusable (Cyrillic 'a' U+0430 in domain)
    idn_raw = "From: Spoof <b@p\u0430ypal.example>\r\nSubject: Alert\r\n\r\nBody\r\n".encode()
    res_idn = verify_raw_mime_auth(idn_raw, dns_resolver=dns)
    assert res_idn["domain_auth"] == "IDN_CONFUSABLE"


def test_tc044_sandbox_worker_blocks_xxe_zip_bomb_and_keeps_ics_inert(
    env: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    _, conn, _ = env
    xxe = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><root>&xxe;</root>'
    xxe_res = run_sandbox_parse_bytes(xxe, mime_type="application/xml", filename="xxe.xml")
    assert xxe_res["parse_status"] == "SANDBOX_REJECTED"
    assert xxe_res["reason"] == "XML_DTD_XXE_BLOCKED"

    # Zip bomb (> 20:1 expansion ratio)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.txt", b"A" * 200_000)
    zip_res = run_sandbox_parse_bytes(
        buf.getvalue(), mime_type="application/zip", filename="bomb.zip", max_expansion_ratio=20
    )
    assert zip_res["parse_status"] == "SANDBOX_REJECTED"
    assert zip_res["reason"] == "ZIP_EXPANSION_LIMIT"

    cal_before = conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0]
    ics = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\n"
        b"BEGIN:VEVENT\r\nUID:ics-1\r\nSUMMARY:Malicious Invite\r\n"
        b"DTSTART:20261204T100000Z\r\nDTEND:20261204T110000Z\r\n"
        b"END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    parsed_ics = run_sandbox_parse_bytes(ics, mime_type="text/calendar", filename="invite.ics")
    assert parsed_ics["parse_status"] == "PARSED"
    assert parsed_ics["data"]["events"][0]["summary"] == "Malicious Invite"
    cal_after = conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0]
    assert cal_before == cal_after


def test_tc045_nfe_key_and_alphanumeric_cnpj_2026_as_text(
    env: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    _, conn, accounts = env
    assert validate_cnpj(_CNPJ_ALPHA_FMT) is True
    assert normalize_cnpj(_CNPJ_ALPHA_FMT) == _CNPJ_ALPHA
    key_info = validate_nfe_access_key(_NFE_KEY)
    assert key_info.cnpj == _CNPJ_ALPHA

    ben_id = upsert_local_beneficiary(
        conn, profile_id="PJ", cnpj_cpf=_CNPJ_ALPHA_FMT, name="Fornecedor Alfanumerico 2026"
    )
    stored_cnpj = conn.execute(
        "SELECT cnpj_cpf, typeof(cnpj_cpf) FROM mail_beneficiaries WHERE beneficiary_id=?",
        (ben_id,),
    ).fetchone()
    assert stored_cnpj[0] == _CNPJ_ALPHA and stored_cnpj[1] == "text"

    xml_nfe = (
        f'<NFe xmlns="http://www.portalfiscal.inf.br/nfe"><infNFe Id="NFe{_NFE_KEY}">'
        f"<ide><dhEmi>2026-10-01T10:00:00-03:00</dhEmi></ide><emit><CNPJ>{_CNPJ_ALPHA}</CNPJ></emit>"
        "<total><ICMSTot><vNF>150.00</vNF></ICMSTot></total></infNFe></NFe>"
    ).encode()
    msg = EmailMessage(policy=SMTP)
    msg["From"] = "nfe@fornecedor.example.invalid"
    msg["Subject"] = "NF-e Alfanumerica"
    msg.add_attachment(xml_nfe, maintype="application", subtype="xml", filename="nfe.xml")
    ing = ingest_raw_mime_stream(
        conn,
        Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent,
        profile_id="PJ",
        account_id=accounts["PJ"],
        stream=io.BytesIO(msg.as_bytes()),
    )
    att_pk = conn.execute(
        "SELECT attachment_pk FROM mail_attachments WHERE message_pk=?", (ing["message_pk"],)
    ).fetchone()[0]
    extracted = extract_and_persist_attachment_docs(
        conn,
        Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent,
        profile_id="PJ",
        message_pk=ing["message_pk"],
        attachment_pk=att_pk,
    )
    assert extracted["documents"][0]["issuer_cnpj"] == _CNPJ_ALPHA
    assert extracted["documents"][0]["amount_cents"] == 15000


def test_tc046_dte_pj_official_portal_no_network_no_auto_due_date(
    env: tuple[Path, sqlite3.Connection, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def denied(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("Rede proibida em TC-046")

    monkeypatch.setattr(socket, "socket", denied)
    monkeypatch.setattr(httpx.Client, "request", denied)
    monkeypatch.setattr(urllib.request, "urlopen", denied)

    bank, conn, accounts = env
    content = (
        "Nova mensagem na caixa postal. Ciencia tacita em 10 dias. "
        "https://dte.sefaz.sp.gov.br/portal"
    )
    msg = EmailMessage(policy=SMTP)
    msg["From"] = "avisos@sefaz.sp.gov.br"
    msg["Subject"] = "DTE - nova intimacao"
    msg.set_content(content)
    ing = ingest_raw_mime_stream(
        conn,
        bank.parent,
        profile_id="PJ",
        account_id=accounts["PJ"],
        stream=io.BytesIO(msg.as_bytes()),
    )
    msg_pk = ing["message_pk"]
    dte = classify_and_persist_dte_message(
        conn,
        profile_id="PJ",
        message_pk=msg_pk,
        sanitized_text=content,
    )
    assert dte is not None
    assert dte["doc_type"] == "DTE_NOTICE"
    assert dte["recommended_action"] == "verify-official-portal"

    row = conn.execute(
        "SELECT doc_type, due_date FROM mail_extracted_docs WHERE message_pk=?", (msg_pk,)
    ).fetchone()
    assert row[0] == "DTE_NOTICE" and row[1] is None

    inspected = _cli_json(bank, "inspect", "--message", msg_pk, profile="PJ")["data"]
    assert any(d["doc_type"] == "DTE_NOTICE" for d in inspected["documents"])


def test_tc047_list_unsubscribe_rfc8058_local_suppression_no_http_post(
    env: tuple[Path, sqlite3.Connection, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def denied(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("HTTP POST proibido em TC-047")

    monkeypatch.setattr(socket, "socket", denied)
    monkeypatch.setattr(httpx.Client, "request", denied)
    monkeypatch.setattr(urllib.request, "urlopen", denied)
    monkeypatch.setattr(smtplib.SMTP, "sendmail", denied)

    bank, conn, accounts = env
    eml = bank.parent / "unsub.eml"
    msg = EmailMessage(policy=SMTP)
    msg["From"] = "news@promo.example.invalid"
    msg["Subject"] = "Newsletter"
    msg["List-Unsubscribe"] = "<https://promo.example.invalid/unsub>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content("Oferta")
    eml.write_bytes(msg.as_bytes())

    ing = _cli_json(
        bank, "ingest", "--source", "eml", "--file", str(eml), "--account-id", accounts["PF"]
    )["data"]
    assert ing["ingested"] == 1
    sup = _cli_json(bank, "suppress", "--match", "promo.example.invalid")["data"]
    assert sup["outbound_http_performed"] is False
    assert sup["suppressed_message_count"] == 1
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM mail_suppression_rules WHERE profile_id='PF'"
        ).fetchone()[0]
        == 1
    )


def test_tc048_export_pfo_excludes_blobs_cursors_tokens_and_fts_body(
    env: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    bank, conn, accounts = env
    secret_body = "CORPO_SENSIVEL_NAO_EXPORTAVEL_998877"
    conn.execute(
        "UPDATE mail_accounts SET sync_cursor='cursor-privado-123' WHERE account_id=?",
        (accounts["PF"],),
    )
    msg = EmailMessage(policy=SMTP)
    msg["From"] = "sender@example.invalid"
    msg["Subject"] = "Export Check"
    msg.set_content(secret_body)
    ingest_raw_mime_stream(
        conn,
        bank.parent,
        profile_id="PF",
        account_id=accounts["PF"],
        stream=io.BytesIO(msg.as_bytes()),
    )
    conn.commit()

    archive = bank.parent / "backup.pfo"
    export_pfo_archive(conn, output_path=archive, passphrase="Passphrase-Forte-Teste-2026!")
    inner_zip, was_encrypted = unpack_container(
        archive.read_bytes(), passphrase="Passphrase-Forte-Teste-2026!"
    )
    assert was_encrypted is True
    with zipfile.ZipFile(io.BytesIO(inner_zip)) as zf:
        raw_dump = b"".join(zf.read(name) for name in zf.namelist())
    assert secret_body.encode("utf-8") not in raw_dump
    assert b"cursor-privado-123" not in raw_dump
    payload_str = raw_dump.decode("utf-8", errors="ignore")
    assert "mail_messages_fts" not in payload_str


def test_tc049_manual_only_without_sent_check_and_dlp_profile_boundary(
    env: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    bank, conn, accounts = env
    conn.execute(
        "UPDATE mail_accounts SET supports_sent_check=0 WHERE account_id=?", (accounts["PF"],)
    )
    manual = prepare_outbound_draft(
        conn,
        bank.parent,
        profile_id="PF",
        account_id=accounts["PF"],
        to=("dest@example.invalid",),
        cc=(),
        bcc=(),
        subject="Manual Only",
        body="Sem verificacao de enviados",
        attachments=(),
    )
    assert manual["state"] == "manual_only"
    assert manual["confirm_token"] is None

    # DLP blocks PJ attachment / PJ CNPJ inside PF draft
    conn.execute(
        "UPDATE mail_accounts SET supports_sent_check=1 WHERE account_id=?", (accounts["PF"],)
    )
    upsert_local_beneficiary(conn, profile_id="PJ", cnpj_cpf=_CNPJ_ALPHA, name="Empresa PJ Isolada")
    pj_attach = bank.parent / "anexo_pj.txt"
    pj_attach.write_text(f"Documento fiscal PJ CNPJ {_CNPJ_ALPHA_FMT}", encoding="utf-8")

    blocked = prepare_outbound_draft(
        conn,
        bank.parent,
        profile_id="PF",
        account_id=accounts["PF"],
        to=("dest@example.invalid",),
        cc=(),
        bcc=(),
        subject="Tentativa Cross-Profile",
        body="Segue anexo",
        attachments=(pj_attach,),
    )
    assert blocked["dlp_status"] == "BLOCKED_PROFILE_BOUNDARY"
    assert blocked["state"] == "aborted"
    assert blocked["confirm_token"] is None
    assert (
        dispatch(
            [
                "--db",
                str(bank),
                "mail-guard",
                "inspect",
                "--profile",
                "PF",
                "--message",
                "nonexistent",
            ]
        )[1]
        != 0
    )
