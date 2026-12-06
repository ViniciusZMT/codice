"""Exact management debt indicators for personal and business contexts (FR-036, BR-029)."""

from __future__ import annotations

import sqlite3
from calendar import monthrange
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from pfo.core.clock import add_months, today_in_tz
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import parse_decimal_rate, validate_cents
from pfo.finance.accounts import VALID_CURRENCIES
from pfo.finance.invoices import parse_reference_month
from pfo.storage.db import transaction

_NON_BASE_NATURES = frozenset({"DECIMO_TERCEIRO", "BONUS", "REEMBOLSO"})
_NON_OPERATING = frozenset({"TRANSFER", "TRANSIT", "EQUITY", "ASSET_ACQUISITION", "LOAN_PAYMENT"})
_NOTE = (
    "Indicador gerencial local e não oficial. Não substitui o Painel do Banco Central (BC). "
    "Os limiares são comparados antes do arredondamento usado na apresentação."
)
_MAX_SAFE_CENTS = 2**53 - 1


def month_bounds(reference_month: str) -> tuple[str, date, date]:
    year, month = parse_reference_month(reference_month)
    start = date(year, month, 1)
    end = date(year, month, monthrange(year, month)[1])
    return start.isoformat()[:7], start, end


def _round_ratio(numerator: int, denominator: int) -> int:
    magnitude, remainder = divmod(abs(numerator), denominator)
    twice = remainder * 2
    if twice > denominator or (twice == denominator and magnitude % 2):
        magnitude += 1
    return -magnitude if numerator < 0 else magnitude


def format_ratio(numerator: int, denominator: int, *, percent: bool = False) -> str | None:
    """Round only the presentation, keeping all inputs and intermediate values integral."""
    if denominator <= 0:
        return None
    value = _round_ratio(numerator * (10_000 if percent else 100), denominator)
    whole, fractional = divmod(abs(value), 100)
    sign = "-" if value < 0 else ""
    return f"{sign}{whole}.{fractional:02d}"


def _fx_rates(
    override: Mapping[str, str | int | Decimal] | None,
) -> dict[str, tuple[int, int]]:
    rates: dict[str, tuple[int, int]] = {}
    for label, raw in (override or {}).items():
        key = label.strip().upper().removesuffix("/BRL")
        if key not in VALID_CURRENCIES - {"BRL"} or key in rates:
            raise PfoError(
                "VALIDATION_ERROR", "Informe uma única taxa de cenário por moeda para BRL."
            )
        if len(str(raw)) > 64:
            raise PfoError("VALIDATION_ERROR", "Taxa de cenário acima do limite de precisão.")
        rate = parse_decimal_rate(raw, field_name="fx_override")
        if rate <= 0 or not -18 <= rate.adjusted() <= 12 or len(rate.as_tuple().digits) > 30:
            raise PfoError("VALIDATION_ERROR", "Taxa de cenário fora da faixa decimal suportada.")
        rates[key] = rate.as_integer_ratio()
    return rates


def _as_brl(row: sqlite3.Row, rates: dict[str, tuple[int, int]]) -> int | None:
    amount, currency = int(row["amount_cents"]), str(row["currency"])
    if currency == "BRL":
        return amount
    if currency in rates:
        num, den = rates[currency]
        converted = _round_ratio(amount * num, den)
        if abs(converted) > _MAX_SAFE_CENTS:
            raise PfoError(
                "VALIDATION_ERROR", "Conversão de cenário excede o limite seguro em centavos."
            )
        return converted
    value = row["base_amount_cents"]
    return None if value is None else int(value)


def _debt(
    conn: sqlite3.Connection,
    ctx: str,
    start: date,
    end: date,
) -> int:
    return sum(
        int(row["amortization_cents"]) + int(row["interest_cents"]) + int(row["fees_cents"])
        for row in conn.execute(
            """
            SELECT i.amortization_cents, i.interest_cents, i.fees_cents
            FROM loan_installments i JOIN loans l ON l.id = i.loan_id
            WHERE l.context_id = ? AND l.deleted_at IS NULL AND i.status != 'CANCELADO'
              AND i.due_date BETWEEN ? AND ?
            """,
            (ctx, start.isoformat(), end.isoformat()),
        )
    )


def _installments(conn: sqlite3.Connection, ctx: str, month: str) -> int:
    return sum(
        int(row[0])
        for row in conn.execute(
            """
            SELECT i.amount_cents
            FROM card_installments i JOIN card_purchases p ON p.id = i.purchase_id
            JOIN card_invoices f ON f.id = i.invoice_id AND f.card_id = p.card_id
            JOIN credit_cards c ON c.id = p.card_id
            WHERE c.context_id = ? AND f.reference_month = ?
              AND c.deleted_at IS NULL AND p.deleted_at IS NULL AND i.deleted_at IS NULL
            """,
            (ctx, month),
        )
    )


def _income_median(totals: Mapping[str, int]) -> tuple[int, int]:
    values = sorted(value for value in totals.values() if value > 0)
    count = len(values)
    if count == 0:
        return 0, 1
    middle = count // 2
    if count % 2:
        return values[middle], 1
    return values[middle - 1] + values[middle], 2


