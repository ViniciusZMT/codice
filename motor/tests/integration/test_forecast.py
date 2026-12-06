"""Integration tests for T-011: Deterministic Forecast 30/60/90d, Cascade Recalculation & Reports.

Covers FR-013, FR-014, FR-015, FR-018, FR-022, BR-001, BR-007, TC-006, TC-015, TC-019,
AC-013..AC-015, NFR-001, NFR-002.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from pfo.core.clock import now_utc_iso
from pfo.core.contexts import init_system, set_context_active
from pfo.core.errors import PfoError
from pfo.core.undo import undo_audit_entry
from pfo.finance.accounts import create_account
from pfo.finance.bills import create_bill, delete_bill, pay_bill, reschedule_bill
from pfo.finance.cards import create_card, create_purchase, delete_purchase
from pfo.finance.forecast import compute_forecast
from pfo.finance.invoices import pay_invoice
from pfo.finance.reports import generate_finance_summary
from pfo.storage.db import connect, transaction
from pfo.storage.migrator import apply_migrations
from pfo.wealth.investments import create_investment
from pfo.wealth.loans import apply_amortization, create_loan, delete_loan


def _setup_db(tmp_path: Path, contexts: list[str] | None = None) -> sqlite3.Connection:
    conn = connect(tmp_path / "pfo.db")
    apply_migrations(conn)
    init_system(conn, contexts=contexts or ["PF", "PJ"], timezone="America/Sao_Paulo")
    return conn


def _assert_no_floats(obj: Any, path: str = "root") -> None:
    """Recursively enforce NFR-001 / BR-002: zero float values in Forecast/Report outputs."""
    assert not isinstance(obj, float), f"Float proibido encontrado em {path}: {obj!r}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_floats(item, f"{path}[{idx}]")


@pytest.mark.integration
def test_tc006_overdue_day0_and_reschedule_to_day15(tmp_path: Path) -> None:
    """TC-006 (BR-007, AC-013): Saldo 100000, vencido 120000 -> furo -20000 no Dia 0;
    após reschedule_bill para Dia +15 -> Dia 0 = +100000 e furo -20000 move para Dia +15
    com alerta VENCIDO_PROGRAMADO.
    """
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=100_000)
        bill = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Boleto Energia Atrasado",
            category="UTILIDADES",
            amount_cents=120_000,
            due_date="2026-12-01",
            reference_date=ref,
        )

        # Before reschedule: overdue bill hits Day 0 -> deficit -20_000 on Day 0
        before = compute_forecast(conn, context_id="PF", days=30, reference_date=ref)
        _assert_no_floats(before)
        assert before["start_balance_cents"] == 100_000
        assert before["start_balance_brl"] == "R$ 1.000,00"
        assert before["end_balance_cents"] == -20_000
        assert before["end_balance_brl"] == "-R$ 200,00"
        assert len(before["daily_series"]) == 31

        day0_before = before["daily_series"][0]
        assert day0_before["day_index"] == 0
        assert day0_before["date"] == "2026-12-04"
        assert day0_before["bills_out_cents"] == 120_000
        assert day0_before["outflows_cents"] == 120_000
        assert day0_before["end_balance_cents"] == -20_000
        assert day0_before["is_deficit"] is True

        assert before["deficit_days"][0] == {
            "day_index": 0,
            "date": "2026-12-04",
            "deficit_cents": -20_000,
            "deficit_brl": "-R$ 200,00",
        }
        assert before["overdue_rescheduled_alerts"] == []

        # Reschedule to Day +15 (2026-12-19) preserving original due_date
        target_day15 = (ref + timedelta(days=15)).isoformat()
        rescheduled = reschedule_bill(
            conn,
            bill_id=bill["id"],
            scheduled_payment_date=target_day15,
            reference_date=ref,
        )
        assert rescheduled["due_date"] == "2026-12-01"
        assert rescheduled["effective_status"] == "VENCIDO_PROGRAMADO"

        # After reschedule: Day 0..14 stay at +100_000, deficit moves to Day +15
        after = compute_forecast(conn, context_id="PF", days=30, reference_date=ref)
        _assert_no_floats(after)
        assert after["daily_series"][0]["end_balance_cents"] == 100_000
        assert after["daily_series"][0]["is_deficit"] is False
        assert after["daily_series"][0]["bills_out_cents"] == 0

        for idx in range(15):
            assert after["daily_series"][idx]["end_balance_cents"] == 100_000
            assert after["daily_series"][idx]["is_deficit"] is False

        day15 = after["daily_series"][15]
        assert day15["day_index"] == 15
        assert day15["date"] == target_day15
        assert day15["bills_out_cents"] == 120_000
        assert day15["end_balance_cents"] == -20_000
        assert day15["is_deficit"] is True

        assert after["deficit_days"][0] == {
            "day_index": 15,
            "date": target_day15,
            "deficit_cents": -20_000,
            "deficit_brl": "-R$ 200,00",
        }
        assert len(after["overdue_rescheduled_alerts"]) == 1
        alert = after["overdue_rescheduled_alerts"][0]
        assert alert["bill_id"] == bill["id"]
        assert alert["status"] == "VENCIDO_PROGRAMADO"
        assert alert["effective_status"] == "VENCIDO_PROGRAMADO"
        assert alert["due_date"] == "2026-12-01"
        assert alert["scheduled_payment_date"] == target_day15
        assert alert["remaining_cents"] == 120_000
        assert alert["day_index"] == 15
        assert alert["in_window"] is True
    finally:
        conn.close()


@pytest.mark.integration
def test_tc015_card_invoices_delete_and_undo_recalculates_forecast(tmp_path: Path) -> None:
    """TC-015 (FR-013, FR-015): Future card invoices impact Forecast; deleting and undoing
    an installment purchase cascades cleanly in Forecast.
    """
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        acc = create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=500_000)
        card = create_card(
            conn,
            context_id="PF",
            name="Cartão Black",
            limit_total_cents=1_000_000,
            closing_day=10,
            due_day=20,
        )
        # Purchase on 2026-12-05 (< closing_day 10) -> invoices 2026-12 (due 12-20), 2027-01 (01-20), 2027-02 (02-20)
        pur = create_purchase(
            conn,
            card_id=card["id"],
            description="Notebook Trabalho",
            total_cents=300_000,
            installments_count=3,
            purchase_date="2026-12-05",
            category="EQUIPAMENTOS",
        )
        first_inv_id = str(pur["installments"][0]["invoice_id"])

        fc1 = compute_forecast(conn, context_id="PF", days=90, reference_date=ref)
        _assert_no_floats(fc1)
        assert fc1["start_balance_cents"] == 500_000
        assert fc1["total_invoices_out_cents"] == 300_000
        assert fc1["end_balance_cents"] == 200_000

        by_date = {d["date"]: d for d in fc1["daily_series"]}
        assert by_date["2026-12-20"]["invoices_out_cents"] == 100_000
        assert by_date["2027-01-20"]["invoices_out_cents"] == 100_000
        assert by_date["2027-02-20"]["invoices_out_cents"] == 100_000

        # Partial payment of 40_000 on 1st invoice reduces start balance by 40_000 and 1st invoice by 40_000
        pay_invoice(
            conn,
            invoice_id=first_inv_id,
            account_id=acc["id"],
            amount_cents=40_000,
            paid_on="2026-12-04",
        )
        fc_partial = compute_forecast(conn, context_id="PF", days=90, reference_date=ref)
        assert fc_partial["start_balance_cents"] == 460_000
        assert fc_partial["total_invoices_out_cents"] == 260_000
        assert fc_partial["end_balance_cents"] == 200_000

        # Cascade delete purchase (with confirm_token) -> invoices disappear from Forecast
        with pytest.raises(PfoError) as exc_del:
            delete_purchase(conn, purchase_id=pur["id"], confirm_token=None)
        assert exc_del.value.code == "CONFIRMATION_REQUIRED"
        token = str(exc_del.value.details["confirm_token"])

        del_res = delete_purchase(conn, purchase_id=pur["id"], confirm_token=token)
        fc_deleted = compute_forecast(conn, context_id="PF", days=90, reference_date=ref)
        assert fc_deleted["total_invoices_out_cents"] == 0
        assert fc_deleted["end_balance_cents"] == 460_000

        # Undo cascade deletion -> Forecast restores all 3 installments immediately (TC-015)
        undo_audit_entry(conn, str(del_res["audit_id"]))
        fc_restored = compute_forecast(conn, context_id="PF", days=90, reference_date=ref)
        assert fc_restored["total_invoices_out_cents"] == 260_000
        assert fc_restored["end_balance_cents"] == 200_000
        restored_by_date = {d["date"]: d for d in fc_restored["daily_series"]}
        assert restored_by_date["2026-12-20"]["invoices_out_cents"] == 60_000
        assert restored_by_date["2027-01-20"]["invoices_out_cents"] == 100_000
        assert restored_by_date["2027-02-20"]["invoices_out_cents"] == 100_000
    finally:
        conn.close()


@pytest.mark.integration
def test_fr018_loans_in_forecast_and_amortization_cascade(tmp_path: Path) -> None:
    """FR-018: Pending loan installments feed Forecast; applying amortization or deleting
    the loan recalculates Forecast deterministically.
    """
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=1_000_000)
        loan = create_loan(
            conn,
            context_id="PF",
            name="Financiamento Veículo",
            principal_cents=1_200_000,
            rate_monthly_decimal="0.01",
            term_months=12,
            system="SAC",
            fixed_fees_cents=1_000,
            due_day=15,
            start_date="2026-12-15",
        )
        # SAC: amort=100_000/m; inst #1 (2026-12-15): 100_000 + 12_000 + 1_000 = 113_000
        # inst #2 (2027-01-15): 100_000 + 11_000 + 1_000 = 112_000
        fc_before = compute_forecast(conn, context_id="PF", days=60, reference_date=ref)
        _assert_no_floats(fc_before)
        by_date = {d["date"]: d for d in fc_before["daily_series"]}
        assert by_date["2026-12-15"]["loans_out_cents"] == 113_000
        assert by_date["2027-01-15"]["loans_out_cents"] == 112_000
        assert fc_before["total_loans_out_cents"] == 225_000
        assert fc_before["end_balance_cents"] == 775_000

        # Apply extraordinary amortization (REDUCE_INSTALLMENT of 600_000 -> new principal 600_000)
        with pytest.raises(PfoError) as exc_am:
            apply_amortization(
                conn,
                loan_id=loan["id"],
                extra_payment_cents=600_000,
                strategy="REDUCE_INSTALLMENT",
                confirm_token=None,
            )
        tok = str(exc_am.value.details["confirm_token"])
        apply_amortization(
            conn,
            loan_id=loan["id"],
            extra_payment_cents=600_000,
            strategy="REDUCE_INSTALLMENT",
            confirm_token=tok,
        )

        # New SAC: amort=50_000/m; inst #1: 50_000 + 6_000 + 1_000 = 57_000
        # inst #2: 50_000 + 5_500 + 1_000 = 56_500 -> total = 113_500
        fc_after = compute_forecast(conn, context_id="PF", days=60, reference_date=ref)
        by_date_after = {d["date"]: d for d in fc_after["daily_series"]}
        assert by_date_after["2026-12-15"]["loans_out_cents"] == 57_000
        assert by_date_after["2027-01-15"]["loans_out_cents"] == 56_500
        assert fc_after["total_loans_out_cents"] == 113_500
        assert fc_after["end_balance_cents"] == 886_500

        # Soft-deleting the loan removes its pending installments from Forecast
        with pytest.raises(PfoError) as exc_dl:
            delete_loan(conn, loan_id=loan["id"], confirm_token=None)
        delete_loan(
            conn, loan_id=loan["id"], confirm_token=str(exc_dl.value.details["confirm_token"])
        )

        fc_deleted = compute_forecast(conn, context_id="PF", days=60, reference_date=ref)
        assert fc_deleted["total_loans_out_cents"] == 0
        assert fc_deleted["end_balance_cents"] == 1_000_000
    finally:
        conn.close()


@pytest.mark.integration
def test_tc019_partial_bill_payment_projects_remaining_60000(tmp_path: Path) -> None:
    """TC-019: Bill 100000 partially paid 40000 -> Forecast projects only 60000 remaining."""
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        acc = create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=200_000)
        bill = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Aluguel Dezembro",
            amount_cents=100_000,
            due_date="2026-12-14",
            reference_date=ref,
        )
        pay_bill(
            conn,
            bill_id=bill["id"],
            account_id=acc["id"],
            amount_cents=40_000,
            paid_on="2026-12-04",
            reference_date=ref,
        )

        fc = compute_forecast(conn, context_id="PF", days=30, reference_date=ref)
        _assert_no_floats(fc)
        assert fc["start_balance_cents"] == 160_000
        day10 = fc["daily_series"][10]
        assert day10["date"] == "2026-12-14"
        assert day10["bills_out_cents"] == 60_000
        assert day10["end_balance_cents"] == 100_000
        assert fc["end_balance_cents"] == 100_000
    finally:
        conn.close()


@pytest.mark.integration
def test_recurrences_receivables_and_no_duplication(tmp_path: Path) -> None:
    """Recurring WEEKLY/MONTHLY bills project future cycles in window without duplicating
    original or already-materialized bills; paid/deleted bills are ignored.
    """
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        acc = create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=100_000)

        # Monthly receivable salary (Dec 10 -> Jan 10 -> Feb 10 within 90d up to 2027-03-04)
        create_bill(
            conn,
            context_id="PF",
            direction="RECEIVABLE",
            description="Salário Mensal",
            amount_cents=500_000,
            due_date="2026-12-10",
            recurrence_rule="MONTHLY",
            reference_date=ref,
        )
        # Pre-existing Jan 10 row with same recurrence must NOT be duplicated!
        create_bill(
            conn,
            context_id="PF",
            direction="RECEIVABLE",
            description="Salário Mensal",
            amount_cents=500_000,
            due_date="2027-01-10",
            recurrence_rule="MONTHLY",
            reference_date=ref,
        )

        # Weekly payable (Dec 6, Dec 13, Dec 20, Dec 27, Jan 3 -> 5 occurrences in 30d window)
        create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Feira Semanal",
            amount_cents=10_000,
            due_date="2026-12-06",
            recurrence_rule="WEEKLY",
            reference_date=ref,
        )

        # Soft-deleted bill and fully paid bill must be ignored
        to_delete = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Ignorar Excluído",
            amount_cents=999_000,
            due_date="2026-12-08",
            reference_date=ref,
        )
        delete_bill(conn, bill_id=to_delete["id"])

        to_pay = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Já Quitado",
            amount_cents=25_000,
            due_date="2026-12-07",
            reference_date=ref,
        )
        pay_bill(
            conn,
            bill_id=to_pay["id"],
            account_id=acc["id"],
            paid_on="2026-12-04",
            reference_date=ref,
        )

        # 30d window (2026-12-04..2027-01-03): start=75_000, inflows=500_000 (Dec 10), outflows=50_000 (5x weekly)
        fc30 = compute_forecast(conn, context_id="PF", days=30, reference_date=ref)
        assert fc30["start_balance_cents"] == 75_000
        assert fc30["total_inflows_cents"] == 500_000
        assert fc30["total_bills_out_cents"] == 50_000
        assert fc30["end_balance_cents"] == 525_000

        # 90d window (2026-12-04..2027-03-04): Salary appears exactly 3x (Dec 10, Jan 10, Feb 10) = 1_500_000
        fc90 = compute_forecast(conn, context_id="PF", days=90, reference_date=ref)
        by_date = {d["date"]: d for d in fc90["daily_series"]}
        assert by_date["2026-12-10"]["inflows_cents"] == 500_000
        assert by_date["2027-01-10"]["inflows_cents"] == 500_000
        assert by_date["2027-02-10"]["inflows_cents"] == 500_000
        assert fc90["total_inflows_cents"] == 1_500_000
    finally:
        conn.close()


@pytest.mark.integration
def test_fr022_liquid_reserve_coverage_d0_d1(tmp_path: Path) -> None:
    """FR-022: Forecast cross-checks worst deficit against D+0/D+1 net liquid reserve only."""
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=50_000)
        create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Despesa Grande",
            amount_cents=200_000,
            due_date="2026-12-10",
            reference_date=ref,
        )
        # Illiquid investment (VENCIMENTO) must NOT count toward D+0/D+1 coverage
        create_investment(
            conn,
            context_id="PF",
            asset_class="RENDA_FIXA_CDB",
            ticker_or_name="CDB 2029 Trancado",
            issuer="Banco X",
            applied_on="2026-01-01",
            amount_cents=500_000,
            liquidity="VENCIMENTO",
            reference_date=ref,
        )
        # D+0 liquid reserve of 80_000 (insufficient for 150_000 deficit -> gap 70_000)
        create_investment(
            conn,
            context_id="PF",
            asset_class="RENDA_FIXA_CDB",
            ticker_or_name="CDB Liquidez Diária",
            issuer="Banco Y",
            applied_on="2026-12-04",
            amount_cents=80_000,
            liquidity="D+0",
            reference_date=ref,
        )

        fc_short = compute_forecast(conn, context_id="PF", days=30, reference_date=ref)
        cov_short = fc_short["liquid_reserve_coverage"]
        assert cov_short["max_deficit_cents"] == 150_000
        assert cov_short["liquid_d0_d1_net_cents"] == 80_000
        assert cov_short["liquid_d0_d1_net_brl"] == "R$ 800,00"
        assert cov_short["covers_worst_deficit"] is False
        assert cov_short["uncovered_gap_cents"] == 70_000

        # Add D+1 reserve of 100_000 -> total D+0/D+1 net = 180_000 -> covers 150_000 deficit
        create_investment(
            conn,
            context_id="PF",
            asset_class="TESOURO_DIRETO",
            ticker_or_name="Tesouro Selic",
            issuer="Tesouro Nacional",
            applied_on="2026-12-04",
            amount_cents=100_000,
            liquidity="D+1",
            reference_date=ref,
        )
        fc_ok = compute_forecast(conn, context_id="PF", days=30, reference_date=ref)
        cov_ok = fc_ok["liquid_reserve_coverage"]
        assert cov_ok["liquid_d0_d1_net_cents"] == 180_000
        assert cov_ok["covers_worst_deficit"] is True
        assert cov_ok["uncovered_gap_cents"] == 0
    finally:
        conn.close()


@pytest.mark.integration
def test_context_isolation_all_breakdown_and_validation(tmp_path: Path) -> None:
    """BR-001: Reject invalid days and inactive contexts; ALL aggregates only active contexts
    and preserves separated by_context breakdown.
    """
    conn = _setup_db(tmp_path, contexts=["PF", "PJ"])
    try:
        ref = date(2026, 12, 4)
        # Invalid days rejected with VALIDATION_ERROR
        for bad_days in (15, 45, 0, -30, True):
            with pytest.raises(PfoError) as exc:
                compute_forecast(conn, context_id="PF", days=bad_days, reference_date=ref)
            assert exc.value.code == "VALIDATION_ERROR"

        # PF has deficit (-20_000), PJ has large surplus (+500_000)
        create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=80_000)
        create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Conta PF",
            amount_cents=100_000,
            due_date="2026-12-10",
            reference_date=ref,
        )
        create_account(conn, context_id="PJ", name="Conta PJ", initial_balance_cents=500_000)

        fc_all = compute_forecast(conn, context_id="ALL", days=30, reference_date=ref)
        _assert_no_floats(fc_all)
        assert fc_all["active_contexts"] == ["PF", "PJ"]
        assert fc_all["start_balance_cents"] == 580_000
        assert fc_all["end_balance_cents"] == 480_000
        assert fc_all["deficit_days"] == []
        # Separated breakdown prevents silently hiding PF deficit inside PJ surplus
        assert fc_all["by_context"]["PF"]["end_balance_cents"] == -20_000
        assert len(fc_all["by_context"]["PF"]["deficit_days"]) > 0
        assert fc_all["by_context"]["PJ"]["end_balance_cents"] == 500_000

        # Deactivating PJ excludes it from ALL and rejects direct PJ forecast
        set_context_active(conn, "PJ", is_active=False)
        with pytest.raises(PfoError) as exc_inact:
            compute_forecast(conn, context_id="PJ", days=30, reference_date=ref)
        assert exc_inact.value.code == "CONTEXT_INACTIVE"

        fc_all_pf_only = compute_forecast(conn, context_id="ALL", days=30, reference_date=ref)
        assert fc_all_pf_only["active_contexts"] == ["PF"]
        assert list(fc_all_pf_only["by_context"].keys()) == ["PF"]
        assert fc_all_pf_only["start_balance_cents"] == 80_000
        assert fc_all_pf_only["end_balance_cents"] == -20_000
    finally:
        conn.close()


@pytest.mark.integration
def test_fr014_generate_finance_summary_and_whatsapp_text(tmp_path: Path) -> None:
    """FR-014: generate_finance_summary consolidates accounts, overdue/upcoming bills,
    cards, open invoices, forecast, and accurate WhatsApp text without inventing numbers.
    """
    conn = _setup_db(tmp_path, contexts=["PF", "PJ"])
    try:
        ref = date(2026, 12, 4)
        create_account(conn, context_id="PF", name="Nubank PF", initial_balance_cents=300_000)
        create_account(conn, context_id="PJ", name="Inter PJ", initial_balance_cents=800_000)

        overdue_bill = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="IPTU Atrasado",
            amount_cents=50_000,
            due_date="2026-12-01",
            reference_date=ref,
        )
        reschedule_bill(
            conn,
            bill_id=overdue_bill["id"],
            scheduled_payment_date="2026-12-12",
            reference_date=ref,
        )
        create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Condomínio",
            amount_cents=120_000,
            due_date="2026-12-15",
            reference_date=ref,
        )
        create_bill(
            conn,
            context_id="PF",
            direction="RECEIVABLE",
            description="Freela Design",
            amount_cents=100_000,
            due_date="2026-12-18",
            reference_date=ref,
        )

        card = create_card(
            conn,
            context_id="PF",
            name="Visa Infinite",
            limit_total_cents=500_000,
            closing_day=10,
            due_day=20,
        )
        create_purchase(
            conn,
            card_id=card["id"],
            description="Passagem Aérea",
            total_cents=150_000,
            installments_count=1,
            purchase_date="2026-12-05",
        )
        create_investment(
            conn,
            context_id="PF",
            asset_class="RENDA_FIXA_CDB",
            ticker_or_name="Reserva Emergência",
            issuer="Banco Z",
            applied_on="2026-12-04",
            amount_cents=250_000,
            liquidity="D+0",
            reference_date=ref,
        )

        summary_pf = generate_finance_summary(conn, context_id="PF", days=30, reference_date=ref)
        _assert_no_floats(summary_pf)
        assert summary_pf["accounts"]["total_balance_cents"] == 300_000
        assert summary_pf["overdue_bills"]["count"] == 1
        assert summary_pf["overdue_bills"]["rescheduled_count"] == 1
        assert summary_pf["upcoming_bills"]["count"] == 2
        assert summary_pf["cards"]["count"] == 1
        assert summary_pf["cards"]["total_available_cents"] == 350_000
        assert summary_pf["open_invoices"]["count"] == 1
        assert summary_pf["open_invoices"]["total_remaining_cents"] == 150_000
        # 300_000 - 50_000 - 120_000 + 100_000 - 150_000 = 80_000
        assert summary_pf["forecast"]["end_balance_cents"] == 80_000

        txt = summary_pf["whatsapp_summary_text"]
        assert isinstance(txt, str)
        assert "Resumo Financeiro (PF)" in txt
        assert "R$ 3.000,00" in txt
        assert "VENCIDO_PROGRAMADO" in txt
        assert "Visa Infinite" in txt
        assert "R$ 3.500,00" in txt
        assert "R$ 1.500,00" in txt
        assert "R$ 800,00" in txt
        assert "R$ 2.500,00" in txt

        summary_all = generate_finance_summary(conn, context_id="ALL", days=30, reference_date=ref)
        _assert_no_floats(summary_all)
        assert summary_all["accounts"]["total_balance_cents"] == 1_100_000
        assert "PF" in summary_all["by_context"]
        assert "PJ" in summary_all["by_context"]
        assert "Separação por Contexto" in summary_all["whatsapp_summary_text"]
        assert "R$ 11.000,00" in summary_all["whatsapp_summary_text"]
    finally:
        conn.close()


@pytest.mark.e2e
@pytest.mark.integration
def test_nfr002_forecast_90d_10000_records_under_2s(tmp_path: Path) -> None:
    """NFR-002: 90-day Forecast over 10,000 records (5,000 transactions + 5,000 bills)
    must complete well under 2.0 seconds with exact integer math.
    """
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        acc = create_account(
            conn, context_id="PF", name="Conta Benchmark", initial_balance_cents=1_000_000
        )
        acc_id = str(acc["id"])
        now = now_utc_iso()

        # Bulk-insert 5,000 transactions (+100 cents each = +500_000) and 5,000 bills
        # (2,500 PAYABLE of 200 cents = 500_000; 2,500 RECEIVABLE of 300 cents = 750_000)
        tx_rows = [
            (
                f"tx_bench_{i:05d}",
                "PF",
                acc_id,
                None,
                None,
                None,
                None,
                f"Tx {i}",
                "BENCH",
                100,
                (ref - timedelta(days=(i % 30))).isoformat(),
                None,
                now,
            )
            for i in range(5_000)
        ]
        bill_rows = [
            (
                f"bill_bench_{i:05d}",
                "PF",
                "PAYABLE" if i % 2 == 0 else "RECEIVABLE",
                f"Bill {i}",
                "BENCH",
                200 if i % 2 == 0 else 300,
                0,
                (ref + timedelta(days=(i % 90))).isoformat(),
                None,
                "PENDENTE",
                None,
                None,
                None,
                now,
                now,
            )
            for i in range(5_000)
        ]

        with transaction(conn, immediate=True):
            conn.executemany(
                """
                INSERT INTO transactions
                    (id, context_id, account_id, bill_id, invoice_id, transfer_group_id,
                     transfer_nature, description, category, amount_cents, occurred_on,
                     deleted_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tx_rows,
            )
            conn.executemany(
                """
                INSERT INTO bills
                    (id, context_id, direction, description, category, amount_cents, paid_cents,
                     due_date, scheduled_payment_date, status, barcode, recurrence_rule,
                     deleted_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                bill_rows,
            )

        t0 = time.perf_counter()
        fc = compute_forecast(conn, context_id="PF", days=90, reference_date=ref)
        elapsed = time.perf_counter() - t0
        print(f"\n[NFR-002 Benchmark] Forecast 90d com 10.000 registros: {elapsed:.6f}s")

        assert elapsed < 2.0, (
            f"Forecast 90d com 10.000 registros levou {elapsed:.4f}s (limite 2.0s)"
        )
        _assert_no_floats(fc)
        assert len(fc["daily_series"]) == 91
        # start = 1_000_000 + 5000*100 = 1_500_000
        assert fc["start_balance_cents"] == 1_500_000
        # inflows = 2500 * 300 = 750_000; outflows = 2500 * 200 = 500_000
        assert fc["total_inflows_cents"] == 750_000
        assert fc["total_bills_out_cents"] == 500_000
        # end = 1_500_000 + 750_000 - 500_000 = 1_750_000
        assert fc["end_balance_cents"] == 1_750_000
    finally:
        conn.close()


@pytest.mark.integration
def test_overdue_card_invoice_and_overdue_loan_hit_day0(tmp_path: Path) -> None:
    """Overdue unpaid card invoice and overdue pending loan installment impact Day 0."""
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=300_000)

        # Card purchase whose invoice due_date is 2026-11-20 (< ref 2026-12-04) -> hits Day 0
        card = create_card(
            conn,
            context_id="PF",
            name="Card Atrasado",
            limit_total_cents=500_000,
            closing_day=10,
            due_day=20,
        )
        create_purchase(
            conn,
            card_id=card["id"],
            description="Compra Novembro",
            total_cents=70_000,
            installments_count=1,
            purchase_date="2026-11-05",
        )

        # Loan whose 1st installment due_date is 2026-11-15 (< ref 2026-12-04) -> hits Day 0
        create_loan(
            conn,
            context_id="PF",
            name="Empréstimo Atrasado",
            principal_cents=120_000,
            rate_monthly_decimal="0.00",
            term_months=12,
            system="SAC",
            fixed_fees_cents=0,
            due_day=15,
            start_date="2026-11-15",
        )

        fc = compute_forecast(conn, context_id="PF", days=30, reference_date=ref)
        day0 = fc["daily_series"][0]
        assert day0["date"] == "2026-12-04"
        assert day0["invoices_out_cents"] == 70_000
        assert day0["loans_out_cents"] == 10_000
        assert day0["outflows_cents"] == 80_000
        assert day0["end_balance_cents"] == 220_000
    finally:
        conn.close()
