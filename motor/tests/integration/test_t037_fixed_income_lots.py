"""FR-050 / TC-034 lot estimates are reproducible and never an automatic tax close."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.storage.db import connect, get_db_revision
from pfo.storage.migrator import apply_migrations
from pfo.wealth.fixed_income_lots import evaluate_fixed_income_lots, summarize_wealth_tax_scope
from pfo.wealth.instruments import create_custody_account, create_instrument
from pfo.wealth.ledger import record_event, reverse_event


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[Path, sqlite3.Connection]]:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield path, conn


def _instrument(
    conn: sqlite3.Connection,
    name: str,
    asset_class: str = "RENDA_FIXA_CDB",
    regime: str = "REGRESSIVO_RF",
    currency: str = "BRL",
) -> str:
    asset = create_instrument(
        conn,
        asset_class=asset_class,
        name=name,
        issuer=f"Emissor {name}",
        tax_regime=regime,
        currency=currency,
    )
    return str(asset["id"])


def _event(
    conn: sqlite3.Connection,
    asset: str,
    day: str,
    *,
    qty: str = "1",
    gross: int = 100_000,
    kind: str = "BUY",
    status: str = "KNOWN",
    irrf: int = 0,
    payload: dict[str, Any] | None = None,
    context: str = "PF",
    custody: str | None = None,
    evidence: str | None = "fixture:nota",
) -> str:
    result = record_event(
        conn,
        context_id=context,
        instrument_id=asset,
        event_type=kind,
        trade_date=day,
        qty_decimal=qty,
        gross_cents=gross,
        cost_status=status,
        irrf_cents=irrf,
        custody_id=custody,
        evidence_ref=evidence,
        payload=payload,
    )
    return str(result["id"])


def _lots(conn: sqlite3.Connection, day: str, *, context: str = "PF") -> dict[str, Any]:
    return evaluate_fixed_income_lots(conn, context_id=context, as_of_date=day)


def test_tc034_cdb_curve_market_net_and_real_irrf_are_independent(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    asset = _instrument(conn, "CDB")
    _event(
        conn,
        asset,
        "2026-01-01",
        qty="10",
        evidence="fixture:compra",
        payload={"lot_id": "cdb-a", "curve_value_cents": 120_000, "market_value_cents": 110_000},
    )
    redemption = _event(
        conn,
        asset,
        "2026-01-11",
        kind="REDEMPTION",
        qty="2",
        gross=24_000,
        irrf=310,
        evidence="fixture:resgate",
        payload={"lot_id": "cdb-a"},
    )
    interest = _event(
        conn,
        asset,
        "2026-01-10",
        kind="INTEREST",
        qty="0",
        gross=2000,
        irrf=500,
        evidence="fixture:cupom",
        payload={"lot_id": "cdb-a", "payment_date": "2026-01-11"},
    )
    before = list(conn.iterdump())
    revision = get_db_revision(conn)
    result, status = dispatch(
        [
            "wealth",
            "fixed-income",
            "lots",
            "--db",
            str(path),
            "--json",
            json.dumps({"context": "PF", "as_of_date": "2026-01-11"}),
        ]
    )
    assert status == 0 and result.contract_version == "5.0"
    [lot] = result.data["lots"]
    assert (lot["lot_id"], lot["qty_decimal"], lot["principal_cents"]) == ("cdb-a", "8", 80_000)
    assert lot["curve_balance_cents"] == 96_000 and lot["curve_source"] == "EXPLICIT"
    assert lot["market_value_cents"] == 88_000
    assert lot["estimated_iof_cents"] == 10_560
    assert lot["estimated_irrf_cents"] == 1224
    assert lot["estimated_net_cents"] == 84_216
    assert lot["estimated_net_at_market_cents"] == 82_108
    rec = lot["irrf_reconciliation"]
    assert (rec["estimated_irrf_cents"], rec["actual_irrf_cents"], rec["diff_cents"]) == (
        756,
        810,
        54,
    )
    assert {event["event_id"]: event["diff_cents"] for event in rec["events"]} == {
        redemption: 4,
        interest: 50,
    }
    assert lot["evidence_refs"] == ["fixture:compra", "fixture:cupom", "fixture:resgate"]
    assert lot["tax_scope_label"] == "LOT_ESTIMATE_ONLY" and lot["auto_tax_closed"] is False
    assert list(conn.iterdump()) == before
    assert get_db_revision(conn) == revision
    assert conn.execute("SELECT count(*) FROM irrf_credits_ledger").fetchone()[0] == 0
    prior = _lots(conn, "2026-01-10")["lots"][0]
    assert prior["principal_cents"] == 100_000
    assert prior["irrf_reconciliation"]["status"] == "NO_REALIZATIONS"


def test_lci_isenta_tesouro_contractual_and_half_even_rounding(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    lci = _instrument(conn, "LCI", "RENDA_FIXA_LCI_LCA", "ISENTO")
    treasury = _instrument(conn, "Tesouro prefixado", "TESOURO_DIRETO")
    half_even = _instrument(conn, "CDB empate de centavo")
    _event(conn, lci, "2025-12-20", payload={"curve_value_cents": 125_000})
    _event(conn, treasury, "2025-01-01", payload={"rate_annual_decimal": "0.12"})
    _event(conn, half_even, "2025-12-02", gross=1000, payload={"curve_value_cents": 1020})
    lots = {lot["instrument_id"]: lot for lot in _lots(conn, "2026-01-01")["lots"]}
    assert lots[lci]["estimated_net_cents"] == 125_000
    assert lots[lci]["estimated_iof_cents"] == lots[lci]["estimated_irrf_cents"] == 0
    assert lots[treasury]["curve_balance_cents"] == 112_000
    assert lots[treasury]["curve_source"] == "CONTRACTED_ANNUAL_RATE"
    assert lots[treasury]["estimated_net_cents"] == 109_900
    assert lots[treasury]["market_value_cents"] is None
    assert lots[half_even]["estimated_irrf_cents"] == 4  # 4.5 -> 4, not 5
    assert lots[half_even]["estimated_net_cents"] == 1016


def test_contract_curve_does_not_double_count_a_paid_coupon(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    asset = _instrument(conn, "Tesouro com cupom", "TESOURO_DIRETO")
    _event(conn, asset, "2025-01-01", payload={"rate_annual_decimal": "0.12"})
    _event(conn, asset, "2026-01-01", kind="INTEREST", qty="0", gross=5000, irrf=875)
    [lot] = _lots(conn, "2026-01-01")["lots"]
    assert lot["curve_balance_cents"] == 107_000
    assert lot["curve_calculation"]["paid_coupon_adjustment_cents"] == 5000
    assert lot["estimated_net_cents"] == 105_775
    assert lot["irrf_reconciliation"]["diff_cents"] == 0


def test_daily_cdi_cache_is_labeled_and_does_not_use_future_quote(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    asset = _instrument(conn, "CDB DI")
    _event(
        conn,
        asset,
        "2026-01-05",
        gross=1_000_000,
        payload={
            "rate_pct_cdi": "110",
            "market_value_cents": 1_010_000,
            "market_value_date": "2026-01-08",
        },
    )
    conn.execute(
        "INSERT INTO market_cache VALUES ('CDI', '0.05', 'BCB_SGS_12', '2026-01-07T10:00:00Z')"
    )
    early = _lots(conn, "2026-01-06")["lots"][0]
    assert early["curve_source"] == "PRINCIPAL_ONLY" and early["curve_balance_cents"] == 1_000_000
    current = _lots(conn, "2026-01-07")["lots"][0]
    assert current["curve_source"] == "CDI_CACHE_PROJECTION"
    assert current["curve_balance_cents"] == 1_001_100
    detail = current["curve_calculation"]
    assert detail["business_days"] == 2 and detail["historical_series_used"] is False
    assert current["market_value_cents"] is None
    assert _lots(conn, "2026-01-08")["lots"][0]["market_value_cents"] == 1_010_000


def test_explicit_selector_then_fifo_conserves_quantity_and_irrf(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    asset = _instrument(conn, "Dois lotes")
    a = _event(conn, asset, "2026-01-01", qty="2", gross=20_000)
    b = _event(conn, asset, "2026-01-02", qty="4", gross=60_000)
    _event(conn, asset, "2026-02-03", kind="SELL", qty="1", gross=17_000, payload={"lot_id": b})
    event = _event(conn, asset, "2026-02-04", kind="REDEMPTION", qty="3", gross=42_000, irrf=13)
    report = _lots(conn, "2026-02-04")
    [remaining] = report["lots"]
    [closed] = report["closed_lots"]
    assert (remaining["lot_id"], remaining["qty_decimal"], remaining["principal_cents"]) == (
        b,
        "2",
        30_000,
    )
    assert closed["lot_id"] == a and closed["qty_decimal"] == "0"
    fifo = [
        r
        for lot in (remaining, closed)
        for r in lot["irrf_reconciliation"]["events"]
        if r["event_id"] == event
    ]
    assert sorted(r["principal_redeemed_cents"] for r in fifo) == [15_000, 20_000]
    assert sum(r["actual_irrf_cents"] for r in fifo) == 13
    assert sum(r["gross_cents"] for r in fifo) == 42_000


def test_unknown_cost_is_not_zero_even_with_documented_values(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    asset = _instrument(conn, "Entrada sem custo comprovado")
    _event(
        conn,
        asset,
        "2026-01-01",
        kind="TRANSFER_IN",
        qty="0",
        gross=0,
        status="PENDING_PROOF",
        payload={"quantity_unknown": True, "curve_value_cents": 12_000, "market_value_cents": 9500},
    )
    [lot] = _lots(conn, "2026-01-07")["lots"]
    assert lot["cost_status"] == "COST_UNKNOWN"
    assert lot["qty_decimal"] is lot["principal_cents"] is lot["estimated_net_cents"] is None
    assert lot["estimated_net_at_market_cents"] is None
    assert (lot["curve_balance_cents"], lot["market_value_cents"]) == (12_000, 9500)


def test_reversals_are_effective_on_date_and_redeem_without_invented_units(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    asset = _instrument(conn, "CDB com correção")
    event = _event(conn, asset, "2026-01-01")
    redemption = _event(conn, asset, "2026-01-04", kind="REDEMPTION", qty="2", irrf=48)
    reverse_event(conn, context_id="PF", event_id=redemption, trade_date="2026-01-07")
    reverse_event(conn, context_id="PF", event_id=event, trade_date="2026-02-01")
    pending = _lots(conn, "2026-01-06")
    assert pending["allocation_complete"] is False
    assert pending["unallocated_events"][0]["actual_irrf_cents"] == 48
    assert pending["lots"][0]["estimated_net_cents"] is None
    corrected = _lots(conn, "2026-01-08")
    assert (
        corrected["allocation_complete"] is True
        and corrected["lots"][0]["principal_cents"] == 100_000
    )
    assert _lots(conn, "2026-02-01")["lots"] == []


def test_linked_transfer_carries_principal_and_tax_age_without_realizing_irrf(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = db
    asset = _instrument(conn, "Custódias")
    origin = create_custody_account(conn, context_id="PF", broker_name="Origem")["id"]
    destination = create_custody_account(conn, context_id="PF", broker_name="Destino")["id"]
    _event(conn, asset, "2026-01-01", qty="5", gross=50_000, custody=origin)
    _event(
        conn,
        asset,
        "2026-07-10",
        kind="TRANSFER_OUT",
        qty="2",
        gross=0,
        custody=origin,
        payload={"transfer_id": "pfo-transfer"},
    )
    _event(
        conn,
        asset,
        "2026-07-11",
        kind="TRANSFER_IN",
        qty="2",
        gross=0,
        custody=destination,
        payload={"transfer_id": "pfo-transfer"},
    )
    transit = _lots(conn, "2026-07-10")["lots"]
    assert sum(lot["principal_cents"] for lot in transit) == 50_000
    assert any(lot["in_transit"] and lot["principal_cents"] == 20_000 for lot in transit)
    after = _lots(conn, "2026-07-11")["lots"]
    assert sum(lot["principal_cents"] for lot in after) == 50_000
    [arrived] = [lot for lot in after if lot["custody_id"] == destination]
    assert arrived["acquired_on"] == "2026-01-01" and arrived["holding_days"] == 191
    assert arrived["irrf_reconciliation"]["status"] == "NO_REALIZATIONS"


def test_mixed_pf_and_pj_reports_keep_scope_evidence_currency_and_vgbl_year(
    db: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = db
    cdb = _instrument(conn, "CDB")
    stock = _instrument(conn, "Ação", "ACOES", "RENDA_VARIAVEL")
    etf = _instrument(conn, "ETF exterior", "ETF_EXTERIOR", "EXTERIOR", "USD")
    btc = _instrument(conn, "BTC", "CRIPTO", "CRIPTO")
    pgbl = _instrument(conn, "PGBL", "PREVIDENCIA", "PGBL")
    vgbl1 = _instrument(conn, "VGBL-1", "PREVIDENCIA", "VGBL")
    vgbl2 = _instrument(conn, "VGBL-2", "PREVIDENCIA", "VGBL")
    _event(conn, cdb, "2026-07-01")
    _event(conn, stock, "2026-07-01")
    _event(
        conn,
        etf,
        "2026-07-01",
        evidence="fixture:exterior",
        payload={
            "market_value_scope": "POSITION",
            "market_value_cents": 115_000,
        },
    )
    _event(conn, btc, "2026-07-01", qty="0.12345678")
    _event(conn, pgbl, "2026-07-01", gross=71_000_000)
    _event(conn, vgbl1, "2025-12-31", gross=50_000_000)
    _event(conn, vgbl1, "2026-07-01", gross=60_000_000)
    _event(conn, vgbl2, "2026-07-02", gross=1)
    _event(conn, vgbl2, "2026-07-30", gross=3_000_000)
    _event(
        conn,
        vgbl2,
        "2026-07-02",
        kind="TRANSFER_IN",
        gross=10_000_000,
        payload={"same_titularity": True},
    )
    _event(conn, cdb, "2026-07-01", gross=45_000, context="PJ", evidence="fixture:pessoa-juridica")
    _event(conn, stock, "2026-07-01", gross=55_000, context="PJ")
    before = get_db_revision(conn)
    early = summarize_wealth_tax_scope(conn, context_id="PF", as_of_date="2026-07-01")
    assert early["informational_flags"] == []  # R$ 600k exatos ainda não disparam o alerta.
    result, code = dispatch(
        [
            "wealth",
            "tax",
            "scope-summary",
            "--db",
            str(path),
            "--json",
            json.dumps({"context": "PF", "as_of_date": "2026-07-15"}),
        ]
    )
    assert code == 0 and result.contract_version == "5.0"
    pf = {pos["instrument_id"]: pos for pos in result.data["positions"]}
    assert pf[cdb]["tax_scope_label"] == "LOT_ESTIMATE_ONLY"
    assert pf[stock]["tax_scope_label"] == "IN_AUTO_TAX_SCOPE"
    assert {pf[pos]["tax_scope_label"] for pos in (etf, btc, pgbl, vgbl1, vgbl2)} == {
        "OUT_OF_AUTO_TAX_SCOPE"
    }
    assert pf[etf]["patrimony_cents"] == 115_000 and pf[etf]["currency"] == "USD"
    assert pf[etf]["evidence_refs"] == ["fixture:exterior"]
    assert pf[etf]["informational_flags"][0]["code"] == "EXTERIOR_DAA"
    assert pf[btc]["informational_flags"][0]["code"] == "DECRIPTO_INFO"
    assert pf[btc]["market_value_cents"] is None
    [alert] = result.data["informational_flags"]
    assert alert["code"] == "VGBL_600K_INFO" and alert["contributions_cents"] == 60_000_001
    assert len(result.data["export_conference_rows"]) == 5
    assert all(row["auto_tax_closed"] is False for row in result.data["export_conference_rows"])
    conn.execute("PRAGMA query_only = ON")
    pj = summarize_wealth_tax_scope(conn, context_id="PJ", as_of_date="2026-07-15")
    assert len(pj["positions"]) == 2 and pj["informational_flags"] == []
    assert {p["tax_scope_label"] for p in pj["positions"]} == {"OUT_OF_AUTO_TAX_SCOPE"}
    [pj_cdb] = pj["lots"]
    assert pj_cdb["principal_cents"] == 45_000 and pj_cdb["estimated_net_cents"] is None
    assert pj_cdb["evidence_refs"] == ["fixture:pessoa-juridica"]
    assert {r["record_kind"] for r in pj["export_conference_rows"]} == {"POSITION", "LOT"}
    assert all(r["auto_tax_closed"] is False for r in pj["export_conference_rows"])
    assert get_db_revision(conn) == before
