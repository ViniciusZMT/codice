"""TC-034 and the tax core of TC-040: reconciliation, evidence and replay."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.storage.db import connect, get_db_revision
from pfo.storage.migrator import apply_migrations
from pfo.storage.staging_store import create_staging_draft
from pfo.wealth.instruments import create_custody_account, create_instrument
from pfo.wealth.ledger import record_event, reverse_event
from pfo.wealth.tax_engine import close_tax_month, darf_due_date
from pfo.wealth.tax_rules import (
    get_irrf_credits,
    get_loss_buckets,
    record_irrf_credit,
    record_loss_bucket,
    register_tax_rule,
)


@pytest.fixture
def bank(tmp_path: Path) -> Path:
    db = tmp_path / "pfo.db"
    with closing(connect(db)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
    return db


@pytest.fixture
def conn(bank: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(bank)) as connection:
        yield connection


def _instrument(
    conn: sqlite3.Connection,
    name: str,
    asset_class: str = "ACOES",
    *,
    issuer: str | None = None,
    currency: str = "BRL",
) -> str:
    return str(
        create_instrument(
            conn,
            asset_class=asset_class,
            name=name,
            issuer=issuer or name,
            currency=currency,
            tax_regime="RENDA_VARIAVEL",
        )["id"]
    )


def _broker(conn: sqlite3.Connection, name: str) -> str:
    return str(create_custody_account(conn, context_id="PF", broker_name=name)["id"])


def _event(
    conn: sqlite3.Connection,
    instrument: str,
    kind: str,
    day: str,
    qty: str = "0",
    gross: int = 0,
    *,
    custody: str | None = None,
    fees: int = 0,
    irrf: int = 0,
    status: str = "KNOWN",
    evidence: str | None = "fixture:nota",
    payload: dict[str, Any] | None = None,
    context: str = "PF",
) -> str:
    return str(
        record_event(
            conn,
            context_id=context,
            instrument_id=instrument,
            custody_id=custody,
            event_type=kind,
            trade_date=day,
            qty_decimal=qty,
            gross_cents=gross,
            fees_cents=fees,
            irrf_cents=irrf,
            evidence_ref=evidence,
            cost_status=status,
            payload=payload,
        )["id"]
    )


def _close(conn: sqlite3.Connection, month: str = "2026-01") -> dict[str, Any]:
    return close_tax_month(conn, context_id="PF", month_ref=month)


def _cli(bank: Path, **payload: Any) -> tuple[Any, int]:
    return dispatch(
        ["wealth", "tax", "close-month", "--db", str(bank), "--json", json.dumps(payload)]
    )


def _gold(conn: sqlite3.Connection) -> tuple[str, str, str]:
    a, b = _broker(conn, "Corretora A"), _broker(conn, "Corretora B")
    stock = _instrument(conn, "Ação", issuer="Mesmo pagador SA")
    stock_other_class = _instrument(conn, "Ação outra classe", issuer="Mesmo pagador SA")
    fund = _instrument(conn, "Fundo", "FIIS")
    _event(conn, stock, "BUY", "2025-11-18", "1000", 850_000, custody=a)
    _event(conn, stock, "BUY", "2025-11-19", "500", 900_000, custody=b)
    _event(conn, stock, "BONUS", "2025-12-01", "100", 100_000, custody=a, evidence="fixture:bonus")
    _event(conn, stock, "JCP", "2025-12-01", gross=10_000, payload={"payment_date": "2025-12-15"})
    _event(conn, stock, "JCP", "2025-12-01", gross=20_000, payload={"payment_date": "2026-01-15"})
    record_loss_bucket(
        conn,
        context_id="PF",
        bucket_type="SWING_ACTIONS",
        month_ref="2025-12",
        opening_cents=50_000,
        delta_cents=0,
        closing_cents=50_000,
    )
    _event(conn, stock, "BUY", "2026-01-14", "100", 100_000, fees=100, custody=a)
    mixed = _event(
        conn,
        stock,
        "SELL",
        "2026-01-14",
        "600",
        1_300_000,
        fees=600,
        irrf=400,
        custody=a,
        payload={"irrf_day_trade_cents": 300, "irrf_swing_cents": 100},
    )
    _event(conn, stock, "SELL", "2026-01-15", "500", 1_416_667, irrf=75, custody=b)
    _event(conn, fund, "BUY", "2026-01-09", "10", 100_000, custody=b)
    _event(conn, fund, "SELL", "2026-01-20", "10", 150_000, irrf=40, custody=b)
    _event(conn, stock, "DIVIDEND", "2026-01-16", gross=3_000_000)
    _event(conn, stock_other_class, "DIVIDEND", "2026-01-21", gross=2_000_100)
    return stock, fund, mixed


def test_tc034_and_tc040_exact_pieces_rules_and_idempotent_close(
    conn: sqlite3.Connection, bank: Path
) -> None:
    _, _, mixed = _gold(conn)
    dec = _close(conn, "2025-12")
    assert dec["status"] == "ISENTO"
    assert dec["memory_json"]["jcp"][0]["expected_irrf_cents"] == 1500
    assert dec["memory_json"]["jcp"][0]["rate_decimal"] == "0.15"

    result, exit_code = _cli(bank, context="PF", month_ref="2026-01")
    assert exit_code == 0 and result.contract_version == "5.0"
    first = result.data
    assert first["status"] == "FECHADO" and first["tax_due_cents"] == 200_430
    assert first["darf_code"] == "6015" and first["due_date"] == "2026-02-27"
    assert first["rules_version"] == "v3.0-br-2026.1" and not first["pending_reasons"]
    memory = first["memory_json"]
    assert memory["stock_exemption"] == {
        "gross_sales_cents": 2_500_000,
        "threshold_cents": 2_000_000,
        "within_limit": False,
        "exempt_gain_cents": 0,
    }
    parts = {item["mode"]: item for item in memory["trades"] if item["event_id"] == mixed}
    day, swing = parts["DAY_TRADE"], parts["SWING"]
    assert (day["qty_decimal"], day["gross_cents"], day["fees_cents"], day["cost_basis_cents"]) == (
        "100",
        216_667,
        100,
        100_100,
    )
    assert (
        swing["qty_decimal"],
        swing["gross_cents"],
        swing["fees_cents"],
        swing["cost_basis_cents"],
    ) == ("500", 1_083_333, 500, 431_818)
    assert memory["buckets"]["SWING_ACTIONS"]["loss_compensated_cents"] == 50_000
    assert {basket: item["irrf_consumed_cents"] for basket, item in memory["buckets"].items()} == {
        "SWING_ACTIONS": 175,
        "DAY_TRADE": 300,
        "FII": 40,
    }
    assert memory["jcp"][0]["expected_irrf_cents"] == 3500
    assert memory["jcp"][0]["rate_decimal"] == "0.175"
    [alert] = memory["dividend_alerts"]
    assert (alert["gross_cents"], alert["regulation_status"], alert["included_in_darf"]) == (
        5_000_100,
        "DRAFT_PENDING_REGULATION",
        False,
    )
    losses = get_loss_buckets(conn, context_id="PF")
    credits = get_irrf_credits(conn, context_id="PF")
    assert len(credits) == 3 and sum(c["consumed_cents"] for c in credits) == 515
    assert len([credit for credit in credits if credit["source_event_id"] == mixed]) == 1
    revision = get_db_revision(conn)
    assert _close(conn) == first
    assert get_loss_buckets(conn, context_id="PF") == losses
    assert get_irrf_credits(conn, context_id="PF") == credits
    assert get_db_revision(conn) == revision


def test_weighted_partial_buys_keep_remaining_cost_and_do_not_cross_brokers(
    conn: sqlite3.Connection,
) -> None:
    asset = _instrument(conn, "Posição parcial")
    a, b = _broker(conn, "A"), _broker(conn, "B")
    _event(conn, asset, "BUY", "2025-12-01", "1", 7_000, custody=b)
    _event(conn, asset, "BUY", "2026-01-08", "2", 20_000, custody=a)
    _event(conn, asset, "BUY", "2026-01-08", "2", 40_000, custody=a, fees=400)
    intraday = _event(conn, asset, "SELL", "2026-01-08", "1", 22_000, custody=a)
    other = _event(conn, asset, "SELL", "2026-01-08", "1", 9_000, custody=b)
    leftover = _event(conn, asset, "SELL", "2026-01-09", "3", 70_000, custody=a)
    result = _close(conn)
    assert result["status"] == "FECHADO" and result["tax_due_cents"] == 1380
    by_event = {trade["event_id"]: trade for trade in result["memory_json"]["trades"]}
    assert by_event[intraday]["cost_basis_cents"] == 15_100
    assert by_event[other]["mode"] == "SWING" and by_event[other]["cost_basis_cents"] == 7000
    assert by_event[leftover]["cost_basis_cents"] == 45_300


def test_evidence_loss_after_close_returns_pending_without_touching_prior_effects(
    conn: sqlite3.Connection,
) -> None:
    stock, _, mixed = _gold(conn)
    complete = _close(conn)
    assert complete["status"] == "FECHADO"
    credits, losses = (
        get_irrf_credits(conn, context_id="PF"),
        get_loss_buckets(conn, context_id="PF"),
    )
    sale = conn.execute(
        "SELECT custody_id FROM investment_events WHERE id = ?", (mixed,)
    ).fetchone()
    reverse_event(conn, context_id="PF", event_id=mixed, trade_date="2026-01-14")
    missing = _event(
        conn,
        stock,
        "SELL",
        "2026-01-14",
        "600",
        1_300_000,
        custody=sale["custody_id"],
        fees=600,
        evidence=None,
    )
    pending = _close(conn)
    assert pending["status"] == "PENDENTE" and pending["tax_due_cents"] is None
    assert pending["darf_code"] is None and pending["due_date"] is None
    assert any(
        reason["code"] == "MISSING_EVIDENCE" and reason["event_id"] == missing
        for reason in pending["pending_reasons"]
    )
    assert all(
        bucket["tax_due_cents"] is None for bucket in pending["memory_json"]["buckets"].values()
    )
    assert _close(conn) == pending
    assert get_irrf_credits(conn, context_id="PF") == credits
    assert get_loss_buckets(conn, context_id="PF") == losses


@pytest.mark.parametrize(
    ("issue", "reason"),
    [
        ("unknown", "COST_UNKNOWN"),
        ("zero-buy-cost", "COST_UNKNOWN"),
        ("pending-proof", "PENDING_PROOF"),
        ("oversold", "INSUFFICIENT_QUANTITY"),
        ("draft", "PENDING_WEALTH_DRAFT"),
        ("historic-bonus", "MISSING_EVIDENCE"),
        ("ambiguous-irrf", "AMBIGUOUS_IRRF_MODALITY"),
        ("unknown-broker", "MISSING_INTERMEDIARY"),
    ],
)
def test_fiscal_gold_rule_fails_closed_on_material_incompleteness(
    conn: sqlite3.Connection, issue: str, reason: str
) -> None:
    asset = _instrument(conn, "Ação")
    broker = None if issue == "unknown-broker" else _broker(conn, "A")
    _event(
        conn,
        asset,
        "BUY",
        "2025-12-01",
        "2",
        0 if issue == "zero-buy-cost" else 7_000,
        custody=broker,
        status={"unknown": "COST_UNKNOWN", "pending-proof": "PENDING_PROOF"}.get(issue, "KNOWN"),
    )
    if issue == "historic-bonus":
        _event(conn, asset, "BONUS", "2025-12-02", "1", 100, custody=broker, evidence=None)
    if issue in ("ambiguous-irrf", "unknown-broker"):
        _event(conn, asset, "BUY", "2026-01-18", "1", 3_500, custody=broker)
    if issue == "draft":
        create_staging_draft(
            conn,
            context_id="PF",
            origin="CSV",
            target_domain="WEALTH",
            payload={"event_type": "SELL", "trade_date": "2026-01-18", "instrument_id": asset},
        )
    _event(
        conn,
        asset,
        "SELL",
        "2026-01-18",
        "5" if issue == "oversold" else "2",
        2_100_000,
        custody=broker,
        irrf=9,
    )
    pending = _close(conn)
    assert pending["status"] == "PENDENTE" and pending["tax_due_cents"] is None
    assert pending["darf_code"] is None and pending["due_date"] is None
    assert reason in {r["code"] for r in pending["pending_reasons"]}
    assert get_irrf_credits(conn, context_id="PF") == []
    assert get_loss_buckets(conn, context_id="PF") == []
    assert conn.execute("SELECT tax_due_cents FROM tax_monthly_closings").fetchone()[0] is None


def test_documentary_evidence_cannot_be_disabled_and_pending_preserves_prior_credits(
    conn: sqlite3.Connection,
    bank: Path,
) -> None:
    asset = _instrument(conn, "Ação com custo conhecido")
    broker = _broker(conn, "Intermediário de teste")
    _event(conn, asset, "BUY", "2025-12-01", "2", 100_000, custody=broker)
    sale = _event(
        conn, asset, "SELL", "2026-01-18", "1", 2_100_000, custody=broker, irrf=35, evidence=None
    )
    record_loss_bucket(
        conn,
        context_id="PF",
        bucket_type="SWING_ACTIONS",
        month_ref="2025-12",
        opening_cents=0,
        delta_cents=500,
        closing_cents=500,
    )
    record_irrf_credit(
        conn, context_id="PF", month_ref="2026-01", amount_cents=35, source_event_id=sale
    )
    before = (get_loss_buckets(conn, context_id="PF"), get_irrf_credits(conn, context_id="PF"))
    revision = get_db_revision(conn)
    response, exit_code = dispatch(
        [
            "wealth",
            "tax",
            "close-month",
            "--db",
            str(bank),
            "--json",
            json.dumps({"context_id": "PF", "month_ref": "2026-01", "require_evidence": False}),
        ]
    )
    assert (
        exit_code != 0 and response.error is not None and response.error.code == "VALIDATION_ERROR"
    )
    assert get_db_revision(conn) == revision
    assert conn.execute("SELECT COUNT(*) FROM tax_monthly_closings").fetchone()[0] == 0
    pending = _close(conn)
    assert pending["status"] == "PENDENTE" and pending["tax_due_cents"] is None
    assert pending["due_date"] is None and pending["darf_code"] is None
    assert any(
        reason["code"] == "MISSING_EVIDENCE" and reason["event_id"] == sale
        for reason in pending["pending_reasons"]
    )
    assert pending["memory_json"]["trades"][0]["cost_basis_cents"] == 50_000
    assert pending["memory_json"]["irrf_allocations"] == []
    assert (
        get_loss_buckets(conn, context_id="PF"),
        get_irrf_credits(conn, context_id="PF"),
    ) == before
    assert before[1][0]["consumed_cents"] == 0


def test_within_limit_stock_gain_is_exempt_but_etfs_are_taxed(conn: sqlite3.Connection) -> None:
    asset = _instrument(conn, "Ação")
    etf = _instrument(conn, "ETF", "ETF_ACOES")
    record_loss_bucket(
        conn,
        context_id="PF",
        bucket_type="SWING_ACTIONS",
        month_ref="2025-12",
        opening_cents=5000,
        delta_cents=0,
        closing_cents=5000,
    )
    for instrument, cost, gross in ((asset, 100_000, 2_000_000), (etf, 100_000, 110_000)):
        _event(conn, instrument, "BUY", "2025-12-01", "2", cost)
        _event(conn, instrument, "SELL", "2026-01-15", "2", gross)
    close = _close(conn)
    assert close["status"] == "FECHADO" and close["tax_due_cents"] == 750
    memory = close["memory_json"]
    assert memory["stock_exemption"]["exempt_gain_cents"] == 1_900_000
    assert memory["buckets"]["SWING_ACTIONS"]["loss_compensated_cents"] == 5000
    assert memory["buckets"]["SWING_ACTIONS"]["net_gain_cents"] == 10_000


def test_exempt_only_month_does_not_spend_loss_or_issue_darf(conn: sqlite3.Connection) -> None:
    asset = _instrument(conn, "Ação")
    record_loss_bucket(
        conn,
        context_id="PF",
        bucket_type="SWING_ACTIONS",
        month_ref="2025-12",
        opening_cents=500,
        delta_cents=0,
        closing_cents=500,
    )
    _event(conn, asset, "BUY", "2025-12-01", "2", 8000)
    _event(conn, asset, "SELL", "2026-01-15", "2", 9000)
    close = _close(conn)
    assert (close["status"], close["tax_due_cents"], close["darf_code"], close["due_date"]) == (
        "ISENTO",
        0,
        None,
        None,
    )
    assert close["memory_json"]["buckets"]["SWING_ACTIONS"]["closing_cents"] == 500


def test_current_rule_and_seeded_loss_are_applied_once_in_the_correct_basket(
    conn: sqlite3.Connection,
) -> None:
    stock = _instrument(conn, "Ação com perda")
    fund = _instrument(conn, "FII com ganho", "FIIS")
    register_tax_rule(
        conn,
        version="fixture-v2",
        asset_scope="FII_DISPOSAL",
        trigger_event="SELL",
        legal_ref="Fixture, sem efeito fiscal real",
        effective_from="2027-01-01",
        params={"rate_decimal": "0.25", "exemption_sales_cents": 0, "darf_code": "6015"},
    )
    record_loss_bucket(
        conn,
        context_id="PF",
        bucket_type="SWING_ACTIONS",
        month_ref="2027-01",
        opening_cents=15,
        delta_cents=0,
        closing_cents=15,
    )
    _event(conn, stock, "BUY", "2026-12-01", "1", 10_000)
    _event(conn, stock, "SELL", "2027-01-15", "1", 8000)
    _event(conn, fund, "BUY", "2026-12-01", "1", 100_000)
    _event(conn, fund, "SELL", "2027-01-15", "1", 101_400)
    result = _close(conn, "2027-01")
    assert result["tax_due_cents"] == 350 and "fixture-v2" in result["rules_version"]
    buckets = result["memory_json"]["buckets"]
    assert buckets["SWING_ACTIONS"]["closing_cents"] == 2015
    assert buckets["FII"]["loss_compensated_cents"] == 0
    assert _close(conn, "2027-01") == result


def test_cripto_exterior_and_pj_have_no_automatic_tax(conn: sqlite3.Connection, bank: Path) -> None:
    classes = ("CRIPTO", "EXTERIOR", "ETF_EXTERIOR", "PREVIDENCIA")
    for label in classes:
        asset = _instrument(conn, label, label)
        _event(conn, asset, "SELL", "2026-01-15", "2", 1_000_000, irrf=100, evidence=None)
        _event(conn, asset, "SELL", "2026-01-15", "2", 8_000_000, context="PJ")
    create_staging_draft(
        conn,
        context_id="PJ",
        origin="CSV",
        target_domain="WEALTH",
        payload={"trade_date": "2026-01-18"},
    )
    foreign_stock = _instrument(conn, "Ação denominada em USD", currency="USD")
    _event(conn, foreign_stock, "SELL", "2026-01-15", "2", 1_000_000, evidence=None)
    result = _close(conn)
    assert result["status"] == "ISENTO" and result["tax_due_cents"] == 0
    assert {item["asset_class"] for item in result["out_of_scope_items"]} == set(classes) | {
        "ACOES"
    }
    assert any(
        item["asset_class"] == "ACOES" and item["currency"] == "USD"
        for item in result["out_of_scope_items"]
    )
    assert {item["status"] for item in result["out_of_scope_items"]} == {"OUT_OF_AUTO_TAX_SCOPE"}
    assert get_irrf_credits(conn, context_id="PF") == []
    pj, exit_code = _cli(bank, context="PJ", month_ref="2026-01")
    assert exit_code != 0 and pj.error.code == "VALIDATION_ERROR"
    assert pj.error.details["code"] == "OUT_OF_AUTO_TAX_SCOPE"
    assert conn.execute("SELECT COUNT(*) FROM tax_monthly_closings").fetchone()[0] == 1


def test_carry_day_credit_only_same_year_and_never_to_swing(conn: sqlite3.Connection) -> None:
    asset, broker = _instrument(conn, "Ação"), _broker(conn, "A")
    _event(conn, asset, "BUY", "2025-11-03", "1", 5_000, custody=broker)
    _event(conn, asset, "SELL", "2025-11-03", "1", 10_000, custody=broker, irrf=2000)
    assert _close(conn, "2025-11")["tax_due_cents"] == 0
    _event(conn, asset, "BUY", "2025-12-01", "1", 10_000, custody=broker)
    _event(conn, asset, "SELL", "2025-12-01", "1", 10_500, custody=broker)
    _event(conn, asset, "BUY", "2025-12-03", "1", 130_000, custody=broker)
    _event(conn, asset, "SELL", "2025-12-04", "1", 2_100_000, custody=broker)
    dec = _close(conn, "2025-12")
    assert dec["memory_json"]["buckets"]["DAY_TRADE"]["irrf_consumed_cents"] == 100
    assert dec["memory_json"]["buckets"]["SWING_ACTIONS"]["irrf_consumed_cents"] == 0
    _event(conn, asset, "BUY", "2026-01-02", "1", 10_000, custody=broker)
    _event(conn, asset, "SELL", "2026-01-02", "1", 15_000, custody=broker)
    assert _close(conn)["tax_due_cents"] == 1000
    assert get_irrf_credits(conn, context_id="PF")[0]["available_cents"] == 900


def test_two_concurrent_closings_share_one_snapshot(conn: sqlite3.Connection, bank: Path) -> None:
    _gold(conn)
    gate = Barrier(2, timeout=10)

    def calculate() -> dict[str, Any]:
        with closing(connect(bank)) as another:
            gate.wait()
            return _close(another)

    with ThreadPoolExecutor(max_workers=2) as executor:
        a = executor.submit(calculate)
        b = executor.submit(calculate)
        assert a.result(timeout=20) == b.result(timeout=20)
    assert conn.execute("SELECT COUNT(*) FROM tax_monthly_closings").fetchone()[0] == 1
    assert sum(c["consumed_cents"] for c in get_irrf_credits(conn, context_id="PF")) == 515


@pytest.mark.parametrize(
    ("month", "due"),
    [("2018-02", "2018-03-29"), ("2026-01", "2026-02-27"), ("2026-11", "2026-12-30")],
)
def test_darf_uses_holidays_weekends_and_banking_year_end(month: str, due: str) -> None:
    assert darf_due_date(month) == due
