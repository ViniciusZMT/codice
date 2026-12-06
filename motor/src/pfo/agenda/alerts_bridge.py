"""Reconcile locally owned financial reminders with their current sources (FR-031)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from typing import Any, TypedDict

from pfo.agenda.events import (
    compute_sync_hash,
    create_event,
    delete_event,
    get_event,
    update_event,
)
from pfo.core.clock import (
    format_utc_iso,
    parse_iso_date,
    today_in_tz,
    validate_iana_timezone,
)
from pfo.core.contexts import get_config, get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import format_brl
from pfo.finance.forecast import compute_forecast
from pfo.storage.db import transaction
from pfo.wealth.fixed_income_lots import _RF, _catalog, _LotReplay
from pfo.wealth.ledger import _active_rows, _Event

_FINANCIAL_SOURCES = ("BILL", "INVOICE", "LOAN", "DEFICIT")


@dataclass(frozen=True)
class _Obligation:
    source_type: str
    source_id: str
    title: str
    due: date
    original_due: date
    remaining_cents: int


class _EventFields(TypedDict):
    title: str
    description: str
    start_at: str
    end_at: str
    timezone: str


def _reference_day(timezone: str, value: date | str | None) -> date:
    if value is None:
        return today_in_tz(timezone)
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return parse_iso_date(value if isinstance(value, str) else "", field_name="reference_date")


def _offsets(conn: sqlite3.Connection, key: str, default: str) -> tuple[int, ...]:
    raw = get_config(conn, key, default)
    try:
        offsets = {int(part.strip()) for part in (raw or "").split(",")}
    except ValueError as exc:
        raise PfoError("VALIDATION_ERROR", f"Antecedências inválidas em {key}.") from exc
    if any(day < 0 for day in offsets):
        raise PfoError("VALIDATION_ERROR", f"Antecedências em {key} não podem ser negativas.")
    return tuple(sorted(offsets, reverse=True))


def _pending_obligations(
    conn: sqlite3.Connection, context_id: str, end: date, *, include_original_due: bool = False
) -> list[_Obligation]:
    end_iso = end.isoformat()
    # Inclusion and amounts parallel the forecast. Keep the true business date
    # for notifications and briefing rather than the forecast's cash-flow day zero.
    rows = conn.execute(
        """
        SELECT 'BILL' AS source_type, id AS source_id, description AS title,
               COALESCE(scheduled_payment_date, due_date) AS due, due_date AS original_due,
               amount_cents - paid_cents AS remaining_cents
        FROM bills
        WHERE context_id = ? AND deleted_at IS NULL AND direction = 'PAYABLE'
          AND status NOT IN ('PAGO', 'CANCELADO') AND amount_cents > paid_cents
          AND (COALESCE(scheduled_payment_date, due_date) <= ? OR (? AND due_date <= ?))
        UNION ALL
        SELECT 'INVOICE', inv.id, card.name, inv.due_date, inv.due_date,
               SUM(inst.amount_cents) - inv.paid_cents
        FROM card_invoices inv
        JOIN credit_cards card ON card.id = inv.card_id
        JOIN card_installments inst ON inst.invoice_id = inv.id
        JOIN card_purchases purchase ON purchase.id = inst.purchase_id
        WHERE card.context_id = ? AND card.deleted_at IS NULL
          AND inst.deleted_at IS NULL AND purchase.deleted_at IS NULL AND inv.due_date <= ?
        GROUP BY inv.id, card.name, inv.due_date, inv.paid_cents
        HAVING SUM(inst.amount_cents) > inv.paid_cents
        UNION ALL
        SELECT 'LOAN', inst.id, loan.name, inst.due_date, inst.due_date,
               inst.amortization_cents + inst.interest_cents + inst.fees_cents
        FROM loan_installments inst
        JOIN loans loan ON loan.id = inst.loan_id
        WHERE loan.context_id = ? AND loan.deleted_at IS NULL
          AND inst.status = 'PENDENTE' AND inst.due_date <= ?
        ORDER BY due, source_type, source_id
        """,
        (
            context_id,
            end_iso,
            include_original_due,
            end_iso,
            context_id,
            end_iso,
            context_id,
            end_iso,
        ),
    )
    return [
        _Obligation(
            str(row["source_type"]),
            str(row["source_id"]),
            str(row["title"]),
            date.fromisoformat(str(row["due"])),
            date.fromisoformat(str(row["original_due"])),
            int(row["remaining_cents"]),
        )
        for row in rows
    ]


def _wealth_offsets(
    conn: sqlite3.Connection,
    key: str,
    default: str,
    override: list[int] | None,
) -> tuple[int, ...]:
    if override is None:
        return _offsets(conn, key, default)
    if (
        not isinstance(override, list)
        or not 1 <= len(override) <= 91
        or any(type(value) is not int or not 0 <= value <= 90 for value in override)
    ):
        raise PfoError("VALIDATION_ERROR", f"{key} exige antecedências inteiras de 0 a 90 dias.")
    return tuple(sorted(set(override), reverse=True))


def _darf_reminders(
    conn: sqlite3.Connection,
    context: str,
    start: date,
    end: date,
) -> list[tuple[str, date, str, str]]:
    if context != "PF":
        return []  # DARF 6015 from this engine never applies to PJ.
    rows = conn.execute(
        """
        WITH ranked AS (
            SELECT month_ref, status, tax_due_cents, darf_code, due_date,
                   ROW_NUMBER() OVER (PARTITION BY month_ref ORDER BY created_at DESC, rowid DESC) AS latest
            FROM tax_monthly_closings WHERE context_id = ?
        )
        SELECT month_ref, tax_due_cents, due_date FROM ranked
        WHERE latest = 1 AND status = 'FECHADO' AND tax_due_cents > 0 AND darf_code = '6015'
          AND due_date BETWEEN ? AND ?
        ORDER BY due_date, month_ref
        """,
        (context, start.isoformat(), end.isoformat()),
    )
    result = []
    for row in rows:
        try:
            due = date.fromisoformat(row["due_date"])
            month = date.fromisoformat(f"{row['month_ref']}-01").isoformat()[:7]
        except ValueError:
            continue
        result.append(
            (
                f"darf_6015:{month}",
                due,
                f"DARF 6015 — {month}",
                f"Vencimento: {due:%d/%m/%Y}. Valor apurado: {format_brl(row['tax_due_cents'])}.",
            )
        )
    return result


def _maturity_reminders(
    conn: sqlite3.Connection,
    context: str,
    start: date,
    end: date,
) -> list[tuple[str, date, str, str]]:
    catalog = _catalog(conn)
    if not any(asset["asset_class"] in _RF for asset in catalog.values()):
        return []
    replay = _LotReplay(context, start, catalog)
    for row in _active_rows(conn, context, start.isoformat()):
        if catalog[row["instrument_id"]]["asset_class"] in _RF:
            replay.apply(_Event.from_row(row))
    result = []
    for lot in replay.lots():
        raw = lot.contract.get("maturity_date")
        if not lot.active or lot.quantity is None or not isinstance(raw, str):
            continue
        try:
            maturity = date.fromisoformat(raw)
        except ValueError:
            continue
        if not start <= maturity <= end:
            continue
        # A lot may split on transfer. Distinguish those pieces without relaying an
        # imported lot reference, broker or instrument name to external calendars.
        identity = sha256(repr((lot.opening_event_id, lot.lot_id)).encode()).hexdigest()
        product = {
            "RENDA_FIXA_CDB": "CDB",
            "RENDA_FIXA_LCI_LCA": "LCI/LCA",
            "TESOURO_DIRETO": "Tesouro Direto",
        }[lot.instrument["asset_class"]]
        result.append(
            (
                f"rf_maturity:{identity}",
                maturity,
                f"Vencimento de renda fixa — {product}",
                f"Vencimento: {maturity:%d/%m/%Y}. Consulte o lote na carteira local.",
            )
        )
    return sorted(result, key=lambda item: (item[1], item[0]))


def sync_financial_alerts(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    reference_date: date | str | None = None,
    days: int = 90,
    alert_days_darf: list[int] | None = None,
    alert_days_rf_maturity: list[int] | None = None,
) -> dict[str, Any]:
    """Synchronize local alert events atomically and return external work, without I/O."""
    if type(days) is not int or not 1 <= days <= 90:
        raise PfoError("VALIDATION_ERROR", "'days' deve ser um inteiro de 1 a 90.")

    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        timezone = get_timezone(conn)
        tz = validate_iana_timezone(timezone)
        start = _reference_day(timezone, reference_date)
        end = start + timedelta(days=days)
        bill_offsets = _offsets(conn, "alert_days_bill", "3,0")
        deficit_offsets = _offsets(conn, "alert_days_deficit", "5")
        darf_offsets = _wealth_offsets(conn, "alert_days_darf", "5,0", alert_days_darf)
        maturity_offsets = _wealth_offsets(
            conn, "alert_days_rf_maturity", "0", alert_days_rf_maturity
        )
        forecast_days = next(horizon for horizon in (30, 60, 90) if horizon >= days)
        forecast = compute_forecast(conn, context_id=ctx, days=forecast_days, reference_date=start)

        existing = {
            (row["source_type"], row["source_id"]): row
            for row in conn.execute(
                """
                SELECT id, source_type, source_id, sync_hash, alert_minutes_before
                FROM calendar_events
                WHERE context_id = ? AND deleted_at IS NULL
                  AND source_type IN (?, ?, ?, ?) AND source_id IS NOT NULL
                ORDER BY source_type, source_id, id
                """,
                (ctx, *_FINANCIAL_SOURCES),
            )
        }
        actions: list[dict[str, Any]] = []

        def ensure(
            kind: str, identifier: str, target: date, offset: int, title: str, detail: str
        ) -> None:
            row = existing.pop((kind, identifier), None)
            if row is None and target < start:
                # Already overdue on first sync. The briefing still lists it.
                return
            try:
                notice = target - timedelta(days=offset)
            except OverflowError as exc:
                raise PfoError(
                    "VALIDATION_ERROR", "Antecedência do alerta fora do calendário."
                ) from exc
            local_start = datetime.combine(notice, time(9), tzinfo=tz)
            local_end = local_start + timedelta(minutes=15)
            start_at = format_utc_iso(local_start)
            end_at = format_utc_iso(local_end)
            event_fields: _EventFields = {
                "title": title,
                "description": detail,
                "start_at": start_at,
                "end_at": end_at,
                "timezone": timezone,
            }
            if row is None:
                event = create_event(
                    conn,
                    **event_fields,
                    context_id=ctx,
                    source_type=kind,
                    source_id=identifier,
                    alert_minutes_before=0,
                    connector_available=False,
                )
                actions.append(_action("CREATE_EXTERNAL", event))
            elif (
                row["sync_hash"] != compute_sync_hash(**event_fields)
                or row["alert_minutes_before"] != 0
            ):
                event = update_event(
                    conn, event_id=str(row["id"]), **event_fields, alert_minutes_before=0
                )
                actions.append(_action("UPDATE_EXTERNAL", event))

        labels = {"BILL": "Conta", "INVOICE": "Fatura", "LOAN": "Parcela"}
        for item in _pending_obligations(conn, ctx, end):
            for offset in bill_offsets:
                ensure(
                    item.source_type,
                    f"{item.source_id}:d{offset}",
                    item.due,
                    offset,
                    f"{labels[item.source_type]}: {item.title.strip()}",
                    f"Data programada: {item.due:%d/%m/%Y}. Pendente: "
                    f"{format_brl(item.remaining_cents)}.",
                )

        # The agenda's schema uses BILL for financial due-date reminders. Namespaced
        # source IDs distinguish these from actual bills and preserve connector behavior.
        for upcoming, offsets in (
            (_darf_reminders(conn, ctx, start, end), darf_offsets),
            (_maturity_reminders(conn, ctx, start, end), maturity_offsets),
        ):
            for source, due, title, detail in upcoming:
                for offset in offsets:
                    ensure("BILL", f"{source}:d{offset}", due, offset, title, detail)

        for item in forecast["deficit_days"]:
            target = date.fromisoformat(item["date"])
            if target > end:
                break
            base_id = f"deficit:{ctx}:{target.isoformat()}"
            for offset in deficit_offsets:
                ensure(
                    "DEFICIT",
                    base_id if len(deficit_offsets) == 1 else f"{base_id}:d{offset}",
                    target,
                    offset,
                    f"Furo de caixa: {ctx}",
                    f"Projeção em {target:%d/%m/%Y}: {item['deficit_brl']}.",
                )

        for obsolete in existing.values():
            event_id = str(obsolete["id"])
            delete_event(conn, event_id=event_id)
            actions.append(
                _action("DELETE_EXTERNAL", get_event(conn, event_id, include_deleted=True))
            )

    return {
        "context_id": ctx,
        "timezone": timezone,
        "reference_date": start.isoformat(),
        "end_date": end.isoformat(),
        "actions": actions,
    }


def _action(action: str, event: dict[str, Any]) -> dict[str, Any]:
    return {
        "action": action,
        "event_id": event["id"],
        "source_type": event["source_type"],
        "source_id": event["source_id"],
        "external_calendar_id": event["external_calendar_id"],
        "external_event_id": event["external_event_id"],
        "event": event,
    }
