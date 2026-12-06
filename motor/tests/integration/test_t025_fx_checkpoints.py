"""TC-026, statement integrity and encrypted archive compatibility for v2.1."""

from __future__ import annotations

import json
import secrets
import shutil
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from pfo.cli import dispatch
from pfo.core.audit import list_audit, record_audit
from pfo.core.clock import now_utc_iso
from pfo.core.confirmation import issue_confirmation_token, require_confirmation
from pfo.core.contexts import get_config, init_system, set_context_active
from pfo.core.errors import PfoError
from pfo.finance import fx, staging
from pfo.finance.accounts import compute_account_balance_cents, create_account, create_transaction
from pfo.finance.bills import create_bill, delete_bill_payment, list_bills, pay_bill
from pfo.finance.cards import get_card_limit_status
from pfo.finance.checkpoints import create_checkpoint, list_checkpoints
from pfo.finance.forecast import compute_forecast
from pfo.finance.goals import create_goal
from pfo.finance.transfers import create_transfer
from pfo.portability.exporter import export_pfo_archive
from pfo.storage import migrator
from pfo.storage.db import connect, get_db_revision

pytestmark = pytest.mark.integration
DAY = "2027-02-08"
NEXT_DAY = "2027-02-09"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        migrator.apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
    return path


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(db_path)) as conn:
        yield conn


def _account(
    conn: sqlite3.Connection, ccy: str = "BRL", *, ctx: str = "PF", initial: int = 0
) -> str:
    return str(
        create_account(
            conn, context_id=ctx, name=f"Conta {ccy}", currency=ccy, initial_balance_cents=initial
        )["id"]
    )


def _transfer_args(src: str, dst: str) -> dict[str, Any]:
    return {
        "context_id": "PF",
        "source_account_id": src,
        "dest_account_id": dst,
        "source_amount_cents": 52_000,
        "dest_amount_cents": 10_000,
        "iof_cents": 700,
        "fee_cents": 300,
        "source_date": DAY,
        "dest_date": NEXT_DAY,
    }


def test_tc026_split_real_legs_fees_and_three_independent_rates(conn: sqlite3.Connection) -> None:
    brl, usd = _account(conn, initial=80_000), _account(conn, "USD")
    revision = get_db_revision(conn)
    result = fx.create_fx_transfer(conn, **_transfer_args(brl, usd))
    assert get_db_revision(conn) == revision + 1
    assert result["in_transit"] and result["transit_group_id"]
    assert result["source_debit_cents"] == -53_000
    assert result["dest_amount_cents"] == 10_000
    assert result["fx_rate_decimal"] == "5.20"
    rows = conn.execute(
        "SELECT * FROM transactions WHERE transfer_group_id = ? ORDER BY occurred_on",
        (result["transfer_group_id"],),
    ).fetchall()
    assert len(rows) == 2
    out, incoming = rows
    assert (out["amount_cents"], out["currency"], out["occurred_on"]) == (-53_000, "BRL", DAY)
    assert (out["iof_cents"], out["fee_cents"]) == (700, 300)
    assert (incoming["amount_cents"], incoming["currency"], incoming["occurred_on"]) == (
        10_000,
        "USD",
        NEXT_DAY,
    )
    assert incoming["base_amount_cents"] == 52_000
    assert incoming["iof_cents"] == incoming["fee_cents"] == 0
    assert all(row["transit_group_id"] == result["transit_group_id"] for row in rows)
    assert all(
        row["economic_event_type"] == "TRANSFER" and row["transfer_nature"] == "INTERNA"
        for row in rows
    )
    assert compute_account_balance_cents(conn, brl) == 27_000
    assert compute_account_balance_cents(conn, usd) == 10_000

    transit_cut = create_checkpoint(
        conn, context_id="PF", account_id=usd, statement_date=DAY, statement_balance_cents=0
    )
    assert transit_cut["traced_transaction_ids"] == []
    assert transit_cut["status"] == "RECONCILED"
    after_credit = create_checkpoint(
        conn,
        context_id="PF",
        account_id=usd,
        statement_date=NEXT_DAY,
        statement_balance_cents=10_000,
    )
    assert after_credit["traced_transaction_ids"] == [result["dest_transaction_id"]]
    assert after_credit["diff_cents"] == 0

    before = [dict(row) for row in rows]
    for kind, rate in (("VALUATION", "5.40"), ("SCENARIO", "5.60")):
        fx.set_fx_rate(conn, pair="USD/BRL", rate_type=kind, ref_date=DAY, rate_decimal=rate)
    changed = fx.set_fx_rate(
        conn, pair="usd/brl", rate_type="valuation", ref_date=DAY, rate_decimal="5.50"
    )
    assert changed["pair"] == "USD/BRL"
    assert dict(conn.execute("SELECT rate_type, rate_decimal FROM fx_rates")) == {
        "HISTORICAL": "5.20",
        "VALUATION": "5.50",
        "SCENARIO": "5.60",
    }
    assert [
        dict(r) for r in conn.execute("SELECT * FROM transactions ORDER BY occurred_on")
    ] == before
    assert list_audit(conn, entity_id=result["source_transaction_id"])[0]["action"] == "FX_TRANSFER"

    create_goal(
        conn,
        context_id="PF",
        account_id=usd,
        name="Reserva",
        target_cents=8000,
        allocated_cents=8000,
    )
    create_transaction(conn, account_id=usd, amount_cents=-3000, occurred_on=NEXT_DAY)
    forecast = compute_forecast(conn, context_id="PF", reference_date=NEXT_DAY)
    assert forecast["start_balance_cents"] == 27_000
    usd_free = forecast["free_balances_by_currency"]["USD"]
    assert usd_free["eligible_balance_cents"] == 7000
    assert usd_free["free_balance_cents"] == -1000
    assert usd_free["scenario_equivalent_brl_cents"] == -5600


