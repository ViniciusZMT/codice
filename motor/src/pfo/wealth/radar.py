"""Spending Radar & Micro-Leak Detector (FR-023, BR-018, TC-010, AC-023, NFR-012).

100% deterministic, headless, integer-cents + exact Decimal arithmetic (ZERO float).
Strictly excludes finite installment plans (BR-018) from subscription/recurrence alerts.
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from pfo.core.clock import parse_iso_date, today_in_tz
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import format_brl, round_half_up_cents, validate_cents

_PCT_QUANT = Decimal("0.01")
_HUNDRED = Decimal("100")
_RECURRENCE_MAX_VARIATION_PCT = Decimal("15")
_SPIKE_MIN_RATIO = Decimal("1.5")

# Finite installment detection patterns (BR-018, TC-010)
_RE_SLASH_INSTALLMENT = re.compile(r"(?<![\d/])(\d{1,3})/(\d{1,3})(?![\d/])")
_RE_PARCELA_DE = re.compile(r"\bparc(?:ela)?\.?\s+(\d{1,3})\s+de\s+(\d{1,3})\b", re.IGNORECASE)
_RE_TIMES_X = re.compile(r"\b(\d{1,3})x\b", re.IGNORECASE)

# Merchant normalization patterns (strip date/month/invoice suffixes while keeping base name)
_RE_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_RE_BR_DATE = re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b")
_RE_YEAR_MONTH = re.compile(r"\b(?:19|20)\d{2}[-/]\d{1,2}\b")
_RE_MONTH_YEAR = re.compile(r"\b\d{1,2}[-/](?:19|20)\d{2}\b")
_RE_MONTH_NAME_YEAR = re.compile(
    r"\b(?:jan(?:eiro)?|fev(?:ereiro)?|feb(?:ruary)?|mar(?:[cç]o|ch)?|abr(?:il)?|apr(?:il)?|"
    r"mai(?:o)?|may|jun(?:ho|e)?|jul(?:ho|y)?|ago(?:sto)?|aug(?:ust)?|"
    r"set(?:embro)?|sep(?:tember)?|out(?:ubro)?|oct(?:ober)?|"
    r"nov(?:embro|ember)?|dez(?:embro)?|dec(?:ember)?)[\s/\-]+(?:19|20)\d{2}\b",
    re.IGNORECASE,
)
_RE_INVOICE_REF = re.compile(
    r"\b(?:fatura|fat\.?|ref\.?|compet[eê]ncia|comp\.?|m[eê]s|nf-?e?|doc\.?|boleto)"
    r"\s*[#:\-]?\s*\d[\d/\-]*\b",
    re.IGNORECASE,
)
_RE_HASH_NUMBER = re.compile(r"#\d+\b")
_RE_TRAILING_REF_WORD = re.compile(
    r"(?:[\s\-:/.,;]+)\b(?:fatura|fat\.?|ref\.?|compet[eê]ncia|comp\.?|m[eê]s)\s*$",
    re.IGNORECASE,
)
_RE_MID_SEP = re.compile(r"\s+[-:/]+\s+")
_RE_MULTI_SPACE = re.compile(r"\s+")
_EDGE_TRIM_CHARS = " \t\r\n-:/.,;"


@dataclass(slots=True)
class _ExpenseRecord:
    source: str
    record_id: str
    merchant_key: str
    category: str
    amount_cents: int
    occurred_on: str
    month_key: str


def is_finite_installment_description(description: str) -> bool:
    """Return True if description matches a finite installment pattern (BR-018, TC-010).

    Matches:
    - ``k/N`` (where 1 <= k <= N and N >= 2, excluding full dates and MM/YYYY)
    - ``parcela k de N`` / ``parc. k de N`` (where 1 <= k <= N and N >= 2)
    - ``Nx`` (where N >= 2)
    """
    if not description:
        return False

    for match in _RE_PARCELA_DE.finditer(description):
        current = int(match.group(1))
        total = int(match.group(2))
        if total >= 2 and 1 <= current <= total:
            return True

    for match in _RE_TIMES_X.finditer(description):
        total = int(match.group(1))
        if total >= 2:
            return True

    for match in _RE_SLASH_INSTALLMENT.finditer(description):
        current = int(match.group(1))
        total = int(match.group(2))
        if total >= 2 and 1 <= current <= total:
            return True

    return False


def normalize_merchant_description(description: str) -> str:
    """Normalize an expense description into a lowercase merchant key without month/invoice noise."""
    raw = description.strip().lower()
    if not raw:
        return "sem_descricao"

    cleaned = _RE_ISO_DATE.sub(" ", raw)
    cleaned = _RE_BR_DATE.sub(" ", cleaned)
    cleaned = _RE_YEAR_MONTH.sub(" ", cleaned)
    cleaned = _RE_MONTH_YEAR.sub(" ", cleaned)
    cleaned = _RE_MONTH_NAME_YEAR.sub(" ", cleaned)
    cleaned = _RE_INVOICE_REF.sub(" ", cleaned)
    cleaned = _RE_HASH_NUMBER.sub(" ", cleaned)
    cleaned = _RE_TRAILING_REF_WORD.sub(" ", cleaned)
    cleaned = _RE_MID_SEP.sub(" ", cleaned)
    cleaned = _RE_MULTI_SPACE.sub(" ", cleaned).strip(_EDGE_TRIM_CHARS)
    return cleaned if cleaned else raw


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
    return parse_iso_date(reference_date, field_name="reference_date")


def _validate_positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Campo '{field_name}' deve ser inteiro >= 1.",
            details={"field": field_name, "value": value},
        )
    return value


def _format_decimal_2(value: Decimal) -> str:
    return str(value.quantize(_PCT_QUANT, rounding=ROUND_HALF_UP))


def scan_spending_radar(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    lookback_days: int = 180,
    micro_threshold_cents: int = 5000,
    micro_min_count: int = 5,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    """Scan active context expenses for price hikes, hidden recurrences, micro-leaks, and spikes.

    Implements FR-023, BR-018, TC-010, AC-023, and NFR-012 (< 3.0s on 10,000 records).
    """
    ctx = require_active_context(conn, context_id)
    days = _validate_positive_int(lookback_days, field_name="lookback_days")
    micro_limit = validate_cents(
        micro_threshold_cents,
        field_name="micro_threshold_cents",
        allow_zero=False,
        allow_negative=False,
    )
    min_count = _validate_positive_int(micro_min_count, field_name="micro_min_count")
    ref_date = _resolve_reference_date(conn, reference_date)

    start_iso = (ref_date - timedelta(days=days)).isoformat()
    end_iso = ref_date.isoformat()

    # Local cache avoids redundant regex execution across repeated descriptions (NFR-012)
    desc_cache: dict[str, tuple[bool, str]] = {}

    def _classify_description(raw_desc: str) -> tuple[bool, str]:
        cached = desc_cache.get(raw_desc)
        if cached is not None:
            return cached
        result = (
            is_finite_installment_description(raw_desc),
            normalize_merchant_description(raw_desc),
        )
        desc_cache[raw_desc] = result
        return result

    # 1. Catalogued recurring merchants from active PAYABLE bills with recurrence_rule
    catalogued_merchants: set[str] = set()
    rec_rows = conn.execute(
        """
        SELECT description
        FROM bills
        WHERE context_id = ?
          AND direction = 'PAYABLE'
          AND deleted_at IS NULL
          AND status != 'CANCELADO'
          AND recurrence_rule IS NOT NULL
        """,
        (ctx,),
    ).fetchall()
    for row in rec_rows:
        _, merchant_key = _classify_description(str(row[0]))
        catalogued_merchants.add(merchant_key)

    expenses: list[_ExpenseRecord] = []
    excluded_finite_installments_count = 0
    loaded_bill_ids: set[str] = set()

    # 2. Active PAYABLE bills within the lookback window
    bill_rows = conn.execute(
        """
        SELECT id, description, category, amount_cents, due_date, recurrence_rule
        FROM bills
        WHERE context_id = ?
          AND direction = 'PAYABLE'
          AND deleted_at IS NULL
          AND status != 'CANCELADO'
          AND due_date >= ?
          AND due_date <= ?
        """,
        (ctx, start_iso, end_iso),
    ).fetchall()
    for row in bill_rows:
        bill_id = str(row[0])
        loaded_bill_ids.add(bill_id)
        raw_desc = str(row[1])
        category = str(row[2]).strip().upper() or "OUTROS"
        amount_cents = int(row[3])
        due_date = str(row[4])
        if row[5] is not None:
            _, m_key = _classify_description(raw_desc)
            catalogued_merchants.add(m_key)

        is_installment, merchant_key = _classify_description(raw_desc)
        if is_installment:
            excluded_finite_installments_count += 1
            continue
        if amount_cents > 0:
            expenses.append(
                _ExpenseRecord(
                    source="bill",
                    record_id=bill_id,
                    merchant_key=merchant_key,
                    category=category,
                    amount_cents=amount_cents,
                    occurred_on=due_date,
                    month_key=due_date[:7],
                )
            )

    # 3. Active expense transactions (excluding transfers, invoice payments, and bills already loaded)
    tx_rows = conn.execute(
        """
        SELECT t.id, t.description, t.category, t.amount_cents, t.occurred_on, t.bill_id
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        WHERE t.context_id = ?
          AND a.deleted_at IS NULL
          AND t.amount_cents < 0
          AND t.deleted_at IS NULL
          AND t.transfer_group_id IS NULL
          AND t.invoice_id IS NULL
          AND t.occurred_on >= ?
          AND t.occurred_on <= ?
        """,
        (ctx, start_iso, end_iso),
    ).fetchall()
    for row in tx_rows:
        linked_bill_id = row[5]
        if linked_bill_id is not None and str(linked_bill_id) in loaded_bill_ids:
            continue
        raw_desc = str(row[1])
        is_installment, merchant_key = _classify_description(raw_desc)
        if is_installment:
            excluded_finite_installments_count += 1
            continue
        amount_cents = -int(row[3])
        occurred_on = str(row[4])
        category = str(row[2]).strip().upper() or "OUTROS"
        expenses.append(
            _ExpenseRecord(
                source="transaction",
                record_id=str(row[0]),
                merchant_key=merchant_key,
                category=category,
                amount_cents=amount_cents,
                occurred_on=occurred_on,
                month_key=occurred_on[:7],
            )
        )

    # 4. Active credit card purchases: include ONLY à vista (installments_count == 1),
    # strictly exclude and count finite installment plans (installments_count > 1) (BR-018)
    card_rows = conn.execute(
        """
        SELECT cp.id, cp.description, cp.category, cp.total_cents,
               cp.installments_count, cp.purchase_date
        FROM card_purchases cp
        JOIN credit_cards cc ON cc.id = cp.card_id
        WHERE cc.context_id = ?
          AND cc.deleted_at IS NULL
          AND cp.deleted_at IS NULL
          AND cp.purchase_date >= ?
          AND cp.purchase_date <= ?
        """,
        (ctx, start_iso, end_iso),
    ).fetchall()
    for row in card_rows:
        installments_count = int(row[4])
        if installments_count > 1:
            excluded_finite_installments_count += 1
            continue
        raw_desc = str(row[1])
        is_installment, merchant_key = _classify_description(raw_desc)
        if is_installment:
            excluded_finite_installments_count += 1
            continue
        amount_cents = int(row[3])
        purchase_date = str(row[5])
        category = str(row[2]).strip().upper() or "OUTROS"
        if amount_cents > 0:
            expenses.append(
                _ExpenseRecord(
                    source="card_purchase",
                    record_id=str(row[0]),
                    merchant_key=merchant_key,
                    category=category,
                    amount_cents=amount_cents,
                    occurred_on=purchase_date,
                    month_key=purchase_date[:7],
                )
            )

    # Single linear pass to build groupings for all 4 detectors
    by_merchant: dict[str, list[_ExpenseRecord]] = defaultdict(list)
    micro_by_merchant_cat: dict[tuple[str, str], list[int]] = defaultdict(list)
    by_category_month: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for exp in expenses:
        by_merchant[exp.merchant_key].append(exp)
        if exp.amount_cents <= micro_limit:
            micro_by_merchant_cat[(exp.merchant_key, exp.category)].append(exp.amount_cents)
        by_category_month[exp.category][exp.month_key] += exp.amount_cents

    # Detector 1 & Detector 2: silent_price_hikes & uncatalogued_recurrences
    silent_price_hikes: list[dict[str, Any]] = []
    uncatalogued_recurrences: list[dict[str, Any]] = []

    for merchant_key, items in by_merchant.items():
        if len(items) < 2:
            continue

        items.sort(key=lambda r: (r.occurred_on, r.record_id))
        latest = items[-1]

        # Detector 1: Silent price hike (compare latest against most recent distinct earlier value)
        previous_item: _ExpenseRecord | None = None
        for idx in range(len(items) - 2, -1, -1):
            if items[idx].amount_cents != latest.amount_cents:
                previous_item = items[idx]
                break

        if previous_item is not None and latest.amount_cents > previous_item.amount_cents:
            increase_cents = latest.amount_cents - previous_item.amount_cents
            increase_pct = (Decimal(increase_cents) * _HUNDRED) / Decimal(
                previous_item.amount_cents
            )
            silent_price_hikes.append(
                {
                    "merchant": merchant_key,
                    "category": latest.category,
                    "previous_cents": previous_item.amount_cents,
                    "previous_brl": format_brl(previous_item.amount_cents),
                    "current_cents": latest.amount_cents,
                    "current_brl": format_brl(latest.amount_cents),
                    "increase_cents": increase_cents,
                    "increase_brl": format_brl(increase_cents),
                    "increase_percent": _format_decimal_2(increase_pct),
                    "previous_date": previous_item.occurred_on,
                    "current_date": latest.occurred_on,
                    "occurrences": len(items),
                }
            )

        # Detector 2: Uncatalogued recurrences (>= 2 distinct months, <= 15% variation, not catalogued)
        if merchant_key not in catalogued_merchants:
            distinct_months = sorted({r.month_key for r in items})
            if len(distinct_months) >= 2:
                min_cents = min(r.amount_cents for r in items)
                max_cents = max(r.amount_cents for r in items)
                variation_pct = (Decimal(max_cents - min_cents) * _HUNDRED) / Decimal(min_cents)
                if variation_pct <= _RECURRENCE_MAX_VARIATION_PCT:
                    total_cents = sum(r.amount_cents for r in items)
                    avg_cents = round_half_up_cents(Decimal(total_cents) / Decimal(len(items)))
                    uncatalogued_recurrences.append(
                        {
                            "merchant": merchant_key,
                            "category": latest.category,
                            "months_count": len(distinct_months),
                            "months": distinct_months,
                            "occurrences": len(items),
                            "min_cents": min_cents,
                            "max_cents": max_cents,
                            "average_cents": avg_cents,
                            "average_brl": format_brl(avg_cents),
                            "total_cents": total_cents,
                            "total_brl": format_brl(total_cents),
                            "variation_percent": _format_decimal_2(variation_pct),
                        }
                    )

    silent_price_hikes.sort(key=lambda a: (-int(a["increase_cents"]), str(a["merchant"])))
    uncatalogued_recurrences.sort(key=lambda a: (-int(a["total_cents"]), str(a["merchant"])))

    # Detector 3: Micro-leaks (individual expenses <= micro_threshold_cents, count >= micro_min_count)
    # Tier 1: grouped by (merchant, category). Tier 2: remaining uncovered micro-expenses by category.
    micro_leaks: list[dict[str, Any]] = []
    uncovered_micro_by_cat: dict[str, list[int]] = defaultdict(list)

    for (merchant_key, category), amounts in micro_by_merchant_cat.items():
        count = len(amounts)
        if count >= min_count:
            total_cents = sum(amounts)
            avg_cents = round_half_up_cents(Decimal(total_cents) / Decimal(count))
            micro_leaks.append(
                {
                    "group_by": "merchant",
                    "merchant": merchant_key,
                    "category": category,
                    "count": count,
                    "total_cents": total_cents,
                    "total_brl": format_brl(total_cents),
                    "average_cents": avg_cents,
                    "average_brl": format_brl(avg_cents),
                }
            )
        else:
            uncovered_micro_by_cat[category].extend(amounts)

    for category, amounts in uncovered_micro_by_cat.items():
        count = len(amounts)
        if count >= min_count:
            total_cents = sum(amounts)
            avg_cents = round_half_up_cents(Decimal(total_cents) / Decimal(count))
            micro_leaks.append(
                {
                    "group_by": "category",
                    "merchant": None,
                    "category": category,
                    "count": count,
                    "total_cents": total_cents,
                    "total_brl": format_brl(total_cents),
                    "average_cents": avg_cents,
                    "average_brl": format_brl(avg_cents),
                }
            )

    micro_leaks.sort(
        key=lambda a: (-int(a["total_cents"]), str(a["category"]), str(a["merchant"] or ""))
    )

    # Detector 4: Category spikes (latest month >= 1.5x average of previous months, >= 2 months)
    category_spikes: list[dict[str, Any]] = []
    for category, month_totals in by_category_month.items():
        if len(month_totals) < 2:
            continue
        sorted_months = sorted(month_totals.items())
        latest_month, latest_cents = sorted_months[-1]
        prior_months = sorted_months[:-1]
        prior_sum = sum(v for _, v in prior_months)
        if prior_sum <= 0:
            continue
        prior_avg_dec = Decimal(prior_sum) / Decimal(len(prior_months))
        ratio_dec = Decimal(latest_cents) / prior_avg_dec
        if ratio_dec >= _SPIKE_MIN_RATIO:
            prior_avg_cents = round_half_up_cents(prior_avg_dec)
            increase_pct = (ratio_dec - Decimal("1")) * _HUNDRED
            category_spikes.append(
                {
                    "category": category,
                    "latest_month": latest_month,
                    "latest_cents": latest_cents,
                    "latest_brl": format_brl(latest_cents),
                    "previous_average_cents": prior_avg_cents,
                    "previous_average_brl": format_brl(prior_avg_cents),
                    "previous_months_count": len(prior_months),
                    "spike_ratio": _format_decimal_2(ratio_dec),
                    "increase_percent": _format_decimal_2(increase_pct),
                }
            )

    category_spikes.sort(key=lambda a: (-int(a["latest_cents"]), str(a["category"])))

    total_alerts = (
        len(silent_price_hikes)
        + len(uncatalogued_recurrences)
        + len(micro_leaks)
        + len(category_spikes)
    )

    return {
        "context_id": ctx,
        "reference_date": ref_date.isoformat(),
        "lookback_days": days,
        "window_start": start_iso,
        "window_end": end_iso,
        "records_analyzed": len(expenses),
        "excluded_finite_installments_count": excluded_finite_installments_count,
        "silent_price_hikes": silent_price_hikes,
        "uncatalogued_recurrences": uncatalogued_recurrences,
        "micro_leaks": micro_leaks,
        "category_spikes": category_spikes,
        "total_alerts": total_alerts,
    }
