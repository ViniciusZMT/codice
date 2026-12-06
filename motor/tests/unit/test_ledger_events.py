"""TC-031/TC-032: append-only investment ledger with exact units and basis."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.finance.staging import approve_staging_draft, create_categorized_staging_draft
from pfo.storage.db import connect, get_db_revision
from pfo.storage.migrator import apply_migrations
from pfo.wealth import ledger
from pfo.wealth.instruments import add_instrument_alias, create_custody_account, create_instrument
from pfo.wealth.ledger import get_positions, rebuild_positions, record_event, reverse_event


@pytest.fixture
def bank(tmp_path: Path) -> Path:
    path = tmp_path / "investments.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
    return path


@pytest.fixture
def conn(bank: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(bank)) as conn:
        yield conn


def _asset(conn: sqlite3.Connection, name: str = "Acme", asset_class: str = "ACOES") -> str:
    regime = {
        "ACOES": "RENDA_VARIAVEL",
        "FIIS": "FII",
        "CRIPTO": "CRIPTO",
        "TESOURO_DIRETO": "REGRESSIVO_RF",
    }[asset_class]
    item = create_instrument(
        conn, name=name, asset_class=asset_class, issuer="Emissor sintético", tax_regime=regime
    )
    return item["id"]


def _event(
    conn: sqlite3.Connection,
    asset: str,
    kind: str,
    day: int,
    **fields: Any,
) -> dict[str, Any]:
    args = {"context_id": "PF", **fields}
    return record_event(
        conn, instrument_id=asset, event_type=kind, trade_date=f"2026-01-{day:02}", **args
    )


def _position(conn: sqlite3.Connection, asset: str, **filters: Any) -> dict[str, Any]:
    return get_positions(conn, context_id="PF", instrument_id=asset, **filters)["positions"][0]


def test_tc031_alias_split_bonus_fii_and_historical_reversal(conn: sqlite3.Connection) -> None:
    asset = _asset(conn)
    add_instrument_alias(
        conn, instrument_id=asset, ticker="OLD3", valid_from="2025-01-01", valid_to="2026-01-01"
    )
    add_instrument_alias(conn, instrument_id=asset, ticker="NEW3", valid_from="2026-01-02")
    original = record_event(
        conn,
        context_id="PF",
        ticker="OLD3",
        event_type="BUY",
        trade_date="2026-01-01",
        qty_decimal="100",
        gross_cents=200_000,
    )
    assert original["instrument_id"] == asset
    split = record_event(
        conn,
        context_id="PF",
        ticker="NEW3",
        event_type="SPLIT",
        trade_date="2026-01-02",
        payload={"ratio": "2"},
    )
    assert split["position_snapshot"]["qty_decimal"] == "200"
    assert split["position_snapshot"]["cost_total_cents"] == 200_000
    bonus = _event(conn, asset, "BONUS", 3, qty_decimal="20", unit_price_decimal="8")
    assert bonus["position_snapshot"]["qty_decimal"] == "220"
    assert bonus["position_snapshot"]["cost_total_cents"] == 216_000

    fii = _asset(conn, "Fundo", "FIIS")
    _event(conn, fii, "BUY", 1, qty_decimal="10", gross_cents=30_000)
    amortization = _event(conn, fii, "FII_AMORTIZATION", 4, gross_cents=2_500)
    assert amortization["position_snapshot"]["cost_total_cents"] == 27_500
    baseline = [
        tuple(row) for row in conn.execute("SELECT * FROM investment_events ORDER BY rowid")
    ]
    revision = get_db_revision(conn)

    def deny_mutation(action: int, table: str | None, *_: Any) -> int:
        if table == "investment_events" and action in {
            sqlite3.SQLITE_UPDATE,
            sqlite3.SQLITE_DELETE,
        }:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(deny_mutation)
    undone = reverse_event(
        conn,
        context_id="PF",
        event_id=bonus["event_id"],
        reason="Cancelamento",
        trade_date="2026-01-05",
    )
    assert undone["reverses_event_id"] == bonus["event_id"]
    assert undone["position_snapshot"]["qty_decimal"] == "200"
    assert undone["position_snapshot"]["cost_total_cents"] == 200_000
    assert _position(conn, asset, as_of_date="2026-01-04")["cost_total_cents"] == 216_000
    assert _position(conn, asset, as_of_date="2026-01-05")["cost_total_cents"] == 200_000
    assert [tuple(row) for row in conn.execute("SELECT * FROM investment_events ORDER BY rowid")][
        :-1
    ] == baseline
    assert get_db_revision(conn) == revision + 1
    assert (
        conn.execute(
            "SELECT entity_type FROM audit_logs WHERE id = ?", (undone["audit_id"],)
        ).fetchone()[0]
        == "investment_events"
    )
    for event in (bonus, undone):
        with pytest.raises(PfoError, match="revertido"):
            reverse_event(conn, context_id="PF", event_id=event["id"])
    assert get_db_revision(conn) == revision + 1


def test_tc032_unknown_opening_and_exact_partial_then_full_disposal(
    conn: sqlite3.Connection,
) -> None:
    legacy = _asset(conn, "Abertura sem comprovante")
    # Required SQLite fields are placeholders in the migrated row, not a zero position.
    conn.execute(
        """
        INSERT INTO investment_events (
            id, context_id, instrument_id, event_type, trade_date, qty_decimal, gross_cents,
            cost_status, payload_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "iev_legacy:0:fixture",
            "PF",
            legacy,
            "TRANSFER_IN",
            "2026-01-01",
            "0",
            0,
            "COST_UNKNOWN",
            '{"quantity_unknown":true}',
            "2026-01-01T00:00:00Z",
        ),
    )
    unknown = _position(conn, legacy)
    assert unknown["qty_decimal"] is None and unknown["quantity_unknown"] is True
    assert unknown["cost_status"] == "COST_UNKNOWN" and unknown["cost_total_cents"] is None
    _event(conn, legacy, "SELL", 4, qty_decimal=1, gross_cents=1_000)
    disposed_unknown = rebuild_positions(conn, context_id="PF", instrument_id=legacy)[
        "realized_disposals"
    ][0]
    assert disposed_unknown["cost_basis_cents"] is None
    assert disposed_unknown["gain_loss_cents"] is None

    asset = _asset(conn)
    # Arrive out of order. Once the earlier purchase is evidenced, replay supplies
    # the correct acquisition cost to the existing disposal without editing it.
    initial_sale = _event(
        conn, asset, "SELL", 3, qty_decimal="1", gross_cents=4_500, fees_cents=30, irrf_cents=7
    )
    assert initial_sale["position_snapshot"]["cost_total_cents"] is None
    _event(conn, asset, "BUY", 2, qty_decimal="3", gross_cents=9_990, fees_cents=10)
    current = rebuild_positions(conn, context_id="PF", instrument_id=asset)
    assert current["positions"][0]["cost_total_cents"] == 6_667
    realized = current["realized_events"][0]
    assert realized["event_id"] == initial_sale["event_id"]
    assert realized["qty_sold"] == "1"
    assert realized["cost_basis_cents"] == 3_333
    assert realized["gain_loss_cents"] == 1_137
    assert realized["irrf_cents"] == 7
    _event(conn, asset, "SELL", 5, qty_decimal="2", gross_cents=9_000)
    closed = rebuild_positions(conn, context_id="PF", instrument_id=asset)
    assert [event["cost_basis_cents"] for event in closed["realized_disposals"]] == [3_333, 6_667]
    assert closed["positions"][0]["qty_decimal"] == "0"
    assert closed["positions"][0]["cost_total_cents"] == 0
    assert closed["positions"][0]["avg_unit_cost_decimal"] is None


