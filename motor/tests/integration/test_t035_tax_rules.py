"""FR-047 and the TC-034 foundation: PF tax rules, losses and credit balances."""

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
from pfo.core.errors import PfoError
from pfo.storage import migrator
from pfo.storage.db import connect, get_db_revision, transaction
from pfo.wealth.instruments import create_instrument
from pfo.wealth.ledger import record_event
from pfo.wealth.tax_rules import (
    consume_irrf_credits,
    get_irrf_credits,
    get_loss_buckets,
    list_tax_rules,
    record_irrf_credit,
    record_loss_bucket,
    register_tax_rule,
    resolve_tax_rule,
)

_TAX_TABLES = {
    "tax_rules_effective_from",
    "loss_carryforward_buckets",
    "irrf_credits_ledger",
    "tax_monthly_closings",
}


@pytest.fixture
def bank(tmp_path: Path) -> Path:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        migrator.apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
    return path


@pytest.fixture
def conn(bank: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(bank)) as connection:
        yield connection


def _cli(bank: Path, cmd: str, **payload: Any) -> tuple[Any, int]:
    return dispatch(["wealth", "tax", cmd, "--db", str(bank), "--json", json.dumps(payload)])


def _tax_rule(
    conn: sqlite3.Connection, asset_scope: str, trigger: str, when: str
) -> dict[str, Any]:
    rule = resolve_tax_rule(conn, asset_scope=asset_scope, trigger_event=trigger, fact_date=when)
    assert rule is not None
    return rule


def test_upgrade_001_through_014_preserves_existing_data_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = tmp_path / "migration-013"
    legacy.mkdir()
    expected = sorted(migrator.MIGRATIONS_DIR.glob("*.sql"))
    for path in expected:
        if path.name[:3] <= "013":
            (legacy / path.name).write_bytes(path.read_bytes())
    with closing(connect(tmp_path / "legacy.db")) as db:
        with monkeypatch.context() as patch:
            patch.setattr(migrator, "MIGRATIONS_DIR", legacy)
            installed = migrator.apply_migrations(db)
        assert len(installed) == 13
        # Fresh 001..014 migrations also run before PF/PJ have been initialized.
        db.execute(
            "INSERT INTO system_config (key, value, updated_at) VALUES ('synthetic', 'preserved', '')"
        )
        assert db.execute("SELECT COUNT(*) FROM contexts").fetchone()[0] == 0
        applied = migrator.apply_migrations(db)
        assert applied[0] == "014_v3_tax_engine"
        assert migrator.get_applied_migrations(db) == [path.stem for path in expected]
        assert db.execute("SELECT value FROM system_config WHERE key = 'synthetic'").fetchone()[
            0
        ] == ("preserved")
        schema = [
            row
            for row in db.execute("SELECT type, tbl_name, sql FROM sqlite_master")
            if row["tbl_name"] in _TAX_TABLES
        ]
        assert {row["tbl_name"] for row in schema if row["type"] == "table"} == _TAX_TABLES
        assert all(row["type"] != "trigger" for row in schema)
        assert all(
            " REAL" not in row["sql"].upper() and " FLOAT" not in row["sql"].upper()
            for row in schema
            if row["sql"] is not None
        )
        versions = db.execute(
            "SELECT COUNT(*) FROM tax_rules_effective_from WHERE version = 'v3.0-br-2026.1'"
        ).fetchone()
        assert versions[0] == 9
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        snapshot = list(db.iterdump())
        assert migrator.apply_migrations(db) == []
        assert list(db.iterdump()) == snapshot


