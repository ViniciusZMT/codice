"""Deterministic 30/60/90-day cash flow Forecast engine with cascade recalculation.

Implements FR-013, FR-015, FR-018, FR-022, BR-001, BR-007, TC-006, AC-013..AC-015, NFR-001, NFR-002.

Formula (BR-007):
    Saldo(d) = Saldo(d-1) + Receitas(d) - Despesas(d) - Faturas(d) - Financiamentos(d)

All monetary amounts are exact integer cents (*_cents); zero floats are permitted.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from pfo.core.clock import add_months, parse_iso_date, today_in_tz
from pfo.core.contexts import get_active_contexts, get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import format_brl
from pfo.finance.goals import compute_free_balances, summarize_free_balances
from pfo.storage.db import transaction
from pfo.wealth.investments import get_liquid_reserve_cents

VALID_FORECAST_DAYS: frozenset[int] = frozenset({30, 60, 90})


def _validate_days(days: object) -> int:
    if isinstance(days, bool) or not isinstance(days, int) or days not in VALID_FORECAST_DAYS:
        raise PfoError(
            "VALIDATION_ERROR",
            "Horizonte de forecast ('days') deve ser 30, 60 ou 90.",
            details={"days": days, "allowed": sorted(VALID_FORECAST_DAYS)},
        )
    return days


def _resolve_reference_date(
    conn: sqlite3.Connection,
    reference_date: date | str | None,
) -> date:
    if reference_date is None:
        return today_in_tz(get_timezone(conn))
    if isinstance(reference_date, datetime):
        return reference_date.date()
    if isinstance(reference_date, date):
        return reference_date
    if isinstance(reference_date, str):
        return parse_iso_date(reference_date, field_name="reference_date")
    raise PfoError(
        "VALIDATION_ERROR",
        "Campo 'reference_date' deve ser data ISO YYYY-MM-DD ou objeto date.",
        details={"received_type": type(reference_date).__name__},
    )


def _collect_non_recurring_bills(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    ref_date: date,
    end_date: date,
    inflows: dict[date, int],
    bills_out: dict[date, int],
) -> None:
    """Aggregate non-recurring open bills in 1 SQL GROUP BY query (NFR-002)."""
    ref_iso = ref_date.isoformat()
    end_iso = end_date.isoformat()
    rows = conn.execute(
        """
        SELECT
            direction,
            CASE
                WHEN due_date < ? THEN
                    CASE
                        WHEN scheduled_payment_date IS NOT NULL
                             AND TRIM(scheduled_payment_date) != ''
                             AND scheduled_payment_date >= ?
                        THEN scheduled_payment_date
                        ELSE ?
                    END
                ELSE
                    CASE
                        WHEN scheduled_payment_date IS NOT NULL
                             AND TRIM(scheduled_payment_date) != ''
                        THEN
                            CASE
                                WHEN scheduled_payment_date < ? THEN ?
                                ELSE scheduled_payment_date
                            END
                        ELSE due_date
                    END
            END AS eff_date,
            COALESCE(SUM(amount_cents - paid_cents), 0) AS pending_cents
        FROM bills
        WHERE context_id = ?
          AND currency = 'BRL'
          AND deleted_at IS NULL
          AND status NOT IN ('PAGO', 'CANCELADO')
          AND amount_cents > paid_cents
          AND recurrence_rule IS NULL
        GROUP BY direction, eff_date
        HAVING eff_date <= ?
        """,
        (ref_iso, ref_iso, ref_iso, ref_iso, ref_iso, context_id, end_iso),
    ).fetchall()

    for r in rows:
        pending = int(r["pending_cents"])
        if pending <= 0:
            continue
        eff_dt = date.fromisoformat(str(r["eff_date"]))
        if eff_dt < ref_date:
            eff_dt = ref_date
        if eff_dt > end_date:
            continue
        if str(r["direction"]) == "RECEIVABLE":
            inflows[eff_dt] += pending
        else:
            bills_out[eff_dt] += pending


def _project_recurrence_step(base_due: date, rule: str, step: int) -> date:
    if rule == "WEEKLY":
        return base_due + timedelta(days=7 * step)
    if rule == "MONTHLY":
        return add_months(base_due, step, preferred_day=base_due.day)
    if rule == "YEARLY":
        return add_months(base_due, 12 * step, preferred_day=base_due.day)
    raise PfoError(
        "VALIDATION_ERROR",
        f"Regra de recorrência inválida: '{rule}'.",
        details={"recurrence_rule": rule},
    )


def _initial_recurrence_step(base_due: date, ref_date: date, rule: str) -> int:
    if base_due >= ref_date:
        return 1
    if rule == "WEEKLY":
        return max(1, (ref_date - base_due).days // 7)
    if rule == "MONTHLY":
        months_diff = (ref_date.year - base_due.year) * 12 + (ref_date.month - base_due.month)
        return max(1, months_diff - 1)
    if rule == "YEARLY":
        return max(1, (ref_date.year - base_due.year) - 1)
    return 1


def _collect_recurring_bills(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    ref_date: date,
    end_date: date,
    inflows: dict[date, int],
    bills_out: dict[date, int],
) -> None:
    """Process open recurring bills and project additional in-window occurrences without duplication."""
    rows = conn.execute(
        """
        SELECT direction, description, amount_cents, paid_cents,
               due_date, scheduled_payment_date, status, recurrence_rule
        FROM bills
        WHERE context_id = ?
          AND currency = 'BRL'
          AND deleted_at IS NULL
          AND recurrence_rule IS NOT NULL
        ORDER BY due_date ASC, id ASC
        """,
        (context_id,),
    ).fetchall()

    if not rows:
        return

    # Track all existing non-deleted recurring occurrences so projections never duplicate them.
    existing_keys: set[tuple[str, str, int, date, str]] = set()
    parsed_rows: list[tuple[str, str, int, int, date, date | None, str, str]] = []
    for r in rows:
        direction = str(r["direction"])
        description = str(r["description"])
        amount_cents = int(r["amount_cents"])
        paid_cents = int(r["paid_cents"])
        due_dt = date.fromisoformat(str(r["due_date"]))
        raw_sched = r["scheduled_payment_date"]
        sched_dt = (
            date.fromisoformat(str(raw_sched).strip())
            if raw_sched is not None and str(raw_sched).strip() != ""
            else None
        )
        status = str(r["status"])
        rule = str(r["recurrence_rule"]).strip().upper()
        existing_keys.add((direction, description, amount_cents, due_dt, rule))
        parsed_rows.append(
            (direction, description, amount_cents, paid_cents, due_dt, sched_dt, status, rule)
        )

    for (
        direction,
        description,
        amount_cents,
        paid_cents,
        due_dt,
        sched_dt,
        status,
        rule,
    ) in parsed_rows:
        if status in ("PAGO", "CANCELADO"):
            continue
        remaining = amount_cents - paid_cents
        if remaining <= 0:
            continue

        # 1. Original occurrence (uses remaining_cents)
        if due_dt < ref_date:
            eff_dt = sched_dt if (sched_dt is not None and sched_dt >= ref_date) else ref_date
        elif sched_dt is not None:
            eff_dt = ref_date if sched_dt < ref_date else sched_dt
        else:
            eff_dt = due_dt

        if ref_date <= eff_dt <= end_date:
            if direction == "RECEIVABLE":
                inflows[eff_dt] += remaining
            else:
                bills_out[eff_dt] += remaining

        # 2. Additional future recurring occurrences within [ref_date, end_date] (uses full amount_cents)
        step = _initial_recurrence_step(due_dt, ref_date, rule)
        while True:
            proj_dt = _project_recurrence_step(due_dt, rule, step)
            step += 1
            if proj_dt > end_date:
                break
            if proj_dt < ref_date:
                continue
            key = (direction, description, amount_cents, proj_dt, rule)
            if key in existing_keys:
                continue
            existing_keys.add(key)
            if direction == "RECEIVABLE":
                inflows[proj_dt] += amount_cents
            else:
                bills_out[proj_dt] += amount_cents


def _query_overdue_rescheduled_alerts(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    ref_date: date,
    end_date: date,
) -> list[dict[str, Any]]:
    """Fetch overdue bills with future scheduled_payment_date (VENCIDO_PROGRAMADO, TC-006)."""
    ref_iso = ref_date.isoformat()
    rows = conn.execute(
        """
        SELECT id, context_id, direction, description, category,
               amount_cents, paid_cents, due_date, scheduled_payment_date, status
        FROM bills
        WHERE context_id = ?
          AND currency = 'BRL'
          AND deleted_at IS NULL
          AND status NOT IN ('PAGO', 'CANCELADO')
          AND amount_cents > paid_cents
          AND due_date < ?
          AND scheduled_payment_date IS NOT NULL
          AND TRIM(scheduled_payment_date) != ''
          AND scheduled_payment_date >= ?
        ORDER BY scheduled_payment_date ASC, due_date ASC, id ASC
        """,
        (context_id, ref_iso, ref_iso),
    ).fetchall()

    alerts: list[dict[str, Any]] = []
    for r in rows:
        amount_cents = int(r["amount_cents"])
        paid_cents = int(r["paid_cents"])
        remaining_cents = amount_cents - paid_cents
        sched_iso = str(r["scheduled_payment_date"]).strip()
        sched_dt = date.fromisoformat(sched_iso)
        in_window = ref_date <= sched_dt <= end_date
        day_index = (sched_dt - ref_date).days if in_window else None
        alerts.append(
            {
                "bill_id": str(r["id"]),
                "context_id": str(r["context_id"]),
                "direction": str(r["direction"]),
                "description": str(r["description"]),
                "category": str(r["category"]),
                "amount_cents": amount_cents,
                "paid_cents": paid_cents,
                "remaining_cents": remaining_cents,
                "remaining_brl": format_brl(remaining_cents),
                "due_date": str(r["due_date"]),
                "scheduled_payment_date": sched_iso,
                "status": "VENCIDO_PROGRAMADO",
                "effective_status": "VENCIDO_PROGRAMADO",
                "day_index": day_index,
                "in_window": in_window,
            }
        )
    return alerts


def _collect_card_invoices(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    ref_date: date,
    end_date: date,
    invoices_out: dict[date, int],
) -> None:
    """Single aggregated SQL query summing pending active card installments minus invoice paid_cents."""
    ref_iso = ref_date.isoformat()
    end_iso = end_date.isoformat()
    rows = conn.execute(
        """
        SELECT
            eff_date,
            COALESCE(SUM(remaining_cents), 0) AS total_invoices_out_cents
        FROM (
            SELECT
                CASE WHEN inv.due_date < ? THEN ? ELSE inv.due_date END AS eff_date,
                CASE
                    WHEN COALESCE(SUM(ci.amount_cents), 0) > inv.paid_cents
                    THEN COALESCE(SUM(ci.amount_cents), 0) - inv.paid_cents
                    ELSE 0
                END AS remaining_cents
            FROM card_invoices inv
            JOIN credit_cards cc ON cc.id = inv.card_id
            JOIN card_installments ci ON ci.invoice_id = inv.id
            JOIN card_purchases cp ON cp.id = ci.purchase_id
            WHERE cc.context_id = ?
              AND cc.deleted_at IS NULL
              AND ci.deleted_at IS NULL
              AND cp.deleted_at IS NULL
              AND inv.due_date <= ?
            GROUP BY inv.id, inv.due_date, inv.paid_cents
        )
        WHERE remaining_cents > 0
        GROUP BY eff_date
        """,
        (ref_iso, ref_iso, context_id, end_iso),
    ).fetchall()

    for r in rows:
        amt = int(r["total_invoices_out_cents"])
        if amt <= 0:
            continue
        eff_dt = date.fromisoformat(str(r["eff_date"]))
        if ref_date <= eff_dt <= end_date:
            invoices_out[eff_dt] += amt


def _collect_loan_installments(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    ref_date: date,
    end_date: date,
    loans_out: dict[date, int],
) -> None:
    """Single aggregated SQL query summing pending loan installments by effective due date (FR-018)."""
    ref_iso = ref_date.isoformat()
    end_iso = end_date.isoformat()
    rows = conn.execute(
        """
        SELECT
            CASE WHEN li.due_date < ? THEN ? ELSE li.due_date END AS eff_date,
            COALESCE(SUM(li.amortization_cents + li.interest_cents + li.fees_cents), 0)
                AS total_loans_out_cents
        FROM loan_installments li
        JOIN loans l ON l.id = li.loan_id
        WHERE l.context_id = ?
          AND l.deleted_at IS NULL
          AND li.status = 'PENDENTE'
          AND li.due_date <= ?
        GROUP BY eff_date
        """,
        (ref_iso, ref_iso, context_id, end_iso),
    ).fetchall()

    for r in rows:
        amt = int(r["total_loans_out_cents"])
        if amt <= 0:
            continue
        eff_dt = date.fromisoformat(str(r["eff_date"]))
        if ref_date <= eff_dt <= end_date:
            loans_out[eff_dt] += amt


def _announced_income(
    conn: sqlite3.Connection, *, context_id: str, ref_date: date, end_date: date
) -> dict[date, int]:
    """Project dated BRL proceeds without treating day-zero history as receivables."""
    amounts: dict[date, int] = defaultdict(int)
    rows = conn.execute(
        """
        SELECT event.payload_json, event.settle_date, event.gross_cents, event.irrf_cents
        FROM investment_events event JOIN instruments asset ON asset.id = event.instrument_id
        WHERE event.context_id = ? AND asset.currency = 'BRL' AND event.trade_date <= ?
          AND event.event_type IN ('DIVIDEND', 'JCP', 'INTEREST')
          AND event.gross_cents > event.irrf_cents
          AND event.id NOT IN (
              SELECT reverses_event_id FROM investment_events
              WHERE context_id = ? AND event_type = 'REVERSAL' AND reverses_event_id IS NOT NULL
          )
        """,
        (context_id, end_date.isoformat(), context_id),
    )
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        status = payload.get("payment_status", payload.get("status"))
        status = status.strip().upper() if isinstance(status, str) else ""
        if payload.get("paid") is True or status in {
            "PAID",
            "PAGO",
            "RECEIVED",
            "RECEBIDO",
            "CANCELLED",
            "CANCELADO",
        }:
            continue
        raw_date = payload.get("payment_date")
        if raw_date is None:
            raw_date = row["settle_date"]
        if not isinstance(raw_date, str):
            continue
        try:
            payment = date.fromisoformat(raw_date)
        except ValueError:
            continue
        announced = payload.get("announced") is True or status in {"ANNOUNCED", "ANUNCIADO"}
        if ref_date < payment <= end_date or (payment == ref_date and announced):
            amounts[payment] += int(row["gross_cents"]) - int(row["irrf_cents"])
    return amounts


def _build_liquid_coverage(
    *,
    liquid_gross_cents: int,
    liquid_net_cents: int,
    daily_series: list[dict[str, Any]],
) -> dict[str, Any]:
    worst_balance = min((int(d["end_balance_cents"]) for d in daily_series), default=0)
    max_deficit_abs = abs(worst_balance) if worst_balance < 0 else 0
    uncovered_gap = max(0, max_deficit_abs - liquid_net_cents)
    covers_worst = liquid_net_cents >= max_deficit_abs
    return {
        "liquid_d0_d1_gross_cents": liquid_gross_cents,
        "liquid_d0_d1_net_cents": liquid_net_cents,
        "liquid_d0_d1_net_brl": format_brl(liquid_net_cents),
        "max_deficit_cents": max_deficit_abs,
        "max_deficit_brl": format_brl(max_deficit_abs),
        "covers_worst_deficit": covers_worst,
        "uncovered_gap_cents": uncovered_gap,
        "uncovered_gap_brl": format_brl(uncovered_gap),
    }


def _compute_single_context_forecast(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    days: int,
    ref_date: date,
) -> dict[str, Any]:
    end_date = ref_date + timedelta(days=days)
    free_balances = compute_free_balances(conn, context_id=context_id, reference_date=ref_date)
    brl = free_balances["free_balances_by_currency"].get("BRL")
    # Keep the legacy physical cash flow separate from spendable cash and FX equivalents.
    start_balance_cents = brl["eligible_balance_cents"] if brl is not None else 0

    inflows: dict[date, int] = defaultdict(int)
    bills_out: dict[date, int] = defaultdict(int)
    invoices_out: dict[date, int] = defaultdict(int)
    loans_out: dict[date, int] = defaultdict(int)

    _collect_non_recurring_bills(
        conn,
        context_id=context_id,
        ref_date=ref_date,
        end_date=end_date,
        inflows=inflows,
        bills_out=bills_out,
    )
    _collect_recurring_bills(
        conn,
        context_id=context_id,
        ref_date=ref_date,
        end_date=end_date,
        inflows=inflows,
        bills_out=bills_out,
    )
    announced = _announced_income(conn, context_id=context_id, ref_date=ref_date, end_date=end_date)
    for payment, amount in announced.items():
        inflows[payment] += amount
    _collect_card_invoices(
        conn,
        context_id=context_id,
        ref_date=ref_date,
        end_date=end_date,
        invoices_out=invoices_out,
    )
    _collect_loan_installments(
        conn,
        context_id=context_id,
        ref_date=ref_date,
        end_date=end_date,
        loans_out=loans_out,
    )

    alerts = _query_overdue_rescheduled_alerts(
        conn,
        context_id=context_id,
        ref_date=ref_date,
        end_date=end_date,
    )

    daily_series: list[dict[str, Any]] = []
    deficit_days: list[dict[str, Any]] = []
    running_balance = start_balance_cents
    total_inflows = 0
    total_bills_out = 0
    total_invoices_out = 0
    total_loans_out = 0

    for day_idx in range(days + 1):
        curr_dt = ref_date + timedelta(days=day_idx)
        curr_iso = curr_dt.isoformat()
        d_in = inflows.get(curr_dt, 0)
        d_bills = bills_out.get(curr_dt, 0)
        d_inv = invoices_out.get(curr_dt, 0)
        d_loans = loans_out.get(curr_dt, 0)
        d_out = d_bills + d_inv + d_loans

        running_balance = running_balance + d_in - d_out
        is_deficit = running_balance < 0

        total_inflows += d_in
        total_bills_out += d_bills
        total_invoices_out += d_inv
        total_loans_out += d_loans

        daily_series.append(
            {
                "day_index": day_idx,
                "date": curr_iso,
                "inflows_cents": d_in,
                "outflows_cents": d_out,
                "bills_out_cents": d_bills,
                "invoices_out_cents": d_inv,
                "loans_out_cents": d_loans,
                "end_balance_cents": running_balance,
                "is_deficit": is_deficit,
            }
        )
        if is_deficit:
            deficit_days.append(
                {
                    "day_index": day_idx,
                    "date": curr_iso,
                    "deficit_cents": running_balance,
                    "deficit_brl": format_brl(running_balance),
                }
            )

    end_balance_cents = running_balance
    reserve = get_liquid_reserve_cents(conn, context_id=context_id, reference_date=ref_date)
    liquid_coverage = _build_liquid_coverage(
        liquid_gross_cents=int(reserve["liquid_d0_d1_gross_cents"]),
        liquid_net_cents=int(reserve["liquid_d0_d1_net_cents"]),
        daily_series=daily_series,
    )

    return {
        "context_id": context_id,
        "reference_date": ref_date.isoformat(),
        "end_date": end_date.isoformat(),
        "days": days,
        "start_balance_cents": start_balance_cents,
        "start_balance_brl": format_brl(start_balance_cents),
        "end_balance_cents": end_balance_cents,
        "end_balance_brl": format_brl(end_balance_cents),
        "total_inflows_cents": total_inflows,
        "announced_dividends_inflow_cents": sum(announced.values()),
        "total_outflows_cents": total_bills_out + total_invoices_out + total_loans_out,
        "total_bills_out_cents": total_bills_out,
        "total_invoices_out_cents": total_invoices_out,
        "total_loans_out_cents": total_loans_out,
        "daily_series": daily_series,
        "deficit_days": deficit_days,
        "overdue_rescheduled_alerts": alerts,
        "liquid_reserve_coverage": liquid_coverage,
        **free_balances,
    }


def compute_forecast(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    days: int = 30,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    """Compute deterministic 30/60/90-day cash flow Forecast for PF, PJ, or consolidated ALL.

    When context_id == 'ALL', aggregates only active contexts (contexts.is_active = 1)
    and includes a separated 'by_context' breakdown so PF and PJ are never silently mixed.
    """
    with transaction(conn):
        return _compute_forecast(
            conn, context_id=context_id, days=days, reference_date=reference_date
        )


def _compute_forecast(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    days: int,
    reference_date: date | str | None,
) -> dict[str, Any]:
    validated_days = _validate_days(days)
    ctx_raw = context_id.strip().upper() if isinstance(context_id, str) else ""
    if not ctx_raw:
        raise PfoError(
            "VALIDATION_ERROR",
            "Contexto inválido. Use 'PF', 'PJ' ou 'ALL'.",
            details={"context_id": context_id},
        )
    ref_date = _resolve_reference_date(conn, reference_date)

    if ctx_raw != "ALL":
        ctx = require_active_context(conn, ctx_raw)
        return _compute_single_context_forecast(
            conn,
            context_id=ctx,
            days=validated_days,
            ref_date=ref_date,
        )

    active_contexts = get_active_contexts(conn)
    if not active_contexts:
        raise PfoError(
            "CONTEXT_INACTIVE",
            "Nenhum contexto ativo (PF/PJ) encontrado para consolidar o forecast.",
            details={"context_id": "ALL"},
        )

    by_context: dict[str, dict[str, Any]] = {
        ctx: _compute_single_context_forecast(
            conn,
            context_id=ctx,
            days=validated_days,
            ref_date=ref_date,
        )
        for ctx in active_contexts
    }

    end_date = ref_date + timedelta(days=validated_days)
    start_balance_cents = sum(int(fc["start_balance_cents"]) for fc in by_context.values())

    daily_series: list[dict[str, Any]] = []
    deficit_days: list[dict[str, Any]] = []
    running_balance = start_balance_cents
    total_inflows = 0
    total_bills_out = 0
    total_invoices_out = 0
    total_loans_out = 0

    for day_idx in range(validated_days + 1):
        curr_iso = (ref_date + timedelta(days=day_idx)).isoformat()
        d_in = sum(int(fc["daily_series"][day_idx]["inflows_cents"]) for fc in by_context.values())
        d_bills = sum(
            int(fc["daily_series"][day_idx]["bills_out_cents"]) for fc in by_context.values()
        )
        d_inv = sum(
            int(fc["daily_series"][day_idx]["invoices_out_cents"]) for fc in by_context.values()
        )
        d_loans = sum(
            int(fc["daily_series"][day_idx]["loans_out_cents"]) for fc in by_context.values()
        )
        d_out = d_bills + d_inv + d_loans

        running_balance = running_balance + d_in - d_out
        is_deficit = running_balance < 0

        total_inflows += d_in
        total_bills_out += d_bills
        total_invoices_out += d_inv
        total_loans_out += d_loans

        daily_series.append(
            {
                "day_index": day_idx,
                "date": curr_iso,
                "inflows_cents": d_in,
                "outflows_cents": d_out,
                "bills_out_cents": d_bills,
                "invoices_out_cents": d_inv,
                "loans_out_cents": d_loans,
                "end_balance_cents": running_balance,
                "is_deficit": is_deficit,
            }
        )
        if is_deficit:
            deficit_days.append(
                {
                    "day_index": day_idx,
                    "date": curr_iso,
                    "deficit_cents": running_balance,
                    "deficit_brl": format_brl(running_balance),
                }
            )

    alerts: list[dict[str, Any]] = []
    for fc in by_context.values():
        alerts.extend(fc["overdue_rescheduled_alerts"])
    alerts.sort(
        key=lambda a: (
            str(a["scheduled_payment_date"]),
            str(a["due_date"]),
            str(a["bill_id"]),
        )
    )

    liquid_gross = sum(
        int(fc["liquid_reserve_coverage"]["liquid_d0_d1_gross_cents"]) for fc in by_context.values()
    )
    liquid_net = sum(
        int(fc["liquid_reserve_coverage"]["liquid_d0_d1_net_cents"]) for fc in by_context.values()
    )
    liquid_coverage = _build_liquid_coverage(
        liquid_gross_cents=liquid_gross,
        liquid_net_cents=liquid_net,
        daily_series=daily_series,
    )
    free_by_account = [
        item for fc in by_context.values() for item in fc["free_balances_by_account"]
    ]

    return {
        "context_id": "ALL",
        "active_contexts": active_contexts,
        "reference_date": ref_date.isoformat(),
        "end_date": end_date.isoformat(),
        "days": validated_days,
        "start_balance_cents": start_balance_cents,
        "start_balance_brl": format_brl(start_balance_cents),
        "end_balance_cents": running_balance,
        "end_balance_brl": format_brl(running_balance),
        "total_inflows_cents": total_inflows,
        "announced_dividends_inflow_cents": sum(
            int(item["announced_dividends_inflow_cents"]) for item in by_context.values()
        ),
        "total_outflows_cents": total_bills_out + total_invoices_out + total_loans_out,
        "total_bills_out_cents": total_bills_out,
        "total_invoices_out_cents": total_invoices_out,
        "total_loans_out_cents": total_loans_out,
        "daily_series": daily_series,
        "deficit_days": deficit_days,
        "overdue_rescheduled_alerts": alerts,
        "liquid_reserve_coverage": liquid_coverage,
        "free_balances_by_account": free_by_account,
        "free_balances_by_currency": summarize_free_balances(free_by_account),
        "by_context": by_context,
    }
