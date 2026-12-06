"""Unit & integration tests for T-012: SAC/PRICE 360/420m accuracy and non-destructive amortization (TC-007, NFR-008)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations
from pfo.wealth.loans import (
    apply_amortization,
    create_loan,
    generate_schedule,
    get_loan,
    simulate_amortization,
)


@pytest.mark.unit
def test_tc007_sac_and_price_360_420_months_zero_cent_divergence(tmp_path: Path) -> None:
    """TC-007 (FR-016, FR-017, NFR-008): SAC & Price 360/420m exact to 0 cents + non-destructive simulation."""
    # Verify 5 reference contracts up to 420 months (NFR-008)
    contracts = [
        ("SAC", 30_000_000, Decimal("0.008"), 360, 2500),
        ("PRICE", 30_000_000, Decimal("0.008"), 360, 2500),
        ("SAC", 45_000_000, Decimal("0.0095"), 420, 3000),
        ("PRICE", 45_000_000, Decimal("0.0095"), 420, 3000),
        ("PRICE", 10_000_000, Decimal("0.012"), 60, 0),
    ]
    for system, principal, rate, term, fees in contracts:
        sched = generate_schedule(
            principal_cents=principal,
            rate_monthly=rate,
            term_months=term,
            system=system,
            fixed_fees_cents=fees,
            first_due_date=date(2027, 1, 10),
            due_day=10,
        )
        assert len(sched) == term
        # Exact principal amortization sum: 0 cents divergence!
        assert sum(r.amortization_cents for r in sched) == principal
        assert sched[-1].remaining_balance_cents == 0
        for row in sched:
            assert row.total_cents == row.amortization_cents + row.interest_cents + row.fees_cents

    # Database contract + non-destructive simulation
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        loan = create_loan(
            conn,
            context_id="PF",
            name="Financiamento Imobiliário SAC",
            principal_cents=30_000_000,
            rate_monthly_decimal="0.008",
            term_months=360,
            system="SAC",
            indexer="TR",
            fixed_fees_cents=2500,
            due_day=10,
            start_date="2027-01-10",
        )
        before_pending = loan["pending_installments_count"]
        before_outstanding = loan["outstanding_principal_cents"]

        sim = simulate_amortization(conn, loan_id=loan["id"], extra_payment_cents=3_000_000)
        assert sim["non_destructive"] is True
        assert sim["reduce_term"]["months_saved"] > 0
        assert (
            sim["reduce_term"]["interest_saved_cents"]
            > sim["reduce_installment"]["interest_saved_cents"]
        )
        assert sim["reduce_installment"]["monthly_relief_cents"] > 0
        assert len(sim["tips"]) >= 2

        # Active loan MUST remain untouched after simulation (BR-014)
        after_sim = get_loan(conn, loan["id"])
        assert after_sim["pending_installments_count"] == before_pending
        assert after_sim["outstanding_principal_cents"] == before_outstanding

        # Apply amortization requires confirm_token
        with pytest.raises(PfoError) as exc_cnf:
            apply_amortization(
                conn,
                loan_id=loan["id"],
                extra_payment_cents=3_000_000,
                strategy="REDUCE_TERM",
                confirm_token=None,
            )
        assert exc_cnf.value.code == "CONFIRMATION_REQUIRED"
        tok = exc_cnf.value.details["confirm_token"]

        applied = apply_amortization(
            conn,
            loan_id=loan["id"],
            extra_payment_cents=3_000_000,
            strategy="REDUCE_TERM",
            confirm_token=tok,
        )
        assert applied["applied"] is True
        after_apply = get_loan(conn, loan["id"])
        assert after_apply["outstanding_principal_cents"] == 27_000_000
        assert after_apply["pending_installments_count"] < before_pending
    finally:
        conn.close()


@pytest.mark.unit
def test_loan_estimated_rate_br013(tmp_path: Path) -> None:
    """BR-013: omitting rate with monthly_payment_cents estimates rate and flags TAXA_ESTIMADA."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PJ"], timezone="America/Sao_Paulo")
        loan = create_loan(
            conn,
            context_id="PJ",
            name="Capital de Giro",
            principal_cents=10_000_000,
            term_months=24,
            system="PRICE",
            due_day=15,
            start_date="2027-01-15",
            monthly_payment_cents=470_735,
        )
        assert loan["is_rate_estimated"] is True
        assert loan["rate_label"] == "TAXA_ESTIMADA"
        rate = Decimal(loan["rate_monthly_decimal"])
        assert Decimal("0.009") < rate < Decimal("0.011")
    finally:
        conn.close()
