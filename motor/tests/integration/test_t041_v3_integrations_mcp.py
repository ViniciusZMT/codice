"""FR-055 integration and the profile-scoped v3 read-only MCP surface."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from pfo.agenda.alerts_bridge import sync_financial_alerts
from pfo.cli import dispatch
from pfo.core.contexts import init_system, set_config
from pfo.finance.forecast import compute_forecast
from pfo.storage.db import connect, get_db_revision, transaction
from pfo.storage.migrator import apply_migrations
from pfo.wealth.fgc import upsert_conglomerate
from pfo.wealth.fundamentals_cache import ingest_fundamentals
from pfo.wealth.instruments import add_instrument_alias, create_instrument
from pfo.wealth.ips import set_ips_policy
from pfo.wealth.ledger import record_event, reverse_event
from pfo.wealth.lenses import register_custom_lens
from pfo.wealth.performance import upsert_benchmark_point, upsert_market_price
from pfo.wealth.tax_engine import close_tax_month
from pfo.wealth.tax_rules import record_irrf_credit, record_loss_bucket

REFERENCE = "2026-11-10"
MONTH = "2026-10"


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, path


def _day(offset: int) -> str:
    return (date.fromisoformat(REFERENCE) + timedelta(days=offset)).isoformat()


def _asset(conn: sqlite3.Connection, cls: str = "ACOES", **kwargs: Any) -> str:
    params = {
        "asset_class": cls,
        "name": "Ativo sintético",
        "issuer": "Emissor de teste",
        "tax_regime": "REGRESSIVO_RF" if cls == "RENDA_FIXA_CDB" else "RENDA_VARIAVEL",
        **kwargs,
    }
    return str(create_instrument(conn, **params)["id"])


def _event(conn: sqlite3.Connection, asset: str, **kwargs: Any) -> str:
    return str(
        record_event(
            conn,
            **{
                "context_id": "PF",
                "instrument_id": asset,
                "event_type": "BUY",
                "trade_date": _day(-10),
                "qty_decimal": "1",
                "gross_cents": 1000,
                "evidence_ref": "fixture-not-a-public-document",
                **kwargs,
            },
        )["id"]
    )


def test_announced_dividend_cash_flow_net_ranges_reversals_and_profile(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = bank
    asset = _asset(conn)
    usd = _asset(conn, currency="USD")
    _event(
        conn,
        asset,
        event_type="DIVIDEND",
        qty_decimal="0",
        gross_cents=2_000,
        irrf_cents=120,
        payload={"payment_date": _day(12)},
        settle_date=_day(13),
    )
    _event(conn, asset, event_type="JCP", gross_cents=1_000, irrf_cents=250, settle_date=_day(30))
    _event(
        conn,
        asset,
        event_type="INTEREST",
        gross_cents=800,
        irrf_cents=50,
        payload={"payment_date": REFERENCE, "announced": True},
    )
    _event(conn, asset, event_type="DIVIDEND", gross_cents=500, payload={"payment_date": REFERENCE})
    _event(conn, asset, event_type="DIVIDEND", gross_cents=900, payload={"payment_date": _day(31)})
    _event(conn, asset, event_type="INTEREST", gross_cents=600, payload={"payment_date": _day(61)})
    _event(
        conn, asset, event_type="DIVIDEND", gross_cents=12000, payload={"payment_date": _day(91)}
    )
    _event(conn, asset, event_type="INTEREST", gross_cents=9000, payload={"payment_date": _day(-1)})
    _event(
        conn,
        asset,
        event_type="DIVIDEND",
        gross_cents=9000,
        payload={"payment_date": _day(3), "payment_status": "PAID"},
    )
    _event(conn, usd, event_type="DIVIDEND", gross_cents=1_000, payload={"payment_date": _day(3)})
    prior = _event(
        conn, asset, event_type="DIVIDEND", gross_cents=60_000, payload={"payment_date": _day(12)}
    )
    reverse_event(conn, context_id="PF", event_id=prior, trade_date=_day(-1))
    _event(
        conn,
        asset,
        context_id="PJ",
        event_type="DIVIDEND",
        gross_cents=700,
        trade_date=_day(12),
        payload={"payment_date": _day(12)},
    )
    revision = get_db_revision(conn)
    pf30 = compute_forecast(conn, context_id="PF", reference_date=REFERENCE, days=30)
    assert pf30["daily_series"][12]["inflows_cents"] == 1880
    assert pf30["daily_series"][13]["inflows_cents"] == 0  # payment_date wins over settle_date
    assert pf30["daily_series"][0]["inflows_cents"] == 750
    assert pf30["daily_series"][30]["inflows_cents"] == 750
    assert pf30["total_inflows_cents"] == pf30["announced_dividends_inflow_cents"] == 3380
    for days, total in ((60, 4280), (90, 4880)):
        pf = compute_forecast(conn, context_id="PF", reference_date=REFERENCE, days=days)
        assert pf["announced_dividends_inflow_cents"] == pf["end_balance_cents"] == total
    consolidated = compute_forecast(conn, context_id="ALL", reference_date=REFERENCE, days=30)
    assert consolidated["announced_dividends_inflow_cents"] == 4080
    assert consolidated["by_context"]["PJ"]["announced_dividends_inflow_cents"] == 700
    assert get_db_revision(conn) == revision
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0


def _closing(
    conn: sqlite3.Connection,
    record: str,
    *,
    status: str,
    amount: int | None,
    due: str | None,
    timestamp: str,
    month: str = MONTH,
    context: str = "PF",
    code: str | None = "6015",
) -> None:
    conn.execute(
        """
        INSERT INTO tax_monthly_closings
        (id,context_id,month_ref,rules_version,status,tax_due_cents,darf_code,due_date,memory_json,created_at)
        VALUES (?, ?, ?, 'fixture', ?, ?, ?, ?, '{}', ?)
        """,
        (record, context, month, status, amount, code, due, timestamp),
    )


def _wealth_actions(report: dict[str, Any], prefix: str) -> list[dict[str, Any]]:
    return [action for action in report["actions"] if action["source_id"].startswith(prefix)]


def test_darf_from_tax_engine_is_idempotent_and_latest_state_removes_stale_reminders(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, path = bank
    asset = _asset(conn)
    _event(conn, asset, trade_date="2026-10-02", qty_decimal="3", gross_cents=2_000_000)
    _event(
        conn,
        asset,
        event_type="SELL",
        trade_date="2026-10-08",
        qty_decimal="3",
        gross_cents=2_280_000,
    )
    closing_report = close_tax_month(conn, context_id="PF", month_ref=MONTH)
    assert closing_report["status"] == "FECHADO"
    assert closing_report["tax_due_cents"] == 42000 and closing_report["darf_code"] == "6015"
    assert closing_report["due_date"] == "2026-11-30"
    latest_time = conn.execute(
        "SELECT created_at FROM tax_monthly_closings WHERE context_id = 'PF'"
    ).fetchone()[0]
    with transaction(conn, immediate=True):
        _closing(
            conn,
            "other-code",
            status="FECHADO",
            amount=900,
            due=_day(20),
            timestamp=latest_time,
            month="2026-09",
            code="0211",
        )
        _closing(
            conn,
            "wrong-profile",
            status="FECHADO",
            amount=900,
            due=_day(20),
            timestamp=latest_time,
            context="PJ",
        )
    result, code = dispatch(
        [
            "agenda",
            "sync-alerts",
            "--db",
            str(path),
            "--json",
            json.dumps({"context_id": "PF", "reference_date": REFERENCE, "days": 30}),
        ]
    )
    assert code == 0
    actions = _wealth_actions(result.data, "darf_6015:")
    assert [item["source_id"] for item in actions] == [
        f"darf_6015:{MONTH}:d5",
        f"darf_6015:{MONTH}:d0",
    ]
    assert actions[0]["event"]["start_at"] == "2026-11-25T12:00:00Z"
    assert actions[1]["event"]["start_at"] == "2026-11-30T12:00:00Z"
    assert "420,00" in actions[0]["event"]["description"]
    assert (
        sync_financial_alerts(conn, context_id="PF", reference_date=REFERENCE, days=30)["actions"]
        == []
    )
    assert not _wealth_actions(
        sync_financial_alerts(conn, context_id="PJ", reference_date=REFERENCE, days=30),
        "darf_6015:",
    )
    with transaction(conn, immediate=True):
        _closing(
            conn, "revised", status="FECHADO", amount=45000, due=_day(21), timestamp=latest_time
        )
        set_config(conn, "alert_days_darf", "2,0")
    changed = _wealth_actions(
        sync_financial_alerts(conn, context_id="PF", reference_date=REFERENCE, days=30),
        "darf_6015:",
    )
    assert {row["action"] for row in changed} == {
        "CREATE_EXTERNAL",
        "UPDATE_EXTERNAL",
        "DELETE_EXTERNAL",
    }
    [updated] = [row for row in changed if row["action"] == "UPDATE_EXTERNAL"]
    assert (
        updated["event_id"] == actions[1]["event_id"]
        and "450,00" in updated["event"]["description"]
    )
    with transaction(conn, immediate=True):
        # Deliberately tie created_at. The latest insert (not a prior positive close) controls the agenda.
        _closing(conn, "pending", status="PENDENTE", amount=None, due=None, timestamp=latest_time)
    removed = _wealth_actions(
        sync_financial_alerts(conn, context_id="PF", reference_date=REFERENCE, days=30),
        "darf_6015:",
    )
    assert len(removed) == 2 and all(row["action"] == "DELETE_EXTERNAL" for row in removed)
    with transaction(conn, immediate=True):
        _closing(
            conn, "restore-fixture", status="FECHADO", amount=1, due=_day(15), timestamp=latest_time
        )
    assert (
        len(
            _wealth_actions(
                sync_financial_alerts(
                    conn, context_id="PF", reference_date=REFERENCE, days=30, alert_days_darf=[0]
                ),
                "darf_6015:",
            )
        )
        == 1
    )
    with transaction(conn, immediate=True):
        _closing(
            conn, "exempt", status="ISENTO", amount=0, due=None, timestamp=latest_time, code=None
        )
    [deleted] = _wealth_actions(
        sync_financial_alerts(
            conn, context_id="PF", reference_date=REFERENCE, days=30, alert_days_darf=[0]
        ),
        "darf_6015:",
    )
    assert deleted["action"] == "DELETE_EXTERNAL"
    assert (
        sync_financial_alerts(conn, context_id="PF", reference_date=REFERENCE, days=30)["actions"]
        == []
    )


def test_rf_maturity_reminders_follow_active_lots_and_withdrawals(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = bank
    asset = _asset(conn, "RENDA_FIXA_CDB", name="Nome privado do instrumento")
    _event(
        conn,
        asset,
        qty_decimal="5",
        payload={"lot_id": "ref privada do lote", "maturity_date": _day(18)},
    )
    _event(conn, asset, payload={"lot_id": "resgatado", "maturity_date": _day(12)})
    _event(
        conn,
        asset,
        event_type="REDEMPTION",
        qty_decimal="1",
        trade_date=_day(-2),
        payload={"lot_id": "resgatado"},
    )
    undone = _event(conn, asset, payload={"maturity_date": _day(7)})
    reverse_event(conn, context_id="PF", event_id=undone, trade_date=_day(-2))
    _event(conn, asset, payload={"maturity_date": _day(31)})
    _event(conn, asset, context_id="PJ", payload={"maturity_date": _day(7)})
    first = sync_financial_alerts(
        conn, context_id="PF", reference_date=REFERENCE, days=30, alert_days_rf_maturity=[0]
    )
    [notice] = _wealth_actions(first, "rf_maturity:")
    assert notice["event"]["start_at"] == f"{_day(18)}T12:00:00Z"
    assert "CDB" in notice["event"]["title"]
    assert "Nome privado" not in json.dumps(notice) and "ref privada" not in json.dumps(notice)
    _event(
        conn,
        asset,
        event_type="REDEMPTION",
        qty_decimal="2",
        trade_date=_day(-1),
        payload={"lot_id": "ref privada do lote"},
    )
    assert (
        sync_financial_alerts(conn, context_id="PF", reference_date=REFERENCE, days=30)["actions"]
        == []
    )
    _event(
        conn,
        asset,
        event_type="REDEMPTION",
        qty_decimal="3",
        trade_date=REFERENCE,
        payload={"lot_id": "ref privada do lote"},
    )
    [removed] = _wealth_actions(
        sync_financial_alerts(conn, context_id="PF", reference_date=REFERENCE, days=30),
        "rf_maturity:",
    )
    assert removed["event_id"] == notice["event_id"] and removed["action"] == "DELETE_EXTERNAL"
    assert (
        len(
            _wealth_actions(
                sync_financial_alerts(conn, context_id="PJ", reference_date=REFERENCE, days=30),
                "rf_maturity:",
            )
        )
        == 1
    )


def _tool_call(request_id: int, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _stdio(
    path: Path, calls: list[dict[str, Any]], *, context: str = "PF"
) -> tuple[dict[int, Any], bytes]:
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    ready = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    data = "".join(
        json.dumps(message) + "\n" for message in [init, ready, listing, *calls]
    ).encode()
    env = os.environ.copy()
    for name in ("PFO_HUMAN_APPROVAL_SECRET", "PFO_HUMAN_APPROVER_ANCHOR_FILE", "PFO_PASSPHRASE"):
        env.pop(name, None)
    process = subprocess.run(
        ["uv", "run", "pfo-mcp", "--context", context, "--db", str(path)],
        input=data,
        capture_output=True,
        timeout=60,
        env=env,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    return {
        reply["id"]: reply["result"] for reply in map(json.loads, process.stdout.splitlines())
    }, process.stdout + process.stderr


def test_six_v3_tools_real_stdio_ro_and_cross_profile_denials(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, path = bank
    group = upsert_conglomerate(conn, name="Banco de teste")["id"]
    rf = _asset(conn, "RENDA_FIXA_CDB", fgc_eligible=True, conglomerate_id=group)
    stock = _asset(conn)
    pj_only = _asset(conn, name="PJ sigiloso")
    add_instrument_alias(conn, instrument_id=stock, ticker="PETR4", valid_from="2026-01-01")
    add_instrument_alias(conn, instrument_id=pj_only, ticker="VALE3", valid_from="2026-01-01")
    _event(conn, stock, trade_date=_day(-20))
    _event(conn, rf, trade_date=_day(-20), payload={"curve_value_cents": 1200})
    _event(conn, pj_only, context_id="PJ", trade_date=_day(-20))
    for day, price in ((_day(-10), "10"), (REFERENCE, "12")):
        upsert_market_price(
            conn, instrument_id=stock, price_date=day, close_decimal=price, source="TEST"
        )
        upsert_market_price(
            conn, instrument_id=rf, price_date=day, close_decimal="12", source="TEST"
        )
        upsert_benchmark_point(conn, code="CDI", ref_date=day, value_decimal=price, source="TEST")
    set_ips_policy(
        conn, context_id="PF", name="Metas do Titular", target_weights_pct={"ACOES": 60, "RF": 40}
    )
    ingest_fundamentals(
        conn,
        instrument_id=stock,
        metrics={"lpa": 2, "vpa": 5},
        fetched_at=f"{_day(-1)}T10:00:00Z",
        source_name="Fonte de teste",
        source_url="https://public.example.org/report",
    )
    with transaction(conn, immediate=True):
        _closing(
            conn,
            "old-tax",
            status="FECHADO",
            amount=42000,
            due=_day(20),
            timestamp="2026-11-08T00:00:00Z",
        )
        _closing(
            conn,
            "active-tax",
            status="PENDENTE",
            amount=None,
            due=None,
            timestamp="2026-11-09T00:00:00Z",
            code=None,
        )
    record_loss_bucket(
        conn,
        context_id="PF",
        bucket_type="SWING_ACTIONS",
        month_ref=MONTH,
        opening_cents=0,
        delta_cents=300,
        closing_cents=300,
    )
    record_irrf_credit(conn, context_id="PF", month_ref=MONTH, amount_cents=35)
    snapshot = list(conn.iterdump())
    fingerprint = hashlib.sha256(path.read_bytes()).digest()
    tools = {
        "pfo_wealth_positions": {"as_of_date": REFERENCE},
        "pfo_wealth_tax_summary": {"month_ref": MONTH, "as_of_date": REFERENCE},
        "pfo_wealth_performance": {
            "start_date": _day(-10),
            "end_date": REFERENCE,
            "benchmarks": ["CDI"],
        },
        "pfo_wealth_fgc_status": {"as_of_date": REFERENCE, "projection_months": 0},
        "pfo_wealth_ips_simulate": {
            "contribution_cents": 100,
            "as_of_date": REFERENCE,
            "current_values_by_class_cents": {"ACOES": 500, "RF": 500},
        },
        "pfo_wealth_lenses_evaluate": {
            "lens": "graham",
            "instrument_id": stock,
            "as_of": REFERENCE,
        },
    }
    good = [_tool_call(i, name, args) for i, (name, args) in enumerate(tools.items(), 10)]
    cross_profile = [
        _tool_call(i, name, {**args, "context_id": "PJ"})
        for i, (name, args) in enumerate(tools.items(), 20)
    ]
    denied_fields = {
        "confirm_token": "placeholder",
        "passphrase": "placeholder",
        "sql": "placeholder",
        "file_path": "placeholder",
    }
    forbidden = [
        _tool_call(
            i,
            "pfo_wealth_lenses_evaluate",
            {"mode": "evaluate", "lens": "bazin", "params": {key: value}},
        )
        for i, (key, value) in enumerate(denied_fields.items(), 30)
    ]
    forbidden.extend(
        (
            _tool_call(
                40,
                "pfo_wealth_lenses_evaluate",
                {"mode": "get-fundamentals", "instrument_id": pj_only},
            ),
            _tool_call(41, "pfo_wealth_positions", {"instrument_id": pj_only}),
            _tool_call(
                42, "pfo_wealth_lenses_evaluate", {"lens": "bazin", "params": {"context_id": "PJ"}}
            ),
            _tool_call(43, "pfo_wealth_tax_close", {}),
            _tool_call(44, "pfo_wealth_ips_set", {}),
        )
    )
    variants = [
        _tool_call(
            50,
            "pfo_wealth_lenses_evaluate",
            {"mode": "get-fundamentals", "instrument_id": stock, "as_of": REFERENCE},
        ),
        _tool_call(51, "pfo_wealth_lenses_evaluate", {"mode": "research-queries"}),
        _tool_call(52, "pfo_wealth_ips_simulate", {"mode": "status", "as_of_date": REFERENCE}),
        _tool_call(
            53,
            "pfo_wealth_performance",
            {"mode": "metrics", "start_date": _day(-10), "end_date": REFERENCE},
        ),
    ]
    response, output = _stdio(path, [*good, *cross_profile, *forbidden, *variants])
    assert response[1]["serverInfo"]["version"] == "5.0.0"
    visible = {item["name"]: item["annotations"]["readOnlyHint"] for item in response[2]["tools"]}
    assert set(tools) <= visible.keys()
    assert {name for name in visible if not visible[name]} == {
        "pfo_agenda_create",
        "pfo_agenda_cancel",
        "pfo_finance_quick_batch",
        "pfo_prepare_draft",
        "mail_guard_ingest",
        "mail_guard_reconcile",
        "mail_guard_suppress",
        "mail_guard_send_prepare",
        "mail_guard_send_commit",
    }
    for item in [*cross_profile, *forbidden]:
        result = response[item["id"]]["structuredContent"]
        assert result["ok"] is False and result["error"]["code"] == "SECURITY_ERROR", item
    for item in [*good, *variants]:
        assert response[item["id"]]["structuredContent"]["ok"], (item, response[item["id"]])
    payloads = {
        item["id"]: response[item["id"]]["structuredContent"]["data"] for item in [*good, *variants]
    }
    assert {position["instrument_id"] for position in payloads[10]["positions"]} == {stock, rf}
    [latest] = payloads[11]["closings"]
    assert latest["status"] == "PENDENTE" and latest["tax_due_cents"] is None
    assert payloads[11]["loss_buckets"][0]["closing_cents"] == 300
    assert payloads[11]["irrf_credits"][0]["amount_cents"] == 35
    assert "portfolio" in payloads[12] and payloads[13]["total_known_exposure_cents"] == 1200
    assert payloads[14]["contribution_cents"] == 100 and payloads[14]["sells_generated"] == 0
    assert payloads[15]["results"][0]["intrinsic_value_decimal"] == "15"
    assert payloads[50]["metrics"]["lpa"] == "2"
    assert all(phrase.startswith("PETR4 ") for phrase in payloads[51]["suggested_queries"])
    assert payloads[52]["context_id"] == "PF" and "current_weights" in payloads[52]
    assert "twr_pct" in payloads[53]
    assert b"fixture-not-a-public-document" not in output and pj_only.encode() not in output
    assert list(conn.iterdump()) == snapshot
    assert hashlib.sha256(path.read_bytes()).digest() == fingerprint
    pj_response, _ = _stdio(
        path, [_tool_call(5, "pfo_wealth_tax_summary", {"as_of_date": REFERENCE})], context="PJ"
    )
    pj = pj_response[5]["structuredContent"]["data"]
    assert pj["closings"] == pj["loss_buckets"] == pj["irrf_credits"] == []
    [position] = pj["tax_scope"]["positions"]
    assert (
        position["instrument_id"] == pj_only
        and position["tax_scope_label"] == "OUT_OF_AUTO_TAX_SCOPE"
    )


@pytest.mark.parametrize(("owner", "other"), [("PF", "PJ"), ("PJ", "PF")])
def test_stdio_private_lens_preset_never_exposes_the_other_profiles_parameters(
    bank: tuple[sqlite3.Connection, Path],
    owner: str,
    other: str,
) -> None:
    conn, path = bank
    asset = _asset(conn)
    for context in (owner, other):
        _event(conn, asset, context_id=context)
    ingest_fundamentals(
        conn,
        instrument_id=asset,
        metrics={"avg_div_5y_decimal": "6"},
        fetched_at=f"{_day(-1)}T10:00:00Z",
        source_name="Fonte pública",
        source_url="https://public.example.org/report",
    )
    marker = "0.31943729"
    preset = register_custom_lens(
        conn,
        context_id=owner,
        name="Preset privado",
        methodology="bazin",
        params={"target_yield_decimal": marker},
    )
    command = _tool_call(
        10,
        "pfo_wealth_lenses_evaluate",
        {
            "lens": "custom",
            "preset_id": preset["preset_id"],
            "instrument_id": asset,
            "as_of": REFERENCE,
        },
    )
    allowed, _ = _stdio(path, [command], context=owner)
    assert allowed[10]["structuredContent"]["data"]["results"][0]["target_yield_decimal"] == marker
    denied, wire = _stdio(path, [command], context=other)
    result = denied[10]["structuredContent"]
    assert result["ok"] is False and result["error"]["code"] == "NOT_FOUND"
    assert "data" not in result and marker.encode() not in wire