def test_observations_same_day_each_keep_their_own_fx_rate(conn: sqlite3.Connection) -> None:
    brl, usd = _account(conn), _account(conn, "USD")
    args = _transfer_args(brl, usd)
    first = fx.create_fx_transfer(conn, **{**args, "dest_date": None})
    second = fx.create_fx_transfer(
        conn, **{**args, "source_amount_cents": 53_500, "dest_date": DAY}
    )
    assert first["transit_group_id"] is None and not first["in_transit"]
    assert first["source_date"] == first["dest_date"] == DAY
    assert first["historical_catalog_written"] is True
    assert second["historical_catalog_written"] is False
    assert conn.execute("SELECT rate_decimal FROM fx_rates").fetchone()[0] == "5.20"
    assert {row[0] for row in conn.execute("SELECT fx_rate_decimal FROM transactions")} == {
        "5.20",
        "5.35",
    }


def test_idempotent_fx_concurrency_and_reuse_with_other_parameters(db_path: Path) -> None:
    with closing(connect(db_path)) as conn:
        args = _transfer_args(_account(conn), _account(conn, "USD"))
        revision = get_db_revision(conn)
    barrier = Barrier(2, timeout=10)

    def record() -> dict[str, Any]:
        with closing(connect(db_path)) as conn:
            barrier.wait()
            return fx.create_fx_transfer(conn, **args, idempotency_key="fx-once")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(record), executor.submit(record)]
        first, second = (future.result() for future in futures)
    assert first == second
    with closing(connect(db_path)) as conn:
        assert get_db_revision(conn) == revision + 1
        assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2
        with pytest.raises(PfoError) as exc:
            fx.create_fx_transfer(
                conn, **{**args, "dest_amount_cents": 11_000}, idempotency_key="fx-once"
            )
        assert exc.value.code == "VALIDATION_ERROR"