def _median_amount(numerator: int, denominator: int) -> int | str | None:
    if numerator <= 0:
        return None
    whole, fraction = divmod(numerator, denominator)
    return f"{whole}.5" if fraction else whole


def calculate_dti(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    reference_month: str | None = None,
    extra_monthly_debt_cents: int = 0,
    fx_override: Mapping[str, str | int | Decimal] | None = None,
) -> dict[str, Any]:
    """Compute local PF/PJ management indicators without mutating the ledger."""
    extra = validate_cents(extra_monthly_debt_cents, field_name="extra_monthly_debt_cents")
    if extra > _MAX_SAFE_CENTS:
        raise PfoError("VALIDATION_ERROR", "Dívida adicional acima do limite seguro.")
    rates = _fx_rates(fx_override)
    with transaction(conn):
        ctx = require_active_context(conn, context_id)
        selected = (
            today_in_tz(get_timezone(conn)).isoformat()[:7]
            if reference_month is None
            else reference_month
        )
        month, start, end = month_bounds(selected)
        debt = _debt(conn, ctx, start, end) + extra
        first_date = add_months(start, -5) if ctx == "PF" else start
        base_by_month: dict[str, int] = {}
        operational = non_recurring = 0
        missing_fx: set[str] = set()
        for row in conn.execute(
            """
            SELECT amount_cents, base_amount_cents, currency, occurred_on, income_nature,
                   is_recurring_income, economic_event_type, loan_id
            FROM transactions
            WHERE context_id = ? AND deleted_at IS NULL AND transfer_group_id IS NULL
              AND invoice_id IS NULL AND is_transit = 0 AND occurred_on BETWEEN ? AND ?
              AND (? = 'PJ' OR amount_cents > 0)
            """,
            (ctx, first_date.isoformat(), end.isoformat(), ctx),
        ):
            event, nature = row["economic_event_type"], row["income_nature"]
            eligible = event not in _NON_OPERATING and event != "REFUND" and nature != "REEMBOLSO"
            is_base = (
                eligible
                and (row["is_recurring_income"] == 1 or nature == "BASE_RECORRENTE")
                and nature not in _NON_BASE_NATURES
            )
            tx_month = str(row["occurred_on"])[:7]
            if ctx == "PJ":
                if not eligible or event == "FIN_EXPENSE" or row["loan_id"] is not None:
                    continue
            elif not (is_base or (tx_month == month and eligible)):
                continue
            base_amount = _as_brl(row, rates)
            if base_amount is None:
                missing_fx.add(str(row["currency"]))
                continue
            if ctx == "PJ":
                operational += base_amount
            else:
                if is_base and base_amount > 0:
                    base_by_month[tx_month] = base_by_month.get(tx_month, 0) + base_amount
                if tx_month == month and eligible and base_amount > 0:
                    operational += base_amount
                    if not is_base:
                        non_recurring += base_amount

        warnings = (
            [f"Movimentos sem taxa em BRL foram excluídos: {', '.join(sorted(missing_fx))}."]
            if missing_fx
            else []
        )
        report: dict[str, Any] = {
            "context_id": ctx,
            "reference_month": month,
            "currency": "BRL",
            "contractual_debt_cents": debt,
            "extra_monthly_debt_cents": extra,
            "operational_cash_cents": operational,
            "methodology_note": _NOTE,
            "warnings": warnings,
        }
        if ctx == "PJ":
            available = debt > 0 and operational > 0
            return {
                **report,
                "debt_service_coverage": format_ratio(operational, debt) if available else None,
                "covers_debt_service": operational >= debt if available else None,
                "insufficient_operational_cash": operational <= 0,
            }

        number, divisor = _income_median(base_by_month)
        insufficient = number <= 0
        samples = len(base_by_month)
        if 0 < samples < 6:
            warnings.append(f"Janela reduzida: {samples} de 6 meses com renda-base positiva.")
        numerator = debt * divisor
        alert_30 = None if insufficient else numerator * 100 >= number * 30
        alert_40 = None if insufficient else numerator * 100 >= number * 40
        card = _installments(conn, ctx, month)
        commitment = format_ratio(debt + card, operational, percent=True)
        return {
            **report,
            "base_income_median_cents": _median_amount(number, divisor),
            "base_income_median_numerator": number if not insufficient else None,
            "base_income_median_denominator": divisor if not insufficient else None,
            "base_income_months": samples,
            "dti_base_percent": format_ratio(numerator, number, percent=True),
            "dti_base_alert": None
            if insufficient
            else ("ALERTA_40" if alert_40 else "ALERTA_30" if alert_30 else "OK"),
            "is_alert_30": alert_30,
            "is_alert_40": alert_40,
            "insufficient_income": insufficient,
            "non_recurring_income_cents": non_recurring,
            "card_installments_cents": card,
            "cash_commitment_cents": debt + card,
            "cash_commitment": commitment,
            "cash_commitment_percent": commitment,
        }