def test_seeds_preserve_exact_rates_vigencies_and_pending_flag(
    conn: sqlite3.Connection, bank: Path
) -> None:
    jcp_2025 = _tax_rule(conn, "JCP", "JCP", "2025-12-15")
    jcp_2026 = _tax_rule(conn, "JCP", "JCP", "2026-01-15")
    assert jcp_2025["params"]["rate_decimal"] == "0.15"
    assert _tax_rule(conn, "JCP", "JCP", "2025-12-31")["id"] == jcp_2025["id"]
    assert jcp_2026["params"]["rate_decimal"] == "0.175"
    assert _tax_rule(conn, "JCP", "JCP", "2026-01-01")["id"] == jcp_2026["id"]
    assert jcp_2025["legal_ref"] == "Lei 9.249/1995 art. 9"
    assert jcp_2026["legal_ref"] == "LC 224/2025"
    swing = _tax_rule(conn, "ACOES_SWING", "SELL", "2026-01-15")
    assert swing["params"] == {
        "rate_decimal": "0.15",
        "exemption_sales_cents": 2_000_000,
        "irrf_rate_decimal": "0.00005",
        "darf_code": "6015",
        "mp_1303_2025_excluded": True,
    }
    for scope, rate, irrf_rate in (
        ("DAY_TRADE", "0.20", "0.01"),
        ("ETF_ACOES_SWING", "0.15", "0.00005"),
        ("FII_DISPOSAL", "0.20", "0.00005"),
    ):
        params = _tax_rule(conn, scope, "SELL", "2026-12-01")["params"]
        assert (params["rate_decimal"], params["irrf_rate_decimal"]) == (rate, irrf_rate)
        assert params["exemption_sales_cents"] == 0 and params["darf_code"] == "6015"
    result, status = _cli(
        bank, "rules-list", context="PF", effective_on="2026-12-01", trigger_event="DIVIDEND"
    )
    assert status == 0 and result.contract_version == "5.0"
    [draft] = result.data
    assert (
        draft["regulation_status"] == draft["params"]["status_flag"] == "DRAFT_PENDING_REGULATION"
    )
    assert draft["params"]["rate_decimal"] == "0.10"
    assert draft["params"]["monthly_payer_threshold_cents"] == 5_000_000
    assert not list_tax_rules(conn, trigger_event="DIVIDEND", include_drafts=False)
    assert not list_tax_rules(conn, trigger_event="DIVIDEND", effective_on="2025-12-31")
    for scope in ("DECRIPTO_INFO", "VGBL_600K_INFO"):
        info = _tax_rule(conn, scope, "INFO", "2026-12-01")["params"]
        assert info["informational_only"] is True
        assert info["auto_tax_scope"] == "OUT_OF_AUTO_TAX_SCOPE"
    vgbl = _tax_rule(conn, "VGBL_600K_INFO", "INFO", "2026-01-01")
    assert vgbl["params"]["annual_contributions_threshold_cents"] == 60_000_000


def test_rule_append_replays_without_mutation_and_preserves_history(
    conn: sqlite3.Connection,
) -> None:
    before = _tax_rule(conn, "JCP", "JCP", "2026-01-15")
    version = "test-future-only"
    data = {
        "version": version,
        "asset_scope": "JCP",
        "trigger_event": "JCP",
        "legal_ref": "Regra sintética de teste",
        "effective_from": "2028-01-01",
        "effective_to": "2028-12-31",
    }
    with pytest.raises(PfoError) as rejected:
        register_tax_rule(conn, **data, params={"other": [0.2]})
    assert rejected.value.code == "VALIDATION_ERROR"
    revision = get_db_revision(conn)
    params = {"rate_decimal": "0.19"}
    new = register_tax_rule(conn, **data, params=params)
    assert register_tax_rule(conn, **data, params=params)["id"] == new["id"]
    assert get_db_revision(conn) == revision + 1
    assert _tax_rule(conn, "JCP", "JCP", "2026-01-15") == before
    assert _tax_rule(conn, "JCP", "JCP", "2028-12-31")["version"] == version
    assert (
        resolve_tax_rule(conn, asset_scope="JCP", trigger_event="JCP", fact_date="2029-01-01")
        is None
    )
    with pytest.raises(PfoError) as backdated:
        register_tax_rule(conn, **{**data, "effective_from": "2027-12-31"}, params=params)
    assert backdated.value.code == "VALIDATION_ERROR"
    with pytest.raises(PfoError) as conflict:
        register_tax_rule(conn, **data, params={"rate_decimal": "0.21"})
    assert conflict.value.code == "VALIDATION_ERROR"
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE entity_type = 'tax_rules_effective_from'"
        ).fetchone()[0]
        == 1
    )


def test_a_draft_does_not_fall_back_to_an_older_confirmed_rule(conn: sqlite3.Connection) -> None:
    model = {
        "asset_scope": "SYNTHETIC_REGULATION",
        "trigger_event": "DIVIDEND",
        "legal_ref": "Regra sintética",
        "params": {"rate_decimal": "0.10"},
    }
    confirmed = register_tax_rule(conn, **model, version="one", effective_from="2026-01-01")
    draft = register_tax_rule(
        conn,
        **model,
        version="two",
        effective_from="2027-01-01",
        regulation_status="DRAFT_PENDING_REGULATION",
    )
    assert _tax_rule(conn, "SYNTHETIC_REGULATION", "DIVIDEND", "2026-12-31") == confirmed
    assert _tax_rule(conn, "SYNTHETIC_REGULATION", "DIVIDEND", "2027-01-01") == draft
    assert (
        list_tax_rules(
            conn,
            asset_scope="SYNTHETIC_REGULATION",
            effective_on="2027-01-01",
            include_drafts=False,
        )
        == []
    )

    successor = register_tax_rule(conn, **model, version="three", effective_from="2027-01-01")
    assert _tax_rule(conn, "SYNTHETIC_REGULATION", "DIVIDEND", "2027-01-01") == successor
    recorded = list_tax_rules(conn, asset_scope="SYNTHETIC_REGULATION")
    assert {rule["id"]: rule["regulation_status"] for rule in recorded} == {
        confirmed["id"]: "CONFIRMED",
        draft["id"]: "DRAFT_PENDING_REGULATION",
        successor["id"]: "CONFIRMED",
    }


