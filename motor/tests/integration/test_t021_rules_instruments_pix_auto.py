"""TC-021/022 and T-021 regressions for deterministic finance intake and settlement."""

from __future__ import annotations

import binascii
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.finance.accounts import compute_account_balance_cents, create_account
from pfo.finance.bills import create_bill
from pfo.finance.instruments import (
    parse_boleto,
    parse_brcode,
    reconcile_obligation_settlement,
)
from pfo.finance.rules import create_rule, simulate_rules
from pfo.mail_guard.bridge import analyze_email
from pfo.storage.db import connect, get_db_revision
from pfo.storage.migrator import apply_migrations

pytestmark = pytest.mark.integration


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[Path, sqlite3.Connection]]:
    db_path = tmp_path / "pfo.db"
    with closing(connect(db_path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield db_path, conn


def _cli(path: Path, command: str, payload: dict[str, Any]) -> Any:
    envelope, code = dispatch([*command.split(), "--db", str(path), "--json", json.dumps(payload)])
    assert code == 0, envelope.model_dump_json()
    assert envelope.contract_version == "5.0"
    return envelope.data


def _bill(conn: sqlite3.Connection, context_id: str, *, amount: int = 100_000) -> str:
    return str(
        create_bill(
            conn,
            context_id=context_id,
            direction="RECEIVABLE",
            description="Serviço de teste",
            amount_cents=amount,
            due_date="2027-03-09",
        )["id"]
    )


def test_tc021_rules_simulate_and_apply_to_finance_staging_only(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    revision = get_db_revision(conn)
    base = {"context_id": "PF", "pattern": "UBER *TRIP", "match_type": "CONTAINS"}
    inferior = _cli(
        path,
        "finance rules create",
        {
            **base,
            "target_category": "Outros",
            "priority": 20,
        },
    )
    winner = _cli(
        path,
        "finance rules create",
        {
            **base,
            "target_category": "Transporte",
            "normalized_name": "Uber",
            "priority": 2,
        },
    )
    _cli(
        path,
        "finance rules create",
        {
            **base,
            "context_id": "PJ",
            "target_category": "Serviço PJ",
            "priority": 1,
        },
    )
    assert get_db_revision(conn) == revision + 3
    ordered = _cli(path, "finance rules list", {"context_id": "PF"})
    assert [row["id"] for row in ordered] == [winner["id"], inferior["id"]]

    preview = _cli(
        path, "finance rules simulate", {"context_id": "PF", "description": "UBER *TRIP 123"}
    )
    assert preview["matched"] and preview["category"] == "Transporte"
    assert get_db_revision(conn) == revision + 3
    raw_ofx = (
        "<STMTTRN><TRNAMT>-15.01<DTPOSTED>20270102<FITID>example-f1<MEMO>UBER *TRIP 123</STMTTRN>"
    )
    data = _cli(path, "finance import ofx", {"context_id": "PF", "raw_content": raw_ofx})
    draft = data["drafts"][0]
    assert draft["context_id"] == "PF" and draft["status"] == "PENDENTE_CONFIRMACAO"
    assert draft["payload"]["raw_description"] == "UBER *TRIP 123"
    assert draft["payload"]["amount_cents"] == 1501
    assert draft["payload"]["normalized_name"] == "Uber"
    assert draft["payload"]["rule_id"] == winner["id"] and draft["payload"]["rule_version"] == 1
    assert conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 0

    manual = _cli(
        path,
        "staging create",
        {
            "context_id": "PF",
            "target_domain": "FINANCE",
            "origin": "FOTO",
            "payload": {
                "description": "UBER *TRIP 123",
                "amount_cents": 1501,
                "category": "Manualmente confirmado",
                "manual_category_confirmed": True,
            },
        },
    )
    assert manual["payload"]["category"] == "Manualmente confirmado"
    assert "rule_id" not in manual["payload"] and "normalized_name" not in manual["payload"]
    pj = simulate_rules(conn, context_id="PJ", description="UBER *TRIP 123")
    assert pj["category"] == "Serviço PJ"

    rev_before_delete = get_db_revision(conn)
    _cli(path, "finance rules delete", {"context_id": "PF", "rule_id": winner["id"]})
    assert get_db_revision(conn) == rev_before_delete + 1
    assert conn.execute(
        "SELECT deleted_at FROM categorization_rules WHERE id = ?", (winner["id"],)
    ).fetchone()[0]
    assert (
        simulate_rules(conn, context_id="PF", description="UBER *TRIP")["rule_id"] == inferior["id"]
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE entity_type = ?", ("categorization_rules",)
        ).fetchone()[0]
        == 4
    )


@pytest.mark.parametrize("pattern", [r"(a+)+$", r"(a|aa)+", r"(x)\1", r"(?=x)", "a" * 129])
def test_rule_refuses_unsafe_or_oversized_regex(
    db: tuple[Path, sqlite3.Connection], pattern: str
) -> None:
    _, conn = db
    with pytest.raises(PfoError) as error:
        create_rule(
            conn, context_id="PF", pattern=pattern, match_type="REGEX", target_category="Teste"
        )
    assert error.value.code == "VALIDATION_ERROR"


def test_rule_precedence_uses_priority_timestamp_and_id(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    rows = [
        create_rule(conn, context_id="PF", pattern=pattern, match_type=mode, target_category=str(i))
        for i, (pattern, mode) in enumerate(
            [(r"^Uber [0-9]+$", "REGEX"), ("Uber", "PREFIX"), ("Uber 13", "EXACT")]
        )
    ]
    conn.execute("UPDATE categorization_rules SET created_at = ?", ("2027-01-01T00:00:00Z",))
    assert simulate_rules(conn, context_id="PF", description="Uber 13")["rule_id"] == min(
        row["id"] for row in rows
    )
    conn.execute(
        "UPDATE categorization_rules SET created_at = ? WHERE id = ?",
        ("2026-01-01T00:00:00Z", rows[0]["id"]),
    )
    assert simulate_rules(conn, context_id="PF", description="Uber 13")["rule_id"] == rows[0]["id"]
    assert not simulate_rules(conn, context_id="PF", description="Outro 13")["matched"]


@pytest.mark.parametrize("fmt", ["csv", "pdf"])
def test_parser_preserves_raw_description_past_display_limit(
    db: tuple[Path, sqlite3.Connection], fmt: str
) -> None:
    path, conn = db
    rule = create_rule(
        conn,
        context_id="PF",
        pattern="Compra longa",
        match_type="CONTAINS",
        target_category="Conferência",
    )
    source = "A" * 250 + " Compra longa"
    raw = (
        f"description,amount_cents,due_date\n{source},-1300,2027-01-15\n"
        if fmt == "csv"
        else f"{source}\nValor: R$ 13,00\nVencimento: 15/01/2027"
    )
    result = _cli(path, f"finance import {fmt}", {"context_id": "PF", "raw_content": raw})
    payload = result["drafts"][0]["payload"]
    assert payload["raw_description"] == source and payload["description"] != source
    assert payload["rule_id"] == rule["id"] and payload["amount_cents"] == 1300


def test_mail_finance_intake_preserves_risk_and_subject(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    subject = "Fatura mensal disponível - Vencimento 20/12/2026"
    rule = create_rule(
        conn, context_id="PF", pattern=subject, match_type="EXACT", target_category="Internet"
    )
    result, _ = analyze_email(
        conn,
        context_id="PF",
        external_msg_id="example-inbox-1",
        sender="cobranca@provedor-fibra.com.br",
        subject=subject,
        body="Sua fatura de internet no valor de R$ 125,50 vence em 20/12/2026.",
        headers={"Authentication-Results": "mx.local; spf=pass; dkim=pass; dmarc=pass"},
    )
    row = conn.execute(
        "SELECT * FROM staging_drafts WHERE id = ?", (result["staging_draft_id"],)
    ).fetchone()
    drafted = json.loads(row["payload_json"])
    assert row["risk_level"] == result["risk_level"] == "BAIXO"
    assert drafted["raw_description"] == subject and drafted["category"] == "Internet"
    assert drafted["rule_id"] == rule["id"] and drafted["amount_cents"] == 12550


def _field(tag: str, body: str) -> str:
    return f"{tag}{len(body):02}{body}"


def _crc(body: str) -> str:
    prefix = body + "6304"
    return prefix + f"{binascii.crc_hqx(prefix.encode(), 0xFFFF):04X}"


def _pix(*, dynamic: bool = False, amount: str = "1000.01", tag: str = "29") -> str:
    mai = _field("00", "br.gov.bcb.pix") + (
        _field("25", "pix.example.invalid/charge")
        if dynamic
        else _field("01", "pix@example.invalid")
    )
    return _crc(
        _field("00", "01")
        + _field("01", "12" if dynamic else "11")
        + _field(tag, mai)
        + _field("52", "0000")
        + _field("53", "986")
        + _field("54", amount)
        + _field("58", "BR")
        + _field("59", "COMÉRCIO")
        + _field("60", "CUIABA")
        + _field("62", _field("05", "T021"))
    )


def _bank_code(factor: int, amount: int = 100_000) -> tuple[str, str]:
    def mod10(s: str) -> str:
        products = [int(c) * (2 - idx % 2) for idx, c in enumerate(s[::-1])]
        return str((-sum(divmod(n, 10)[0] + divmod(n, 10)[1] for n in products)) % 10)

    body = "0019" + f"{factor:04}{amount:010}" + "1234567890123456789012345"
    check = 11 - sum(int(c) * (idx % 8 + 2) for idx, c in enumerate(body[::-1])) % 11
    dv = str(1 if check in (10, 11) else check)
    code = body[:4] + dv + body[4:]
    a, b, c = code[:4] + code[19:24], code[24:34], code[34:44]
    return code, a + mod10(a) + b + mod10(b) + c + mod10(c) + dv + code[5:19]


def test_tc022_offline_parser_and_confirmed_hybrid_link(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    revision = get_db_revision(conn)
    static = _cli(path, "finance instrument parse-brcode", {"br_code_raw": _pix()})
    dynamic = parse_brcode(_pix(dynamic=True, tag="51"))
    assert static["kind"] == "PIX_ESTATICO" and static["pix_key"] == "pix@example.invalid"
    assert static["amount_cents"] == 100001 and static["merchant_name"] == "COMÉRCIO"
    assert static["pix_txid"] == "T021" and static["currency_code"] == "986"
    assert (
        dynamic["kind"] == "PIX_DINAMICO"
        and dynamic["pix_location"] == "pix.example.invalid/charge"
    )
    barcode, line = _bank_code(1000)
    parsed = _cli(
        path,
        "finance instrument parse-boleto",
        {
            "code": line,
            "reference_date": "2025-02-22",
        },
    )
    assert parsed == {
        "kind": "BOLETO_47",
        "barcode_44": barcode,
        "bank_code": "001",
        "due_date": "2025-02-22",
        "amount_cents": 100_000,
        "valid": True,
    }
    assert get_db_revision(conn) == revision

    bill_id = _bill(conn, "PJ")
    params = {"context_id": "PJ", "bill_id": bill_id, "code": line, "reference_date": "2025-02-22"}
    denied, code = dispatch(
        ["finance", "instrument", "link", "--db", str(path), "--json", json.dumps(params)]
    )
    assert (
        code == 6
        and denied.error is not None
        and conn.execute("SELECT COUNT(*) FROM payment_instruments").fetchone()[0] == 0
    )
    boleto = _cli(path, "finance instrument link", {**params, "confirmed_link": True})
    pix = _cli(
        path,
        "finance instrument link",
        {
            "context_id": "PJ",
            "bill_id": bill_id,
            "br_code_raw": _pix(dynamic=True),
            "confirmed_link": True,
        },
    )
    again = _cli(path, "finance instrument link", {**params, "confirmed_link": True})
    assert again["id"] == boleto["id"] and pix["id"] != boleto["id"]
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM payment_instruments WHERE bill_id = ? AND verified_link = ?",
            (bill_id, 1),
        ).fetchone()[0]
        == 2
    )


@pytest.mark.parametrize(
    "code",
    [
        _pix()[:-4] + "0000",
        _crc("00020129549925pix.example.invalid"),
        _pix(amount="10.001"),
        _crc(_pix()[:-8] + _field("59", "DUPLICADO")),
    ],
)
def test_brcode_rejects_corruption_malformed_tlv_and_fractional_cents(code: str) -> None:
    with pytest.raises(PfoError) as error:
        parse_brcode(code)
    assert error.value.code == "VALIDATION_ERROR"


def test_boleto_dvs_formats_and_both_due_date_epochs() -> None:
    barcode, line = _bank_code(1001)
    assert parse_boleto(barcode, reference_date="2025-02-22")["due_date"] == "2025-02-23"
    assert parse_boleto(line, reference_date="2025-02-21")["due_date"] == "2000-07-04"
    assert parse_boleto(_bank_code(0)[0])["due_date"] is None
    official = "81770000000 0 01093659970 2 41131079703 9 00143370831 8"
    collection = parse_boleto(official)
    assert collection["kind"] == "ARRECADACAO_48" and collection["amount_cents"] is None
    assert parse_boleto(collection["barcode_44"])["kind"] == "BARRAS_44"
    # Synthetic Mod 11 barcode with the real-value flag 8.
    mod11 = "82890000215048200974123220154098290108605940"
    assert parse_boleto(mod11)["amount_cents"] == 2_150_482
    # Altering either a field DV or the general DV must be rejected.
    bad = (
        line[:9] + str((int(line[9]) + 1) % 10) + line[10:],
        barcode[:4] + str((int(barcode[4]) + 1) % 10) + barcode[5:],
        official[:-1] + "7",
        mod11[:3] + "0" + mod11[4:],
    )
    for code in bad:
        with pytest.raises(PfoError) as error:
            parse_boleto(code)
        assert error.value.code == "VALIDATION_ERROR"


@pytest.mark.parametrize("arrival", [("boleto", "pix", "refund"), ("refund", "pix", "boleto")])
def test_obligation_real_duplicate_refund_and_reimport_are_order_independent(
    db: tuple[Path, sqlite3.Connection], arrival: tuple[str, ...]
) -> None:
    _, conn = db
    bill_id = _bill(conn, "PJ")
    account = create_account(conn, context_id="PJ", name="Extrato")["id"]
    operations: dict[str, dict[str, Any]] = {
        "boleto": {
            "amount_cents": 102_000,
            "end_to_end_id": "statement-boleto",
            "interest_cents": 2000,
            "occurred_on": "2027-03-10",
        },
        "pix": {
            "amount_cents": 100_000,
            "end_to_end_id": "statement-pix",
            "occurred_on": "2027-03-11",
        },
        "refund": {
            "amount_cents": 100_000,
            "end_to_end_id": "statement-refund",
            "movement_type": "REFUND",
            "reverses_end_to_end_id": "statement-pix",
            "occurred_on": "2027-03-12",
        },
    }
    options = {"context_id": "PJ", "bill_id": bill_id, "account_id": account}
    for label in arrival:
        result = reconcile_obligation_settlement(conn, **options, **operations[label])
        if label == "pix" and arrival[0] == "boleto":
            assert result["transit_balance_cents"] == 100_000
        if label == "refund" and arrival[0] == "refund":
            assert result["transit_balance_cents"] == -100_000
    assert result["paid_cents"] == 100_000 and result["bill_status"] == "PAGO"
    assert result["transit_balance_cents"] == 0
    assert compute_account_balance_cents(conn, account) == 102_000
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE entity_type = ? AND entity_id = ? AND action = ?",
            ("bills", bill_id, "RECONCILE"),
        ).fetchone()[0]
        == 1
    )
    rows = conn.execute(
        "SELECT amount_cents, is_transit, economic_event_type FROM transactions "
        "WHERE bill_id = ? ORDER BY occurred_on",
        (bill_id,),
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        (102_000, 0, "REVENUE"),
        (100_000, 1, "TRANSIT"),
        (-100_000, 1, "TRANSIT"),
    ]
    allocations = conn.execute(
        "SELECT component_type, amount_cents FROM reconciliation_allocations WHERE status = ?",
        ("CONFIRMED",),
    ).fetchall()
    assert dict(allocations) == {
        "PRINCIPAL": 100_000,
        "INTEREST": 2000,
        "TRANSIT_EXCESS": 100_000,
        "TRANSIT_REFUND": -100_000,
    }
    revision = get_db_revision(conn)
    for label in reversed(arrival):
        replay = reconcile_obligation_settlement(conn, **options, **operations[label])
        assert replay["duplicate"] and replay["transit_balance_cents"] == 0
    assert get_db_revision(conn) == revision


def test_settlement_idempotency_key_and_context_boundaries(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    bill = _bill(conn, "PJ", amount=100)
    account = create_account(conn, context_id="PJ", name="PJ")["id"]
    foreign = create_account(conn, context_id="PF", name="PF")["id"]
    query = {
        "context_id": "PJ",
        "bill_id": bill,
        "account_id": account,
        "amount_cents": 100,
        "occurred_on": "2027-03-09",
        "idempotency_key": "statement-1",
    }
    with pytest.raises(PfoError) as denied:
        reconcile_obligation_settlement(conn, **{**query, "account_id": foreign})
    assert denied.value.code == "NOT_FOUND"
    created = reconcile_obligation_settlement(conn, **query)
    assert created["bill_status"] == "PAGO"
    assert (
        reconcile_obligation_settlement(conn, **query)["transaction_id"]
        == created["transaction_id"]
    )
    with pytest.raises(PfoError, match="idempotência"):
        reconcile_obligation_settlement(conn, **{**query, "amount_cents": 99})
    assert (
        conn.execute("SELECT COUNT(*) FROM transactions WHERE bill_id = ?", (bill,)).fetchone()[0]
        == 1
    )


def test_pix_auto_three_independent_states_for_failed_attempt_adhoc_and_cancel(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    ctx = {"context_id": "PJ"}
    account = create_account(conn, context_id="PJ", name="Conta PJ")["id"]
    auth = _cli(
        path, "finance pix-auto authorize", {**ctx, "creditor": "Fornecedor", "max_cents": 25000}
    )
    spec = {
        **ctx,
        "authorization_id": auth["id"],
        "cycle_ref": "2027-03",
        "scheduled_date": "2027-03-09",
        "amount_cents": 24000,
    }
    cycle = _cli(path, "finance pix-auto cycle", spec)
    assert cycle["status"] == "AGENDADO"
    assert _cli(path, "finance pix-auto cycle", spec)["bill_id"] == cycle["bill_id"]
    cmd = {**ctx, "cycle_id": cycle["id"]}
    failed = _cli(
        path,
        "finance pix-auto attempt",
        {
            **cmd,
            "attempt_number": 1,
            "status": "FALHA",
            "failure_reason": "Sem saldo",
        },
    )
    assert failed["cycle_status"] == "FALHOU"
    _cli(path, "finance pix-auto attempt", {**cmd, "attempt_number": 2, "status": "PENDENTE"})
    pay = {**cmd, "action": "pay-adhoc", "account_id": account, "occurred_on": "2027-03-09"}
    paid = _cli(path, "finance pix-auto cycle", pay)
    assert paid["status"] == "PAGO_AVULSO" and paid["settlement"]["paid_cents"] == 24000
    assert _cli(path, "finance pix-auto cycle", pay)["settlement"]["duplicate"]
    canceled = _cli(path, "finance pix-auto cancel", {**cmd, "scope": "CYCLE"})
    assert canceled["status"] == "PAGO_AVULSO" and canceled["authorization_status"] == "ATIVA"
    assert conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 1
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE bill_id = ?", (cycle["bill_id"],)
        ).fetchone()[0]
        == 1
    )
    other = _cli(path, "finance pix-auto cycle", {**spec, "cycle_ref": "2027-04"})
    assert (
        _cli(
            path,
            "finance pix-auto cancel",
            {
                **ctx,
                "cycle_id": other["id"],
                "scope": "CYCLE",
            },
        )["status"]
        == "CANCELADO"
    )
    assert (
        _cli(
            path,
            "finance pix-auto cancel",
            {
                **ctx,
                "authorization_id": auth["id"],
                "scope": "AUTHORIZATION",
            },
        )["status"]
        == "CANCELADA"
    )


def test_pix_auto_records_actual_settlement_and_return_without_creating_a_second_bill(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    ctx = {"context_id": "PF"}
    account = create_account(conn, context_id="PF", name="Conta PF")["id"]
    auth = _cli(path, "finance pix-auto authorize", {**ctx, "creditor": "Serviço"})
    cycle = _cli(
        path,
        "finance pix-auto cycle",
        {
            **ctx,
            "authorization_id": auth["id"],
            "cycle_ref": "2027-03",
            "scheduled_date": "2027-03-09",
            "amount_cents": 900,
        },
    )
    attempt = {
        **ctx,
        "cycle_id": cycle["id"],
        "account_id": account,
        "attempt_number": 1,
        "end_to_end_id": "example-original",
        "attempted_at": "2027-03-09",
    }
    settled = _cli(path, "finance pix-auto attempt", {**attempt, "status": "LIQUIDADA"})
    assert settled["cycle_status"] == "PAGO_AUTOMATICO"
    refund = _cli(
        path,
        "finance pix-auto attempt",
        {
            **attempt,
            "status": "DEVOLVIDA",
            "refund_end_to_end_id": "example-refund",
            "attempted_at": "2027-03-10",
        },
    )
    assert refund["settlement"]["transit_balance_cents"] == 0
    assert refund["status"] == "DEVOLVIDA" and refund["settlement"]["paid_cents"] == 0
    assert refund["cycle_status"] == "FALHOU"
    assert compute_account_balance_cents(conn, account) == 0
    assert conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 1
    assert conn.execute("SELECT status FROM pix_auto_authorizations").fetchone()[0] == "ATIVA"