def test_fractional_units_and_exact_half_even_ties(conn: sqlite3.Connection) -> None:
    crypto = _asset(conn, "Cripto", "CRIPTO")
    _event(
        conn,
        crypto,
        "BUY",
        1,
        qty_decimal=Decimal("0.12345678"),
        unit_price_decimal=Decimal("11.000000001"),
        gross_cents=3,
    )
    _event(conn, crypto, "SELL", 2, qty_decimal="0.06172839", gross_cents=2)
    result = rebuild_positions(conn, context_id="PF")
    assert result["realized_disposals"][0]["cost_basis_cents"] == 2
    assert result["positions"][0]["qty_decimal"] == "0.06172839"
    assert result["positions"][0]["cost_total_cents"] == 1
    # A Decimal far below a half-cent still rounds down, even at a high scale.
    other = _asset(conn, "Cripto B", "CRIPTO")
    _event(conn, other, "BUY", 1, qty_decimal="1", gross_cents=3)
    _event(conn, other, "SELL", 2, qty_decimal="0.499999999999999999999999", gross_cents=3)
    assert (
        rebuild_positions(conn, context_id="PF", instrument_id=other)["realized_disposals"][0][
            "cost_basis_cents"
        ]
        == 1
    )


def test_equal_trade_date_and_timestamp_use_append_order(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 1, 1, tzinfo=UTC)

    monkeypatch.setattr(ledger, "datetime", FixedDatetime)
    asset = _asset(conn)
    first = _event(conn, asset, "BUY", 1, qty_decimal=2, gross_cents=3_000)
    second = _event(conn, asset, "SELL", 1, qty_decimal=1, gross_cents=2_000)
    assert first["created_at"] == second["created_at"]
    assert first["event_id"] < second["event_id"]
    assert second["position_snapshot"]["cost_total_cents"] == 1_500


