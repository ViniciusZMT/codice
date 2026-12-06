"""FR-053 / TC-037: only owner targets, exact cents and no automatic disposal."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

import pytest

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.finance.accounts import create_account, create_transaction
from pfo.storage.db import connect, get_db_revision
from pfo.storage.migrator import apply_migrations
from pfo.wealth.fgc import upsert_conglomerate
from pfo.wealth.instruments import create_instrument
from pfo.wealth.ips import get_ips_status, set_ips_policy, simulate_contribution
from pfo.wealth.ledger import record_event
from pfo.wealth.performance import upsert_market_price

DAY = "2026-11-10"
TARGET = {"RF": "50", "Ações": "35", "FIIs": "15"}
CURRENT = {"RF": 6_500_000, "Ações": 2_500_000, "FIIs": 1_000_000}


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, path


def _set(conn: sqlite3.Connection, **kwargs: Any) -> dict[str, Any]:
    return set_ips_policy(
        conn,
        **{"context_id": "PF", "name": "Metas do titular", "target_weights_pct": TARGET, **kwargs},
    )


def _simulate(conn: sqlite3.Connection, **kwargs: Any) -> dict[str, Any]:
    return simulate_contribution(
        conn,
        **{
            "context_id": "PF",
            "as_of_date": DAY,
            "contribution_cents": 1_000_000,
            "current_values_by_class_cents": CURRENT,
            **kwargs,
        },
    )


def _allocations(result: dict[str, Any]) -> dict[str, int]:
    return {row["asset_class"]: row["amount_cents"] for row in result["allocations"]}


def test_tc037_exact_contribution_is_read_only_and_contains_no_tickers(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, path = bank
    policy = _set(conn, max_per_issuer_pct="35", respect_fgc_limit=True)
    revision = get_db_revision(conn)
    result = _simulate(conn)
    assert _allocations(result) == {"ACOES": 675_000, "FIIS": 325_000, "RENDA_FIXA": 0}
    assert result["policy_id"] == policy["policy_id"]
    assert (result["total_before_cents"], result["total_after_cents"]) == (10_000_000, 11_000_000)
    assert (
        result["residual_cash_cents"]
        == result["sells_generated"]
        == result["tax_impact_cents"]
        == 0
    )
    assert result["pre_weights"] == {"ACOES": "25.0000", "FIIS": "10.0000", "RENDA_FIXA": "65.0000"}
    assert set(result["unverified_checks"]) == {
        "ISSUER_LIMIT_UNVERIFIED_AT_CLASS_LEVEL",
        "FGC_LIMIT_UNVERIFIED_AT_CLASS_LEVEL",
    }
    assert all(
        set(row) == {"asset_class", "amount_cents", "target_after_cents"}
        for row in result["allocations"]
    )
    assert "não constitui recomendação" in result["compliance_notice"]
    assert conn.execute("SELECT COUNT(*) FROM investment_events").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0
    assert get_db_revision(conn) == revision
    cli, code = _cli(
        path,
        "simulate-contribution",
        context="PF",
        contribution_cents=1_000_000,
        current_values_by_class_cents=CURRENT,
        as_of_date=DAY,
    )
    assert code == 0
    assert cli["data"] == result


def test_bands_reserve_liquidity_and_class_cap(bank: tuple[sqlite3.Connection, Path]) -> None:
    conn, _ = bank
    _set(
        conn,
        min_reserve_cents=200_000,
        min_liquidity_pct="1",
        max_per_class_pct={"ACOES": "25"},
        bands_pct={"RF": {"min_pct": "45", "max_pct": "55"}, "ACOES": "10", "FIIS": "2"},
    )
    status = get_ips_status(conn, context_id="PF", current_values_by_class_cents=CURRENT)
    classes = {row["asset_class"]: row for row in status["bands"]}
    assert [classes[key]["status"] for key in ("ACOES", "FIIS", "RENDA_FIXA")] == [
        "IN_BAND",
        "UNDERWEIGHT",
        "OVERWEIGHT",
    ]
    assert status["reserve_shortfall_cents"] == 200_000
    assert status["min_liquidity_met"] is False
    assert classes["ACOES"]["over_class_limit"] is False
    result = _simulate(conn)
    assert _allocations(result) == {"ACOES": 250_000, "FIIS": 260_000, "RENDA_FIXA": 0}
    assert result["reserved_from_contribution_cents"] == 200_000
    assert result["residual_cash_cents"] == 490_000
    assert result["reserve_shortfall_after_cents"] == result["liquidity_shortfall_after_cents"] == 0
    assert result["post_weights"]["CAIXA"] == "4.4545"


def test_largest_remainder_is_stable_for_targets_and_contribution(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = bank
    _set(
        conn,
        target_weights_pct={
            "ACOES": Decimal("33.333333333333333333"),
            "FIIS": "33.333333333333333333",
            "RF": "33.333333333333333334",
        },
    )
    with localcontext() as dc:
        dc.prec = 5
        first = _simulate(conn, contribution_cents=2, current_values_by_class_cents={})
    assert _allocations(first) == {"ACOES": 1, "FIIS": 0, "RENDA_FIXA": 1}
    assert first["residual_cash_cents"] == 0
    _set(conn, target_weights_pct={"FIIS": "50", "ACOES": "50"})
    second = _simulate(
        conn, contribution_cents=1, current_values_by_class_cents={"FIIS": 1, "ACOES": 1}
    )
    assert _allocations(second) == {"ACOES": 1, "FIIS": 0}


def test_reserve_outweighs_class_targets_and_cash_is_not_added_twice(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = bank
    _set(
        conn,
        target_weights_pct={"ACOES": "80", "CAIXA": "20"},
        min_liquidity_pct="20",
        min_reserve_cents=400,
    )
    result = _simulate(
        conn, contribution_cents=300, current_values_by_class_cents={"ACOES": 700, "CAIXA": 50}
    )
    assert result["reserve_shortfall_after_cents"] == 50
    assert result["reserved_from_contribution_cents"] == result["residual_cash_cents"] == 300
    assert result["post_weights"]["CAIXA"] == "33.3333"
    result = _simulate(
        conn, contribution_cents=500, current_values_by_class_cents={"ACOES": 700, "CAIXA": 50}
    )
    assert result["reserved_from_contribution_cents"] == 350
    assert _allocations(result) == {"ACOES": 150, "CAIXA": 0}
    assert result["post_weights"] == {"ACOES": "68.0000", "CAIXA": "32.0000"}


@pytest.mark.parametrize(
    "changes",
    [
        {"target_weights_pct": {}},
        {"target_weights_pct": {"ACOES": "99.999"}},
        {"target_weights_pct": {"FAKE4": "100"}},
        {"target_weights_pct": {"ACOES": 100.0}},
        {"target_weights_pct": {"ACOES": True, "FIIS": 99}},
        {"target_weights_pct": {"ACOES": "NaN"}},
        {"target_weights_pct": {"ACOES": "1e-999999"}},
        {"target_weights_pct": {"ACOES": -1, "FIIS": 101}},
        {"target_weights_pct": {"RF": "50", "RENDA_FIXA_CDB": "50"}},
        {"target_weights_pct": {"Ações": "50", "ACOES": "50"}},
        {"min_liquidity_pct": 0.5},
        {"min_reserve_cents": True},
        {"bands_pct": {"ACOES": {"min": 40, "max": 50}}},
        {"bands_pct": {"FIIS": 0.5}},
        {"max_per_class_pct": {"OUTROS": 10}},
        {"max_per_issuer_pct": 35.0},
    ],
)
def test_invalid_policies_leave_active_policy_untouched(
    bank: tuple[sqlite3.Connection, Path], changes: dict[str, Any]
) -> None:
    conn, _ = bank
    active = _set(conn)
    revision = get_db_revision(conn)
    with pytest.raises(PfoError) as error:
        _set(conn, **changes)
    assert error.value.code == "VALIDATION_ERROR"
    assert get_ips_status(conn, context_id="PF")["policy_id"] == active["policy_id"]
    assert get_db_revision(conn) == revision


def _cli(path: Path, command: str, **payload: Any) -> tuple[dict[str, Any], int]:
    result, code = dispatch(
        ["wealth", "ips", command, "--db", str(path), "--json", json.dumps(payload)]
    )
    return result.model_dump(), code


def test_policy_versioning_auditing_cli_and_context_isolation(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, path = bank
    first = _set(conn)
    dormant = _set(conn, set_active=False)
    assert not dormant["is_active"]
    assert _simulate(conn)["policy_id"] == first["policy_id"]
    pj = _set(conn, context_id="PJ")
    revision = get_db_revision(conn)
    newer, code = _cli(
        path, "set", context="PF", name="Nova", target_weights_pct=TARGET, max_per_class_pct="70"
    )
    assert code == 0 and newer["contract_version"] == "5.0"
    assert get_db_revision(conn) > revision
    active_id = newer["data"]["policy_id"]
    assert _simulate(conn)["policy_id"] == active_id
    assert not get_ips_status(conn, context_id="PF", policy_id=first["policy_id"])["is_active"]
    assert get_ips_status(conn, context_id="PJ")["policy_id"] == pj["policy_id"]
    assert (
        conn.execute("SELECT COUNT(*) FROM audit_logs WHERE entity_type='ips_policies'").fetchone()[
            0
        ]
        == 4
    )
    missing, code = _cli(path, "status", context="PJ", policy_id=active_id)
    assert code != 0 and missing["error"]["code"] == "NOT_FOUND"
    for payload in (
        {"target_weights_pct": {"RF": 100.0}},
        {"target_weights_pct": TARGET, "min_liquidity_pct": 3.5},
        {"target_weights_pct": TARGET, "max_per_class_pct": 35.0},
        {},
    ):
        invalid, code = _cli(path, "set", context="PF", name="Inválida", **payload)
        assert code != 0 and invalid["error"]["code"] == "VALIDATION_ERROR"


def _instrument(conn: sqlite3.Connection, asset_class: str, issuer: str, **kwargs: Any) -> str:
    return create_instrument(
        conn,
        asset_class=asset_class,
        name=issuer,
        issuer=issuer,
        tax_regime="REGRESSIVO_RF" if asset_class == "RENDA_FIXA_CDB" else "RENDA_VARIAVEL",
        **kwargs,
    )["id"]


def _buy(conn: sqlite3.Connection, asset: str, **kwargs: Any) -> None:
    record_event(
        conn,
        **{
            "context_id": "PF",
            "instrument_id": asset,
            "event_type": "BUY",
            "trade_date": DAY,
            "qty_decimal": "1",
            "gross_cents": 10_000,
            **kwargs,
        },
    )


def test_real_holdings_use_dated_quotes_curve_and_only_scoped_liquid_cash(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = bank
    group = upsert_conglomerate(conn, name="Grupo de teste", fgc_limit_cents=21_999)["id"]
    stock = _instrument(conn, "ACOES", "Emissor A")
    cdb = _instrument(conn, "RENDA_FIXA_CDB", "Emissor B", conglomerate_id=group, fgc_eligible=True)
    _buy(conn, stock, qty_decimal="10")
    _buy(conn, stock, context_id="PJ", qty_decimal="99")
    upsert_market_price(
        conn, instrument_id=stock, price_date=DAY, close_decimal="35", source="TEST"
    )
    upsert_market_price(
        conn, instrument_id=stock, price_date="2026-11-15", close_decimal="99", source="TEST"
    )
    _buy(conn, cdb, payload={"curve_value_cents": 22_000})
    account = create_account(
        conn,
        context_id="PF",
        name="Conta teste",
        account_type="CORRENTE",
        initial_balance_cents=5000,
        blocked_cents=2000,
    )["id"]
    create_transaction(
        conn,
        context_id="PF",
        account_id=account,
        amount_cents=4000,
        occurred_on="2026-11-15",
        description="crédito posterior",
    )
    _set(conn, max_per_issuer_pct="50", min_reserve_cents=4_000, respect_fgc_limit=True)
    result = get_ips_status(conn, context_id="PF", as_of_date=DAY)
    assert result["valuation_complete"] is True
    assert result["total_value_cents"] == 62_000
    assert result["current_values_by_class_cents"] == {
        "ACOES": 35_000,
        "FIIS": 0,
        "RENDA_FIXA": 22_000,
        "CAIXA": 5000,
    }
    assert (
        result["eligible_liquid_cash_cents"] == 3_000 and result["reserve_shortfall_cents"] == 1_000
    )
    assert result["issuer_limit_status"] == result["fgc_ordinary_limit_status"] == "OVER_LIMIT"
    assert result["issuer_breach_count"] == result["fgc_breach_count"] == 1
    assert "ISSUER_METADATA_MISSING" in result["unverified_checks"]


def test_unpriced_ledger_does_not_invent_weights_or_allocate(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = bank
    _set(conn, respect_fgc_limit=True)
    asset = _instrument(conn, "ACOES", "Emissor sem cotação")
    cdb = _instrument(conn, "RENDA_FIXA_CDB", "Emissor sem conglomerado", fgc_eligible=True)
    _buy(conn, asset)
    _buy(conn, cdb, payload={"curve_value_cents": 10_000})
    result = _simulate(conn, current_values_by_class_cents=None)
    assert result["total_before_cents"] is None and result["total_after_cents"] is None
    assert all(weight is None for weight in result["post_weights"].values())
    assert sum(_allocations(result).values()) == 0
    assert result["residual_cash_cents"] == 1_000_000
    assert {"PRICE_MISSING", "FGC_LIMIT_UNVERIFIED_AT_CLASS_LEVEL"} <= set(
        result["unverified_checks"]
    )
