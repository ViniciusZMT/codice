"""Fixed-asset register and deterministic straight-line depreciation."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import date
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso, parse_iso_date
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.finance.dti import month_bounds
from pfo.finance.fx import validate_safe_cents
from pfo.storage.db import bump_db_revision, transaction


def create_fixed_asset(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    name: str,
    acquisition_date: str,
    in_service_date: str,
    cost_cents: int,
    useful_life_months: int,
    monthly_depreciation_cents: int | None = None,
    loan_id: str | None = None,
) -> dict[str, Any]:
    label = name.strip() if isinstance(name, str) else ""
    if not label or len(label) > 200:
        raise PfoError("VALIDATION_ERROR", "Informe um nome de até 200 caracteres.")
    acquired = parse_iso_date(acquisition_date, field_name="acquisition_date")
    service = parse_iso_date(in_service_date, field_name="in_service_date")
    if service < acquired:
        raise PfoError("VALIDATION_ERROR", "Entrada em uso não pode anteceder a aquisição.")
    cost = validate_safe_cents(cost_cents, field_name="cost_cents", allow_zero=False)
    life = validate_safe_cents(
        useful_life_months, field_name="useful_life_months", allow_zero=False
    )
    value = (
        cost // life
        if monthly_depreciation_cents is None
        else validate_safe_cents(
            monthly_depreciation_cents,
            field_name="monthly_depreciation_cents",
        )
    )
    if value > cost:
        raise PfoError("VALIDATION_ERROR", "Depreciação mensal não pode exceder o custo.")
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        if (
            loan_id is not None
            and conn.execute(
                "SELECT 1 FROM loans WHERE id = ? AND context_id = ? AND deleted_at IS NULL",
                (loan_id, ctx),
            ).fetchone()
            is None
        ):
            raise PfoError("NOT_FOUND", "Financiamento ativo não encontrado no contexto.")
        now, asset_id = now_utc_iso(), new_id("asset")
        row = {
            "id": asset_id,
            "context_id": ctx,
            "name": label,
            "acquisition_date": acquired.isoformat(),
            "in_service_date": service.isoformat(),
            "cost_cents": cost,
            "useful_life_months": life,
            "monthly_depreciation_cents": value,
            "loan_id": loan_id,
            "deleted_at": None,
            "created_at": now,
            "updated_at": now,
        }
        conn.execute(
            """
            INSERT INTO fixed_assets (id, context_id, name, acquisition_date, in_service_date,
                cost_cents, useful_life_months, monthly_depreciation_cents, loan_id, created_at, updated_at)
            VALUES (:id, :context_id, :name, :acquisition_date, :in_service_date,
                :cost_cents, :useful_life_months, :monthly_depreciation_cents, :loan_id, :created_at, :updated_at)
            """,
            row,
        )
        record_audit(
            conn,
            entity_type="fixed_assets",
            entity_id=asset_id,
            action="CREATE",
            before=None,
            after={k: v for k, v in row.items() if k != "name"},
        )
        bump_db_revision(conn)
        return row


def list_fixed_assets(conn: sqlite3.Connection, *, context_id: str) -> list[dict[str, Any]]:
    ctx = require_active_context(conn, context_id)
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM fixed_assets WHERE context_id = ? AND deleted_at IS NULL ORDER BY acquisition_date, id",
            (ctx,),
        )
    ]


def delete_fixed_asset(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    asset_id: str,
) -> dict[str, Any]:
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        row = conn.execute(
            "SELECT * FROM fixed_assets WHERE context_id = ? AND id = ? AND deleted_at IS NULL",
            (ctx, asset_id),
        ).fetchone()
        if row is None:
            raise PfoError("NOT_FOUND", "Imobilizado ativo não encontrado no contexto.")
        now = now_utc_iso()
        conn.execute(
            "UPDATE fixed_assets SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, asset_id),
        )
        before = dict(row)
        before.pop("name")
        record_audit(
            conn,
            entity_type="fixed_assets",
            entity_id=asset_id,
            action="SOFT_DELETE",
            before=before,
            after={**before, "deleted_at": now, "updated_at": now},
        )
        bump_db_revision(conn)
        return {"id": asset_id, "context_id": ctx, "deleted_at": now, "deleted": True}


def _month_offset(service: date, day: date) -> int:
    return (day.year - service.year) * 12 + day.month - service.month


def _accumulated(asset: Mapping[str, Any], months: int) -> int:
    cost = int(asset["cost_cents"])
    if months >= int(asset["useful_life_months"]):
        return cost
    return min(cost, max(0, months) * int(asset["monthly_depreciation_cents"]))


def compute_asset_depreciation_for_month(asset: Mapping[str, Any], reference_month: str) -> int:
    _, day, _ = month_bounds(reference_month)
    elapsed = _month_offset(parse_iso_date(asset["in_service_date"]), day)
    return _accumulated(asset, elapsed + 1) - _accumulated(asset, elapsed)


def compute_asset_book_value_as_of(
    asset: Mapping[str, Any],
    as_of_date: str | date,
) -> dict[str, int]:
    day = (
        parse_iso_date(as_of_date, field_name="as_of_date")
        if isinstance(as_of_date, str)
        else as_of_date
    )
    acquired = parse_iso_date(asset["acquisition_date"])
    service = parse_iso_date(asset["in_service_date"])
    cost = int(asset["cost_cents"]) if day >= acquired else 0
    depreciated = _accumulated(asset, _month_offset(service, day) + 1) if day >= service else 0
    return {
        "cost_cents": cost,
        "accumulated_depreciation_cents": depreciated,
        "net_book_value_cents": cost - depreciated,
    }