def test_inplit_fraction_auction_and_separate_income(conn: sqlite3.Connection) -> None:
    asset = _asset(conn)
    _event(conn, asset, "BUY", 1, qty_decimal="105", gross_cents=10_500)
    _event(
        conn,
        asset,
        "INPLIT",
        2,
        qty_decimal="10",
        payload={
            "fraction_qty_decimal": "0.5",
            "auction_proceeds_cents": 650,
            "retain_fractions": False,
        },
    )
    _event(
        conn,
        asset,
        "DIVIDEND",
        3,
        gross_cents=700,
        payload={
            "ex_date": "2026-01-03",
            "payment_date": "2026-02-01",
        },
    )
    _event(
        conn,
        asset,
        "JCP",
        4,
        gross_cents=800,
        irrf_cents=120,
        payload={
            "ex_date": "2026-01-04",
            "payment_date": "2026-02-02",
        },
    )
    result = get_positions(conn, context_id="PF")
    assert result["positions"][0]["qty_decimal"] == "10"
    assert result["positions"][0]["cost_total_cents"] == 10_000
    [auction] = result["realized_disposals"]
    assert (auction["qty_sold"], auction["cost_basis_cents"], auction["gain_loss_cents"]) == (
        "0.5",
        500,
        150,
    )
    assert auction["disposal_kind"] == "FRACTION_AUCTION"
    assert [
        (item["event_type"], item["ex_date"], item["payment_date"], item["irrf_cents"])
        for item in result["income_events"]
    ] == [
        ("DIVIDEND", "2026-01-03", "2026-02-01", 0),
        ("JCP", "2026-01-04", "2026-02-02", 120),
    ]


@pytest.mark.parametrize("early_in", [False, True])
def test_paired_transfer_preserves_basis_in_and_out_of_custody(
    conn: sqlite3.Connection, early_in: bool
) -> None:
    asset = _asset(conn)
    source = create_custody_account(conn, context_id="PF", broker_name="Origem")["id"]
    destination = create_custody_account(conn, context_id="PF", broker_name="Destino")["id"]
    _event(conn, asset, "BUY", 1, custody_id=source, qty_decimal=10, gross_cents=10_000)
    out_day, in_day = (3, 2) if early_in else (2, 3)
    _event(
        conn,
        asset,
        "TRANSFER_OUT",
        out_day,
        custody_id=source,
        qty_decimal=3,
        payload={"same_titularity": True, "transfer_id": "sintetica-1"},
    )
    if not early_in:
        transit = _position(conn, asset)
        assert transit["cost_total_cents"] == 10_000
        assert (
            next(bucket for bucket in transit["by_custody"] if bucket["in_transit"])[
                "cost_total_cents"
            ]
            == 3_000
        )
    _event(
        conn,
        asset,
        "TRANSFER_IN",
        in_day,
        custody_id=destination,
        qty_decimal=3,
        gross_cents=432,
        payload={"transfer_id": "sintetica-1"},
    )
    result = rebuild_positions(conn, context_id="PF")
    [position] = result["positions"]
    assert position["qty_decimal"] == "10" and position["cost_total_cents"] == 10_000
    assert {
        bucket["custody_id"]: bucket["cost_total_cents"] for bucket in position["by_custody"]
    } == {
        source: 7_000,
        destination: 3_000,
    }
    assert result["realized_events"] == []


