"""T-055 transport contracts using synthetic mail and no live provider."""

from __future__ import annotations

import base64
import io
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfWriter

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard.cnpj import compute_nfe_access_key_dv
from pfo.mail_guard.connectors.base import SendResult, SentCheckResult, SyncBatch
from pfo.mail_guard.ingestion import ensure_mail_account
from pfo.mail_guard.reconciler import upsert_local_beneficiary
from pfo.mail_guard.suppression import delete_suppression_rule
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_CNPJ = "12ABC34501DE35"
_BASE_KEY = f"352610{_CNPJ}55001000000001112345678"
_KEY = _BASE_KEY + compute_nfe_access_key_dv(_BASE_KEY)
_PASSWORD = b"senha-ficticia-para-pdf-de-teste"
_UNTRUSTED_BODY = "marcador-privado-html-que-nao-deve-sair"
_MAIL_TOOLS = {
    "mail_guard_ingest",
    "mail_guard_inspect",
    "mail_guard_reconcile",
    "mail_guard_suppress",
    "mail_guard_send_prepare",
    "mail_guard_send_commit",
}


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[tuple[Path, sqlite3.Connection, dict[str, str]]]:
    bank = tmp_path / "pfo.db"
    with closing(connect(bank)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        accounts = {
            profile: ensure_mail_account(
                conn,
                profile_id=profile,
                email_address=f"conta-{profile.lower()}@example.test",
                provider="gmail",
                supports_sent_check=True,
            )
            for profile in ("PF", "PJ")
        }
        upsert_local_beneficiary(
            conn, profile_id="PF", cnpj_cpf=_CNPJ, name="Beneficiário sintético"
        )
        yield bank, conn, accounts


def _wire(*, pdf: bool = False, xml: bool = False, nfe_amount: str = "9.83") -> bytes:
    mail = EmailMessage(policy=SMTP)
    mail["From"] = "example@bulletin.example.test"
    mail["Subject"] = "Documentos em teste"
    mail["List-Unsubscribe"] = "<https://example.test/unsubscribe>"
    mail.set_content(f"<html><b>{_UNTRUSTED_BODY}</b></html>", subtype="html")
    if xml:
        value = f"""<NFe xmlns="http://www.portalfiscal.inf.br/nfe"><infNFe Id="NFe{_KEY}">
            <ide><dhEmi>2026-10-01T10:00:00-03:00</dhEmi></ide><emit><CNPJ>{_CNPJ}</CNPJ></emit>
            <total><ICMSTot><vNF>{nfe_amount}</vNF></ICMSTot></total></infNFe></NFe>"""
        mail.add_attachment(
            value.encode(), maintype="application", subtype="xml", filename="nfe.xml"
        )
    if pdf:
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.encrypt(_PASSWORD.decode())
        output = io.BytesIO()
        writer.write(output)
        mail.add_attachment(
            output.getvalue(),
            maintype="application",
            subtype="pdf",
            filename="locked.pdf",
        )
    return mail.as_bytes()


def _env() -> dict[str, str]:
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


def _cli_process(bank: Path, *cmd: str, stdin: bytes = b"") -> dict[str, Any]:
    argv = ["mail-guard", *cmd, "--profile", "PF", "--db", str(bank)]
    env = _env()
    entry = [sys.executable, "-m", "pfo.cli"]
    if cmd[:2] in (("send", "prepare"), ("beneficiary", "add")) or cmd[:1] == ("reconcile",):
        import secrets

        from pfo.core.confirmation import (
            HUMAN_APPROVAL_SECRET_ENV,
            compute_human_approval_proof,
            human_approval_secret_fingerprint,
        )

        challenge, rc = dispatch([*argv, "--approval-challenge"])
        assert rc == 0
        payload = challenge.data["approval_challenge"]
        key = secrets.token_hex(32)
        anchor = bank.parent / "isolated-test-anchor.sha256"
        anchor.write_text(human_approval_secret_fingerprint(key), encoding="ascii")
        env[HUMAN_APPROVAL_SECRET_ENV] = key
        proof = compute_human_approval_proof(
            key,
            token=payload["challenge_id"],
            context_id=payload["context_id"],
            db_revision=payload["db_revision"],
            target_id=payload["target_id"],
            params_hash=payload["params_hash"],
        )
        entry = [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; from functools import partial; "
            "from pfo.core import confirmation as c; from pfo.cli import main; "
            "c.require_human_approval_proof = partial(c.require_human_approval_proof, "
            "trust_anchor_path=Path(sys.argv.pop(1))); sys.exit(main())",
            str(anchor),
        ]
        argv.append("--human-approval-proof-stdin")
        stdin = proof.encode() + b"\n"
    proc = subprocess.run(
        [*entry, *argv],
        input=stdin,
        capture_output=True,
        env=env,
        timeout=45,
        check=False,
    )
    assert _PASSWORD not in proc.stdout + proc.stderr
    reply = json.loads(proc.stdout)
    assert reply["contract_version"] == "5.0"
    assert reply["ok"] is (proc.returncode == 0)
    return reply


def test_cli_ingest_inspect_unlock_reconcile_and_suppress(
    storage: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    bank, conn, accounts = storage
    eml = bank.parent / "mail.eml"
    eml.write_bytes(_wire(pdf=True, xml=True))
    ingest = ("ingest", "--source", "eml", "--file", str(eml), "--account-id", accounts["PF"])
    imported = _cli_process(bank, *ingest)["data"]
    assert imported["ingested"] == 1 and imported["opened_conflicts"] == 0
    [message_pk] = imported["message_pks"]
    assert _cli_process(bank, *ingest)["data"]["deduplicated_level_2"] == 1
    inspected = _cli_process(bank, "inspect", "--message", message_pk)["data"]
    assert {
        "domain_auth",
        "doc_integrity",
        "external_confirmation",
        "human_authorization",
    } <= inspected.keys()
    assert inspected["doc_integrity"] == "ENCRYPTED_LOCKED"
    assert _UNTRUSTED_BODY not in json.dumps(inspected)
    assert "trust_score" not in json.dumps(inspected)
    attachment_id = conn.execute(
        "SELECT attachment_pk FROM mail_attachments WHERE is_encrypted_pdf=1",
    ).fetchone()[0]
    assert (
        _cli_process(
            bank,
            "unlock-pdf",
            "--attachment",
            attachment_id,
            "--password",
            "negar",
        )["error"]["code"]
        == "SECURITY_ERROR"
    )
    unlocked = _cli_process(
        bank,
        "unlock-pdf",
        "--attachment",
        attachment_id,
        stdin=_PASSWORD + b"\n",
    )["data"]
    assert unlocked["parse_status"] == "PARSED"
    doc_id = conn.execute(
        "SELECT doc_id FROM mail_extracted_docs WHERE doc_type='NFE_XML'"
    ).fetchone()[0]
    checked = _cli_process(
        bank,
        "reconcile",
        "--doc",
        doc_id,
        "--bank-ref",
        "dda-conferido",
        "--bank-beneficiary-cnpj",
        _CNPJ,
        "--bank-amount-cents",
        "983",
    )["data"]
    assert checked["external_confirmation"] == "BANK_CONFIRMED"
    assert checked["assessment"]["external_confirmation"] == "BANK_CONFIRMED"
    suppressed = _cli_process(bank, "suppress", "--match", "example.test")["data"]
    assert suppressed["outbound_http_performed"] is False
    assert suppressed["suppressed_message_count"] == 1
    assert _PASSWORD.decode() not in "\n".join(conn.iterdump())


class _Connector:
    provider = "gmail"
    supports_sent_check = True

    def __init__(self) -> None:
        self.sends = 0

    def fetch_incremental(self, cursor: str | None, *, max_results: int = 100) -> SyncBatch:
        return SyncBatch((), None)

    def send_raw_mime(self, raw_mime: bytes, *, idempotency_key: str) -> SendResult:
        self.sends += 1
        return SendResult("sent-fixture")

    def send_for_account(
        self,
        raw_mime: bytes,
        *,
        email_address: str,
        idempotency_key: str,
    ) -> SendResult:
        assert email_address == "conta-pf@example.test"
        return self.send_raw_mime(raw_mime, idempotency_key=idempotency_key)

    def check_sent_for_account(
        self,
        *,
        email_address: str,
        provider_send_id: str | None,
        rfc_message_id: str | None,
        canonical_hash: str,
    ) -> SentCheckResult:
        assert email_address == "conta-pf@example.test"
        return self.check_sent_message(
            provider_send_id=provider_send_id,
            rfc_message_id=rfc_message_id,
            canonical_hash=canonical_hash,
        )

    def check_sent_message(
        self,
        *,
        provider_send_id: str | None,
        rfc_message_id: str | None,
        canonical_hash: str,
    ) -> SentCheckResult:
        return SentCheckResult(True, "sent-fixture")


def _payload(account_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "to": ["recipiente@example.test"],
        "cc": [],
        "bcc": [],
        "subject": "Revisão local",
        "body": "Rascunho sintético",
        "attachments": [],
        **fields,
    }


def test_cli_counts_semantic_replays_separately_from_conflicts(
    storage: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    bank, _, accounts = storage
    replay = []
    for index, amount in enumerate(("9.83", "9.83", "9.84")):
        eml = bank.parent / f"nfe-{index}.eml"
        eml.write_bytes(_wire(xml=True, nfe_amount=amount))
        data = _cli_process(
            bank,
            "ingest",
            "--source",
            "eml",
            "--file",
            str(eml),
            "--account-id",
            accounts["PF"],
        )["data"]
        assert data["ingested"] == 1
        replay.append((data["deduplicated_level_3"], data["opened_conflicts"]))
    assert replay == [(0, 0), (1, 0), (0, 2)]


def test_cli_prepare_commit_bound_hash_and_manual_only(
    storage: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    bank, conn, accounts = storage
    path = bank.parent / "draft.json"
    attach = bank.parent / "relatorio.txt"
    attach.write_bytes(b"comprovante A")
    path.write_text(
        json.dumps(_payload(accounts["PF"], attachments=[attach.name])), encoding="utf-8"
    )
    draft = _cli_process(bank, "send", "prepare", "--draft", str(path))["data"]
    assert draft["state"] == "draft"
    attach.write_bytes(b"comprovante B")
    connector = _Connector()
    env, rc = dispatch(
        [
            "mail-guard",
            "send",
            "commit",
            "--profile",
            "PF",
            "--outbox",
            draft["outbox_id"],
            "--token",
            draft["confirm_token"],
            "--draft",
            str(path),
            "--db",
            str(bank),
        ],
        mail_connectors={accounts["PF"]: connector},
    )
    assert env.contract_version == "5.0" and rc != 0
    assert env.error and env.error.details["code"] == "TOKEN_HASH_MISMATCH"
    assert connector.sends == 0
    assert conn.execute("SELECT state FROM mail_outbox").fetchone()[0] == "aborted"
    ready = _cli_process(bank, "send", "prepare", "--draft", str(path))["data"]
    sent, rc = dispatch(
        [
            "mail-guard",
            "send",
            "commit",
            "--profile",
            "PF",
            "--outbox",
            ready["outbox_id"],
            "--token",
            ready["confirm_token"],
            "--draft",
            str(path),
            "--db",
            str(bank),
        ],
        mail_connectors={accounts["PF"]: connector},
    )
    assert rc == 0 and sent.contract_version == "5.0" and sent.data["state"] == "confirmed-in-sent"
    assert connector.sends == 1

    conn.execute(
        "UPDATE mail_accounts SET supports_sent_check=0 WHERE account_id=?", (accounts["PF"],)
    )
    manual = _cli_process(bank, "send", "prepare", "--draft", str(path))["data"]
    assert manual["state"] == "manual_only" and manual["confirm_token"] is None
    denied = _cli_process(
        bank,
        "send",
        "commit",
        "--outbox",
        manual["outbox_id"],
        "--token",
        "invalid",
        "--draft",
        str(path),
    )
    assert denied["error"]["details"]["code"] == "OUTBOX_MANUAL_ONLY"


def _rpc(n: int, method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": n, "method": method, "params": params}


def _call(n: int, tool: str, **args: Any) -> dict[str, Any]:
    return _rpc(n, "tools/call", name=tool, arguments=args)


def _mcp(bank: Path, *requests: dict[str, Any], profile: str = "PF") -> dict[int, Any]:
    lines = "".join(json.dumps(item) + "\n" for item in (_rpc(1, "initialize"), *requests))
    proc = subprocess.run(
        [sys.executable, "-m", "pfo.mcp.server", "--db", str(bank), "--context", profile],
        input=lines.encode(),
        env=_env(),
        timeout=45,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    replies = {reply["id"]: reply["result"] for reply in map(json.loads, proc.stdout.splitlines())}
    assert len(replies) == len(requests) + 1
    return replies


def _mcp_data(result: dict[str, Any], *, ok: bool = True) -> dict[str, Any]:
    content = result["structuredContent"]
    assert content["contract_version"] == "5.0" and content["ok"] is ok
    assert result["isError"] is not ok
    assert json.loads(result["content"][0]["text"]) == content
    return content["data" if ok else "error"]


def test_mcp_real_stdio_profile_confined_mail_operations(
    storage: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    bank, conn, accounts = storage
    inbox = bank.parent / "inbox" / "PF"
    inbox.mkdir(parents=True)
    (inbox / "test.eml").write_bytes(_wire(xml=True))
    reply = _mcp(
        bank,
        _rpc(2, "tools/list"),
        _call(3, "mail_guard_ingest", account_id=accounts["PF"], source="eml", filename="test.eml"),
        _call(
            4, "mail_guard_ingest", account_id=accounts["PF"], source="eml", filename="../test.eml"
        ),
        _call(
            5, "mail_guard_ingest", account_id=accounts["PF"], source="eml", file_path=str(inbox)
        ),
        _call(6, "mail_guard_ingest", account_id=accounts["PJ"], source="eml", filename="test.eml"),
    )
    listed = {tool["name"] for tool in reply[2]["tools"]}
    assert {name for name in listed if name.startswith("mail_guard_")} == _MAIL_TOOLS
    assert "mail_guard_unlock_pdf" not in listed
    imported = _mcp_data(reply[3])
    assert imported["ingested"] == 1
    [message_pk] = imported["message_pks"]
    for number in (4, 5, 6):
        _mcp_data(reply[number], ok=False)
    doc_id = conn.execute(
        "SELECT doc_id FROM mail_extracted_docs WHERE doc_type='NFE_XML'"
    ).fetchone()[0]

    conn.execute(
        "UPDATE mail_accounts SET supports_sent_check=0 WHERE account_id=?", (accounts["PF"],)
    )
    manual = prepare_outbound_for_fixture(bank, accounts["PF"])
    second = _mcp(
        bank,
        _call(2, "mail_guard_inspect", message_pk=message_pk),
        _call(
            3,
            "mail_guard_reconcile",
            doc_id=doc_id,
            bank_ref="alegacao-mcp",
            bank_amount_cents=983,
            bank_beneficiary_cnpj=_CNPJ,
        ),
        _call(4, "mail_guard_suppress", match="example.test", reason="regra local"),
        _call(5, "mail_guard_send_prepare", draft=_payload(accounts["PF"])),
        _call(6, "mail_guard_send_commit", outbox_id=manual, token="A" * 43),
        _call(7, "mail_guard_inspect", message_pk=message_pk, profile_id="PJ"),
        _call(8, "mail_guard_ingest", source="sync", account_id=accounts["PF"]),
        _call(
            9,
            "mail_guard_reconcile",
            doc_id=doc_id,
            bank_ref="divergencia-mcp",
            bank_beneficiary_cnpj=_CNPJ,
            bank_amount_cents=984,
        ),
        _call(10, "mail_guard_inspect", message_pk=message_pk),
        _call(
            11,
            "mail_guard_reconcile",
            doc_id=doc_id,
            bank_ref="segunda-alegacao-mcp",
            bank_beneficiary_cnpj=_CNPJ,
            bank_amount_cents=983,
        ),
    )
    inspected = _mcp_data(second[2])
    assert _UNTRUSTED_BODY not in json.dumps(inspected)
    assert "<html>" not in json.dumps(inspected)
    assert inspected["external_confirmation"] == "BENEFICIARY_UNVERIFIED"
    assert _mcp_data(second[3])["external_confirmation"] == "BENEFICIARY_UNVERIFIED"
    assert _mcp_data(second[3])["confirmation_channel"] == "HUMAN_CLI_REQUIRED"
    assert _mcp_data(second[5])["state"] == "manual_only"
    assert _mcp_data(second[5])["approval_channel"] == "HUMAN_CLI_REQUIRED"
    assert _mcp_data(second[6], ok=False)["details"]["code"] == "OUTBOX_MANUAL_ONLY"
    assert _mcp_data(second[7], ok=False)["code"] == "SECURITY_ERROR"
    assert _mcp_data(second[8], ok=False)["details"]["code"] == "MAIL_CONNECTOR_NOT_CONFIGURED"
    assert _mcp_data(second[9])["external_confirmation"] == "BENEFICIARY_MISMATCH"
    assert _mcp_data(second[10])["external_confirmation"] == "BENEFICIARY_MISMATCH"
    assert _mcp_data(second[11])["external_confirmation"] == "BENEFICIARY_MISMATCH"
    assert (
        _cli_process(
            bank,
            "reconcile",
            "--doc",
            doc_id,
            "--bank-ref",
            "dda-conferido",
            "--bank-beneficiary-cnpj",
            _CNPJ,
            "--bank-amount-cents",
            "983",
        )["data"]["external_confirmation"]
        == "BANK_CONFIRMED"
    )
    foreign = _mcp(bank, _call(2, "mail_guard_inspect", message_pk=message_pk), profile="PJ")
    _mcp_data(foreign[2], ok=False)
    suppressed = _mcp_data(second[4])
    assert suppressed["outbound_http_performed"] is False
    assert suppressed["suppressed_message_count"] == 1
    actor, details = conn.execute(
        "SELECT actor, details_json FROM mail_audit_events WHERE entity_id=? AND action='SUPPRESSION_RULE_CREATED'",
        (suppressed["rule_id"],),
    ).fetchone()
    assert actor == "agent" and json.loads(details)["channel"] == "mcp"
    with pytest.raises(PfoError) as denied:
        delete_suppression_rule(conn, profile_id="PF", rule_id=suppressed["rule_id"], actor="agent")
    assert denied.value.code == "SECURITY_ERROR"
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM mail_suppression_rules WHERE rule_id=?", (suppressed["rule_id"],)
        ).fetchone()[0]
        == 1
    )


def prepare_outbound_for_fixture(bank: Path, account_id: str) -> str:
    path = bank.parent / "manual.json"
    path.write_text(json.dumps(_payload(account_id)), encoding="utf-8")
    return str(_cli_process(bank, "send", "prepare", "--draft", str(path))["data"]["outbox_id"])


def test_mcp_secrets_and_native_provider_tools_are_blocked(
    storage: tuple[Path, sqlite3.Connection, dict[str, str]],
) -> None:
    bank, conn, accounts = storage
    native = (
        "gmail_read",
        "gmail_send",
        "outlook_read",
        "outlook_send",
        "smtp_send",
        "mcp__codex_apps__gmail__search_emails",
    )
    args = [
        _call(2, "mail_guard_unlock_pdf", password=_PASSWORD.decode()),
        _call(3, "unlock_pdf"),
        *[_call(n, tool) for n, tool in enumerate(native, start=4)],
        _call(20, "mail_guard_inspect", message_pk="known", token="A" * 43),
        _call(21, "mail_guard_send_commit", outbox_id="out", confirm_token="A" * 43),
        _call(
            22,
            "mail_guard_ingest",
            account_id=accounts["PF"],
            source="eml",
            raw_mime_b64=base64.b64encode(_wire()).decode(),
        ),
    ]
    results = _mcp(bank, *args)
    for n in (2, 3):
        denied = _mcp_data(results[n], ok=False)
        assert denied["code"] == "SECURITY_ERROR"
        assert denied["details"]["code"] == "UNLOCK_PDF_MCP_BLOCKED"
    for n in range(4, 4 + len(native)):
        denied = _mcp_data(results[n], ok=False)
        assert denied["code"] == "SECURITY_ERROR"
        assert denied["details"]["code"] == "AGENTIC_NATIVE_MAIL_BYPASS_BLOCKED"
    for n in (20, 21):
        assert _mcp_data(results[n], ok=False)["code"] == "SECURITY_ERROR"
    assert _mcp_data(results[22])["ingested"] == 1
    assert _PASSWORD.decode() not in json.dumps(results)
    assert conn.execute("SELECT COUNT(*) FROM mail_outbox").fetchone()[0] == 0


def test_mcp_send_needs_out_of_band_approval_for_this_draft(
    storage: tuple[Path, sqlite3.Connection, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import secrets
    from functools import partial

    from pfo.core.confirmation import (
        HUMAN_APPROVAL_SECRET_ENV,
        compute_human_approval_proof,
        human_approval_secret_fingerprint,
        require_human_approval_proof,
    )
    from pfo.mcp.server import _MailSession, _Server

    bank, conn, accounts = storage
    connector = _Connector()
    server = _Server(bank, 1000, "PF", mail=_MailSession({accounts["PF"]: connector}))
    server.handle(_rpc(1, "initialize"))

    def call(n: int, tool: str, *, ok: bool = True, **params: Any) -> dict[str, Any]:
        reply = server.handle(_call(n, tool, **params))
        assert reply is not None
        return _mcp_data(reply["result"], ok=ok)

    draft = _payload(accounts["PF"])
    prepared = call(2, "mail_guard_send_prepare", draft=draft)
    assert prepared["state"] == "draft" and prepared["human_approval_required"]
    assert prepared["approval_channel"] == "HUMAN_CLI_REQUIRED"
    assert "confirm_token" not in prepared
    outbox_id = prepared["outbox_id"]
    assert (
        conn.execute(
            "SELECT confirm_token_hash FROM mail_outbox WHERE outbox_id=?", (outbox_id,)
        ).fetchone()[0]
        is None
    )
    assert (
        call(3, "mail_guard_send_commit", outbox_id=outbox_id, token="A" * 43, ok=False)["details"][
            "code"
        ]
        == "OUTBOX_APPROVAL_REQUIRED"
    )
    assert connector.sends == 0

    local_file = bank.parent / "approve.json"
    local_file.write_text(json.dumps(draft), encoding="utf-8")
    argv = [
        "mail-guard",
        "send",
        "prepare",
        "--profile",
        "PF",
        "--outbox",
        outbox_id,
        "--draft",
        str(local_file),
        "--db",
        str(bank),
        "--human-approval-proof-stdin",
    ]
    empty, rc = dispatch(argv, stdin_text="")
    assert rc != 0 and empty.error and empty.error.code == "SECURITY_ERROR"
    with monkeypatch.context() as host:
        key = secrets.token_hex(32)
        anchor = bank.parent / "test-approver.sha256"
        anchor.write_text(human_approval_secret_fingerprint(key), encoding="ascii")
        host.setenv(HUMAN_APPROVAL_SECRET_ENV, key)
        host.setattr(
            "pfo.core.confirmation.require_human_approval_proof",
            partial(require_human_approval_proof, trust_anchor_path=anchor),
        )
        challenge = prepared["approval_challenge"]
        proof = compute_human_approval_proof(
            key,
            token=challenge["challenge_id"],
            context_id=challenge["context_id"],
            db_revision=challenge["db_revision"],
            target_id=challenge["target_id"],
            params_hash=challenge["params_hash"],
        )
        local_file.write_text(json.dumps({**draft, "body": "corpo trocado"}), encoding="utf-8")
        wrong, rc = dispatch(argv, stdin_text=proof + "\n")
        assert rc != 0 and wrong.error and wrong.error.details["code"] == "TOKEN_HASH_MISMATCH"
        local_file.write_text(json.dumps(draft), encoding="utf-8")
        result, rc = dispatch(argv, stdin_text=proof + "\n")
        assert rc == 0 and result.ok
        token = result.data["confirm_token"]
    assert (
        call(4, "mail_guard_send_commit", outbox_id=outbox_id, token=token)["state"]
        == "confirmed-in-sent"
    )
    assert (
        call(5, "mail_guard_send_commit", outbox_id=outbox_id, token=token, ok=False)["details"][
            "code"
        ]
        == "OUTBOX_NOT_DISPATCHABLE"
    )
    assert connector.sends == 1
    assert token not in "\n".join(conn.iterdump())
