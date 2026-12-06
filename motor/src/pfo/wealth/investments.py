"""Investments CRUD across 6 classes, gross/net tax estimation, and D+0/D+1 liquidity (FR-019, FR-020, FR-022, BR-015, BR-016)."""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso, parse_iso_date, today_in_tz
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import format_brl, parse_decimal_rate, validate_cents
from pfo.storage.db import transaction
from pfo.wealth.taxes_br import estimate_net_position

VALID_ASSET_CLASSES: frozenset[str] = frozenset(
    {"RENDA_FIXA_CDB", "TESOURO_DIRETO", "ACOES", "FIIS", "CRIPTO", "PREVIDENCIA"}
)
VALID_TAX_REGIMES: frozenset[str] = frozenset(
    {"REGRESSIVO_RF", "ISENTO", "RENDA_VARIAVEL", "CRIPTO", "PGBL", "VGBL"}
)
VALID_LIQUIDITY: frozenset[str] = frozenset({"D+0", "D+1", "D+N", "VENCIMENTO"})
DEFAULT_TAX_REGIME_BY_CLASS: dict[str, str] = {
    "RENDA_FIXA_CDB": "REGRESSIVO_RF",
    "TESOURO_DIRETO": "REGRESSIVO_RF",
    "ACOES": "RENDA_VARIAVEL",
    "FIIS": "RENDA_VARIAVEL",
    "CRIPTO": "CRIPTO",
    "PREVIDENCIA": "VGBL",
}


def _compute_position_dict(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    reference_date: date,
) -> dict[str, Any]:
    inv_id = str(row["id"])
    movs = conn.execute(
        """
        SELECT movement_type, amount_cents, quantity_decimal, occurred_on
        FROM investment_movements
        WHERE investment_id = ?
        ORDER BY occurred_on ASC, created_at ASC
        """,
        (inv_id,),
    ).fetchall()

    aportes = sum(int(m["amount_cents"]) for m in movs if str(m["movement_type"]) == "APORTE")
    resgates = sum(int(m["amount_cents"]) for m in movs if str(m["movement_type"]) == "RESGATE")
    proventos = sum(int(m["amount_cents"]) for m in movs if str(m["movement_type"]) == "PROVENTO")
    invested_cents = max(0, aportes - resgates)

    qty_total = Decimal("0")
    for m in movs:
        q = parse_decimal_rate(str(m["quantity_decimal"]))
        if str(m["movement_type"]) == "APORTE":
            qty_total += q
        elif str(m["movement_type"]) == "RESGATE":
            qty_total = max(Decimal("0"), qty_total - q)

    applied_on = parse_iso_date(str(row["applied_on"]))
    holding_days = max(0, (reference_date - applied_on).days)
    last_mkt = row["last_market_value_cents"]
    gross_value_cents = int(last_mkt) if last_mkt is not None else invested_cents

    tax_est = estimate_net_position(
        asset_class=str(row["asset_class"]),
        tax_regime=str(row["tax_regime"]),
        invested_cents=invested_cents,
        gross_value_cents=gross_value_cents,
        holding_days=holding_days,
    )

    return {
        "id": inv_id,
        "context_id": str(row["context_id"]),
        "asset_class": str(row["asset_class"]),
        "tax_regime": str(row["tax_regime"]),
        "ticker_or_name": str(row["ticker_or_name"]),
        "issuer": str(row["issuer"]),
        "indexer": str(row["indexer"]),
        "rate_decimal": str(row["rate_decimal"]),
        "liquidity": str(row["liquidity"]),
        "maturity_date": str(row["maturity_date"]) if row["maturity_date"] else None,
        "applied_on": str(row["applied_on"]),
        "quantity_decimal": str(qty_total),
        "invested_cents": invested_cents,
        "dividends_received_cents": proventos,
        "gross_value_cents": gross_value_cents,
        "gross_value_brl": format_brl(gross_value_cents),
        "iof_cents": tax_est["iof_cents"],
        "ir_cents": tax_est["ir_cents"],
        "net_value_cents": tax_est["net_value_cents"],
        "net_value_brl": format_brl(int(tax_est["net_value_cents"])),
        "gross_gain_cents": tax_est["gross_gain_cents"],
        "net_gain_cents": tax_est["net_gain_cents"],
        "holding_days": holding_days,
        "last_market_at": str(row["last_market_at"]) if row["last_market_at"] else None,
        "valuation_source": "MARKET_OR_MANUAL" if last_mkt is not None else "COST_BASIS_OFFLINE",
        "tax_note": tax_est["tax_note"],
    }