def test_wealth_events_preserve_cost_and_separate_proceeds(conn: sqlite3.Connection) -> None:
    asset, destination = _asset(conn), _asset(conn, "Nova ação")
    _event(conn, asset, "BUY", 1, qty_decimal=100, gross_cents=100_000)
    _event(conn, asset, "SUBSCRIPTION", 2, qty_decimal=10, gross_cents=8_000, fees_cents=100)
    _event(conn, asset, "RIGHTS_SELL", 3, qty_decimal=5, gross_cents=1_000, fees_cents=23)
    assert _position(conn, asset)["cost_total_cents"] == 108_100
    _event(
        conn,
        asset,
        "CORPORATE_REORG",
        4,
        payload={
            "target_instrument_id": destination,
            "source_qty_after_decimal": "80",
            "ratio": "2",
            "allocated_cost_cents": 40_000,
        },
    )
    assert _position(conn, asset)["cost_total_cents"] == 68_100
    assert _position(conn, destination)["qty_decimal"] == "60"
    # An instrument filter still accounts for the source leg of cross-asset operations.
    assert _position(conn, destination)["cost_total_cents"] == 40_000
    _event(conn, destination, "CORPORATE_REORG", 5, payload={"cost_factor": "0.9"})
    assert _position(conn, destination)["cost_total_cents"] == 36_000
    _event(conn, destination, "CORPORATE_REORG", 6, cost_status="PENDING_PROOF")
    assert _position(conn, destination)["cost_status"] == "PENDING_PROOF"
    assert _position(conn, destination)["cost_total_cents"] is None
    [rights] = rebuild_positions(conn, context_id="PF")["realized_disposals"]
    assert rights["event_type"] == "RIGHTS_SELL" and rights["gain_loss_cents"] == 977

    fii = _asset(conn, "Fundo imobiliário", "FIIS")
    _event(conn, fii, "BUY", 1, qty_decimal=10, gross_cents=2_000)
    _event(conn, fii, "FII_AMORTIZATION", 2, gross_cents=2_500)
    _event(conn, fii, "FII_AMORTIZATION", 3, gross_cents=300, cost_status="PENDING_PROOF")
    amortizations = rebuild_positions(conn, context_id="PF", instrument_id=fii)[
        "amortization_events"
    ]
    assert amortizations[0]["amortization_excess_cents"] == 500
    assert amortizations[1]["amortization_excess_cents"] is None
    assert _position(conn, fii, as_of_date="2026-01-02")["cost_total_cents"] == 0
    assert _position(conn, fii)["cost_status"] == "PENDING_PROOF"

    fixed = _asset(conn, "Título", "TESOURO_DIRETO")
    _event(conn, fixed, "BUY", 1, qty_decimal=10, gross_cents=10_000)
    _event(conn, fixed, "REDEMPTION", 2, qty_decimal=3, gross_cents=3_500, irrf_cents=100)
    _event(conn, fixed, "INTEREST", 3, gross_cents=250)
    redemption = rebuild_positions(conn, context_id="PF", instrument_id=fixed)
    assert redemption["positions"][0]["cost_total_cents"] == 7_000
    assert redemption["realized_disposals"][0]["irrf_cents"] == 100
    assert redemption["income_events"][0]["event_type"] == "INTEREST"


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("gross_cents", 100.0),
        ("gross_cents", True),
        ("fees_cents", False),
        ("irrf_cents", 1.0),
        ("qty_decimal", 1.0),
        ("qty_decimal", True),
        ("qty_decimal", "1e9999"),
        ("unit_price_decimal", 1.0),
        ("unit_price_decimal", False),
        ("unit_price_decimal", "NaN"),
        ("payload", {"metadata": [{"price": 1.0}]}),
        ("payload", {"extra_cents": True}),
    ],
)
def test_record_rejects_ambiguous_numeric_values_atomically(
    conn: sqlite3.Connection, field: str, bad: Any
) -> None:
    asset = _asset(conn)
    revision = get_db_revision(conn)
    with pytest.raises(PfoError) as err:
        _event(conn, asset, "BUY", 1, **{"qty_decimal": "1", **{field: bad}})
    assert err.value.code == "VALIDATION_ERROR"
    assert get_db_revision(conn) == revision
    assert conn.execute("SELECT COUNT(*) FROM investment_events").fetchone()[0] == 0


def test_context_isolation_for_custody_positions_and_reversal(conn: sqlite3.Connection) -> None:
    asset = _asset(conn)
    pf = create_custody_account(conn, context_id="PF", broker_name="Corretora")["id"]
    pj = create_custody_account(conn, context_id="PJ", broker_name="Corretora")["id"]
    original = _event(conn, asset, "BUY", 1, qty_decimal=1, gross_cents=100, custody_id=pf)
    _event(conn, asset, "BUY", 1, context_id="PJ", qty_decimal=2, gross_cents=300, custody_id=pj)
    revision = get_db_revision(conn)
    with pytest.raises(PfoError) as denied:
        _event(conn, asset, "BUY", 1, qty_decimal=10, gross_cents=100, custody_id=pj)
    assert denied.value.code == "NOT_FOUND"
    with pytest.raises(PfoError) as denied:
        reverse_event(conn, context_id="PJ", event_id=original["event_id"])
    assert denied.value.code == "NOT_FOUND"
    assert get_db_revision(conn) == revision
    assert get_positions(conn, context_id="PF")["positions"][0]["qty_decimal"] == "1"
    assert get_positions(conn, context_id="PJ")["positions"][0]["qty_decimal"] == "2"


