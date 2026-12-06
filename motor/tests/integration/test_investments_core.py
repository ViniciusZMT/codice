"""Integration tests for T-013 & T-014: 6 investment classes, IOF/IR 15d CDB, offline fallback (TC-008, NFR-009)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from pfo.core.contexts import init_system
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations
from pfo.wealth.investments import (
    create_investment,
    get_liquid_reserve_cents,
    summarize_investments,
    update_investment,
)
from pfo.wealth.market_client import sync_market_indicators


@pytest.mark.integration
def test_tc008_six_classes_cdb_15d_iof_ir_and_offline_fallback(tmp_path: Path) -> None:
    """TC-008 (FR-019, FR-020, NFR-009): 6 classes + 15d CDB (50% IOF + 22.5% IR) + blocked network."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        ref_date = date(2026, 12, 16)  # 15 days after 2026-12-01

        # 1. CDB 15 days: invested 1000000 (R$ 10k), gross 1010000 (gain 10000 cents = R$ 100)
        # Day 15 IOF = 50% -> 5000 cents; remaining gain = 5000 cents; IR 22.5% -> 1125 cents
        # Net = 1010000 - 5000 - 1125 = 1003875 cents!
        cdb = create_investment(
            conn,
            context_id="PF",
            asset_class="RENDA_FIXA_CDB",
            tax_regime="REGRESSIVO_RF",
            ticker_or_name="CDB Liquidez Diária 100% CDI",
            issuer="Banco Inter",
            applied_on="2026-12-01",
            amount_cents=1_000_000,
            last_market_value_cents=1_010_000,
            liquidity="D+0",
            indexer="CDI",
            rate_decimal="100",
            reference_date=ref_date,
        )
        assert cdb["holding_days"] == 15
        assert cdb["iof_cents"] == 5000
        assert cdb["ir_cents"] == 1125
        assert cdb["net_value_cents"] == 1_003_875

        # Remaining 5 mandatory asset classes (BR-015)
        create_investment(
            conn,
            context_id="PF",
            asset_class="TESOURO_DIRETO",
            tax_regime="REGRESSIVO_RF",
            ticker_or_name="Tesouro Selic 2029",
            issuer="Tesouro Nacional",
            applied_on="2025-01-01",
            amount_cents=500_000,
            last_market_value_cents=550_000,
            liquidity="D+1",
            indexer="SELIC",
            reference_date=ref_date,
        )
        create_investment(
            conn,
            context_id="PF",
            asset_class="ACOES",
            tax_regime="RENDA_VARIAVEL",
            ticker_or_name="PETR4",
            issuer="Petrobras",
            applied_on="2025-06-01",
            amount_cents=400_000,
            last_market_value_cents=440_000,
            liquidity="D+N",
            indexer="IBOV",
            reference_date=ref_date,
        )
        create_investment(
            conn,
            context_id="PF",
            asset_class="FIIS",
            tax_regime="RENDA_VARIAVEL",
            ticker_or_name="HGLG11",
            issuer="Patria",
            applied_on="2025-06-01",
            amount_cents=300_000,
            last_market_value_cents=320_000,
            liquidity="D+N",
            indexer="IFIX",
            reference_date=ref_date,
        )
        create_investment(
            conn,
            context_id="PF",
            asset_class="CRIPTO",
            tax_regime="CRIPTO",
            ticker_or_name="BTC",
            issuer="Bitcoin Network",
            applied_on="2025-06-01",
            amount_cents=200_000,
            last_market_value_cents=250_000,
            liquidity="D+0",
            indexer="BTC",
            reference_date=ref_date,
        )
        create_investment(
            conn,
            context_id="PF",
            asset_class="PREVIDENCIA",
            tax_regime="VGBL",
            ticker_or_name="VGBL Renda Fixa",
            issuer="BTG Pactual",
            applied_on="2025-06-01",
            amount_cents=100_000,
            last_market_value_cents=110_000,
            liquidity="VENCIMENTO",
            indexer="CDI",
            reference_date=ref_date,
        )

        # Simulate blocked internet in VM (httpx mock transport raising ConnectError)
        def _blocked_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Network blocked in VM", request=request)

        with httpx.Client(transport=httpx.MockTransport(_blocked_handler)) as blocked_client:
            mkt_data, mkt_warnings = sync_market_indicators(
                conn,
                indicators=["CDI", "SELIC", "IPCA"],
                max_retries=0,
                http_client=blocked_client,
            )
        assert mkt_data["mode"] == "OFFLINE_FALLBACK"
        assert len(mkt_warnings) >= 1

        # Portfolio & liquidity still operate 100% offline!
        summary = summarize_investments(conn, context_id="PF", reference_date=ref_date)
        assert summary["positions_count"] == 6
        assert set(summary["by_asset_class"].keys()) == {
            "RENDA_FIXA_CDB",
            "TESOURO_DIRETO",
            "ACOES",
            "FIIS",
            "CRIPTO",
            "PREVIDENCIA",
        }
        assert summary["total_gross_cents"] > summary["total_net_cents"] > 0

        liq = get_liquid_reserve_cents(conn, context_id="PF", reference_date=ref_date)
        # D+0 (CDB + BTC) + D+1 (Tesouro Selic)
        assert liq["liquid_d0_d1_net_cents"] > 1_500_000

        # Manual market update works offline
        upd = update_investment(
            conn,
            investment_id=cdb["id"],
            last_market_value_cents=1_020_000,
            reference_date=ref_date,
        )
        assert upd["gross_value_cents"] == 1_020_000
    finally:
        conn.close()
