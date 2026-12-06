"""TC-024 and NFR-018 checks for the physically isolated What-If simulator."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from pathlib import Path
from threading import Event
from time import monotonic_ns
from typing import Any

import pytest

from pfo import cli
from pfo.core.confirmation import issue_confirmation_token, require_confirmation
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.finance import what_if
from pfo.finance.accounts import create_account, create_transaction
from pfo.finance.bills import create_bill, reschedule_bill
from pfo.storage.db import bump_db_revision, connect, get_db_revision, maintenance_lock, transaction
from pfo.storage.migrator import apply_migrations
from pfo.wealth.loans import create_loan

pytestmark = pytest.mark.integration


@pytest.fixture
def path(tmp_path: Path) -> Path:
    result = tmp_path / "pfo 1% # scenario.db"
    with closing(connect(result)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
    return result


@pytest.fixture
def seed(path: Path) -> Iterator[tuple[Path, dict[str, str]]]:
    with closing(connect(path)) as conn:
        brl = create_account(
            conn, context_id="PF", name="Principal", initial_balance_cents=100_000
        )["id"]
        usd = create_account(conn, context_id="PF", name="Exterior", initial_balance_cents=10_000)[
            "id"
        ]
        pj = create_account(conn, context_id="PJ", name="PJ", initial_balance_cents=9_000_000)["id"]
        conn.execute("UPDATE accounts SET currency = ? WHERE id = ?", ("USD", usd))
        create_transaction(
            conn,
            account_id=brl,
            amount_cents=400_000,
            occurred_on="2027-01-02",
            income_nature="BASE_RECORRENTE",
        )
        create_transaction(conn, account_id=usd, amount_cents=-3000, occurred_on="2027-01-02")
        create_transaction(conn, account_id=pj, amount_cents=90_000, occurred_on="2027-01-02")
        conn.execute(
            """
            INSERT INTO savings_goals (id, context_id, account_id, currency, name,
                target_cents, allocated_cents, created_at, updated_at)
            VALUES ('goal-fixture', 'PF', ?, 'USD', 'Reserva teste', 8000, 8000,
                '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z')
            """,
            (usd,),
        )
        conn.executemany(
            """
            INSERT INTO fx_rates (id, pair, rate_type, ref_date, rate_decimal, created_at)
            VALUES (?, 'USD/BRL', ?, ?, ?, '2027-01-01T00:00:00Z')
            """,
            [
                ("fx-old", "VALUATION", "2026-12-15", "5.20"),
                ("fx-future", "VALUATION", "2027-01-03", "9.99"),
                ("fx-scenario", "SCENARIO", "2027-01-01", "9.99"),
            ],
        )
        create_loan(
            conn,
            context_id="PF",
            name="Financiamento",
            principal_cents=120_000,
            term_months=1,
            system="SAC",
            due_day=20,
            start_date="2027-01-20",
            rate_monthly_decimal="0",
        )
        keys = {"brl": brl, "usd": usd}
        for key, ctx, cents in (
            ("cancel", "PF", 10_000),
            ("reschedule", "PF", 20_000),
            ("foreign", "PJ", 999_999),
        ):
            keys[key] = create_bill(
                conn,
                context_id=ctx,
                direction="PAYABLE",
                description="Conta de teste",
                amount_cents=cents,
                due_date="2027-01-20",
            )["id"]
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    yield path, keys


def _command(path: Path, payload: dict[str, Any]):
    return cli.dispatch(["finance", "what-if", "--db", str(path), "--json", json.dumps(payload)])


def _logical(path: Path) -> tuple[int, tuple[str, ...]]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        return get_db_revision(conn), tuple(conn.iterdump())


def test_bill_reschedule_revises_forecast_snapshot_and_stales_confirmation(
    seed: tuple[Path, dict[str, str]],
) -> None:
    path, ids = seed
    scope = {"context_id": "PF", "reference_date": "2027-01-02", "days": 30}
    before = what_if.run_what_if(db_path=path, **scope)
    bill_id = ids["reschedule"]
    params = {
        "context_id": "PF",
        "operation": "test.approval",
        "target_id": bill_id,
        "params": {"approve": True},
    }
    with closing(connect(path)) as conn:
        revision = get_db_revision(conn)
        token = issue_confirmation_token(conn, **params)["token"]
        assert get_db_revision(conn) == revision == before["snapshot_revision"]
        reschedule_bill(
            conn,
            bill_id=bill_id,
            scheduled_payment_date="2027-04-01",
            reference_date="2027-01-02",
        )
        assert get_db_revision(conn) == revision + 1
        with pytest.raises(PfoError, match="revisão") as stale:
            require_confirmation(conn, token=token, **params)
        assert stale.value.code == "CONFIRMATION_REQUIRED"
        assert (
            conn.execute(
                "SELECT used_at FROM confirmation_tokens WHERE token = ?", (token,)
            ).fetchone()[0]
            is None
        )
    after = what_if.run_what_if(db_path=path, **scope)
    assert after["snapshot_revision"] == revision + 1
    key = "total_bills_out_cents"
    assert before["baseline"]["forecast"][key] - after["baseline"]["forecast"][key] == 20_000


def test_audited_mutation_and_revision_rollback_at_root_and_savepoint(
    seed: tuple[Path, dict[str, str]],
) -> None:
    path, ids = seed
    with closing(connect(path)) as conn:
        original = tuple(conn.iterdump())
        revision = get_db_revision(conn)

        def write() -> None:
            reschedule_bill(
                conn,
                bill_id=ids["reschedule"],
                scheduled_payment_date="2027-03-21",
                reference_date="2027-01-02",
            )

        with pytest.raises(RuntimeError, match="root abort"), transaction(conn, immediate=True):
            with pytest.raises(RuntimeError, match="savepoint abort"), transaction(conn):
                write()
                assert get_db_revision(conn) == revision + 1
                raise RuntimeError("savepoint abort")
            assert get_db_revision(conn) == revision
            assert tuple(conn.iterdump()) == original
            write()
            assert get_db_revision(conn) == revision + 1
            # Existing explicit revision requests and further audits coalesce in one commit.
            assert bump_db_revision(conn) == revision + 1
            raise RuntimeError("root abort")
        assert get_db_revision(conn) == revision
        assert tuple(conn.iterdump()) == original
        write()
        assert get_db_revision(conn) == revision + 1


def test_tc024_cli_leaves_hash_and_logical_state_unchanged(
    seed: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, keys = seed
    expected = _logical(db)
    initial_hash = hashlib.sha256(db.read_bytes()).hexdigest()

    def unexpected(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("The What-If CLI touched its ordinary read-write/migration/IO path")

    monkeypatch.setattr(cli, "connect", unexpected)
    monkeypatch.setattr(cli, "apply_migrations", unexpected)
    monkeypatch.setattr(cli, "log_event", unexpected)
    payload = {
        "context_id": "PF",
        "reference_date": "2027-01-01",
        "days": 30,
        "extra_monthly_debt_cents": 40_000,
        "fx_overrides": {"USD/BRL": "5.60"},
        "extra_expenses": [
            {
                "description": "Despesa simulada",
                "category": "OUTROS",
                "amount_cents": 15000,
                "due_date": "2027-01-10",
            }
        ],
        "extra_incomes": [
            {
                "description": "Receita simulada",
                "category": "OUTROS",
                "amount_cents": 7000,
                "due_date": "2027-01-11",
            }
        ],
        "cancel_bill_ids": [keys["cancel"]],
        "reschedule_bills": [
            {"bill_id": keys["reschedule"], "scheduled_payment_date": "2027-03-02"}
        ],
    }
    envelope, code = _command(db, payload)
    assert code == 0, envelope.model_dump_json()
    assert envelope.contract_version == "5.0"
    result = envelope.data
    assert result["read_only_isolated"] is True and result["snapshot_revision"] == expected[0]
    assert result["context_id"] == "PF" and result["reference_month"] == "2027-01"
    baseline, simulated = result["baseline"], result["simulated"]
    assert baseline["dti"]["dti_base_percent"] == "30.00"
    assert simulated["dti"]["dti_base_percent"] == "40.00"
    assert baseline["forecast"]["start_balance_cents"] == 500_000
    assert baseline["forecast"]["end_balance_cents"] == 350_000
    assert simulated["forecast"]["end_balance_cents"] == 372_000
    assert result["deltas"] == {
        "end_balance_cents": 22000,
        "lowest_balance_cents": 22000,
        "contractual_debt_cents": 40_000,
    }
    assert baseline["balances"]["USD"]["free_balance_brl_cents"] == -5200
    assert simulated["balances"]["USD"]["free_balance_brl_cents"] == -5600
    assert simulated["balances"]["USD"]["balance_cents"] == 7000
    assert simulated["balances"]["USD"]["reserved_cents"] == 8000
    assert simulated["balances"]["USD"]["free_balance_cents"] == -1000
    assert result["fx_scenario_conversions"]["USD"]["rate_decimal"] == "5.60"

    again, code = _command(db, payload)
    assert code == 0
    assert {k: v for k, v in again.data.items() if k != "elapsed_ms"} == {
        k: v for k, v in result.items() if k != "elapsed_ms"
    }
    assert hashlib.sha256(db.read_bytes()).hexdigest() == initial_hash
    assert _logical(db) == expected


def test_origin_and_lease_close_before_any_calculation_and_scenario_rates_stay_inside_clone(
    seed: tuple[Path, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, _ = seed
    forecast = what_if.compute_forecast
    actual_connect = sqlite3.connect
    opened_source: list[sqlite3.Connection] = []
    seen: list[str] = []

    def observe_connect(target: str, **kwargs: Any) -> sqlite3.Connection:
        if target != ":memory:":
            assert target == db.as_uri() + "?mode=ro" and kwargs["uri"]
            connection = actual_connect(target, **kwargs)
            opened_source.append(connection)
            return connection
        return actual_connect(target, **kwargs)

    def observe_forecast(conn: sqlite3.Connection, **kwargs: Any) -> dict[str, Any]:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA database_list").fetchone()["file"] == ""
        assert len(opened_source) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            opened_source[0].execute("SELECT 1")
        with maintenance_lock(db, exclusive=True):
            seen.append(
                str(
                    conn.execute(
                        "SELECT rate_decimal FROM fx_rates WHERE rate_type = 'SCENARIO'"
                    ).fetchone()[0]
                )
            )
        return forecast(conn, **kwargs)

    monkeypatch.setattr(what_if.sqlite3, "connect", observe_connect)
    monkeypatch.setattr(what_if, "compute_forecast", observe_forecast)
    result = what_if.run_what_if(
        db_path=db, context_id="PF", reference_date="2027-01-01", fx_overrides={"USD": "5.60"}
    )
    assert result["simulated"]["balances"]["USD"]["free_balance_brl_cents"] == -5600
    assert seen == ["9.99", "5.60"]


def test_writer_commits_during_copy_and_snapshot_revision_matches_its_own_totals(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with closing(connect(path)) as conn:
        account = create_account(conn, context_id="PF", name="PF", initial_balance_cents=1200)["id"]
        conn.executemany(
            """
            INSERT INTO transactions (id, context_id, account_id, description, amount_cents, occurred_on, created_at)
            VALUES (?, 'PF', ?, ?, 1, '2026-07-01', '2026-07-01T00:00:00Z')
            """,
            ((f"padding-{n}", account, "A" * 1200) for n in range(2200)),
        )
        revision = get_db_revision(conn)

    may_write, committed, writer_ready = Event(), Event(), Event()

    def writer() -> None:
        with closing(connect(path)) as conn:
            writer_ready.set()
            assert may_write.wait(5), "Backup did not reach a partial page copy"
            with transaction(conn, immediate=True):
                conn.execute(
                    "UPDATE accounts SET initial_balance_cents = ? WHERE id = ?", (9200, account)
                )
                bump_db_revision(conn)
            committed.set()

    before = what_if._Budget.backup_progress
    observed: list[int] = []

    def allow_concurrent_write(
        budget: what_if._Budget,
        status: int,
        remaining: int,
        total: int,
    ) -> None:
        if remaining > 0 and not observed:
            observed.append(remaining)
            may_write.set()
            assert committed.wait(4), "Concurrent WAL writer did not commit"
        before(budget, status, remaining, total)

    monkeypatch.setattr(what_if._Budget, "backup_progress", allow_concurrent_write)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(writer)
        assert writer_ready.wait(5)
        result = what_if.run_what_if(db_path=path, context_id="PF", reference_date="2027-01-01")
        job.result(timeout=5)
    assert observed
    actual = what_if.run_what_if(db_path=path, context_id="PF", reference_date="2027-01-01")
    assert result["snapshot_revision"] == revision
    assert result["baseline"]["forecast"]["start_balance_cents"] == 3400
    assert result["simulated"]["forecast"]["start_balance_cents"] == 3400
    assert actual["snapshot_revision"] == revision + 1
    assert actual["baseline"]["forecast"]["start_balance_cents"] == 11_400


def test_missing_database_and_exclusive_restore_lock_fail_closed(path: Path) -> None:
    missing = path.parent / "never-created" / "pfo.db"
    reply, code = _command(missing, {"context_id": "PF"})
    assert code == 9 and reply.error is not None
    assert reply.error.code == "NOT_FOUND" and not missing.parent.exists()
    with maintenance_lock(path, exclusive=True):
        reply, code = _command(path, {"context_id": "PF"})
        assert code == 11 and reply.error is not None and reply.error.code == "INTEGRITY_ERROR"


@pytest.mark.parametrize(
    "extra",
    [
        {"days": 31},
        {"days": True},
        {"max_duration_ms": 0},
        {"max_duration_ms": 30001},
        {"cancel_bill_ids": [f"bill-{n}" for n in range(101)]},
        {"fx_overrides": {"USD": 5.6}},
        {"fx_overrides": {"EUR": "0"}},
        {"fx_overrides": {"USD": "5.6", "USD/BRL": "5.6"}},
        {
            "extra_expenses": [
                {"description": "teste", "amount_cents": 5.5, "due_date": "2027-01-10"}
            ]
        },
        {"db_path": "outside.db"},
    ],
)
def test_cli_validates_scenario_before_running(path: Path, extra: dict[str, Any]) -> None:
    reply, code = _command(path, {"context_id": "PF", **extra})
    assert code == 2 and reply.error is not None and reply.error.code == "VALIDATION_ERROR"


def test_bill_edits_cannot_cross_context_or_conflict(seed: tuple[Path, dict[str, str]]) -> None:
    path, keys = seed
    with pytest.raises(PfoError) as denied:
        what_if.run_what_if(db_path=path, context_id="PF", cancel_bill_ids=[keys["foreign"]])
    assert denied.value.code == "NOT_FOUND"
    with pytest.raises(PfoError, match="conflitantes"):
        what_if.run_what_if(
            db_path=path,
            context_id="PF",
            cancel_bill_ids=[keys["cancel"]],
            reschedule_bills=[{"bill_id": keys["cancel"], "scheduled_payment_date": "2027-01-10"}],
        )


@pytest.mark.parametrize("phase", ["backup", "sql"])
def test_deadline_interrupts_backup_and_simulation(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    time_ns = 0

    def starting_clock() -> int:
        return time_ns

    monkeypatch.setattr(what_if, "monotonic_ns", starting_clock)
    if phase == "backup":

        def late_progress(
            budget: what_if._Budget, _status: int, _remaining: int, _total: int
        ) -> None:
            nonlocal time_ns
            time_ns = 10_000_000
            budget.check()

        monkeypatch.setattr(what_if._Budget, "backup_progress", late_progress)
    else:

        def late_sql(conn: sqlite3.Connection, **_kwargs: Any) -> dict[str, Any]:
            nonlocal time_ns
            time_ns = 10_000_000
            conn.execute(
                "WITH RECURSIVE scan(n) AS (VALUES(1) UNION ALL SELECT n + 1 FROM scan WHERE n < 1000)"
                " SELECT SUM(n) FROM scan"
            ).fetchone()
            pytest.fail("SQLite progress handler did not interrupt the calculation")

        monkeypatch.setattr(what_if, "compute_forecast", late_sql)
    with pytest.raises(PfoError, match="tempo máximo") as timeout:
        what_if.run_what_if(db_path=path, context_id="PF", max_duration_ms=10)
    assert timeout.value.code == "VALIDATION_ERROR"
    with maintenance_lock(path, exclusive=True):
        assert path.is_file()


def test_foreign_half_even_and_fixed_clock(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with closing(connect(path)) as conn:
        a = create_account(conn, context_id="PF", name="EUR", initial_balance_cents=1)["id"]
        conn.execute("UPDATE accounts SET currency = 'EUR' WHERE id = ?", (a,))
    calls = 0

    def resolve_once(_zone: str) -> date:
        nonlocal calls
        calls += 1
        return date(2027, 3, 1)

    monkeypatch.setattr(what_if, "today_in_tz", resolve_once)
    report = what_if.run_what_if(db_path=path, context_id="PF", fx_overrides={"EUR": "2.50"})
    assert calls == 1 and report["reference_month"] == "2027-03"
    assert report["baseline"]["balances"]["EUR"]["balance_brl_cents"] is None
    assert report["simulated"]["balances"]["EUR"]["balance_brl_cents"] == 2


def test_nfr018_what_if_90_days_10000_movements_under_2500ms(path: Path) -> None:
    with closing(connect(path)) as conn:
        account = create_account(conn, context_id="PF", name="PF", initial_balance_cents=500_000)[
            "id"
        ]
        with transaction(conn, immediate=True):
            conn.executemany(
                """
                INSERT INTO transactions (id, context_id, account_id, amount_cents, occurred_on,
                    is_recurring_income, income_nature, created_at)
                VALUES (?, 'PF', ?, ?, ?, ?, ?, '2027-01-01T00:00:00Z')
                """,
                (
                    (
                        f"bench-{idx}",
                        account,
                        250 if idx % 2 == 0 else -100,
                        f"2027-01-{1 + idx % 28:02}",
                        idx % 2 == 0,
                        "BASE_RECORRENTE" if idx % 2 == 0 else None,
                    )
                    for idx in range(10_000)
                ),
            )
    started = monotonic_ns()
    outcome = what_if.run_what_if(
        db_path=path,
        context_id="PF",
        reference_date="2027-01-31",
        days=90,
        extra_monthly_debt_cents=40_000,
        fx_overrides={"USD": "5.60"},
        extra_expenses=[
            {"description": "Despesa teste", "amount_cents": 900, "due_date": "2027-02-10"}
        ],
        max_duration_ms=2500,
    )
    elapsed_ns = monotonic_ns() - started
    print(f"NFR-018 What-If 90d (10.000 lançamentos): {elapsed_ns // 1_000_000} ms")
    assert elapsed_ns < 2_500_000_000
    assert outcome["baseline"]["forecast"]["start_balance_cents"] == 1_250_000
    assert outcome["deltas"]["end_balance_cents"] == -900