def test_fx_rolls_back_if_audit_fails(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _transfer_args(_account(conn), _account(conn, "GBP"))
    revision = get_db_revision(conn)

    def fail(*args: Any, **kwargs: Any) -> str:
        raise PfoError("INTEGRITY_ERROR", "Falha sintética de auditoria.")

    monkeypatch.setattr(fx, "record_audit", fail)
    with pytest.raises(PfoError, match="Falha sintética"):
        fx.create_fx_transfer(conn, **args, idempotency_key="test-rollback")
    assert get_db_revision(conn) == revision
    for table in ("transactions", "fx_rates", "idempotency_keys"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("cents", "rate", "converted"),
    [
        (1, "0.5", 0),
        (3, "0.5", 2),
        (5, "0.5", 2),
        (-3, "0.5", -2),
        (-5, "0.5", -2),
        (1, "0.500000000000000000000000000001", 1),
        (fx.MAX_SAFE_CENTS, Decimal("1"), fx.MAX_SAFE_CENTS),
    ],
)
def test_exact_half_even_and_safe_boundary(cents: int, rate: str | Decimal, converted: int) -> None:
    assert fx.convert_cents(cents, rate) == converted


@pytest.mark.parametrize(
    ("cents", "rate"),
    [
        (1, 0.5),
        (1, True),
        (1, "NaN"),
        (1, "Infinity"),
        (1, "0"),
        (1, "-5"),
        (1, "1e999999999"),
        (fx.MAX_SAFE_CENTS + 1, "1"),
        (fx.MAX_SAFE_CENTS, "2"),
        (True, "1"),
    ],
)
def test_reject_inexact_rates_and_unsafe_amounts(cents: Any, rate: Any) -> None:
    with pytest.raises(PfoError) as exc:
        fx.convert_cents(cents, rate)
    assert exc.value.code == "VALIDATION_ERROR"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pair", "USD/USD"),
        ("pair", "BTC/BRL"),
        ("pair", "USD-BRL"),
        ("rate_type", "SPOT"),
        ("ref_date", "2027-02-30"),
        ("rate_decimal", False),
        ("rate_decimal", 5.50),
    ],
)
def test_rate_set_validation_is_non_mutating(
    conn: sqlite3.Connection, field: str, value: Any
) -> None:
    payload = {"pair": "USD/BRL", "rate_type": "VALUATION", "ref_date": DAY, "rate_decimal": "5.50"}
    revision = get_db_revision(conn)
    with pytest.raises(PfoError) as exc:
        fx.set_fx_rate(conn, **{**payload, field: value})
    assert exc.value.code == "VALIDATION_ERROR"
    assert get_db_revision(conn) == revision


def test_fx_requires_distinct_currencies_and_active_accounts_in_context(
    conn: sqlite3.Connection,
) -> None:
    brl, brl2, usd, pj = (
        _account(conn),
        _account(conn),
        _account(conn, "USD"),
        _account(conn, "USD", ctx="PJ"),
    )
    for payload, expected in [
        (_transfer_args(brl, brl2), "VALIDATION_ERROR"),
        (_transfer_args(brl, pj), "NOT_FOUND"),
        (
            {**_transfer_args(brl, usd), "source_amount_cents": fx.MAX_SAFE_CENTS},
            "VALIDATION_ERROR",
        ),
        ({**_transfer_args(brl, usd), "fee_cents": -1}, "VALIDATION_ERROR"),
        ({**_transfer_args(brl, usd), "dest_amount_cents": True}, "VALIDATION_ERROR"),
    ]:
        with pytest.raises(PfoError) as exc:
            fx.create_fx_transfer(conn, **payload)
        assert exc.value.code == expected
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0


def test_legacy_transfer_guards_currency_and_preserves_both_native_legs(
    conn: sqlite3.Connection,
) -> None:
    brl, usd, usd2 = _account(conn), _account(conn, "USD", initial=10_000), _account(conn, "USD")
    before = get_db_revision(conn)
    with pytest.raises(PfoError, match="finance fx transfer"):
        create_transfer(
            conn, from_account_id=brl, to_account_id=usd, amount_cents=700, occurred_on=DAY
        )
    assert get_db_revision(conn) == before
    result = create_transfer(
        conn, from_account_id=usd, to_account_id=usd2, amount_cents=700, occurred_on=DAY
    )
    assert result["currency"] == "USD" and result["amount_brl"] is None
    assert get_db_revision(conn) == before + 1
    assert compute_account_balance_cents(conn, usd) == 9300
    assert compute_account_balance_cents(conn, usd2) == 700
    assert {tuple(r) for r in conn.execute("SELECT currency, amount_cents FROM transactions")} == {
        ("USD", 700),
        ("USD", -700),
    }