@pytest.mark.parametrize("value", [0, 1, "0.25"])
def test_sql_rejects_non_null_pending_even_when_tax_is_zero(
    conn: sqlite3.Connection, value: int | str
) -> None:
    sql = """
        INSERT INTO tax_monthly_closings (
            id, context_id, month_ref, rules_version, status, tax_due_cents, memory_json, created_at
        ) VALUES (?, 'PF', '2026-01', 'v3.0-br-2026.1', ?, ?, '{}', '2026-02-01T00:00:00Z')
        """
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute(sql, ("bad", "PENDENTE", value))
    conn.execute(sql, ("good", "PENDENTE", None))
    conn.execute(sql, ("exempt", "ISENTO", 0))
    assert (
        conn.execute("SELECT tax_due_cents FROM tax_monthly_closings WHERE id='good'").fetchone()[0]
        is None
    )


def test_sql_enforces_integer_balances_scope_and_credit_ceiling(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute(
            "INSERT INTO loss_carryforward_buckets VALUES "
            "('bad', 'PF', 'FII', '2026-01', 0, ?, 0, '')",
            ("0.5",),
        )
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute(
            "INSERT INTO irrf_credits_ledger VALUES "
            "('bad-source', 'PF', '2026-01', 'not-an-event', 15, 2, '')"
        )
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute(
            "INSERT INTO irrf_credits_ledger VALUES "
            "('overdrawn', 'PF', '2026-01', NULL, 15, 16, '')"
        )


def test_loss_baskets_carry_only_own_balance_and_never_impose_future_loss(
    conn: sqlite3.Connection, bank: Path
) -> None:
    for basket, amount in (("SWING_ACTIONS", 1300), ("DAY_TRADE", 700), ("FII", 250)):
        result, status = _cli(
            bank,
            "losses",
            context="PF",
            action="seed-opening",
            month_ref="2025-12",
            bucket_type=basket,
            opening_cents=amount,
        )
        assert status == 0 and result.data["closing_cents"] == amount
    mutation = {"context_id": "PF", "bucket_type": "SWING_ACTIONS", "month_ref": "2026-01"}
    after = record_loss_bucket(
        conn, **mutation, opening_cents=1300, delta_cents=-350, closing_cents=950
    )
    assert after["closing_cents"] == 950
    assert (
        record_loss_bucket(
            conn, **mutation, opening_cents=1300, delta_cents=-350, closing_cents=950
        )
        == after
    )
    for args, balances in (
        ({**mutation, "month_ref": "2026-02"}, (1300, -350, 950)),
        ({**mutation, "month_ref": "2025-11"}, (950, 0, 950)),
        ({**mutation, "month_ref": "2026-02", "bucket_type": "DAY_TRADE"}, (950, 0, 950)),
        ({**mutation, "month_ref": "2026-02"}, (950, -950, 1)),
        ({**mutation, "month_ref": "2026-02"}, (True, 0, 1)),
    ):
        with pytest.raises(PfoError) as exc:
            record_loss_bucket(
                conn,
                **args,
                opening_cents=balances[0],
                delta_cents=balances[1],
                closing_cents=balances[2],
            )
        assert exc.value.code == "VALIDATION_ERROR"
    old = get_loss_buckets(conn, context_id="PF", up_to_month="2025-12")
    assert {row["bucket_type"]: row["closing_cents"] for row in old} == {
        "SWING_ACTIONS": 1300,
        "DAY_TRADE": 700,
        "FII": 250,
    }
    listed, status = _cli(
        bank, "losses", context="PF", month_ref="2026-01", bucket_type="SWING_ACTIONS"
    )
    assert status == 0 and [row["closing_cents"] for row in listed.data] == [1300, 950]
    assert conn.execute("SELECT COUNT(*) FROM irrf_credits_ledger").fetchone()[0] == 0


def _source(conn: sqlite3.Connection, context: str) -> str:
    asset = create_instrument(
        conn,
        asset_class="ACOES",
        name=f"Ativo sintético {context}",
        issuer="Emissor sintético",
        tax_regime="RENDA_VARIAVEL",
    )["id"]
    event = record_event(
        conn,
        context_id=context,
        instrument_id=asset,
        event_type="SELL",
        trade_date="2026-01-15",
        qty_decimal="1",
        gross_cents=20_000,
        irrf_cents=6,
    )
    return str(event["id"])


def test_irrf_ledger_deduplicates_evidence_and_never_consumes_from_future(
    conn: sqlite3.Connection, bank: Path
) -> None:
    pf_event = _source(conn, "PF")
    pj_event = _source(conn, "PJ")
    credit = record_irrf_credit(
        conn, context_id="PF", month_ref="2026-01", amount_cents=6, source_event_id=pf_event
    )
    assert (
        record_irrf_credit(
            conn, context_id="PF", month_ref="2026-01", amount_cents=6, source_event_id=pf_event
        )
        == credit
    )
    with pytest.raises(PfoError) as foreign:
        record_irrf_credit(
            conn, context_id="PF", month_ref="2026-01", amount_cents=6, source_event_id=pj_event
        )
    assert foreign.value.code == "NOT_FOUND"
    old = record_irrf_credit(conn, context_id="PF", month_ref="2025-12", amount_cents=12)
    future = record_irrf_credit(conn, context_id="PF", month_ref="2026-02", amount_cents=40)
    with pytest.raises(PfoError, match="elegível"):
        consume_irrf_credits(
            conn, context_id="PF", month_ref="2026-01", amount_cents=1, credit_ids=[future["id"]]
        )
    applied = consume_irrf_credits(
        conn,
        context_id="PF",
        month_ref="2026-01",
        amount_cents=14,
        credit_ids=[credit["id"], old["id"]],
    )
    assert applied["consumed_cents"] == 14
    assert [part["credit_id"] for part in applied["allocations"]] == [old["id"], credit["id"]]
    assert [part["amount_cents"] for part in applied["allocations"]] == [12, 2]
    result, status = _cli(bank, "irrf", context="PF", month_ref="2026-01", only_available=True)
    assert status == 0 and result.data[0]["available_cents"] == 4
    reallocation = consume_irrf_credits(conn, context_id="PF", month_ref="2026-01", amount_cents=10)
    assert (reallocation["consumed_cents"], reallocation["remaining_cents"]) == (4, 6)
    assert get_irrf_credits(conn, context_id="PF", month_ref="2026-01", only_available=True) == []
    assert get_irrf_credits(conn, context_id="PF", month_ref="2026-02")[0]["available_cents"] == 40
    assert get_loss_buckets(conn, context_id="PF") == []
    assert conn.execute("SELECT COUNT(*) FROM tax_monthly_closings").fetchone()[0] == 0


def test_concurrent_irrf_consumers_cannot_spend_same_credit(
    conn: sqlite3.Connection, bank: Path
) -> None:
    credit = record_irrf_credit(conn, context_id="PF", month_ref="2026-01", amount_cents=100)
    barrier = Barrier(2, timeout=10)

    def consume() -> int:
        with closing(connect(bank)) as debtor:
            barrier.wait()
            result = consume_irrf_credits(
                debtor,
                context_id="PF",
                month_ref="2026-01",
                amount_cents=80,
                credit_ids=[credit["id"]],
            )
            return int(result["consumed_cents"])

    with ThreadPoolExecutor(max_workers=2) as executor:
        jobs = [executor.submit(consume) for _ in range(2)]
        assert sorted(job.result(timeout=20) for job in jobs) == [20, 80]
    [row] = get_irrf_credits(conn, context_id="PF")
    assert row["consumed_cents"] == 100 and row["available_cents"] == 0
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE entity_id = ? AND action = 'CONSUME'",
            (credit["id"],),
        ).fetchone()[0]
        == 2
    )


def test_failed_tax_mutations_rollback_values_and_audit(conn: sqlite3.Connection) -> None:
    before = get_db_revision(conn)
    with pytest.raises(RuntimeError, match="synthetic"), transaction(conn, immediate=True):
        record_loss_bucket(
            conn,
            context_id="PF",
            bucket_type="FII",
            month_ref="2026-01",
            opening_cents=0,
            delta_cents=1,
            closing_cents=1,
        )
        record_irrf_credit(conn, context_id="PF", month_ref="2026-01", amount_cents=1)
        raise RuntimeError("synthetic rollback")
    assert get_db_revision(conn) == before
    assert get_loss_buckets(conn, context_id="PF") == []
    assert get_irrf_credits(conn, context_id="PF") == []
    for cmd in ("rules-list", "losses", "irrf"):
        with pytest.raises(PfoError, match="exclusivos de PF"):
            {"rules-list": list_tax_rules, "losses": get_loss_buckets, "irrf": get_irrf_credits}[
                cmd
            ](conn, context_id="PJ")
