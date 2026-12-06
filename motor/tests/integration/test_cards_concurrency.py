"""Integration tests for T-009: Credit cards, BEGIN IMMEDIATE limit lock, Brazilian cutoff, invoices, and undo (TC-002..TC-005, TC-015)."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.core.undo import undo_audit_entry
from pfo.finance.accounts import compute_account_balance_cents, create_account
from pfo.finance.cards import (
    create_card,
    create_purchase,
    delete_card,
    delete_purchase,
    get_card_limit_status,
    list_cards,
    list_purchases,
    update_card_limit,
    update_purchase,
)
from pfo.finance.invoices import (
    compute_invoice_dates,
    get_invoice,
    list_invoices,
    pay_invoice,
)
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations


@pytest.mark.integration
def test_tc002_purchase_installments_and_brazilian_cutoff(tmp_path: Path) -> None:
    """TC-002 (BR-002, BR-005): 10000 in 3x -> 3334/3333/3333; purchase ON closing day enters next cycle."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        card = create_card(
            conn,
            context_id="PF",
            name="Nubank PF",
            limit_total_cents=500_000,
            closing_day=10,
            due_day=17,
        )

        # Purchase BEFORE closing day (09 < 10) -> 1st installment in 2026-03
        p_before = create_purchase(
            conn,
            card_id=card["id"],
            description="Monitor Ultrawide",
            total_cents=10_000,
            installments_count=3,
            purchase_date="2026-03-09",
            category="TECNOLOGIA",
        )
        inst_before = p_before["installments"]
        assert [i["amount_cents"] for i in inst_before] == [3334, 3333, 3333]
        assert sum(i["amount_cents"] for i in inst_before) == 10_000
        assert [i["reference_month"] for i in inst_before] == ["2026-03", "2026-04", "2026-05"]
        assert inst_before[0]["closing_date"] == "2026-03-10"
        assert inst_before[0]["due_date"] == "2026-03-17"

        # Purchase ON closing day (10 >= 10) -> 1st installment enters NEXT cycle (2026-04) per BR-005
        p_on_cutoff = create_purchase(
            conn,
            card_id=card["id"],
            description="Teclado Mecânico",
            total_cents=10_000,
            installments_count=3,
            purchase_date="2026-03-10",
        )
        inst_cutoff = p_on_cutoff["installments"]
        assert [i["amount_cents"] for i in inst_cutoff] == [3334, 3333, 3333]
        assert [i["reference_month"] for i in inst_cutoff] == ["2026-04", "2026-05", "2026-06"]

        # Verify due_day <= closing_day rolls due_date to next month and clamps short months (Feb)
        closing_iso, due_iso = compute_invoice_dates("2026-02", closing_day=31, due_day=5)
        assert closing_iso == "2026-02-28"
        assert due_iso == "2026-03-05"

        closing_jan, due_jan = compute_invoice_dates("2026-01", closing_day=31, due_day=31)
        assert closing_jan == "2026-01-31"
        assert due_jan == "2026-02-28"

        status = get_card_limit_status(conn, card["id"])
        assert status["committed_cents"] == 20_000
        assert status["limit_available_cents"] == 480_000
    finally:
        conn.close()


