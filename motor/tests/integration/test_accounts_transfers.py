"""Integration tests for T-007: Accounts CRUD, PF/PJ isolation, and PF<->PJ transfers (TC-018)."""

from __future__ import annotations

from pathlib import Path

import pytest

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.core.undo import undo_audit_entry
from pfo.finance.accounts import (
    compute_account_balance_cents,
    create_account,
    list_accounts,
)
from pfo.finance.transfers import create_transfer, reverse_transfer
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations


@pytest.mark.integration
def test_tc018_pf_pj_transfer_pro_labore_reversal_and_missing_nature(tmp_path: Path) -> None:
    """TC-018 (FR-006, BR-011): 500000 PJ->PF PRO_LABORE + atomic reversal; rejects missing nature."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"], timezone="America/Sao_Paulo")

        pj_acc = create_account(
            conn, context_id="PJ", name="Conta PJ Banco X", initial_balance_cents=1_000_000
        )
        pf_acc = create_account(
            conn, context_id="PF", name="Conta PF Banco Y", initial_balance_cents=200_000
        )

        # Reject PF<->PJ without transfer_nature
        with pytest.raises(PfoError) as exc_no_nat:
            create_transfer(
                conn,
                from_account_id=pj_acc["id"],
                to_account_id=pf_acc["id"],
                amount_cents=500_000,
                occurred_on="2026-12-03",
                transfer_nature=None,
            )
        assert exc_no_nat.value.code == "VALIDATION_ERROR"

        # Valid PJ -> PF PRO_LABORE transfer
        trf = create_transfer(
            conn,
            from_account_id=pj_acc["id"],
            to_account_id=pf_acc["id"],
            amount_cents=500_000,
            occurred_on="2026-12-03",
            transfer_nature="PRO_LABORE",
            idempotency_key="trf_pro_labore_01",
        )
        assert trf["is_cross_context"] is True
        assert trf["from_new_balance_cents"] == 500_000
        assert trf["to_new_balance_cents"] == 700_000
        assert "não substitui" in str(trf["tax_guidance_note"]).lower()

        # Verify strict PF/PJ isolation in list_accounts
        assert list_accounts(conn, context_id="PJ")["total_balance_cents"] == 500_000
        assert list_accounts(conn, context_id="PF")["total_balance_cents"] == 700_000

        # Atomic reversal requires confirm_token (2-step)
        with pytest.raises(PfoError) as exc_cnf:
            reverse_transfer(conn, transfer_group_id=trf["transfer_group_id"], confirm_token=None)
        assert exc_cnf.value.code == "CONFIRMATION_REQUIRED"
        tok = exc_cnf.value.details["confirm_token"]

        rev = reverse_transfer(conn, transfer_group_id=trf["transfer_group_id"], confirm_token=tok)
        assert rev["reversed"] is True
        assert compute_account_balance_cents(conn, pj_acc["id"]) == 1_000_000
        assert compute_account_balance_cents(conn, pf_acc["id"]) == 200_000

        # Undo the reversal restores both legs atomically!
        undo_audit_entry(conn, rev["audit_id"])
        assert compute_account_balance_cents(conn, pj_acc["id"]) == 500_000
        assert compute_account_balance_cents(conn, pf_acc["id"]) == 700_000
    finally:
        conn.close()


@pytest.mark.integration
def test_tc001_account_creation_blocked_on_inactive_pj(tmp_path: Path) -> None:
    """TC-001 end-to-end on finance accounts: PF active, PJ inactive -> 0 records written."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")
        with pytest.raises(PfoError) as exc:
            create_account(conn, context_id="PJ", name="Conta PJ", initial_balance_cents=0)
        assert exc.value.code == "CONTEXT_INACTIVE"
        cnt = int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])
        assert cnt == 0
    finally:
        conn.close()