def test_legacy_bill_pay_guards_currency_and_next_occurrence_keeps_it(
    conn: sqlite3.Connection,
) -> None:
    brl, usd = _account(conn, initial=78_000), _account(conn, "USD", initial=7100)
    opts = {
        "context_id": "PF",
        "direction": "PAYABLE",
        "description": "Mensal",
        "amount_cents": 800,
        "due_date": DAY,
        "recurrence_rule": "MONTHLY",
        "reference_date": DAY,
    }
    bill = create_bill(conn, **opts, currency="usd")
    create_bill(conn, **{**opts, "due_date": "2027-03-08"})
    assert bill["currency"] == "USD" and bill["amount_brl"] is None
    before = get_db_revision(conn)
    with pytest.raises(PfoError, match="mesma moeda"):
        pay_bill(conn, bill_id=bill["id"], account_id=brl, paid_on=DAY)
    assert get_db_revision(conn) == before
    paid = pay_bill(conn, bill_id=bill["id"], account_id=usd, paid_on=DAY, reference_date=DAY)
    assert paid["currency"] == "USD" and paid["paid_amount_brl"] is None
    assert paid["bill"]["status"] == "PAGO"
    assert paid["next_recurring_bill"]["currency"] == "USD"
    assert compute_account_balance_cents(conn, usd) == 6300
    assert [
        tuple(row) for row in conn.execute("SELECT currency, amount_cents FROM transactions")
    ] == [("USD", -800)]
    listed = list_bills(conn, context_id="PF", reference_date=DAY)
    assert listed["total_amount_cents"] == 800
    assert listed["totals_by_currency"]["USD"]["amount_cents"] == 1600

    with pytest.raises(PfoError) as challenge:
        delete_bill_payment(conn, transaction_id=paid["transaction_id"])
    reverted = delete_bill_payment(
        conn,
        transaction_id=paid["transaction_id"],
        confirm_token=challenge.value.details["confirm_token"],
        reference_date=DAY,
    )
    assert reverted["currency"] == "USD" and reverted["reversed_amount_brl"] is None
    assert compute_account_balance_cents(conn, usd) == 7100


def test_checkpoint_exposes_missing_csv_debit_without_creating_adjustment(
    conn: sqlite3.Connection,
) -> None:
    account = _account(conn, initial=100_000)
    imported, _ = staging.import_financial_file(
        conn,
        context_id="PF",
        file_format="CSV",
        raw_content="id,description,date,amount_cents\nfirst,Movimento presente,2027-02-07,-5000\n",
    )
    draft_id = imported["drafts"][0]["id"]
    with pytest.raises(PfoError) as confirmation:
        staging.approve_staging_draft(conn, draft_id=draft_id, idempotency_key="csv-present")
    approved = staging.approve_staging_draft(
        conn,
        draft_id=draft_id,
        idempotency_key="csv-present",
        confirm_token=confirmation.value.details["confirm_token"],
    )
    present = pay_bill(
        conn, bill_id=approved["created_entity_id"], account_id=account, paid_on="2027-02-07"
    )
    create_transaction(conn, account_id=account, amount_cents=1100, occurred_on=NEXT_DAY)
    removed = create_transaction(conn, account_id=account, amount_cents=-11, occurred_on=DAY)
    conn.execute(
        "UPDATE transactions SET deleted_at = ? WHERE id = ?", (now_utc_iso(), removed["id"])
    )
    count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    revision = get_db_revision(conn)

    expected = {
        "context_id": "PF",
        "account_id": account,
        "statement_date": DAY,
        "statement_balance_cents": 75_000,
        "source_ref": "extrato-fevereiro.csv",
    }
    divergent = create_checkpoint(conn, **expected)
    assert divergent["status"] == "DIVERGENT"
    assert divergent["calculated_balance_cents"] == 95_000 and divergent["diff_cents"] == -20_000
    assert divergent["traced_transaction_ids"] == [present["transaction_id"]]
    assert divergent["included_transaction_count"] == 1
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == count
    assert get_db_revision(conn) == revision + 1

    create_transaction(conn, account_id=account, amount_cents=-20_000, occurred_on=DAY)
    reconciled = create_checkpoint(conn, **expected)
    assert reconciled["status"] == "RECONCILED" and reconciled["diff_cents"] == 0
    assert reconciled["included_transaction_count"] == 2
    by_id = {row["id"]: row for row in list_checkpoints(conn, account_id=account)}
    assert by_id[divergent["id"]]["diff_cents"] == -20_000
    assert list_audit(conn, entity_id=divergent["id"])[0]["after"]["traced_transaction_ids"] == [
        present["transaction_id"]
    ]
    assert list_checkpoints(conn, context_id="PJ", account_id=account) == []
    with pytest.raises(PfoError) as wrong_context:
        create_checkpoint(conn, **{**expected, "context_id": "PJ"})
    assert wrong_context.value.code == "NOT_FOUND"
    set_context_active(conn, "PF", is_active=False)
    assert list_checkpoints(conn) == []