@pytest.mark.integration
def test_tc003_limit_block_shortfall(tmp_path: Path) -> None:
    """TC-003 (BR-003): limit 60000, purchase 65000 in 10x -> LIMITE_INSUFICIENTE with shortfall 5000 and 0 rows saved."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        card = create_card(
            conn,
            context_id="PF",
            name="Cartão Limitado",
            limit_total_cents=60_000,
            closing_day=5,
            due_day=12,
        )

        with pytest.raises(PfoError) as exc_info:
            create_purchase(
                conn,
                card_id=card["id"],
                description="Notebook",
                total_cents=65_000,
                installments_count=10,
                purchase_date="2026-04-02",
            )
        err = exc_info.value
        assert err.code == "LIMITE_INSUFICIENTE"
        assert err.details["limit_available_cents"] == 60_000
        assert err.details["requested_cents"] == 65_000
        assert err.details["shortfall_cents"] == 5_000

        purchases_cnt = int(conn.execute("SELECT COUNT(*) FROM card_purchases").fetchone()[0])
        installments_cnt = int(conn.execute("SELECT COUNT(*) FROM card_installments").fetchone()[0])
        invoices_cnt = int(conn.execute("SELECT COUNT(*) FROM card_invoices").fetchone()[0])
        assert purchases_cnt == 0
        assert installments_cnt == 0
        assert invoices_cnt == 0
    finally:
        conn.close()


@pytest.mark.integration
def test_tc004_limit_reduction_below_committed(tmp_path: Path) -> None:
    """TC-004 (BR-004): committed 200000, reduce limit to 150000 -> available 0; purchase of 100 blocked."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        card = create_card(
            conn,
            context_id="PF",
            name="Cartão Black",
            limit_total_cents=300_000,
            closing_day=15,
            due_day=25,
        )
        create_purchase(
            conn,
            card_id=card["id"],
            description="Viagem",
            total_cents=200_000,
            installments_count=4,
            purchase_date="2026-05-10",
        )

        updated = update_card_limit(conn, card_id=card["id"], limit_total_cents=150_000)
        assert updated["limit_total_cents"] == 150_000
        assert updated["committed_cents"] == 200_000
        assert updated["limit_available_cents"] == 0
        assert updated["over_limit_cents"] == 50_000

        with pytest.raises(PfoError) as exc_info:
            create_purchase(
                conn,
                card_id=card["id"],
                description="Café",
                total_cents=100,
                installments_count=1,
                purchase_date="2026-05-11",
            )
        assert exc_info.value.code == "LIMITE_INSUFICIENTE"
        assert exc_info.value.details["limit_available_cents"] == 0
        assert exc_info.value.details["requested_cents"] == 100
        assert exc_info.value.details["shortfall_cents"] == 100
    finally:
        conn.close()


@pytest.mark.integration
def test_tc005_concurrent_purchases_begin_immediate(tmp_path: Path) -> None:
    """TC-005 (BR-003): limit 100000, 2 concurrent SQLite WAL connections trying 60000 -> exactly 1 succeeds and 1 fails."""
    db_path = tmp_path / "pfo_concurrent.db"
    setup_conn = connect(db_path)
    try:
        journal = str(setup_conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        assert journal == "wal"
        apply_migrations(setup_conn)
        init_system(setup_conn, contexts=["PF"], timezone="America/Sao_Paulo")
        card = create_card(
            setup_conn,
            context_id="PF",
            name="Cartão Concorrente",
            limit_total_cents=100_000,
            closing_day=10,
            due_day=20,
        )
        card_id = str(card["id"])
    finally:
        setup_conn.close()

    barrier = threading.Barrier(2)

    def _worker(worker_idx: int) -> dict[str, Any]:
        worker_conn = connect(db_path)
        try:
            barrier.wait(timeout=10.0)
            purchase = create_purchase(
                worker_conn,
                card_id=card_id,
                description=f"Compra Paralela {worker_idx}",
                total_cents=60_000,
                installments_count=3,
                purchase_date="2026-06-05",
            )
            return {"ok": True, "purchase_id": purchase["id"]}
        except PfoError as exc:
            return {"ok": False, "code": exc.code, "details": exc.details}
        finally:
            worker_conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, 1)
        f2 = pool.submit(_worker, 2)
        results = [f1.result(timeout=20.0), f2.result(timeout=20.0)]

    successes = [r for r in results if r["ok"]]
    failures = [r for r in results if not r["ok"]]

    assert len(successes) == 1
    assert len(failures) == 1
    assert failures[0]["code"] == "LIMITE_INSUFICIENTE"
    assert failures[0]["details"]["limit_available_cents"] == 40_000
    assert failures[0]["details"]["shortfall_cents"] == 20_000

    verify_conn = connect(db_path)
    try:
        status = get_card_limit_status(verify_conn, card_id)
        assert status["committed_cents"] == 60_000
        assert status["limit_available_cents"] == 40_000
        active_purchases = int(
            verify_conn.execute(
                "SELECT COUNT(*) FROM card_purchases WHERE card_id = ? AND deleted_at IS NULL",
                (card_id,),
            ).fetchone()[0]
        )
        assert active_purchases == 1
    finally:
        verify_conn.close()


