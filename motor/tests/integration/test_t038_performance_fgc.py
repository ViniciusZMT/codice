"""FR-051/052 and TC-035/036: unitized analytics, confirmed prices and known FGC exposure."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.finance.accounts import create_account, create_transaction, get_account, update_account
from pfo.finance.staging import approve_staging_draft
from pfo.storage.db import connect, get_db_revision
from pfo.storage.migrator import apply_migrations, get_applied_migrations
from pfo.wealth.fgc import get_fgc_status, upsert_conglomerate
from pfo.wealth.importers.cotahist import import_cotahist
from pfo.wealth.instruments import (
    add_instrument_alias,
    create_custody_account,
    create_instrument,
)
from pfo.wealth.ledger import record_event
from pfo.wealth.performance import (
    calculate_performance,
    compare_benchmarks,
    solve_xirr,
    upsert_benchmark_point,
    upsert_market_price,
)


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[tuple[Path, sqlite3.Connection]]:
    db = tmp_path / "pfo.db"
    with closing(connect(db)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield db, conn


def _cli(path: Path, *words: str, **payload: Any) -> tuple[Any, int]:
    return dispatch([*words, "--db", str(path), "--json", json.dumps(payload)])


def _instrument(
    conn: sqlite3.Connection,
    name: str,
    *,
    asset_class: str = "ACOES",
    fgc: bool = False,
    group: str | None = None,
    currency: str = "BRL",
) -> str:
    return str(
        create_instrument(
            conn,
            asset_class=asset_class,
            name=name,
            issuer=f"Emissor {name}",
            tax_regime="REGRESSIVO_RF" if asset_class != "ACOES" else "RENDA_VARIAVEL",
            fgc_eligible=fgc,
            conglomerate_id=group,
            currency=currency,
        )["id"]
    )


def _event(
    conn: sqlite3.Connection,
    asset: str,
    day: str,
    *,
    qty: str = "1",
    cost: int = 100_000,
    kind: str = "BUY",
    context: str = "PF",
    custody: str | None = None,
    payload: dict[str, Any] | None = None,
) -> str:
    return str(
        record_event(
            conn,
            context_id=context,
            instrument_id=asset,
            custody_id=custody,
            event_type=kind,
            trade_date=day,
            qty_decimal=qty,
            gross_cents=cost,
            evidence_ref="fixture:evidence",
            payload=payload,
        )["event_id"]
    )


def test_tc035_twr_gold_and_benchmarks_use_same_window_currency_total_return(
    bank: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = bank
    start, end = "2025-01-01", "2026-01-01"
    # 1000 * 1.10 + 9000 = 10100; a 10% decline then leaves 9090.
    points = [
        {"date": start, "value_cents": 100_000},
        {"date": "2025-07-01", "value_cents": 1_010_000, "external_flow_cents": 900_000},
        {"date": end, "value_cents": 909_000},
    ]
    for code, end_level in (("CDI", "112"), ("IBOV", "105"), ("IMA-B", "107"), ("IPCA+", "108")):
        upsert_benchmark_point(conn, code=code, ref_date=start, value_decimal="100")
        upsert_benchmark_point(conn, code=code, ref_date=end, value_decimal=end_level)
    upsert_benchmark_point(conn, code="IFIX", ref_date=start, value_decimal="100")
    response, status = _cli(
        path,
        "wealth",
        "performance",
        "benchmark-compare",
        context="PF",
        start_date=start,
        end_date=end,
        valuation_points=points,
    )
    assert status == 0 and response.contract_version == "5.0"
    report = response.data
    portfolio = report["portfolio"]
    assert portfolio["twr_pct"] == "-1.00"
    assert portfolio["simple_return_pct"] == "-9.10"
    assert portfolio["xirr_status"] == "OK" and portfolio["xirr_pct"] != portfolio["twr_pct"]
    assert portfolio["max_drawdown_pct"] == "-10.00"
    assert portfolio["volatility"]["sample_points"] == 2
    assert portfolio["volatility"]["coverage_ratio"] == "0.0082"
    assert portfolio["volatility"]["frequency"] == "IRREGULAR_VALUATION_POINTS"
    assert portfolio["currency"] == "BRL"
    assert report["start_date"] == start and report["end_date"] == end
    benchmarks = {item["code"]: item for item in report["benchmarks"]}
    assert benchmarks["IBOV"]["return_pct"] == "5.00"
    assert benchmarks["IBOV"]["excess_return_pct"] == "-6.00"
    assert benchmarks["CDI"]["return_pct"] == "12.00"
    assert benchmarks["IFIX"]["status"] == "INSUFFICIENT_COVERAGE"
    assert not benchmarks["IPCA_PLUS"]["total_return_index"]
    for code in ("CDI", "IFIX", "IBOV", "IMA_B"):
        assert benchmarks[code]["total_return_index"] and not benchmarks[code]["dividends_added"]
    usd = compare_benchmarks(
        conn,
        context_id="PF",
        start_date=start,
        end_date=end,
        currency="USD",
        valuation_points=points,
        benchmarks=["IBOV"],
    )
    assert usd["benchmarks"][0]["status"] == "CURRENCY_MISMATCH"
    with pytest.raises(PfoError, match="outra moeda"):
        calculate_performance(
            conn,
            context_id="PF",
            start_date=start,
            end_date=end,
            valuation_points=[{"date": start, "value_cents": 10_000, "currency": "USD"}],
        )


def test_unitized_drawdown_and_volatility_ignore_a_large_cash_withdrawal(
    bank: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = bank
    result = calculate_performance(
        conn,
        context_id="PF",
        start_date="2026-01-01",
        end_date="2026-01-04",
        valuation_points=[
            {"date": "2026-01-01", "value_cents": 100_000},
            {"date": "2026-01-02", "value_cents": 110_000},
            {"date": "2026-01-03", "value_before_flow_cents": 110_000, "flow_cents": -99_000},
            {"date": "2026-01-04", "value_cents": 9900},
        ],
    )
    assert result["twr_pct"] == "-1.00" and result["max_drawdown_pct"] == "-10.00"
    assert result["unitized_series"][2]["period_return_pct"] == "0.00"
    assert result["unitized_series"][2]["unit_value_decimal"] == "1.1"
    assert result["volatility"] == {
        "volatility_pct": "10.00",
        "frequency": "DAILY",
        "currency": "BRL",
        "sample_points": 3,
        "valuation_points": 4,
        "coverage_ratio": "1.0000",
        "annualized": False,
    }


def test_xirr_has_no_single_rate_for_two_roots_tangent_or_no_crossing() -> None:
    dates = [date(2025 + i, 1, 1) for i in range(3)]
    assert solve_xirr(zip(dates[:2], [-10_000, 11_000], strict=True)) == {
        "xirr_status": "OK",
        "xirr_pct": "10.00",
    }
    for flows in ([-10_000, 23_000, -13_200], [-10_000, 22_000, -12_100], [5, 9, 10]):
        assert solve_xirr(zip(dates, flows, strict=True)) == {
            "xirr_status": "XIRR_AMBIGUOUS",
            "xirr_pct": None,
        }
    very_short = solve_xirr([(date(2026, 1, 1), -100), (date(2026, 1, 2), 200)])
    assert very_short["xirr_status"] == "OK" and very_short["xirr_pct"].endswith("E+111")


def test_xirr_certifies_global_domain_below_the_old_negative_cutoff() -> None:
    first = date(2025, 1, 1)
    days = [first + timedelta(days=offset) for offset in (0, 365, 730)]
    # The NPV zeros are y=1 and y=0.00001, where y=1+r. Both are admissible.
    assert solve_xirr(zip(days, (-100000, 100001, -1), strict=True)) == {
        "xirr_status": "XIRR_AMBIGUOUS",
        "xirr_pct": None,
    }
    single = solve_xirr(zip(days[:2], (-100000, 1), strict=True))
    assert single["xirr_status"] == "OK"
    assert Decimal(single["xirr_pct"]).quantize(Decimal("0.001")) == Decimal("-99.999")
    assert solve_xirr(zip(days[:2], (-100000, 110000), strict=True)) == {
        "xirr_status": "OK",
        "xirr_pct": "10.00",
    }


def test_history_values_holdings_and_deposits_without_looking_into_future(
    bank: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = bank
    stock = _instrument(conn, "Benchmark sintético separado")
    _event(conn, stock, "2026-01-01", qty="100", cost=100_000)
    _event(conn, stock, "2026-01-02", qty="900", cost=990_000)
    _event(conn, stock, "2026-01-02", qty="50", cost=55_000, context="PJ")
    for day, level in (("2026-01-01", "10"), ("2026-01-02", "11"), ("2026-01-03", "9.9")):
        upsert_market_price(conn, instrument_id=stock, price_date=day, close_decimal=level)
    result = calculate_performance(
        conn, context_id="PF", start_date="2026-01-01", end_date="2026-01-03"
    )
    assert result["twr_pct"] == "-1.00" and result["max_drawdown_pct"] == "-10.00"
    assert [row["value_cents"] for row in result["unitized_series"]] == [
        100_000,
        1_100_000,
        990_000,
    ]
    assert result["valuation_source"] == "LEDGER_MARKET_HISTORY"
    assert result["unitized_series"][1]["external_flow_cents"] == 990_000
    later = _instrument(conn, "Sem cotação na data")
    _event(conn, later, "2026-01-02")
    upsert_market_price(conn, instrument_id=later, price_date="2026-01-03", close_decimal="12")
    pending = calculate_performance(
        conn, context_id="PF", start_date="2026-01-01", end_date="2026-01-03"
    )
    assert pending["performance_status"] == "INSUFFICIENT_VALUATION" and pending["twr_pct"] is None
    assert any(i["date"] == "2026-01-02" and i["required"] for i in pending["valuation_issues"])


def test_portfolio_dividend_is_not_added_to_a_total_return_index(
    bank: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = bank
    stock = _instrument(conn, "Ação com provento")
    _event(conn, stock, "2026-01-01", qty="100", cost=100_000)
    _event(conn, stock, "2026-01-02", kind="DIVIDEND", qty="0", cost=10_000)
    upsert_market_price(conn, instrument_id=stock, price_date="2026-01-01", close_decimal="10")
    upsert_market_price(conn, instrument_id=stock, price_date="2026-01-02", close_decimal="9")
    upsert_benchmark_point(conn, code="IBOV", ref_date="2026-01-01", value_decimal="100")
    upsert_benchmark_point(conn, code="IBOV", ref_date="2026-01-02", value_decimal="102")
    result = compare_benchmarks(
        conn, context_id="PF", start_date="2026-01-01", end_date="2026-01-02", benchmarks=["IBOV"]
    )
    assert result["portfolio"]["unitized_series"][-1]["external_flow_cents"] == -10_000
    assert result["portfolio"]["twr_pct"] == "0.00"
    [bench] = result["benchmarks"]
    assert bench["total_return_index"] and not bench["dividends_added"]
    assert bench["return_pct"] == "2.00" and bench["excess_return_pct"] == "-2.00"


def _quote(price: int = 12345) -> bytes:
    line = bytearray(b" " * 245)
    line[:27] = b"012026020302PETR4       010"
    line[27:39] = b"PETROBRAS   "
    for start in (56, 69, 82, 95, 108):
        line[start : start + 13] = f"{price:013d}".encode("ascii")
    return bytes(line)


def _token(conn: sqlite3.Connection, draft: str, key: str) -> str:
    with pytest.raises(PfoError) as approval:
        approve_staging_draft(conn, draft_id=draft, idempotency_key=key)
    assert approval.value.code == "CONFIRMATION_REQUIRED"
    return str(approval.value.details["confirm_token"])


def test_cotahist_promotes_only_confirmed_exact_public_close(
    bank: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = bank
    stock = _instrument(conn, "PETR4")
    add_instrument_alias(conn, instrument_id=stock, ticker="PETR4", valid_from="2025-01-01")
    quote = path.with_name("cotahist.txt")
    quote.write_bytes(_quote())
    [draft_id] = import_cotahist(conn, context_id="PF", file_path=quote)["draft_ids"]
    assert conn.execute("SELECT COUNT(*) FROM market_prices_history").fetchone()[0] == 0
    token = _token(conn, draft_id, "cotahist-one")
    assert conn.execute("SELECT COUNT(*) FROM market_prices_history").fetchone()[0] == 0
    out = approve_staging_draft(
        conn, draft_id=draft_id, idempotency_key="cotahist-one", confirm_token=token
    )
    assert out["created_entity"]["instrument_id"] == stock
    assert out["created_entity"]["close_decimal"] == "123.45"
    assert out["cascade_impact"]["entity_type"] == "market_price"
    assert conn.execute("SELECT COUNT(*) FROM investment_events").fetchone()[0] == 0
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE entity_type = 'market_prices_history'"
        ).fetchone()[0]
        == 1
    )
    assert (
        approve_staging_draft(
            conn, draft_id=draft_id, idempotency_key="cotahist-one", confirm_token=token
        )
        == out
    )
    quote.write_bytes(_quote(15000))
    [conflict] = import_cotahist(conn, context_id="PF", file_path=quote)["draft_ids"]
    conflict_token = _token(conn, conflict, "cotahist-conflict")
    with pytest.raises(PfoError) as rejected:
        approve_staging_draft(
            conn,
            draft_id=conflict,
            confirm_token=conflict_token,
            idempotency_key="cotahist-conflict",
        )
    assert rejected.value.code == "AMBIGUOUS_TARGET"
    assert conn.execute("SELECT close_decimal FROM market_prices_history").fetchone()[0] == "123.45"
    assert conn.execute("SELECT status FROM staging_drafts WHERE id = ?", (conflict,)).fetchone()[
        0
    ] == ("PENDENTE_CONFIRMACAO")


def test_tc036_fgc_groups_distinct_issuers_adds_bank_accounts_and_projects_breach(
    bank: tuple[Path, sqlite3.Connection],
) -> None:
    path, conn = bank
    created, status = _cli(
        path, "wealth", "fgc", "conglomerate-upsert", name="Conglomerado 1", cnpj_root="12.345.678"
    )
    assert status == 0 and created.data["cnpj_root"] == "12345678"
    first = created.data["id"]
    second = upsert_conglomerate(conn, name="Conglomerado 2")["id"]
    a = create_custody_account(conn, context_id="PF", broker_name="Corretora A")["id"]
    b = create_custody_account(conn, context_id="PF", broker_name="Corretora B")["id"]
    cdb = _instrument(conn, "CDB 1", asset_class="RENDA_FIXA_CDB", fgc=True, group=first)
    lci = _instrument(conn, "LCI 1", asset_class="RENDA_FIXA_LCI_LCA", fgc=True, group=first)
    other = _instrument(conn, "CDB 2", asset_class="RENDA_FIXA_CDB", fgc=True, group=second)
    _event(
        conn,
        cdb,
        "2026-01-01",
        cost=12_000_000,
        custody=a,
        payload={"curve_value_cents": 12_800_000},
    )
    _event(conn, lci, "2026-01-01", cost=11_700_000, custody=b)
    _event(
        conn,
        other,
        "2026-01-01",
        cost=22_500_000,
        custody=a,
        payload={"rate_annual_decimal": "0.12"},
    )
    _event(conn, cdb, "2026-01-01", cost=9_000_000, context="PJ")
    acc = create_account(
        conn,
        context_id="PF",
        name="Conta garantida",
        initial_balance_cents=1_000_000,
        conglomerate_id=first,
        fgc_eligible=True,
    )
    create_transaction(
        conn, context_id="PF", account_id=acc["id"], amount_cents=200_000, occurred_on="2026-01-01"
    )
    create_transaction(
        conn, context_id="PF", account_id=acc["id"], amount_cents=600_000, occurred_on="2026-01-02"
    )
    create_account(
        conn, context_id="PF", name="Não mapeada", initial_balance_cents=100_000, fgc_eligible=True
    )
    create_account(
        conn,
        context_id="PF",
        name="USD",
        initial_balance_cents=55_000,
        currency="USD",
        conglomerate_id=second,
        fgc_eligible=True,
    )
    create_account(
        conn,
        context_id="PF",
        name="Saldo negativo",
        initial_balance_cents=-10_000,
        conglomerate_id=first,
        fgc_eligible=True,
    )
    unsupported = _instrument(
        conn, "Tesouro indevidamente marcado", asset_class="TESOURO_DIRETO", fgc=True, group=first
    )
    _event(conn, unsupported, "2026-01-01", cost=3_000_000)
    response, status = _cli(
        path, "wealth", "fgc", "status", context="PF", as_of_date="2026-01-01", projection_months=24
    )
    assert status == 0 and response.contract_version == "5.0"
    data = response.data
    [excess] = data["over_limit"]
    assert excess["conglomerate_id"] == first
    assert (excess["exposure_cents"], excess["account_exposure_cents"], excess["excess_cents"]) == (
        25_700_000,
        1_200_000,
        700_000,
    )
    [projected] = data["projected_breaches"]
    assert projected["conglomerate_id"] == second
    assert (
        projected["months_to_breach"],
        projected["projected_breach_date"],
        projected["projected_exposure_cents"],
    ) == (12, "2027-01-01", 25_200_000)
    assert data["total_known_exposure_cents"] == 48_300_000
    assert data["total_mapped_exposure_cents"] == 48_200_000
    assert data["global_quadrennial_limit_cents"] == 100_000_000
    assert (
        data["global_remaining_guarantee_cents"] is None
        and "acionamentos" in data["cmn_5279_2026_note"]
    )
    assert len(data["unmapped_eligible_items"]) == 1
    assert data["unvalued_items"][0]["reason"] == "NO_BRL_CONVERSION"
    assert data["excluded_ineligible_products"][0]["instrument_id"] == unsupported
    assert (
        get_fgc_status(conn, context_id="PJ", as_of_date="2026-01-01")["total_known_exposure_cents"]
        == 9_000_000
    )


def test_account_fgc_mapping_can_change_or_be_cleared_without_changing_balance(
    bank: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = bank
    group = upsert_conglomerate(conn, name="Casa")["id"]
    acc = create_account(conn, context_id="PF", name="Legada", initial_balance_cents=400)
    assert acc["conglomerate_id"] is None and acc["fgc_eligible"] is False
    changed = update_account(conn, account_id=acc["id"], conglomerate_id=group, fgc_eligible=True)
    assert changed["fgc_eligible"] is True and changed["conglomerate_id"] == group
    with pytest.raises(PfoError):
        update_account(conn, account_id=acc["id"], conglomerate_id="missing")
    assert get_account(conn, acc["id"]) == changed
    cleared = update_account(
        conn, account_id=acc["id"], clear_conglomerate=True, fgc_eligible=False
    )
    assert cleared["conglomerate_id"] is None and cleared["current_balance_cents"] == 400


def test_015_schema_types_and_prices_are_auditable_and_idempotent(
    bank: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = bank
    assert "015_v3_analytics_fgc_ips" in get_applied_migrations(conn)
    assert not apply_migrations(conn)
    sql = "\n".join(
        row["sql"]
        for row in conn.execute(
            "SELECT sql FROM sqlite_schema WHERE name IN "
            "('market_prices_history','benchmark_series','financial_conglomerates','ips_policies')"
        )
    ).upper()
    assert all(kind not in sql for kind in (" REAL", " FLOAT", "TRIGGER"))
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    asset = _instrument(conn, "Preço exato")
    before = get_db_revision(conn)
    data = upsert_market_price(
        conn, instrument_id=asset, price_date="2026-02-03", close_decimal="9.123456789123456789"
    )
    assert data["close_decimal"] == "9.123456789123456789"
    assert (
        upsert_market_price(
            conn,
            instrument_id=asset,
            price_date="2026-02-03",
            close_decimal="9.1234567891234567890",
        )
        == data
    )
    assert get_db_revision(conn) == before + 1
