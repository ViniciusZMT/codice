"""TC-025: currency-native savings goals, available balances and Forecast."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from pfo.cli import dispatch
from pfo.core.audit import list_audit
from pfo.core.contexts import init_system, set_context_active
from pfo.core.errors import PfoError
from pfo.finance import goals
from pfo.finance.accounts import (
    compute_account_balance_cents,
    create_account,
    create_transaction,
    delete_account,
    get_account,
    list_accounts,
    update_account,
)
from pfo.finance.bills import create_bill
from pfo.finance.forecast import compute_forecast
from pfo.storage.db import connect, get_db_revision
from pfo.storage.migrator import apply_migrations

pytestmark = pytest.mark.integration
DAY = date(2027, 1, 20)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
    return path


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(db_path)) as connection:
        yield connection


def _add_rate(
    conn: sqlite3.Connection,
    *,
    rate: str,
    kind: str,
    day: str,
    pair: str = "USD/BRL",
) -> None:
    conn.execute(
        """
        INSERT INTO fx_rates (id, pair, rate_type, ref_date, rate_decimal, created_at)
        VALUES (?, ?, ?, ?, ?, '2027-01-01T00:00:00Z')
        """,
        (f"{pair}:{kind}:{day}", pair, kind, day, rate),
    )


def test_tc025_forecast_retains_negative_native_cash_without_using_brl(
    conn: sqlite3.Connection,
) -> None:
    brl = create_account(conn, context_id="PF", name="Principal", initial_balance_cents=50_000)
    usd = create_account(
        conn, context_id="PF", name="Exterior", currency="usd", initial_balance_cents=10_000
    )
    usd_id = str(usd["id"])
    goals.create_goal(
        conn,
        context_id="PF",
        account_id=usd_id,
        name="Viagem",
        target_cents=8000,
        allocated_cents=8000,
    )
    expense = create_transaction(
        conn, account_id=usd_id, amount_cents=-3000, occurred_on="2027-01-19"
    )
    _add_rate(conn, rate="5.60", kind="SCENARIO", day="2027-01-15")
    _add_rate(conn, rate="5.20", kind="VALUATION", day="2027-01-19")
    _add_rate(conn, rate="18", kind="SCENARIO", day="2027-01-21")
    before = list(conn.iterdump())

    report = compute_forecast(conn, context_id="PF", reference_date=DAY)
    assert report["context_id"] == "PF"
    assert report["start_balance_cents"] == report["end_balance_cents"] == 50_000
    assert report["deficit_days"] == []
    accounts = {item["account_id"]: item for item in report["free_balances_by_account"]}
    expected_usd = {
        "currency": "USD",
        "eligible_balance_cents": 7000,
        "reserved_cents": 8000,
        "blocked_cents": 0,
        "free_balance_cents": -1000,
        "is_negative_free_balance": True,
        "scenario_rate_decimal": "5.60",
        "scenario_equivalent_brl_cents": -5600,
    }
    assert accounts[usd_id] == {"account_id": usd_id, "context_id": "PF", **expected_usd}
    assert report["free_balances_by_currency"]["USD"] == expected_usd
    assert accounts[brl["id"]]["free_balance_cents"] == 50_000

    assert compute_account_balance_cents(conn, usd_id) == 7000
    assert get_account(conn, usd_id)["current_balance_brl"] is None
    accounts_report = list_accounts(conn, context_id="PF")
    assert accounts_report["total_balance_cents"] == 50_000
    assert accounts_report["total_balances_by_currency"] == {"BRL": 50_000, "USD": 7000}
    assert list(conn.iterdump()) == before
    assert expense["base_amount_cents"] is None


def test_blocked_funds_and_goals_do_not_duplicate_physical_cash(conn: sqlite3.Connection) -> None:
    acc = create_account(
        conn, context_id="PF", name="Principal", initial_balance_cents=10_000, blocked_cents=2000
    )
    acc_id = str(acc["id"])
    active = goals.create_goal(
        conn, context_id="PF", account_id=acc_id, name="Reserva A", target_cents=5000
    )
    other = goals.create_goal(
        conn,
        context_id="PF",
        account_id=acc_id,
        name="Reserva B",
        target_cents=200,
        allocated_cents=200,
    )
    deleted = goals.create_goal(
        conn,
        context_id="PF",
        account_id=acc_id,
        name="Removida",
        target_cents=900,
        allocated_cents=900,
    )
    goals.allocate_goal(conn, goal_id=active["id"], amount_cents=9000)
    goals.withdraw_goal(conn, goal_id=active["id"], amount_cents=100)
    goals.delete_goal(conn, goal_id=deleted["id"])
    removed_move = create_transaction(conn, account_id=acc_id, amount_cents=-400)
    conn.execute(
        "UPDATE transactions SET deleted_at = ? WHERE id = ?", (DAY.isoformat(), removed_move["id"])
    )
    assert list_accounts(conn, context_id="PF")["accounts"][0]["blocked_cents"] == 2000
    assert len(goals.list_goals(conn, context_id="PF", account_id=acc_id, currency="brl")) == 2
    assert {g["id"] for g in goals.list_goals(conn)} == {active["id"], other["id"]}

    report = compute_forecast(conn, context_id="PF", reference_date=DAY)
    assert report["start_balance_cents"] == 10_000
    native = report["free_balances_by_currency"]["BRL"]
    assert (
        native["eligible_balance_cents"],
        native["reserved_cents"],
        native["blocked_cents"],
    ) == (10_000, 9100, 2000)
    assert native["free_balance_cents"] == -1100
    assert native["scenario_equivalent_brl_cents"] == -1100
    assert native["is_negative_free_balance"]


def test_mutations_audit_and_revision_are_atomic(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    revision = get_db_revision(conn)
    acc_id = create_account(conn, context_id="PF", name="Conta")["id"]
    goal = goals.create_goal(
        conn,
        context_id="PF",
        account_id=acc_id,
        name="Nome privado",
        target_cents=40,
        target_date="2027-02-01",
        allocated_cents=50,
    )
    assert goal["target_date"] == "2027-02-01"
    assert goal["currency"] == "BRL"
    assert get_db_revision(conn) == revision + 2
    goal_id = goal["id"]

    with pytest.raises(PfoError) as err:
        goals.withdraw_goal(conn, goal_id=goal_id, amount_cents=51)
    assert err.value.code == "VALIDATION_ERROR"
    assert get_db_revision(conn) == revision + 2
    assert goals.withdraw_goal(conn, goal_id=goal_id, amount_cents=50)["allocated_cents"] == 0
    assert goals.allocate_goal(conn, goal_id=goal_id, amount_cents=400)["allocated_cents"] == 400

    def failure(_conn: sqlite3.Connection) -> int:
        raise PfoError("INTEGRITY_ERROR", "Falha sintética na revisão.")

    with monkeypatch.context() as patch:
        patch.setattr(goals, "bump_db_revision", failure)
        with pytest.raises(PfoError, match="Falha sintética"):
            goals.allocate_goal(conn, goal_id=goal_id, amount_cents=1)
    assert goals.list_goals(conn, account_id=acc_id)[0]["allocated_cents"] == 400
    assert get_db_revision(conn) == revision + 4

    assert goals.delete_goal(conn, goal_id=goal_id)["deleted"]
    assert get_db_revision(conn) == revision + 5
    assert [log["action"] for log in list_audit(conn, entity_id=goal_id)] == [
        "SOFT_DELETE",
        "ALLOCATE",
        "WITHDRAW",
        "CREATE",
    ]
    assert all("name" not in log["after"] for log in list_audit(conn, entity_id=goal_id))
    assert conn.execute("SELECT deleted_at FROM savings_goals WHERE id = ?", (goal_id,)).fetchone()[
        0
    ]
    with pytest.raises(PfoError) as removed:
        goals.allocate_goal(conn, goal_id=goal_id, amount_cents=1)
    assert removed.value.code == "NOT_FOUND"


def test_context_isolation_for_goals_and_consolidated_forecast(conn: sqlite3.Connection) -> None:
    pf = create_account(conn, context_id="PF", name="PF", currency="EUR", initial_balance_cents=8)
    pj = create_account(conn, context_id="PJ", name="PJ", currency="EUR", initial_balance_cents=4)
    orphan = create_account(
        conn, context_id="PF", name="Antiga", currency="GBP", initial_balance_cents=9
    )
    goals.create_goal(
        conn, context_id="PF", account_id=pf["id"], name="PF", target_cents=30, allocated_cents=10
    )
    goal = goals.create_goal(
        conn, context_id="PJ", account_id=pj["id"], name="PJ", target_cents=20, allocated_cents=1
    )
    orphan_goal = goals.create_goal(
        conn,
        context_id="PF",
        account_id=orphan["id"],
        name="Antiga",
        target_cents=9,
        allocated_cents=9,
    )
    assert delete_account(conn, account_id=orphan["id"])["deleted"]
    with pytest.raises(PfoError) as deleted:
        goals.withdraw_goal(conn, goal_id=orphan_goal["id"], amount_cents=1)
    assert deleted.value.code == "NOT_FOUND"
    with pytest.raises(PfoError) as wrong:
        goals.create_goal(
            conn, context_id="PF", account_id=pj["id"], name="Errada", target_cents=11
        )
    assert wrong.value.code == "NOT_FOUND"
    assert goals.list_goals(conn, context_id="PF", account_id=pj["id"]) == []

    all_contexts = compute_forecast(conn, context_id="ALL", reference_date=DAY)
    by_ctx = all_contexts["by_context"]
    assert by_ctx["PF"]["free_balances_by_currency"]["EUR"]["free_balance_cents"] == -2
    assert by_ctx["PJ"]["free_balances_by_currency"]["EUR"]["free_balance_cents"] == 3
    assert all_contexts["free_balances_by_currency"]["EUR"]["free_balance_cents"] == 1
    assert set(all_contexts["free_balances_by_currency"]) == {"EUR"}
    assert {a["context_id"] for a in all_contexts["free_balances_by_account"]} == {"PF", "PJ"}

    set_context_active(conn, context_id="PJ", is_active=False)
    assert all(item["context_id"] == "PF" for item in goals.list_goals(conn))
    with pytest.raises(PfoError) as inactive:
        goals.allocate_goal(conn, goal_id=goal["id"], amount_cents=1)
    assert inactive.value.code == "CONTEXT_INACTIVE"
    report = compute_forecast(conn, context_id="ALL", reference_date=DAY)
    assert report["active_contexts"] == ["PF"]
    assert report["free_balances_by_currency"]["EUR"]["free_balance_cents"] == -2


def test_decimal_fallback_override_and_half_even_on_native_totals(conn: sqlite3.Connection) -> None:
    for name in ("A", "B"):
        account = create_account(conn, context_id="PF", name=name, currency="USD")
        goals.create_goal(
            conn,
            context_id="PF",
            account_id=account["id"],
            name="Reserva",
            target_cents=1,
            allocated_cents=1,
        )
    eur = create_account(
        conn, context_id="PF", name="Euro", currency="EUR", initial_balance_cents=100
    )
    _add_rate(conn, rate="5.50", kind="VALUATION", day="2027-01-15")
    _add_rate(conn, rate="5.25", kind="VALUATION", day="2027-01-13")
    _add_rate(conn, rate="99", kind="HISTORICAL", day="2027-01-20", pair="EUR/BRL")
    valuation = goals.compute_free_balances(conn, context_id="PF", reference_date=DAY)
    assert valuation["free_balances_by_currency"]["USD"]["scenario_equivalent_brl_cents"] == -11
    assert all(
        a["scenario_equivalent_brl_cents"] == -6
        for a in valuation["free_balances_by_account"]
        if a["currency"] == "USD"
    )
    assert valuation["free_balances_by_currency"]["EUR"]["scenario_equivalent_brl_cents"] is None
    assert eur["currency"] == "EUR"

    simulated = goals.compute_free_balances(
        conn, context_id="PF", scenario_fx_rates={"USD/BRL": "4.50"}, reference_date=DAY
    )
    assert simulated["free_balances_by_currency"]["USD"]["scenario_equivalent_brl_cents"] == -9
    assert all(
        a["scenario_equivalent_brl_cents"] == -4
        for a in simulated["free_balances_by_account"]
        if a["currency"] == "USD"
    )
    assert conn.execute("SELECT count(*) FROM fx_rates").fetchone()[0] == 3


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("target_cents", -1),
        ("allocated_cents", True),
        ("allocated_cents", 1.0),
        ("target_cents", "50"),
        ("target_cents", 2**60),
        ("target_date", "2027-02-30"),
        ("currency", "USD"),
        ("name", "  "),
    ],
)
def test_goal_creation_rejects_invalid_input(
    conn: sqlite3.Connection, field: str, value: Any
) -> None:
    account = create_account(conn, context_id="PF", name="Conta")
    before = get_db_revision(conn)
    kwargs = {"context_id": "PF", "account_id": account["id"], "name": "Meta", "target_cents": 5}
    with pytest.raises(PfoError) as err:
        goals.create_goal(conn, **{**kwargs, field: value})
    assert err.value.code == "VALIDATION_ERROR"
    assert get_db_revision(conn) == before
    assert goals.list_goals(conn, context_id="PF") == []


@pytest.mark.parametrize(
    "payload", [{"blocked_cents": -1}, {"blocked_cents": True}, {"currency": "JPY"}]
)
def test_account_rejects_invalid_currency_or_block(
    conn: sqlite3.Connection, payload: dict[str, Any]
) -> None:
    with pytest.raises(PfoError) as err:
        create_account(conn, context_id="PF", name="A", **payload)
    assert err.value.code == "VALIDATION_ERROR"


def test_new_account_fields_preserve_legacy_initial_balance_range(conn: sqlite3.Connection) -> None:
    account = create_account(conn, context_id="PF", name="Legado", initial_balance_cents=2**53)
    assert account["currency"] == "BRL"
    assert account["blocked_cents"] == 0
    assert account["current_balance_cents"] == 2**53
    updated = update_account(conn, account_id=account["id"], initial_balance_cents=-(2**53))
    assert updated["current_balance_cents"] == -(2**53)


def test_all_five_goal_routes_and_currency_fields_via_cli(db_path: Path) -> None:
    def run(path: list[str], payload: dict[str, Any], *, valid: bool = True) -> Any:
        envelope, status = dispatch([*path, "--db", str(db_path), "--json", json.dumps(payload)])
        assert (status == 0) is valid
        assert envelope.contract_version == "5.0"
        if valid:
            return envelope.data
        assert envelope.error is not None
        return envelope.error.code

    base = ["finance", "goal"]
    account = run(
        ["finance", "account", "create"],
        {"context_id": "PF", "name": "Conta GBP", "currency": "GBP", "blocked_cents": 2},
    )
    assert account["currency"] == "GBP" and account["blocked_cents"] == 2
    goal = run(
        [*base, "create"],
        {"context_id": "PF", "account_id": account["id"], "name": "Meta", "target_cents": 50},
    )
    assert goal["currency"] == "GBP"
    goal_id = goal["id"]
    assert run([*base, "allocate"], {"goal_id": goal_id, "amount_cents": 8})["allocated_cents"] == 8
    assert run([*base, "withdraw"], {"goal_id": goal_id, "amount_cents": 3})["allocated_cents"] == 5
    assert (
        run([*base, "withdraw"], {"goal_id": goal_id, "amount_cents": 1.0}, valid=False)
        == "VALIDATION_ERROR"
    )
    assert run([*base, "list"], {"currency": "GBP", "context_id": "PF"})[0]["id"] == goal_id
    report = run(["finance", "forecast"], {"context_id": "PF", "reference_date": DAY.isoformat()})
    assert report["free_balances_by_currency"]["GBP"]["free_balance_cents"] == -7
    assert run([*base, "delete"], {"goal_id": goal_id})["deleted"]
    assert run([*base, "list"], {"context_id": "PF"}) == []


def test_forecast_excludes_foreign_obligations_from_brl_flow(conn: sqlite3.Connection) -> None:
    create_account(conn, context_id="PF", name="BRL", initial_balance_cents=1000)
    for rule in (None, "MONTHLY"):
        bill = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Exterior",
            amount_cents=50,
            due_date="2027-01-19",
            scheduled_payment_date="2027-01-21",
            recurrence_rule=rule,
            reference_date=DAY,
        )
        conn.execute("UPDATE bills SET currency = ? WHERE id = ?", ("USD", bill["id"]))
    report = compute_forecast(conn, context_id="PF", reference_date=DAY)
    assert report["end_balance_cents"] == 1000
    assert report["total_bills_out_cents"] == 0
    assert report["overdue_rescheduled_alerts"] == []
