"""TC-023 coverage for exact debt indicators and soft monthly envelopes."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.finance.accounts import compute_account_balance_cents, create_account, create_transaction
from pfo.finance.cards import create_card, create_purchase, record_card_refund
from pfo.finance.dti import calculate_dti
from pfo.finance.envelopes import create_envelope, get_envelope_status
from pfo.finance.invoices import pay_invoice
from pfo.finance.transfers import create_transfer
from pfo.storage.db import connect, get_db_revision
from pfo.storage.migrator import apply_migrations
from pfo.wealth.loans import create_loan

pytestmark = pytest.mark.integration


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[Path, sqlite3.Connection]]:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield path, conn


def _dispatch(path: Path, command: str, payload: dict[str, Any], *flags: str):
    return dispatch([*command.split(), "--db", str(path), "--json", json.dumps(payload), *flags])


def _cli(path: Path, command: str, payload: dict[str, Any], *flags: str) -> Any:
    response, code = _dispatch(path, command, payload, *flags)
    assert code == 0, response.model_dump_json()
    assert response.contract_version == "5.0"
    return response.data


def _account(conn: sqlite3.Connection, ctx: str = "PF", currency: str = "BRL") -> str:
    account = str(create_account(conn, context_id=ctx, name=f"Conta {ctx} {currency}")["id"])
    if currency != "BRL":
        # T-025 provisions non-BRL accounts. Model that existing schema state here.
        conn.execute("UPDATE accounts SET currency = ? WHERE id = ?", (currency, account))
    return account


def _loan(conn: sqlite3.Connection, amount: int, ctx: str = "PF", *, fees: int = 0) -> str:
    return str(
        create_loan(
            conn,
            context_id=ctx,
            name="Crédito sintético",
            principal_cents=amount,
            term_months=1,
            system="SAC",
            due_day=20,
            start_date="2027-01-20",
            rate_monthly_decimal="0",
            fixed_fees_cents=fees,
        )["id"]
    )


def _card(conn: sqlite3.Connection, ctx: str = "PF") -> str:
    return str(
        create_card(
            conn,
            context_id=ctx,
            name="Cartão sintético",
            limit_total_cents=200_000,
            closing_day=25,
            due_day=5,
        )["id"]
    )


def _tx(
    conn: sqlite3.Connection,
    account: str,
    amount: int,
    *,
    day: str = "2027-01-02",
    **fields: Any,
) -> dict[str, Any]:
    return create_transaction(
        conn, account_id=account, amount_cents=amount, occurred_on=day, **fields
    )


@pytest.mark.parametrize(
    ("debt", "alert", "is_40"),
    [
        (39_996, "ALERTA_30", False),
        (40_000, "ALERTA_40", True),
    ],
)
def test_tc023_dti_alert_uses_exact_ratio_before_display(
    db: tuple[Path, sqlite3.Connection],
    debt: int,
    alert: str,
    is_40: bool,
) -> None:
    path, conn = db
    account = _account(conn)
    _tx(conn, account, 100_000, is_recurring_income=True)
    _loan(conn, debt)
    revision = get_db_revision(conn)
    result = _cli(path, "finance dti", {"context_id": "PF", "reference_month": "2027-01"})
    assert result["contractual_debt_cents"] == debt
    assert result["base_income_median_cents"] == 100_000
    assert result["dti_base_percent"] == "40.00"
    assert result["is_alert_30"] is True and result["is_alert_40"] is is_40
    assert result["dti_base_alert"] == alert
    assert any("Janela reduzida" in warning for warning in result["warnings"])
    assert get_db_revision(conn) == revision


def test_dti_six_months_and_half_cent_median_do_not_round_thresholds(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    account = _account(conn)
    for prefix, amount in (
        ("2026-07", 4_000_000),
        ("2026-08", 95_000),
        ("2026-09", 100_001),
        ("2026-10", 140_000),
        ("2026-11", 110_000),
        ("2026-12", 90_000),
        ("2027-01", 100_000),
    ):
        _tx(conn, account, amount, day=f"{prefix}-02", income_nature="BASE_RECORRENTE")
    good = _loan(conn, 39_000, fees=1000)
    canceled = _loan(conn, 500_000)
    _loan(conn, 100_000, "PJ")
    conn.execute("UPDATE loan_installments SET status = ? WHERE loan_id = ?", ("PAGO", good))
    conn.execute(
        "UPDATE loan_installments SET status = ? WHERE loan_id = ?", ("CANCELADO", canceled)
    )
    report = calculate_dti(conn, context_id="PF", reference_month="2027-01")
    assert report["contractual_debt_cents"] == 40_000
    assert report["base_income_months"] == 6 and report["warnings"] == []
    assert report["base_income_median_numerator"] == 200_001
    assert report["base_income_median_denominator"] == 2
    assert report["base_income_median_cents"] == "100000.5"
    assert report["dti_base_alert"] == "ALERTA_30" and report["is_alert_40"] is False


def test_dti_base_excludes_bonus_and_refunds_cash_commitment_counts_installments_once(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    account = _account(conn)
    peer = _account(conn)
    _tx(conn, account, 400_000, income_nature="BASE_RECORRENTE")
    _tx(conn, account, 400_000, income_nature="BONUS", is_recurring_income=True)
    _tx(conn, account, 20_000, income_nature="DECIMO_TERCEIRO", is_recurring_income=True)
    _tx(conn, account, 100_000, income_nature="REEMBOLSO", is_recurring_income=True)
    _tx(conn, account, 999_999, is_transit=True, is_recurring_income=True)
    create_transfer(
        conn,
        from_account_id=peer,
        to_account_id=account,
        amount_cents=5_000,
        occurred_on="2027-01-05",
    )
    _loan(conn, 120_000)
    card = _card(conn)
    create_purchase(
        conn,
        card_id=card,
        description="Compra parcelada",
        total_cents=60_000,
        installments_count=3,
        purchase_date="2027-01-07",
    )
    invoice_id = conn.execute(
        "SELECT id FROM card_invoices WHERE card_id = ? AND reference_month = ?",
        (card, "2027-01"),
    ).fetchone()[0]
    pay_invoice(conn, invoice_id=invoice_id, account_id=account, paid_on="2027-01-22")
    report = _cli(path, "finance dti", {"context_id": "PF", "reference_month": "2027-01"})
    assert report["dti_base_percent"] == "30.00" and report["dti_base_alert"] == "ALERTA_30"
    assert report["non_recurring_income_cents"] == 420_000
    assert report["operational_cash_cents"] == 820_000
    assert report["card_installments_cents"] == 20_000
    assert report["cash_commitment_cents"] == 140_000
    assert report["cash_commitment_percent"] == "17.07"
    assert "não oficial" in report["methodology_note"]
    scenario = calculate_dti(
        conn, context_id="PF", reference_month="2027-01", extra_monthly_debt_cents=40_000
    )
    assert scenario["dti_base_percent"] == "40.00" and scenario["is_alert_40"] is True


def test_dti_without_recurring_income_distinguishes_no_base_from_cash(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    _loan(conn, 120)
    report = calculate_dti(conn, context_id="PF", reference_month="2027-01")
    assert (
        report["dti_base_percent"] is report["dti_base_alert"] is report["cash_commitment"] is None
    )
    assert report["insufficient_income"] is True
    _tx(conn, _account(conn), 240, income_nature="BONUS")
    report = calculate_dti(conn, context_id="PF", reference_month="2027-01")
    assert report["dti_base_percent"] is None and report["base_income_median_cents"] is None
    assert (
        report["cash_commitment_percent"] == "50.00" and report["non_recurring_income_cents"] == 240
    )


def test_pj_coverage_uses_net_operating_cash_and_keeps_undercoverage_visible(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    account = _account(conn, "PJ")
    _loan(conn, 40_000, "PJ")
    _tx(conn, account, 100_000, economic_event_type="REVENUE")
    _tx(conn, account, -40_000, economic_event_type="OPEX")
    _tx(conn, account, -40_000, economic_event_type="LOAN_PAYMENT")
    _tx(conn, account, 200_000, economic_event_type="EQUITY")
    _tx(conn, account, -50_000, economic_event_type="ASSET_ACQUISITION")
    _tx(conn, account, 99_000, is_transit=True)
    _tx(conn, _account(conn, "PF"), 999_999)
    args = {"context_id": "PJ", "reference_month": "2027-01"}
    covered = _cli(path, "finance dti", args)
    assert covered["operational_cash_cents"] == 60_000
    assert covered["debt_service_coverage"] == "1.50" and covered["covers_debt_service"]
    not_covered = _cli(path, "finance dti", {**args, "extra_monthly_debt_cents": 35_000})
    assert not_covered["debt_service_coverage"] == "0.80" and not not_covered["covers_debt_service"]
    no_debt = calculate_dti(conn, context_id="PJ", reference_month="2027-02")
    no_cash = calculate_dti(
        conn, context_id="PJ", reference_month="2027-02", extra_monthly_debt_cents=1
    )
    assert no_debt["debt_service_coverage"] is None
    assert no_cash["debt_service_coverage"] is None and no_cash["insufficient_operational_cash"]


def test_dti_fx_override_uses_exact_rounding_and_rejects_float_and_implicit_sums(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    account = _account(conn, currency="USD")
    tx = _tx(conn, account, 101, currency="USD", is_recurring_income=True)
    _loan(conn, 100)
    base = {"context_id": "PF", "reference_month": "2027-01"}
    no_rate = _cli(path, "finance dti", base)
    assert no_rate["dti_base_percent"] is None and "USD" in no_rate["warnings"][0]
    # 101 * 2.5 = 252.5 cents, which is rounded HALF_EVEN to 252.
    converted = _cli(path, "finance dti", {**base, "fx_override": {"USD/BRL": "2.5"}})
    assert converted["base_income_median_cents"] == 252
    assert converted["dti_base_percent"] == "39.68"
    denied, code = _dispatch(path, "finance dti", {**base, "fx_override": {"USD": 2.5}})
    assert code == 2 and denied.error is not None
    conn.execute("UPDATE transactions SET base_amount_cents = ? WHERE id = ?", (444, tx["id"]))
    assert _cli(path, "finance dti", base)["base_income_median_cents"] == 444


def _status(path: Path, month: str, envelope: str, ctx: str = "PF") -> dict[str, Any]:
    report = _cli(
        path,
        "finance envelope status",
        {
            "context_id": ctx,
            "reference_month": month,
            "envelope_id": envelope,
        },
    )
    return report["envelopes"][0]


def test_tc030b_budget_purchase_vs_installment_vs_cash_and_february_refund(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    account = _account(conn)
    card = _card(conn)
    for _ in range(2):
        _tx(conn, account, -1500, description="Uber", category="Consumo")
    purchase = create_purchase(
        conn,
        card_id=card,
        description="Compra original",
        total_cents=10_001,
        installments_count=3,
        purchase_date="2027-01-04",
        category="Consumo",
    )
    invoice = conn.execute(
        "SELECT id FROM card_invoices WHERE card_id = ? AND reference_month = ?",
        (card, "2027-01"),
    ).fetchone()[0]
    first_installment = conn.execute(
        "SELECT amount_cents FROM card_installments WHERE invoice_id = ?",
        (invoice,),
    ).fetchone()[0]
    pay_invoice(conn, invoice_id=invoice, account_id=account, paid_on="2027-01-26")
    # Force matching category, so the test proves the invoice linkage, not a category exclusion.
    conn.execute("UPDATE transactions SET category = ? WHERE invoice_id = ?", ("CONSUMO", invoice))
    _tx(conn, account, -4000, category="Consumo", is_transit=True)
    create_transfer(
        conn,
        from_account_id=account,
        to_account_id=_account(conn),
        amount_cents=4000,
        occurred_on="2027-01-11",
    )
    conn.execute(
        "UPDATE transactions SET category = ? WHERE transfer_group_id IS NOT NULL", ("CONSUMO",)
    )
    ctx = {"context_id": "PF"}
    envelopes = {
        basis: _cli(
            path,
            "finance envelope create",
            {
                **ctx,
                "category": "Consumo",
                "basis": basis,
                "monthly_limit_cents": 15_000,
            },
        )["id"]
        for basis in ("COMPETENCIA_COMPRA", "PARCELA", "CAIXA")
    }
    assert {row["id"] for row in _cli(path, "finance envelope list", ctx)} == set(
        envelopes.values()
    )
    january = _status(path, "2027-01", envelopes["COMPETENCIA_COMPRA"])
    assert january["gross_spent_cents"] == january["net_spent_cents"] == 13_001
    assert january["status"] == "ALERTA_80" and january["over_budget_cents"] == 0
    assert (
        _status(path, "2027-01", envelopes["PARCELA"])["net_spent_cents"]
        == 3000 + first_installment
    )
    assert _status(path, "2027-01", envelopes["CAIXA"])["net_spent_cents"] == 3000
    revision = get_db_revision(conn)
    params = {
        **ctx,
        "purchase_id": purchase["id"],
        "amount_cents": 1000,
        "refunded_on": "2027-02-02",
    }
    credit = _cli(path, "finance cards refund", params, "--idempotency-key", "statement-refund")
    assert (
        _cli(path, "finance cards refund", params, "--idempotency-key", "statement-refund")
        == credit
    )
    assert get_db_revision(conn) == revision + 1
    february = _status(path, "2027-02", envelopes["COMPETENCIA_COMPRA"])
    assert (
        february["gross_spent_cents"],
        february["refunds_cents"],
        february["net_spent_cents"],
    ) == (
        0,
        1000,
        -1000,
    )
    assert february["refund_items"] == [
        {
            "id": credit["id"],
            "purchase_id": purchase["id"],
            "original_purchase_date": "2027-01-04",
            "amount_cents": 1000,
            "refunded_on": "2027-02-02",
        }
    ]
    assert _status(path, "2027-01", envelopes["COMPETENCIA_COMPRA"]) == january
    assert (
        conn.execute(
            "SELECT total_cents FROM card_purchases WHERE id = ?",
            (purchase["id"],),
        ).fetchone()[0]
        == 10_001
    )
    assert (
        conn.execute(
            "SELECT SUM(amount_cents) FROM card_installments WHERE purchase_id = ?",
            (purchase["id"],),
        ).fetchone()[0]
        == 10_001
    )


@pytest.mark.parametrize(
    ("mode", "prior", "carry", "effective", "state"),
    [
        ("NONE", 4000, 0, 10_000, "ALERTA_80"),
        ("CARRY_POSITIVE", 4000, 6000, 16_000, "OK"),
        ("CARRY_POSITIVE", 13_000, 0, 10_000, "ALERTA_80"),
        ("CARRY_SIGNED", 13_000, -3000, 7000, "ALERTA_100"),
        ("CARRY_SIGNED", 22_000, -12_000, 0, "SEM_ORCAMENTO"),
    ],
)
def test_envelope_rollover_modes(
    db: tuple[Path, sqlite3.Connection],
    mode: str,
    prior: int,
    carry: int,
    effective: int,
    state: str,
) -> None:
    path, conn = db
    account = _account(conn)
    _tx(conn, account, -prior, category="Consumo")
    _tx(conn, account, -8000, category="Consumo", day="2027-02-02")
    created = create_envelope(
        conn,
        context_id="PF",
        category="Consumo",
        basis="CAIXA",
        monthly_limit_cents=10_000,
        rollover_mode=mode,
    )
    status = _status(path, "2027-02", created["id"])
    assert (status["rollover_cents"], status["effective_limit_cents"], status["status"]) == (
        carry,
        effective,
        state,
    )
    assert status["over_budget_cents"] == max(0, 8000 - effective)
    assert (status["utilization_percent"] is None) is (effective == 0)


def test_zero_budget_currency_isolation_and_soft_delete_does_not_block_spending(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    account = _account(conn, currency="USD")
    ctx = {"context_id": "PF"}
    env = _cli(
        path,
        "finance envelope create",
        {
            **ctx,
            "category": "Consumo",
            "basis": "CAIXA",
            "currency": "USD",
            "monthly_limit_cents": 0,
            "rollover_mode": "CARRY_SIGNED",
        },
    )
    _tx(conn, _account(conn), -9999, category="Consumo")
    _tx(conn, _account(conn, "PJ", "USD"), -9999, category="Consumo")
    _tx(conn, account, -1250, category="Consumo")
    status = _status(path, "2027-01", env["id"])
    assert status["status"] == "SEM_ORCAMENTO" and status["utilization_percent"] is None
    assert status["net_spent_cents"] == status["over_budget_cents"] == 1250
    before = get_db_revision(conn)
    wrong, code = _dispatch(
        path, "finance envelope delete", {"context_id": "PJ", "envelope_id": env["id"]}
    )
    assert code == 9 and wrong.error is not None and get_db_revision(conn) == before
    assert _cli(path, "finance envelope delete", {**ctx, "envelope_id": env["id"]})["deleted"]
    assert get_db_revision(conn) == before + 1
    assert _cli(path, "finance envelope list", ctx) == []
    assert conn.execute(
        "SELECT deleted_at FROM budget_envelopes WHERE id = ?", (env["id"],)
    ).fetchone()[0]


def test_refund_cap_is_atomic_and_isolated_by_context(db: tuple[Path, sqlite3.Connection]) -> None:
    path, conn = db
    card = _card(conn)
    purchase = create_purchase(
        conn,
        card_id=card,
        total_cents=10_001,
        description="Compra de teste",
        purchase_date="2027-01-05",
    )["id"]
    params = {"purchase_id": purchase, "refunded_on": "2027-02-04", "amount_cents": 6000}
    with pytest.raises(PfoError) as wrong_ctx:
        record_card_refund(conn, context_id="PJ", **params)
    assert wrong_ctx.value.code == "NOT_FOUND"

    barrier = Barrier(2, timeout=10)

    def refund() -> str:
        with closing(connect(path)) as local:
            barrier.wait()
            try:
                record_card_refund(local, context_id="PF", **params)
            except PfoError as exc:
                assert exc.details["remaining_refundable_cents"] == 4001
                return exc.code
            return "OK"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(refund), pool.submit(refund)]
        assert sorted(result.result(timeout=10) for result in results) == ["OK", "VALIDATION_ERROR"]
    assert conn.execute("SELECT COUNT(*) FROM card_refunds").fetchone()[0] == 1
    exact_remaining = record_card_refund(conn, context_id="PF", **{**params, "amount_cents": 4001})
    assert exact_remaining["remaining_refundable_cents"] == 0
    with pytest.raises(PfoError) as no_room:
        record_card_refund(conn, context_id="PF", **{**params, "amount_cents": 1})
    assert no_room.value.details["remaining_refundable_cents"] == 0
    assert (
        conn.execute("SELECT total_cents FROM card_purchases WHERE id = ?", (purchase,)).fetchone()[
            0
        ]
        == 10_001
    )


def test_create_transaction_metadata_and_v11_defaults(db: tuple[Path, sqlite3.Connection]) -> None:
    _, conn = db
    pf = _account(conn)
    pj = _account(conn, "PJ")
    loan = _loan(conn, 1000)
    revision = get_db_revision(conn)
    first = _tx(conn, pf, 100)
    assert first["currency"] == "BRL" and first["base_amount_cents"] == 100
    assert first["income_nature"] is first["loan_id"] is first["economic_event_type"] is None
    assert first["principal_cents"] == first["interest_cents"] == first["is_transit"] == 0
    second = _tx(
        conn,
        pf,
        -110,
        economic_event_type="LOAN_PAYMENT",
        recognition_date="2027-01-01",
        end_to_end_id="test-e2e",
        fitid="test-fitid",
        principal_cents=100,
        interest_cents=10,
        loan_id=loan,
    )
    assert second["fitid"] == "test-fitid" and second["end_to_end_id"] == "test-e2e"
    assert second["recognition_date"] == "2027-01-01" and second["loan_id"] == loan
    assert second["principal_cents"] + second["interest_cents"] == -second["amount_cents"]
    assert get_db_revision(conn) == revision + 2 and compute_account_balance_cents(conn, pf) == -10
    for options in (
        {"account_id": pj, "context_id": "PF"},
        {"account_id": pj, "loan_id": loan},
        {"account_id": pf, "currency": "USD"},
        {"account_id": pf, "is_recurring_income": 1},
    ):
        with pytest.raises(PfoError):
            create_transaction(conn, amount_cents=100, **options)
    assert get_db_revision(conn) == revision + 2
    assert get_envelope_status(conn, context_id="PJ", reference_month="2027-01")["envelopes"] == []