@pytest.mark.integration
def test_tc015_delete_installment_purchase_and_undo(tmp_path: Path) -> None:
    """TC-015 (FR-002, FR-010): confirmed delete of installment purchase frees limit; undo restores purchase, installments, and limit."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        card = create_card(
            conn,
            context_id="PF",
            name="Cartão Undo",
            limit_total_cents=100_000,
            closing_day=10,
            due_day=20,
        )
        purchase = create_purchase(
            conn,
            card_id=card["id"],
            description="Cadeira Ergonômica",
            total_cents=90_000,
            installments_count=3,
            purchase_date="2026-07-05",
        )
        assert get_card_limit_status(conn, card["id"])["committed_cents"] == 90_000
        assert get_card_limit_status(conn, card["id"])["limit_available_cents"] == 10_000

        # Step 1: Delete requires persisted confirmation token
        with pytest.raises(PfoError) as exc_cnf:
            delete_purchase(conn, purchase_id=purchase["id"], confirm_token=None)
        assert exc_cnf.value.code == "CONFIRMATION_REQUIRED"
        assert exc_cnf.value.details["operation"] == "finance.card.purchase.delete"
        token = str(exc_cnf.value.details["confirm_token"])

        # Step 2: Confirmed delete cascades to installments and releases limit
        deleted = delete_purchase(conn, purchase_id=purchase["id"], confirm_token=token)
        assert deleted["deleted"] is True
        assert deleted["deleted_installments_count"] == 3
        assert deleted["committed_cents"] == 0
        assert deleted["limit_available_cents"] == 100_000

        active_inst_after_del = int(
            conn.execute(
                "SELECT COUNT(*) FROM card_installments WHERE purchase_id = ? AND deleted_at IS NULL",
                (purchase["id"],),
            ).fetchone()[0]
        )
        assert active_inst_after_del == 0
        assert list_purchases(conn, card_id=card["id"])["purchases"] == []

        # Step 3: Undo restores purchase + all 3 installments + exact committed limit
        reverted = undo_audit_entry(conn, str(deleted["audit_id"]))
        assert len(reverted["restored_entities"]) == 4  # 1 purchase + 3 installments

        restored_status = get_card_limit_status(conn, card["id"])
        assert restored_status["committed_cents"] == 90_000
        assert restored_status["limit_available_cents"] == 10_000

        restored_purchases = list_purchases(conn, card_id=card["id"])["purchases"]
        assert len(restored_purchases) == 1
        assert [i["amount_cents"] for i in restored_purchases[0]["installments"]] == [
            30_000,
            30_000,
            30_000,
        ]
    finally:
        conn.close()


@pytest.mark.integration
def test_pay_invoice_partial_and_full_releases_limit_and_debits_account(tmp_path: Path) -> None:
    """FR-011: partial and full invoice payment debits account, marks PAGA, releases limit, supports idempotency and undo."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"], timezone="America/Sao_Paulo")

        acc_pf = create_account(
            conn, context_id="PF", name="Conta PF", initial_balance_cents=500_000
        )
        acc_pj = create_account(
            conn, context_id="PJ", name="Conta PJ", initial_balance_cents=500_000
        )
        card = create_card(
            conn,
            context_id="PF",
            name="Cartão PF",
            limit_total_cents=100_000,
            closing_day=10,
            due_day=20,
        )
        create_purchase(
            conn,
            card_id=card["id"],
            description="Curso Técnico",
            total_cents=60_000,
            installments_count=2,
            purchase_date="2026-08-05",
        )

        # Check invoice effective statuses across dates (ABERTA -> FECHADA -> VENCIDA)
        inv_open = list_invoices(conn, card_id=card["id"], reference_date="2026-08-08")
        assert len(inv_open["invoices"]) == 2
        first_inv_id = str(inv_open["invoices"][0]["id"])
        assert inv_open["invoices"][0]["reference_month"] == "2026-08"
        assert inv_open["invoices"][0]["total_cents"] == 30_000
        assert inv_open["invoices"][0]["remaining_cents"] == 30_000
        assert inv_open["invoices"][0]["status"] == "ABERTA"

        inv_closed = get_invoice(conn, first_inv_id, reference_date="2026-08-15")
        assert inv_closed["status"] == "FECHADA"

        inv_overdue = get_invoice(conn, first_inv_id, reference_date="2026-08-21")
        assert inv_overdue["status"] == "VENCIDA"

        # Cross-context payment (PJ account paying PF card) must be blocked (BR-011)
        with pytest.raises(PfoError) as exc_cross:
            pay_invoice(
                conn,
                invoice_id=first_inv_id,
                account_id=acc_pj["id"],
                amount_cents=10_000,
                paid_on="2026-08-18",
            )
        assert exc_cross.value.code == "VALIDATION_ERROR"

        # Partial payment of 10_000 releases 10_000 of limit immediately and debits account
        p1 = pay_invoice(
            conn,
            invoice_id=first_inv_id,
            account_id=acc_pf["id"],
            amount_cents=10_000,
            paid_on="2026-08-18",
        )
        assert p1["amount_paid_cents"] == 10_000
        assert p1["invoice_paid_cents"] == 10_000
        assert p1["invoice_remaining_cents"] == 20_000
        assert p1["invoice_status"] == "FECHADA"
        assert p1["account_new_balance_cents"] == 490_000
        assert p1["card_committed_cents"] == 50_000
        assert p1["card_limit_available_cents"] == 50_000

        # Overpayment above remaining balance is rejected
        with pytest.raises(PfoError) as exc_over:
            pay_invoice(
                conn,
                invoice_id=first_inv_id,
                account_id=acc_pf["id"],
                amount_cents=25_000,
                paid_on="2026-08-19",
            )
        assert exc_over.value.code == "VALIDATION_ERROR"

        # Full payment of remaining balance (amount_cents=None) with idempotency_key
        p2 = pay_invoice(
            conn,
            invoice_id=first_inv_id,
            account_id=acc_pf["id"],
            amount_cents=None,
            paid_on="2026-08-19",
            idempotency_key="pay_inv_2026_08_final",
        )
        assert p2["amount_paid_cents"] == 20_000
        assert p2["invoice_paid_cents"] == 30_000
        assert p2["invoice_remaining_cents"] == 0
        assert p2["invoice_status"] == "PAGA"
        assert p2["account_new_balance_cents"] == 470_000
        assert p2["card_committed_cents"] == 30_000
        assert p2["card_limit_available_cents"] == 70_000

        # Idempotent retry returns exact cached payload without double debit
        p2_retry = pay_invoice(
            conn,
            invoice_id=first_inv_id,
            account_id=acc_pf["id"],
            amount_cents=None,
            paid_on="2026-08-19",
            idempotency_key="pay_inv_2026_08_final",
        )
        assert p2_retry["transaction_id"] == p2["transaction_id"]
        assert compute_account_balance_cents(conn, acc_pf["id"]) == 470_000

        # Verify ledger transaction carries invoice_id and negative amount_cents
        tx_row = conn.execute(
            "SELECT invoice_id, amount_cents FROM transactions WHERE id = ?",
            (p2["transaction_id"],),
        ).fetchone()
        assert tx_row is not None
        assert str(tx_row["invoice_id"]) == first_inv_id
        assert int(tx_row["amount_cents"]) == -20_000

        # Undo of p2 restores account balance to 490_000 and committed limit to 50_000
        undo_audit_entry(conn, str(p2["audit_id"]))
        assert compute_account_balance_cents(conn, acc_pf["id"]) == 490_000
        assert get_card_limit_status(conn, card["id"])["committed_cents"] == 50_000
        assert get_invoice(conn, first_inv_id, reference_date="2026-08-19")["paid_cents"] == 10_000
    finally:
        conn.close()