def create_investment(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    asset_class: str,
    ticker_or_name: str,
    issuer: str,
    applied_on: str,
    amount_cents: int,
    liquidity: str,
    tax_regime: str | None = None,
    indexer: str = "CDI",
    rate_decimal: str | Decimal | int = "0",
    quantity_decimal: str | Decimal | int = "1",
    maturity_date: str | None = None,
    last_market_value_cents: int | None = None,
    last_market_at: str | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    ctx = require_active_context(conn, context_id)
    cls = asset_class.strip().upper()
    if cls not in VALID_ASSET_CLASSES:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Classe de investimento inválida: '{asset_class}'. Use uma das 6 classes oficiais (BR-015).",
        )
    regime = (
        tax_regime.strip().upper()
        if isinstance(tax_regime, str) and tax_regime.strip()
        else DEFAULT_TAX_REGIME_BY_CLASS[cls]
    )
    if regime not in VALID_TAX_REGIMES:
        raise PfoError("VALIDATION_ERROR", f"Regime tributário inválido: '{regime}'.")
    liq = liquidity.strip().upper()
    if liq not in VALID_LIQUIDITY:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Liquidez inválida: '{liquidity}'. Use D+0, D+1, D+N ou VENCIMENTO.",
        )

    clean_ticker = ticker_or_name.strip()
    clean_issuer = issuer.strip()
    if not clean_ticker or not clean_issuer:
        raise PfoError("VALIDATION_ERROR", "Campos 'ticker_or_name' e 'issuer' são obrigatórios.")

    amt = validate_cents(amount_cents, field_name="amount_cents", allow_zero=False)
    rate = parse_decimal_rate(rate_decimal, field_name="rate_decimal")
    qty = parse_decimal_rate(quantity_decimal, field_name="quantity_decimal")
    app_date = parse_iso_date(applied_on, field_name="applied_on").isoformat()
    mat_date = (
        parse_iso_date(maturity_date, field_name="maturity_date").isoformat()
        if maturity_date
        else None
    )
    mkt_val = (
        validate_cents(
            last_market_value_cents, field_name="last_market_value_cents", allow_zero=True
        )
        if last_market_value_cents is not None
        else amt
    )

    inv_id = new_id("inv")
    mov_id = new_id("imv")
    now = now_utc_iso()
    mkt_at = last_market_at or now

    with transaction(conn, immediate=True):
        conn.execute(
            """
            INSERT INTO investments
                (id, context_id, asset_class, tax_regime, ticker_or_name, issuer, indexer,
                 rate_decimal, liquidity, maturity_date, applied_on, last_market_value_cents,
                 last_market_at, deleted_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                inv_id,
                ctx,
                cls,
                regime,
                clean_ticker,
                clean_issuer,
                indexer.strip().upper(),
                str(rate),
                liq,
                mat_date,
                app_date,
                mkt_val,
                mkt_at,
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO investment_movements
                (id, investment_id, movement_type, amount_cents, quantity_decimal, occurred_on, created_at)
            VALUES (?, ?, 'APORTE', ?, ?, ?, ?)
            """,
            (mov_id, inv_id, amt, str(qty), app_date, now),
        )
        record_audit(
            conn,
            entity_type="investments",
            entity_id=inv_id,
            action="CREATE",
            before=None,
            after={
                "id": inv_id,
                "context_id": ctx,
                "asset_class": cls,
                "tax_regime": regime,
                "ticker_or_name": clean_ticker,
                "amount_cents": amt,
            },
        )

    ref = reference_date or today_in_tz(get_timezone(conn))
    row = conn.execute("SELECT * FROM investments WHERE id = ?", (inv_id,)).fetchone()
    assert row is not None
    return _compute_position_dict(conn, row, reference_date=ref)


