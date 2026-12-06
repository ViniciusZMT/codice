"""Integration tests for T-008: Bills (Payable/Receivable), Boletos, Recurrence, Rescheduling & Partial Settlement.

Covers FR-007, FR-008, BR-007, BR-008, TC-019, AC-007, AC-008.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.core.undo import undo_audit_entry
from pfo.finance.accounts import compute_account_balance_cents, create_account
from pfo.finance.bills import (
    compute_next_due_date,
    create_bill,
    delete_bill,
    delete_bill_payment,
    effective_bill_status,
    get_bill,
    list_bills,
    pay_bill,
    reschedule_bill,
    update_bill,
)
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations


def _setup_db(tmp_path: Path, contexts: list[str] | None = None) -> sqlite3.Connection:
    conn = connect(tmp_path / "pfo.db")
    apply_migrations(conn)
    init_system(conn, contexts=contexts or ["PF", "PJ"], timezone="America/Sao_Paulo")
    return conn


@pytest.mark.integration
def test_tc019_partial_payment_and_payment_reversal(tmp_path: Path) -> None:
    """TC-019 (FR-008, BR-008, AC-008): 100000 bill, pay 40000 -> PARCIAL, unpay with token -> PENDENTE."""
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        acc = create_account(
            conn, context_id="PF", name="Conta PF Principal", initial_balance_cents=200_000
        )
        bill = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Aluguel Dezembro",
            category="MORADIA",
            amount_cents=100_000,
            due_date="2026-12-10",
            barcode="34191.79001 01043.510047 91020.150008 5 99990000100000",
            reference_date=ref,
        )
        assert bill["status"] == "PENDENTE"
        assert bill["effective_status"] == "PENDENTE"
        assert bill["remaining_cents"] == 100_000
        assert bill["amount_brl"] == "R$ 1.000,00"
        assert bill["remaining_brl"] == "R$ 1.000,00"

        # Partial payment of 40000 cents
        pay_res = pay_bill(
            conn,
            bill_id=bill["id"],
            account_id=acc["id"],
            amount_cents=40_000,
            paid_on="2026-12-04",
            reference_date=ref,
        )
        assert pay_res["bill"]["status"] == "PARCIAL"
        assert pay_res["bill"]["effective_status"] == "PARCIAL"
        assert pay_res["bill"]["paid_cents"] == 40_000
        assert pay_res["bill"]["remaining_cents"] == 60_000
        assert pay_res["bill"]["remaining_brl"] == "R$ 600,00"
        assert pay_res["account_new_balance_cents"] == 160_000
        assert compute_account_balance_cents(conn, acc["id"]) == 160_000

        # Deleting payment without confirm_token must fail with CONFIRMATION_REQUIRED
        with pytest.raises(PfoError) as exc_cnf:
            delete_bill_payment(
                conn,
                transaction_id=pay_res["transaction_id"],
                confirm_token=None,
                reference_date=ref,
            )
        assert exc_cnf.value.code == "CONFIRMATION_REQUIRED"
        assert exc_cnf.value.details["operation"] == "finance.bill.unpay"
        tok = str(exc_cnf.value.details["confirm_token"])

        # Deleting payment with valid confirm_token restores account & bill
        rev = delete_bill_payment(
            conn,
            transaction_id=pay_res["transaction_id"],
            confirm_token=tok,
            reference_date=ref,
        )
        assert rev["reversed"] is True
        assert rev["account_new_balance_cents"] == 200_000
        assert compute_account_balance_cents(conn, acc["id"]) == 200_000
        assert rev["bill"]["paid_cents"] == 0
        assert rev["bill"]["remaining_cents"] == 100_000
        assert rev["bill"]["status"] == "PENDENTE"
        assert rev["bill"]["effective_status"] == "PENDENTE"

        # Undo of the reversal restores transaction and bill back to PARCIAL
        undo_audit_entry(conn, rev["audit_id"])
        restored_bill = get_bill(conn, bill["id"], reference_date=ref)
        assert restored_bill["paid_cents"] == 40_000
        assert restored_bill["status"] == "PARCIAL"
        assert compute_account_balance_cents(conn, acc["id"]) == 160_000

        # Reversing payment when bill is already overdue sets persisted status to VENCIDO
        overdue_ref = date(2026, 12, 15)
        with pytest.raises(PfoError) as exc_cnf2:
            delete_bill_payment(
                conn,
                transaction_id=pay_res["transaction_id"],
                confirm_token=None,
                reference_date=overdue_ref,
            )
        tok2 = str(exc_cnf2.value.details["confirm_token"])
        rev2 = delete_bill_payment(
            conn,
            transaction_id=pay_res["transaction_id"],
            confirm_token=tok2,
            reference_date=overdue_ref,
        )
        assert rev2["bill"]["paid_cents"] == 0
        assert rev2["bill"]["status"] == "VENCIDO"
        assert rev2["bill"]["effective_status"] == "VENCIDO"
    finally:
        conn.close()


@pytest.mark.integration
def test_overdue_unscheduled_vs_rescheduled_and_list_filter(tmp_path: Path) -> None:
    """FR-007, BR-007, AC-007: Distinguish VENCIDO vs VENCIDO_PROGRAMADO preserving original due_date."""
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 10)
        b_overdue = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Internet Fibra",
            amount_cents=12_990,
            due_date="2026-12-05",
            reference_date=ref,
        )
        b_resched = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Energia Elétrica",
            amount_cents=25_000,
            due_date="2026-12-05",
            reference_date=ref,
        )
        b_future = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Condomínio",
            amount_cents=80_000,
            due_date="2026-12-20",
            reference_date=ref,
        )

        # Before rescheduling both past-due bills are VENCIDO
        assert b_overdue["effective_status"] == "VENCIDO"
        assert b_resched["effective_status"] == "VENCIDO"
        assert b_future["effective_status"] == "PENDENTE"

        # Reschedule b_resched to 2026-12-15 (>= ref) -> VENCIDO_PROGRAMADO, due_date unchanged
        rescheduled = reschedule_bill(
            conn,
            bill_id=b_resched["id"],
            scheduled_payment_date="2026-12-15",
            reference_date=ref,
        )
        assert rescheduled["due_date"] == "2026-12-05"
        assert rescheduled["scheduled_payment_date"] == "2026-12-15"
        assert rescheduled["effective_status"] == "VENCIDO_PROGRAMADO"

        # If reference_date moves past scheduled_payment_date (2026-12-16), becomes VENCIDO again
        after_sched = get_bill(conn, b_resched["id"], reference_date=date(2026, 12, 16))
        assert after_sched["effective_status"] == "VENCIDO"

        # list_bills filters accurately by effective_status
        only_overdue = list_bills(conn, context_id="PF", status="VENCIDO", reference_date=ref)
        assert [b["id"] for b in only_overdue["bills"]] == [b_overdue["id"]]

        only_prog = list_bills(
            conn, context_id="PF", status="VENCIDO_PROGRAMADO", reference_date=ref
        )
        assert [b["id"] for b in only_prog["bills"]] == [b_resched["id"]]

        # Direct effective_bill_status check for PAGO/CANCELADO
        assert (
            effective_bill_status(
                {"status": "PAGO", "due_date": "2026-01-01", "scheduled_payment_date": None},
                ref,
            )
            == "PAGO"
        )
        assert (
            effective_bill_status(
                {"status": "CANCELADO", "due_date": "2026-01-01", "scheduled_payment_date": None},
                ref,
            )
            == "CANCELADO"
        )
    finally:
        conn.close()


@pytest.mark.integration
def test_recurrence_and_receivable_settlement(tmp_path: Path) -> None:
    """FR-007: WEEKLY/MONTHLY/YEARLY recurrence, auto-next bill on full settlement, and RECEIVABLE credit."""
    assert compute_next_due_date("2026-12-04", "WEEKLY") == date(2026, 12, 11)
    assert compute_next_due_date("2026-01-31", "MONTHLY") == date(2026, 2, 28)
    assert compute_next_due_date("2024-02-29", "YEARLY") == date(2025, 2, 28)

    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        pj_acc = create_account(
            conn, context_id="PJ", name="Conta PJ", initial_balance_cents=500_000
        )
        rec_bill = create_bill(
            conn,
            context_id="PJ",
            direction="RECEIVABLE",
            description="Honorários Cliente Alpha",
            category="RECEITA",
            amount_cents=300_000,
            due_date="2026-12-05",
            recurrence_rule="MONTHLY",
            reference_date=ref,
        )
        assert rec_bill["recurrence_rule"] == "MONTHLY"

        # Partial receipt does NOT generate next occurrence yet
        p1 = pay_bill(
            conn,
            bill_id=rec_bill["id"],
            account_id=pj_acc["id"],
            amount_cents=100_000,
            paid_on="2026-12-05",
            reference_date=ref,
        )
        assert p1["bill"]["status"] == "PARCIAL"
        assert p1["account_new_balance_cents"] == 600_000
        assert p1["next_recurring_bill"] is None

        # Full settlement of remaining balance (amount_cents=None) credits account & spawns next month
        p2 = pay_bill(
            conn,
            bill_id=rec_bill["id"],
            account_id=pj_acc["id"],
            amount_cents=None,
            paid_on="2026-12-06",
            reference_date=ref,
        )
        assert p2["paid_amount_cents"] == 200_000
        assert p2["bill"]["status"] == "PAGO"
        assert p2["bill"]["remaining_cents"] == 0
        assert p2["account_new_balance_cents"] == 800_000
        assert p2["next_recurring_bill"] is not None
        assert p2["next_recurring_bill"]["due_date"] == "2027-01-05"
        assert p2["next_recurring_bill"]["status"] == "PENDENTE"
        assert p2["next_recurring_bill"]["amount_cents"] == 300_000
        assert p2["next_recurring_bill"]["recurrence_rule"] == "MONTHLY"

        # Listing PJ bills shows both the paid bill and the new pending recurrence
        listed = list_bills(conn, context_id="PJ", reference_date=ref)
        assert listed["count"] == 2

        # Rescheduling an already PAGO bill is rejected
        with pytest.raises(PfoError) as exc_resched:
            reschedule_bill(
                conn,
                bill_id=rec_bill["id"],
                scheduled_payment_date="2026-12-20",
                reference_date=ref,
            )
        assert exc_resched.value.code == "VALIDATION_ERROR"
    finally:
        conn.close()


@pytest.mark.integration
def test_reject_overpayment_cross_context_and_idempotency(tmp_path: Path) -> None:
    """Reject overpayment, cross-context PF/PJ account mismatch, float amounts, and honor idempotency."""
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        pf_acc = create_account(
            conn, context_id="PF", name="Conta PF", initial_balance_cents=100_000
        )
        pj_acc = create_account(
            conn, context_id="PJ", name="Conta PJ", initial_balance_cents=500_000
        )

        pf_bill = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Seguro Auto",
            amount_cents=50_000,
            due_date="2026-12-10",
            reference_date=ref,
        )

        # Reject paying PF bill using PJ account
        with pytest.raises(PfoError) as exc_ctx:
            pay_bill(
                conn,
                bill_id=pf_bill["id"],
                account_id=pj_acc["id"],
                amount_cents=50_000,
                reference_date=ref,
            )
        assert exc_ctx.value.code == "VALIDATION_ERROR"
        assert compute_account_balance_cents(conn, pj_acc["id"]) == 500_000

        # Reject payment above remaining_cents
        with pytest.raises(PfoError) as exc_over:
            pay_bill(
                conn,
                bill_id=pf_bill["id"],
                account_id=pf_acc["id"],
                amount_cents=50_001,
                reference_date=ref,
            )
        assert exc_over.value.code == "VALIDATION_ERROR"

        # Reject float monetary value
        with pytest.raises(PfoError) as exc_float:
            pay_bill(
                conn,
                bill_id=pf_bill["id"],
                account_id=pf_acc["id"],
                amount_cents=100.50,  # type: ignore[arg-type]
                reference_date=ref,
            )
        assert exc_float.value.code == "VALIDATION_ERROR"

        # Idempotent pay_bill: second call with same key returns cached result without double debit
        first = pay_bill(
            conn,
            bill_id=pf_bill["id"],
            account_id=pf_acc["id"],
            amount_cents=20_000,
            idempotency_key="pay_seguro_01",
            reference_date=ref,
        )
        second = pay_bill(
            conn,
            bill_id=pf_bill["id"],
            account_id=pf_acc["id"],
            amount_cents=20_000,
            idempotency_key="pay_seguro_01",
            reference_date=ref,
        )
        assert second["transaction_id"] == first["transaction_id"]
        assert compute_account_balance_cents(conn, pf_acc["id"]) == 80_000

        # Reject overpayment above remaining (30000)
        with pytest.raises(PfoError) as exc_over2:
            pay_bill(
                conn,
                bill_id=pf_bill["id"],
                account_id=pf_acc["id"],
                amount_cents=35_000,
                reference_date=ref,
            )
        assert exc_over2.value.code == "VALIDATION_ERROR"

        # Pay remaining 30000 -> PAGO; further payment rejected
        pay_bill(conn, bill_id=pf_bill["id"], account_id=pf_acc["id"], reference_date=ref)
        with pytest.raises(PfoError) as exc_paid:
            pay_bill(
                conn,
                bill_id=pf_bill["id"],
                account_id=pf_acc["id"],
                amount_cents=100,
                reference_date=ref,
            )
        assert exc_paid.value.code == "VALIDATION_ERROR"
    finally:
        conn.close()


@pytest.mark.integration
def test_delete_bill_with_payments_requires_confirm_and_reversible_undo(tmp_path: Path) -> None:
    """BR-008: delete_bill with payments requires confirm_token, cascades tx soft-delete, and supports undo."""
    conn = _setup_db(tmp_path)
    try:
        ref = date(2026, 12, 4)
        acc = create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=300_000)

        # Unpaid bill deletes directly without confirm_token
        unpaid = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Boleto Teste Sem Pagamento",
            amount_cents=15_000,
            due_date="2026-12-20",
            reference_date=ref,
        )
        del_unpaid = delete_bill(conn, bill_id=unpaid["id"])
        assert del_unpaid["deleted"] is True
        assert del_unpaid["cascaded_transaction_ids"] == []
        with pytest.raises(PfoError) as exc_nf:
            get_bill(conn, unpaid["id"], reference_date=ref)
        assert exc_nf.value.code == "NOT_FOUND"

        # Bill with two partial payments requires confirm_token
        paid_bill = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Reforma Escritório",
            amount_cents=100_000,
            due_date="2026-12-15",
            reference_date=ref,
        )
        p1 = pay_bill(
            conn,
            bill_id=paid_bill["id"],
            account_id=acc["id"],
            amount_cents=30_000,
            reference_date=ref,
        )
        p2 = pay_bill(
            conn,
            bill_id=paid_bill["id"],
            account_id=acc["id"],
            amount_cents=25_000,
            reference_date=ref,
        )
        assert compute_account_balance_cents(conn, acc["id"]) == 245_000

        with pytest.raises(PfoError) as exc_cnf:
            delete_bill(conn, bill_id=paid_bill["id"], confirm_token=None)
        assert exc_cnf.value.code == "CONFIRMATION_REQUIRED"
        assert exc_cnf.value.details["operation"] == "finance.bill.delete"
        assert exc_cnf.value.details["impact"]["linked_transactions"] == 2
        tok = str(exc_cnf.value.details["confirm_token"])

        del_res = delete_bill(conn, bill_id=paid_bill["id"], confirm_token=tok)
        assert del_res["deleted"] is True
        assert set(del_res["cascaded_transaction_ids"]) == {
            p1["transaction_id"],
            p2["transaction_id"],
        }
        assert del_res["updated_account_balances_cents"][acc["id"]] == 300_000
        assert compute_account_balance_cents(conn, acc["id"]) == 300_000

        with pytest.raises(PfoError) as exc_gone:
            get_bill(conn, paid_bill["id"], reference_date=ref)
        assert exc_gone.value.code == "NOT_FOUND"

        # Undo restores both the bill AND both cascaded transactions atomically
        undo_res = undo_audit_entry(conn, del_res["audit_id"])
        assert len(undo_res["restored_entities"]) == 3
        restored = get_bill(conn, paid_bill["id"], reference_date=ref)
        assert restored["paid_cents"] == 55_000
        assert restored["status"] == "PARCIAL"
        assert compute_account_balance_cents(conn, acc["id"]) == 245_000
    finally:
        conn.close()


@pytest.mark.integration
def test_update_bill_validations_and_inactive_context(tmp_path: Path) -> None:
    """Validate update_bill constraints and inactive context enforcement."""
    conn = _setup_db(tmp_path, contexts=["PF"])
    try:
        ref = date(2026, 12, 4)
        # Blocked on inactive PJ context
        with pytest.raises(PfoError) as exc_inactive:
            create_bill(
                conn,
                context_id="PJ",
                direction="PAYABLE",
                description="DAS Simples",
                amount_cents=50_000,
                due_date="2026-12-20",
                reference_date=ref,
            )
        assert exc_inactive.value.code == "CONTEXT_INACTIVE"

        acc = create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=100_000)
        bill = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Plano de Saúde",
            amount_cents=80_000,
            due_date="2026-12-15",
            reference_date=ref,
        )
        pay_bill(
            conn,
            bill_id=bill["id"],
            account_id=acc["id"],
            amount_cents=30_000,
            reference_date=ref,
        )

        # Cannot reduce amount_cents below paid_cents
        with pytest.raises(PfoError) as exc_low:
            update_bill(conn, bill_id=bill["id"], amount_cents=20_000, reference_date=ref)
        assert exc_low.value.code == "VALIDATION_ERROR"

        # Cannot mark CANCELADO with active payments
        with pytest.raises(PfoError) as exc_cancel:
            update_bill(conn, bill_id=bill["id"], status="CANCELADO", reference_date=ref)
        assert exc_cancel.value.code == "VALIDATION_ERROR"

        # Valid update of description, barcode, category, and amount_cents
        updated = update_bill(
            conn,
            bill_id=bill["id"],
            description="Plano de Saúde Familiar",
            category="SAUDE",
            amount_cents=90_000,
            barcode="23793.38128 60000.000003 00000.000400 1 84340000090000",
            recurrence_rule="MONTHLY",
            reference_date=ref,
        )
        assert updated["description"] == "Plano de Saúde Familiar"
        assert updated["category"] == "SAUDE"
        assert updated["amount_cents"] == 90_000
        assert updated["remaining_cents"] == 60_000
        assert updated["status"] == "PARCIAL"
        assert updated["recurrence_rule"] == "MONTHLY"
    finally:
        conn.close()