@pytest.mark.integration
def test_update_purchase_idempotency_card_delete_and_guards(tmp_path: Path) -> None:
    """Verify update_purchase reallocation + limit check, purchase idempotency, delete_card confirmation, and PF/PJ guards."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        # Inactive context PJ must be rejected
        with pytest.raises(PfoError) as exc_ctx:
            create_card(
                conn,
                context_id="PJ",
                name="Cartão PJ Inativo",
                limit_total_cents=100_000,
                closing_day=10,
                due_day=20,
            )
        assert exc_ctx.value.code == "CONTEXT_INACTIVE"

        # Float monetary value must be rejected
        with pytest.raises(PfoError) as exc_float:
            create_card(
                conn,
                context_id="PF",
                name="Cartão Float",
                limit_total_cents=100.5,  # type: ignore[arg-type]
                closing_day=10,
                due_day=20,
            )
        assert exc_float.value.code == "VALIDATION_ERROR"

        card = create_card(
            conn,
            context_id="PF",
            name="Cartão Principal",
            limit_total_cents=100_000,
            closing_day=10,
            due_day=20,
        )
        assert len(list_cards(conn, context_id="PF")["cards"]) == 1

        # Idempotent create_purchase
        p1 = create_purchase(
            conn,
            card_id=card["id"],
            description="Livros",
            total_cents=40_000,
            installments_count=2,
            purchase_date="2026-09-05",
            idempotency_key="pur_idemp_1",
        )
        p1_again = create_purchase(
            conn,
            card_id=card["id"],
            description="Livros",
            total_cents=40_000,
            installments_count=2,
            purchase_date="2026-09-05",
            idempotency_key="pur_idemp_1",
        )
        assert p1_again["id"] == p1["id"]
        assert get_card_limit_status(conn, card["id"])["committed_cents"] == 40_000

        # update_purchase exceeding limit is rejected
        with pytest.raises(PfoError) as exc_upd_lim:
            update_purchase(conn, purchase_id=p1["id"], total_cents=120_000)
        assert exc_upd_lim.value.code == "LIMITE_INSUFICIENTE"
        assert exc_upd_lim.value.details["shortfall_cents"] == 20_000

        # update_purchase reallocating installments + shifting cutoff date
        updated = update_purchase(
            conn,
            purchase_id=p1["id"],
            total_cents=50_000,
            installments_count=3,
            purchase_date="2026-09-10",  # ON closing day -> starts in 2026-10
        )
        assert [i["amount_cents"] for i in updated["installments"]] == [16_668, 16_666, 16_666]
        assert [i["reference_month"] for i in updated["installments"]] == [
            "2026-10",
            "2026-11",
            "2026-12",
        ]
        assert get_card_limit_status(conn, card["id"])["committed_cents"] == 50_000

        # delete_card with active purchases requires confirmation token
        with pytest.raises(PfoError) as exc_card_del:
            delete_card(conn, card_id=card["id"], confirm_token=None)
        assert exc_card_del.value.code == "CONFIRMATION_REQUIRED"
        tok = str(exc_card_del.value.details["confirm_token"])

        del_res = delete_card(conn, card_id=card["id"], confirm_token=tok)
        assert del_res["deleted"] is True
        assert del_res["deleted_purchases_count"] == 1
        assert list_cards(conn, context_id="PF")["cards"] == []

        # Undo restores card + purchase + installments
        undo_audit_entry(conn, str(del_res["audit_id"]))
        assert len(list_cards(conn, context_id="PF")["cards"]) == 1
        assert get_card_limit_status(conn, card["id"])["committed_cents"] == 50_000
    finally:
        conn.close()