def move_investment(
    conn: sqlite3.Connection,
    *,
    investment_id: str,
    movement_type: str,
    amount_cents: int,
    occurred_on: str,
    quantity_decimal: str | Decimal | int = "0",
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Record an immutable accounting movement (APORTE, RESGATE, PROVENTO) (BR-016)."""
    mtype = movement_type.strip().upper()
    if mtype not in ("APORTE", "RESGATE", "PROVENTO"):
        raise PfoError("VALIDATION_ERROR", "movement_type deve ser APORTE, RESGATE ou PROVENTO.")
    amt = validate_cents(amount_cents, field_name="amount_cents", allow_zero=False)
    qty = parse_decimal_rate(quantity_decimal, field_name="quantity_decimal")
    occ = parse_iso_date(occurred_on, field_name="occurred_on").isoformat()
    mov_id = new_id("imv")
    now = now_utc_iso()

    with transaction(conn, immediate=True):
        row = conn.execute(
            "SELECT * FROM investments WHERE id = ? AND deleted_at IS NULL",
            (investment_id,),
        ).fetchone()
        if row is None:
            raise PfoError("NOT_FOUND", f"Investimento '{investment_id}' não encontrado.")
        require_active_context(conn, str(row["context_id"]))
        conn.execute(
            """
            INSERT INTO investment_movements
                (id, investment_id, movement_type, amount_cents, quantity_decimal, occurred_on, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (mov_id, investment_id, mtype, amt, str(qty), occ, now),
        )
        # Adjust last_market_value_cents proportionally on APORTE/RESGATE
        if row["last_market_value_cents"] is not None and mtype in ("APORTE", "RESGATE"):
            new_mkt = (
                int(row["last_market_value_cents"]) + amt
                if mtype == "APORTE"
                else max(0, int(row["last_market_value_cents"]) - amt)
            )
            conn.execute(
                "UPDATE investments SET last_market_value_cents = ?, updated_at = ? WHERE id = ?",
                (new_mkt, now, investment_id),
            )
        record_audit(
            conn,
            entity_type="investment_movements",
            entity_id=mov_id,
            action="CREATE",
            before=None,
            after={
                "investment_id": investment_id,
                "movement_type": mtype,
                "amount_cents": amt,
                "occurred_on": occ,
            },
        )
    ref = reference_date or today_in_tz(get_timezone(conn))
    updated = conn.execute("SELECT * FROM investments WHERE id = ?", (investment_id,)).fetchone()
    assert updated is not None
    return {
        "movement_id": mov_id,
        "position": _compute_position_dict(conn, updated, reference_date=ref),
    }


def update_investment(
    conn: sqlite3.Connection,
    *,
    investment_id: str,
    last_market_value_cents: int | None = None,
    last_market_at: str | None = None,
    liquidity: str | None = None,
    tax_regime: str | None = None,
    rate_decimal: str | Decimal | int | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        row = conn.execute(
            "SELECT * FROM investments WHERE id = ? AND deleted_at IS NULL",
            (investment_id,),
        ).fetchone()
        if row is None:
            raise PfoError("NOT_FOUND", f"Investimento '{investment_id}' não encontrado.")
        require_active_context(conn, str(row["context_id"]))
        before = dict(row)

        new_mkt = (
            validate_cents(
                last_market_value_cents, field_name="last_market_value_cents", allow_zero=True
            )
            if last_market_value_cents is not None
            else row["last_market_value_cents"]
        )
        new_mkt_at = (
            last_market_at or now if last_market_value_cents is not None else row["last_market_at"]
        )
        new_liq = liquidity.strip().upper() if liquidity is not None else str(row["liquidity"])
        if new_liq not in VALID_LIQUIDITY:
            raise PfoError("VALIDATION_ERROR", f"Liquidez inválida: '{new_liq}'.")
        new_regime = (
            tax_regime.strip().upper() if tax_regime is not None else str(row["tax_regime"])
        )
        if new_regime not in VALID_TAX_REGIMES:
            raise PfoError("VALIDATION_ERROR", f"Regime tributário inválido: '{new_regime}'.")
        new_rate = (
            str(parse_decimal_rate(rate_decimal, field_name="rate_decimal"))
            if rate_decimal is not None
            else str(row["rate_decimal"])
        )

        conn.execute(
            """
            UPDATE investments
            SET last_market_value_cents = ?, last_market_at = ?, liquidity = ?,
                tax_regime = ?, rate_decimal = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_mkt, new_mkt_at, new_liq, new_regime, new_rate, now, investment_id),
        )
        record_audit(
            conn,
            entity_type="investments",
            entity_id=investment_id,
            action="UPDATE",
            before=before,
            after={
                **before,
                "last_market_value_cents": new_mkt,
                "last_market_at": new_mkt_at,
                "liquidity": new_liq,
                "tax_regime": new_regime,
                "rate_decimal": new_rate,
                "updated_at": now,
            },
        )
    ref = reference_date or today_in_tz(get_timezone(conn))
    updated = conn.execute("SELECT * FROM investments WHERE id = ?", (investment_id,)).fetchone()
    assert updated is not None
    return _compute_position_dict(conn, updated, reference_date=ref)


def delete_investment(conn: sqlite3.Connection, *, investment_id: str) -> dict[str, Any]:
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        row = conn.execute(
            "SELECT * FROM investments WHERE id = ? AND deleted_at IS NULL",
            (investment_id,),
        ).fetchone()
        if row is None:
            raise PfoError("NOT_FOUND", f"Investimento '{investment_id}' não encontrado.")
        require_active_context(conn, str(row["context_id"]))
        before = dict(row)
        conn.execute(
            "UPDATE investments SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, investment_id),
        )
        audit_id = record_audit(
            conn,
            entity_type="investments",
            entity_id=investment_id,
            action="SOFT_DELETE",
            before=before,
            after={**before, "deleted_at": now},
        )
    return {"deleted": True, "investment_id": investment_id, "audit_id": audit_id}


def list_investments(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    reference_date: date | None = None,
) -> list[dict[str, Any]]:
    ctx = require_active_context(conn, context_id)
    ref = reference_date or today_in_tz(get_timezone(conn))
    rows = conn.execute(
        """
        SELECT * FROM investments
        WHERE context_id = ? AND deleted_at IS NULL
        ORDER BY asset_class ASC, ticker_or_name ASC
        """,
        (ctx,),
    ).fetchall()
    return [_compute_position_dict(conn, r, reference_date=ref) for r in rows]


def summarize_investments(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Portfolio summary with gross/net totals, breakdown by 6 classes, and D+0/D+1 liquidity (FR-020, FR-022)."""
    ctx = require_active_context(conn, context_id)
    positions = list_investments(conn, context_id=ctx, reference_date=reference_date)
    total_invested = sum(int(p["invested_cents"]) for p in positions)
    total_gross = sum(int(p["gross_value_cents"]) for p in positions)
    total_net = sum(int(p["net_value_cents"]) for p in positions)
    total_iof = sum(int(p["iof_cents"]) for p in positions)
    total_ir = sum(int(p["ir_cents"]) for p in positions)
    liquid_gross = sum(
        int(p["gross_value_cents"]) for p in positions if p["liquidity"] in ("D+0", "D+1")
    )
    liquid_net = sum(
        int(p["net_value_cents"]) for p in positions if p["liquidity"] in ("D+0", "D+1")
    )

    by_class: dict[str, dict[str, int]] = {}
    for p in positions:
        cls = str(p["asset_class"])
        bucket = by_class.setdefault(cls, {"count": 0, "gross_cents": 0, "net_cents": 0})
        bucket["count"] += 1
        bucket["gross_cents"] += int(p["gross_value_cents"])
        bucket["net_cents"] += int(p["net_value_cents"])

    cache_row = conn.execute("SELECT MAX(fetched_at) AS latest FROM market_cache").fetchone()
    offline_cached_at = str(cache_row["latest"]) if cache_row and cache_row["latest"] else None

    return {
        "context_id": ctx,
        "positions_count": len(positions),
        "total_invested_cents": total_invested,
        "total_gross_cents": total_gross,
        "total_gross_brl": format_brl(total_gross),
        "total_iof_cents": total_iof,
        "total_ir_cents": total_ir,
        "total_net_cents": total_net,
        "total_net_brl": format_brl(total_net),
        "liquid_d0_d1_gross_cents": liquid_gross,
        "liquid_d0_d1_net_cents": liquid_net,
        "liquid_d0_d1_net_brl": format_brl(liquid_net),
        "by_asset_class": by_class,
        "offline_cached_at": offline_cached_at,
        "positions": positions,
    }


def get_liquid_reserve_cents(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Return D+0/D+1 net liquid reserve for cross-checking Forecast deficits (FR-022)."""
    summary = summarize_investments(conn, context_id=context_id, reference_date=reference_date)
    return {
        "context_id": context_id,
        "liquid_d0_d1_gross_cents": summary["liquid_d0_d1_gross_cents"],
        "liquid_d0_d1_net_cents": summary["liquid_d0_d1_net_cents"],
        "liquid_d0_d1_net_brl": summary["liquid_d0_d1_net_brl"],
        "offline_cached_at": summary["offline_cached_at"],
    }
