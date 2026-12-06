"""Security tests for T-014: Web research sanitization (TC-009, BR-017, NFR-010)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pfo.core.contexts import init_system
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations
from pfo.wealth.investments import create_investment
from pfo.wealth.research_sanitizer import ALLOWED_RESEARCH_KEYS, build_research_payload


@pytest.mark.security
def test_tc009_research_payload_zero_pii_or_balance_leakage_20_queries(tmp_path: Path) -> None:
    """TC-009 (FR-021, BR-017, NFR-010): 20 portfolio assets -> 0% leakage of balance, qty, name, CNPJ."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PJ"], timezone="America/Sao_Paulo")

        secret_cnpj = "12.345.678/0001-99"
        secret_amount = 9_876_543
        secret_qty = "4321.5"

        public_tickers = [
            "PETR4",
            "VALE3",
            "ITUB4",
            "BBDC4",
            "BBAS3",
            "ABEV3",
            "WEGE3",
            "B3SA3",
            "HGLG11",
            "KNRI11",
            "MXRF11",
            "XPML11",
            "VISC11",
            "XPLG11",
            "BTLG11",
            "BOVA11",
            "IVVB11",
            "SMAL11",
            "TAEE11",
            "KLBN11",
        ]

        for idx, ticker in enumerate(public_tickers):
            create_investment(
                conn,
                context_id="PJ",
                asset_class="ACOES" if idx % 2 == 0 else "FIIS",
                ticker_or_name=f"{ticker} {secret_cnpj}",
                issuer=f"EmissorPrivado{idx:02d} R$ 98.765,43",
                applied_on="2026-01-10",
                amount_cents=secret_amount,
                quantity_decimal=secret_qty,
                liquidity="D+0",
                indexer="CDI",
            )

        payload = build_research_payload(conn, context_id="PJ")
        assert len(payload["assets"]) == 20
        assert len(payload["suggested_queries"]) == 20

        serialized = json.dumps(payload, ensure_ascii=False)
        # Assert ZERO leakage of CNPJ, exact balance, BRL amount, or quantity
        assert secret_cnpj not in serialized
        assert "12345678000199" not in serialized
        assert str(secret_amount) not in serialized
        assert "98.765,43" not in serialized
        assert secret_qty not in serialized
        assert "EmissorPrivado" not in serialized
        assert {asset["ticker_or_name"] for asset in payload["assets"]} == set(public_tickers)

        for asset in payload["assets"]:
            assert set(asset.keys()) == ALLOWED_RESEARCH_KEYS
            assert asset["issuer"] == ""
    finally:
        conn.close()