def test_checkpoint_rejects_unsafe_difference(conn: sqlite3.Connection) -> None:
    acc = _account(conn, initial=fx.MAX_SAFE_CENTS)
    with pytest.raises(PfoError) as exc:
        create_checkpoint(
            conn, context_id="PF", account_id=acc, statement_date=DAY, statement_balance_cents=-1
        )
    assert exc.value.code == "VALIDATION_ERROR"
    assert list_checkpoints(conn) == []


def test_cli_exposes_four_new_routes_and_rejects_non_exact_values(db_path: Path) -> None:
    with closing(connect(db_path)) as conn:
        brl, eur = _account(conn, initial=50_000), _account(conn, "EUR")

    def cmd(tokens: list[str], data: dict[str, Any], *flags: str) -> Any:
        envelope, status = dispatch(
            ["finance", *tokens, "--db", str(db_path), "--json", json.dumps(data), *flags]
        )
        assert envelope.contract_version == "5.0"
        return envelope, status

    quote = {"pair": "EUR/BRL", "rate_type": "SCENARIO", "ref_date": DAY, "rate_decimal": "5.60"}
    envelope, code = cmd(["fx", "rate-set"], quote)
    assert code == 0 and envelope.data["rate_decimal"] == "5.60"
    for value in (5.60, False):
        envelope, code = cmd(["fx", "rate-set"], {**quote, "rate_decimal": value})
        assert code != 0 and envelope.error.code == "VALIDATION_ERROR"
    envelope, code = cmd(
        ["fx", "transfer"], _transfer_args(brl, eur), "--idempotency-key", "test-fx"
    )
    assert code == 0 and envelope.data["dest_currency"] == "EUR"
    envelope, code = cmd(
        ["checkpoint", "create"],
        {
            "context_id": "PF",
            "account_id": eur,
            "statement_date": NEXT_DAY,
            "statement_balance_cents": 10_000,
        },
    )
    assert code == 0 and envelope.data["status"] == "RECONCILED"
    envelope, code = cmd(["checkpoint", "list"], {"context_id": "PF", "account_id": eur})
    assert code == 0 and envelope.data[0]["diff_cents"] == 0