def test_cli_wealth_draft_and_ledger_contract(bank: Path, conn: sqlite3.Connection) -> None:
    asset = _asset(conn)

    def cli(*args: str, payload: dict[str, Any]) -> tuple[Any, int]:
        return dispatch([*args, "--db", str(bank), "--json", json.dumps(payload)])

    event = {
        "instrument_id": asset,
        "event_type": "BUY",
        "trade_date": "2026-01-05",
        "qty_decimal": "2.25",
        "gross_cents": 2_250,
    }
    draft, code = cli(
        "staging",
        "create",
        payload={
            "context_id": "PF",
            "origin": "B3_CSV",
            "target_domain": "WEALTH",
            "payload": event,
        },
    )
    assert code == 0 and draft.data["status"] == "PENDENTE_CONFIRMACAO"
    params = {"draft_id": draft.data["id"]}
    revision = get_db_revision(conn)
    assert conn.execute("SELECT COUNT(*) FROM investment_events").fetchone()[0] == 0
    command = ("staging", "approve", "--idempotency-key", "fixture-wealth")
    challenge, required = cli(*command, payload=params)
    assert required == 6 and challenge.error.code == "CONFIRMATION_REQUIRED"
    token = challenge.error.details["confirm_token"]
    approved, code = cli(*command, "--confirm-token", token, payload=params)
    assert code == 0 and approved.data["cascade_impact"]["entity_type"] == "investment_event"
    assert get_db_revision(conn) == revision + 1
    event_id = approved.data["created_entity_id"]
    retry, code = cli(*command, "--confirm-token", token, payload=params)
    assert code == 0 and retry.data["created_entity_id"] == event_id
    assert conn.execute("SELECT COUNT(*) FROM investment_events").fetchone()[0] == 1

    direct, code = cli(
        "wealth",
        "ledger",
        "record",
        payload={
            **event,
            "context": "PF",
            "trade_date": "2026-01-06",
        },
    )
    assert code == 0 and direct.data["position_snapshot"]["qty_decimal"] == "4.5"
    bad, code = cli(
        "wealth",
        "ledger",
        "record",
        payload={
            **event,
            "context": "PF",
            "qty_decimal": 2.25,
        },
    )
    assert code != 0 and bad.error.code == "VALIDATION_ERROR"
    for verb in ("positions", "rebuild"):
        show, code = cli(
            "wealth",
            "ledger",
            verb,
            payload={
                "context": "PF",
                "as_of_date": "2026-01-05",
            },
        )
        assert code == 0 and show.data["positions"][0]["cost_total_cents"] == 2_250
    revoked, code = cli(
        "wealth", "ledger", "reverse", payload={"context": "PF", "event_id": event_id}
    )
    assert code == 0 and revoked.data["reverses_event_id"] == event_id
    assert revoked.data["position_snapshot"]["qty_decimal"] == "2.25"


def test_invalid_wealth_promotion_rolls_back_claim_and_keeps_confirmation_unused(
    conn: sqlite3.Connection,
) -> None:
    asset = _asset(conn)
    draft = create_categorized_staging_draft(
        conn,
        context_id="PF",
        origin="B3_CSV",
        target_domain="WEALTH",
        payload={
            "instrument_id": asset,
            "event_type": "BUY",
            "trade_date": "2026-01-01",
            "qty_decimal": True,
            "gross_cents": 100,
        },
    )
    params = {"draft_id": draft["id"], "idempotency_key": "fixture-invalid"}
    with pytest.raises(PfoError) as challenge:
        approve_staging_draft(conn, **params)
    assert challenge.value.code == "CONFIRMATION_REQUIRED"
    token = challenge.value.details["confirm_token"]
    revision = get_db_revision(conn)
    with pytest.raises(PfoError) as invalid:
        approve_staging_draft(conn, **params, confirm_token=token)
    assert invalid.value.code == "VALIDATION_ERROR" and get_db_revision(conn) == revision
    assert conn.execute("SELECT COUNT(*) FROM investment_events").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM staging_drafts").fetchone()[0] == "PENDENTE_CONFIRMACAO"
    assert (
        conn.execute(
            "SELECT used_at FROM confirmation_tokens WHERE token = ?", (token,)
        ).fetchone()[0]
        is None
    )
    with pytest.raises(PfoError, match="mesmo contexto"):
        approve_staging_draft(conn, **params, overrides={"context_id": "PJ"})
