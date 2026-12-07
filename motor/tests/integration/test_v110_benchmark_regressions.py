"""Regression tests for v1.1.0 fixes discovered in the live A/B benchmark."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from pfo.accounting.reports import generate_balance_sheet, generate_dre
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.finance.accounts import create_account, create_transaction
from pfo.finance.cards import (
    create_card,
    create_purchase,
    get_card_limit_status,
    record_card_refund,
)
from pfo.finance.transfers import create_transfer, reverse_transfer
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations


def _init_pf_pj(tmp_path: Path) -> sqlite3.Connection:
    conn = connect(tmp_path / "codice_v110.db")
    apply_migrations(conn)
    init_system(conn, contexts=["PF", "PJ"], timezone="America/Sao_Paulo")
    return conn


def test_dre_pj_includes_pro_labore_and_reembolso_excludes_lucros_and_aporte(
    tmp_path: Path,
) -> None:
    """Outgoing PJ PRO_LABORE and REEMBOLSO are PJ OPEX; DISTRIBUICAO_LUCROS and APORTE stay equity-only."""
    conn = _init_pf_pj(tmp_path)
    try:
        pf_acc = create_account(
            conn,
            context_id="PF",
            name="Conta PF",
            initial_balance_cents=0,
        )["id"]
        pj_acc = create_account(
            conn,
            context_id="PJ",
            name="Conta PJ",
            initial_balance_cents=2_605_080,  # R$ 26.050,80 -> PL final R$ 31.851,30
        )["id"]

        # Revenue R$ 25.160,50
        create_transaction(
            conn,
            context_id="PJ",
            account_id=pj_acc,
            amount_cents=2_516_050,
            category="SERVICOS",
            description="Faturamento PJ",
            occurred_on="2026-12-05",
            economic_event_type="REVENUE",
        )
        # Direct OPEX R$ 12.580,00
        create_transaction(
            conn,
            context_id="PJ",
            account_id=pj_acc,
            amount_cents=-1_258_000,
            category="CUSTOS_FIXOS",
            description="Despesas operacionais PJ",
            occurred_on="2026-12-06",
            economic_event_type="OPEX",
        )
        # PJ -> PF PRO_LABORE R$ 3.500,00 (DRE OPEX)
        pro_labore = create_transfer(
            conn,
            from_account_id=pj_acc,
            to_account_id=pf_acc,
            amount_cents=350_000,
            occurred_on="2026-12-06",
            transfer_nature="PRO_LABORE",
            description="Pró-labore sócio",
        )
        # PJ -> PF REEMBOLSO R$ 280,00 (DRE OPEX)
        create_transfer(
            conn,
            from_account_id=pj_acc,
            to_account_id=pf_acc,
            amount_cents=28_000,
            occurred_on="2026-12-06",
            transfer_nature="REEMBOLSO",
            description="Reembolso despesa PJ",
        )
        # PJ -> PF DISTRIBUICAO_LUCROS R$ 5.000,00 (Equity only, NOT DRE)
        create_transfer(
            conn,
            from_account_id=pj_acc,
            to_account_id=pf_acc,
            amount_cents=500_000,
            occurred_on="2026-12-06",
            transfer_nature="DISTRIBUICAO_LUCROS",
            description="Distribuição de lucros",
        )
        # PF -> PJ APORTE R$ 2.000,00 (Equity only, NOT DRE)
        create_transfer(
            conn,
            from_account_id=pf_acc,
            to_account_id=pj_acc,
            amount_cents=200_000,
            occurred_on="2026-12-06",
            transfer_nature="APORTE",
            description="Aporte de capital",
        )

        dre = generate_dre(conn, context_id="PJ", start_month="2026-12", end_month="2026-12")
        assert dre["revenue_cents"] == 2_516_050
        assert dre["opex_cents"] == 1_636_000  # 12.580 + 3.500 + 280
        assert dre["net_income_cents"] == 880_050  # R$ 8.800,50

        bs = generate_balance_sheet(conn, context_id="PJ", as_of_date="2026-12-31")
        assert bs["equity_cents"] == 3_185_130  # 26.050,80 + 8.800,50 - 5.000 + 2.000
        assert bs["equity_cents"] == bs["total_assets_cents"] - bs["total_liabilities_cents"]

        # Reversing PRO_LABORE cancels its DRE OPEX impact cleanly
        with pytest.raises(PfoError) as exc_cnf:
            reverse_transfer(
                conn,
                transfer_group_id=pro_labore["transfer_group_id"],
                confirm_token=None,
            )
        reverse_transfer(
            conn,
            transfer_group_id=pro_labore["transfer_group_id"],
            confirm_token=exc_cnf.value.details["confirm_token"],
        )
        dre_after_rev = generate_dre(
            conn, context_id="PJ", start_month="2026-12", end_month="2026-12"
        )
        assert dre_after_rev["opex_cents"] == 1_286_000  # 12.580 + 280
        assert dre_after_rev["net_income_cents"] == 1_230_050
    finally:
        conn.close()


def test_partial_card_refund_restores_available_credit_limit(tmp_path: Path) -> None:
    """Partial card refund immediately reduces committed_cents and restores limit_available_cents."""
    conn = _init_pf_pj(tmp_path)
    try:
        card = create_card(
            conn,
            context_id="PF",
            name="Cartão Principal",
            limit_total_cents=1_000_000,  # R$ 10.000,00
            closing_day=10,
            due_day=17,
        )
        p1 = create_purchase(
            conn,
            card_id=card["id"],
            description="Compras à vista",
            total_cents=100_572,  # R$ 1.005,72
            installments_count=1,
            purchase_date="2026-12-02",
            category="MERCADO",
        )
        create_purchase(
            conn,
            card_id=card["id"],
            description="Compra parcelada",
            total_cents=751_950,  # R$ 7.519,50
            installments_count=6,
            purchase_date="2026-12-03",
            category="EQUIPAMENTOS",
        )

        before = get_card_limit_status(conn, card["id"])
        assert before["committed_cents"] == 852_522
        assert before["limit_available_cents"] == 147_478

        record_card_refund(
            conn,
            context_id="PF",
            purchase_id=p1["id"],
            amount_cents=4_785,  # R$ 47,85
            refunded_on="2026-12-05",
            description="Estorno parcial",
        )

        after = get_card_limit_status(conn, card["id"])
        assert after["committed_cents"] == 847_737
        assert after["limit_available_cents"] == 152_263

        # A R$ 1.500,00 purchase now fits within the restored R$ 1.522,63 available limit
        p3 = create_purchase(
            conn,
            card_id=card["id"],
            description="Compra pós-estorno",
            total_cents=150_000,
            installments_count=1,
            purchase_date="2026-12-06",
            category="OUTROS",
        )
        assert p3["limit_available_cents"] == 2_263
    finally:
        conn.close()