def test_restore_encrypted_v11_migrates_balances_limits_audit_and_invalidates_live_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_migrations = tmp_path / "legacy-migrations"
    legacy_migrations.mkdir()
    files = sorted(migrator.MIGRATIONS_DIR.glob("00[1-9]_*.sql"))
    assert len(files) == 9
    for path in files:
        shutil.copyfile(path, legacy_migrations / path.name)
    legacy = tmp_path / "legacy-v11.db"
    archive = tmp_path / "snapshot-v11.pfo"
    passphrase = secrets.token_urlsafe(24)
    params = {"account_id": "acc_legacy"}
    with monkeypatch.context() as isolated:
        isolated.setattr(migrator, "MIGRATIONS_DIR", legacy_migrations)
        isolated.setattr(migrator, "SCHEMA_VERSION", "1.1")
        with closing(connect(legacy)) as conn:
            assert len(migrator.apply_migrations(conn)) == 9
            init_system(conn, contexts=["PF"])
            # Init imports the current version statically. Restore the legacy system metadata.
            conn.execute("UPDATE system_config SET value = '1.1' WHERE key = 'schema_version'")
            now = now_utc_iso()
            conn.execute(
                """
                INSERT INTO accounts (id, context_id, name, initial_balance_cents, created_at, updated_at)
                VALUES ('acc_legacy', 'PF', 'Conta histórica', 100000, ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO transactions (id, context_id, account_id, amount_cents, occurred_on, created_at)
                VALUES ('tx_legacy', 'PF', 'acc_legacy', -20000, ?, ?)
                """,
                (DAY, now),
            )
            conn.execute(
                """
                INSERT INTO credit_cards (
                    id, context_id, name, limit_total_cents, closing_day, due_day, created_at, updated_at
                ) VALUES ('card_legacy', 'PF', 'Cartão histórico', 350000, 20, 5, ?, ?)
                """,
                (now, now),
            )
            audit_id = record_audit(
                conn,
                entity_type="transactions",
                entity_id="tx_legacy",
                action="CREATE",
                before=None,
                after={"amount_cents": -20_000},
            )
            issued = issue_confirmation_token(
                conn,
                operation="finance.account.delete",
                target_id="acc_legacy",
                params=params,
                ttl_seconds=3600,
            )
            original = list_audit(conn, entity_id="tx_legacy")
            assert tuple(
                conn.execute(
                    "SELECT used_at, expires_at FROM confirmation_tokens WHERE token = ?",
                    (issued["token"],),
                ).fetchone()
            ) == (None, issued["expires_at"])
            assert issued["expires_at"] > now_utc_iso()
            backup, _ = export_pfo_archive(conn, output_path=archive, passphrase=passphrase)
            assert backup["encrypted"]
            assert get_config(conn, "schema_version") == "1.1"

    restored_path = tmp_path / "restored.db"
    assert not restored_path.exists()
    response, exit_code = dispatch(
        [
            "portability",
            "restore",
            "--db",
            str(restored_path),
            "--json",
            json.dumps({"input_path": str(archive)}),
            "--passphrase-stdin",
        ],
        stdin_text=passphrase + "\n",
    )
    assert exit_code == 0 and response.ok
    assert (
        response.data["source_schema_version"] == "1.1" and response.data["schema_version"] == "5.0"
    )
    with closing(connect(restored_path)) as conn:
        assert get_config(conn, "schema_version") == "5.0"
        assert migrator.get_applied_migrations(conn) == [
            path.stem for path in sorted(migrator.MIGRATIONS_DIR.glob("*.sql"))
        ]
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
        assert compute_account_balance_cents(conn, "acc_legacy") == 80_000
        assert get_card_limit_status(conn, "card_legacy")["limit_available_cents"] == 350_000
        assert list_audit(conn, entity_id="tx_legacy") == original and original[0]["id"] == audit_id
        assert tuple(
            conn.execute(
                "SELECT amount_cents, base_amount_cents, currency FROM transactions WHERE id = 'tx_legacy'"
            ).fetchone()
        ) == (-20_000, -20_000, "BRL")
        assert conn.execute("SELECT COUNT(*) FROM confirmation_tokens").fetchone()[0] == 0
        with pytest.raises(PfoError) as rejected:
            require_confirmation(
                conn,
                token=issued["token"],
                operation="finance.account.delete",
                target_id="acc_legacy",
                params=params,
            )
        assert rejected.value.code == "CONFIRMATION_REQUIRED"
