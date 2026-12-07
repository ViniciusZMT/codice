"""Read-only accrual, cash and net-worth reports over recorded economic facts."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from typing import Any

from pfo.accounting.fixed_assets import (
    compute_asset_book_value_as_of,
    compute_asset_depreciation_for_month,
    list_fixed_assets,
)
from pfo.core.clock import add_months, parse_iso_date
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.finance.dti import month_bounds
from pfo.storage.db import transaction

# An allocation is evidence for a split, not another cash movement. Notably, the
# settlement engine can mark an entire row TRANSIT when only a portion is transit.
_MOVEMENT_CTE = """
WITH tx0 AS (
    SELECT t.*, COALESCE(t.recognition_date, t.occurred_on) AS accrual_day,
           COALESCE(t.economic_event_type, m.accounting_type) AS kind
    FROM transactions t
    JOIN accounts a ON a.id = t.account_id AND a.context_id = t.context_id AND a.currency = t.currency
    LEFT JOIN accounting_category_map m ON m.category = t.category
    WHERE t.context_id = :ctx AND t.deleted_at IS NULL AND a.deleted_at IS NULL
      AND (t.occurred_on <= :end OR t.recognition_date <= :end)
), splits AS (
    SELECT r.movement_id,
           SUM(CASE WHEN r.component_type = 'INTEREST' THEN ABS(r.amount_cents) ELSE 0 END) AS interest,
           SUM(CASE WHEN r.component_type IN ('TRANSIT_EXCESS', 'TRANSIT_REFUND')
                    THEN ABS(r.amount_cents) ELSE 0 END) AS transit,
           SUM(CASE WHEN r.component_type = 'PRINCIPAL' AND r.target_type IN ('BILL','INVOICE','INSTALLMENT','PURCHASE')
                    THEN ABS(r.amount_cents) ELSE 0 END) AS obligation
    FROM reconciliation_allocations r JOIN tx0 t ON t.id = r.movement_id
    WHERE r.context_id = :ctx AND r.status = 'CONFIRMED'
    GROUP BY r.movement_id
), tx AS (
    SELECT t.*, COALESCE(s.obligation, 0) AS linked_principal,
        MIN(ABS(t.amount_cents), CASE WHEN COALESCE(s.interest, 0) > 0 THEN s.interest
            ELSE ABS(t.interest_cents) END) AS actual_interest,
        (CASE WHEN t.amount_cents < 0 THEN -1 ELSE 1 END) *
            CASE WHEN COALESCE(s.transit, 0) > 0 THEN MIN(s.transit, ABS(t.amount_cents))
                 WHEN (t.is_transit = 1 OR t.kind = 'TRANSIT') AND t.transfer_group_id IS NULL
                 THEN MAX(0, ABS(t.amount_cents) - ABS(t.interest_cents) - COALESCE(s.obligation, 0))
                 ELSE 0 END AS cash_transit
    FROM tx0 t LEFT JOIN splits s ON s.movement_id = t.id
)
"""
_BILL_QUERY = """
SELECT b.*, COALESCE(b.recognition_date, b.due_date) AS accrual_day,
       CASE WHEN m.accounting_type IN ('ASSET','LIABILITY','EQUITY','TRANSIT',
                                       'REVENUE','DEDUCTION','OPEX','FIN_EXPENSE') THEN m.accounting_type
            WHEN b.category IN ('TRANSFERENCIA','TRANSFER','TRANSITO','IMOBILIZADO','ASSET_ACQUISITION')
            THEN CASE WHEN b.category IN ('IMOBILIZADO','ASSET_ACQUISITION') THEN 'ASSET' ELSE 'TRANSIT' END
            WHEN b.direction = 'RECEIVABLE' THEN 'REVENUE' ELSE 'OPEX' END AS kind
FROM bills b LEFT JOIN accounting_category_map m ON m.category = b.category
WHERE b.context_id = :ctx AND b.deleted_at IS NULL AND b.status <> 'CANCELADO'
  AND COALESCE(b.recognition_date, b.due_date) <= :end
"""
_CARD_QUERY = """
SELECT p.id AS id, p.card_id AS card_id, p.purchase_date AS day, p.total_cents AS amount_cents,
       COALESCE(m.accounting_type, 'OPEX') AS kind, 'PURCHASE' AS event
FROM card_purchases p JOIN credit_cards c ON c.id = p.card_id
LEFT JOIN accounting_category_map m ON m.category = p.category
WHERE c.context_id = :ctx AND c.deleted_at IS NULL AND p.deleted_at IS NULL
    AND p.purchase_date <= :end
UNION ALL
SELECT r.id, p.card_id, r.refunded_on, -r.amount_cents, COALESCE(m.accounting_type, 'OPEX'), 'REFUND'
FROM card_refunds r JOIN card_purchases p ON p.id = r.purchase_id
JOIN credit_cards c ON c.id = p.card_id LEFT JOIN accounting_category_map m ON m.category = p.category
WHERE c.context_id = :ctx AND c.deleted_at IS NULL AND p.deleted_at IS NULL
    AND r.deleted_at IS NULL AND r.refunded_on <= :end
"""
_DRE_KEYS = (
    "revenue_cents",
    "deductions_cents",
    "opex_cents",
    "depreciation_cents",
    "financial_income_cents",
    "financial_expense_cents",
)
_CASH_KEYS = (
    "inflows_cents",
    "outflows_cents",
    "net_cash_flow_cents",
    "transit_inflows_cents",
    "transit_outflows_cents",
    "transit_net_cents",
    "transfers_net_cents",
)
_ASSET_KEYS = (
    "cash_cents",
    "accounts_receivable_cents",
    "investments_cents",
    "fixed_assets_net_cents",
    "transit_assets_cents",
    "card_credit_cents",
)
_LIABILITY_KEYS = (
    "bank_overdraft_cents",
    "accounts_payable_cents",
    "card_payables_cents",
    "loan_principal_outstanding_cents",
    "transit_liabilities_cents",
)


def _cents(value: object) -> int:
    if type(value) is not int:
        raise PfoError(
            "INTEGRITY_ERROR", "Fato contábil inválido: esperado valor inteiro em centavos."
        )
    return value


def _rows(conn: sqlite3.Connection, query: str, **params: str) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(query, params)]


def _bank_accounts(
    conn: sqlite3.Connection,
    ctx: str,
    day: str,
) -> list[dict[str, Any]]:
    return _rows(
        conn,
        """
        SELECT a.id, a.name, a.currency, a.initial_balance_cents,
               a.initial_balance_cents + COALESCE(SUM(t.amount_cents),0) AS balance_cents
        FROM accounts a
        LEFT JOIN transactions t ON t.account_id = a.id AND t.context_id = a.context_id
            AND t.currency = a.currency AND t.deleted_at IS NULL AND t.occurred_on <= :end
        WHERE a.context_id = :ctx AND a.deleted_at IS NULL
        GROUP BY a.id ORDER BY a.currency, a.id
        """,
        ctx=ctx,
        end=day,
    )


def _movements(conn: sqlite3.Connection, ctx: str, day: str) -> list[dict[str, Any]]:
    return _rows(
        conn,
        _MOVEMENT_CTE + " SELECT * FROM tx WHERE occurred_on <= :end ORDER BY occurred_on,id",
        ctx=ctx,
        end=day,
    )


def _bills(conn: sqlite3.Connection, ctx: str, day: str) -> list[dict[str, Any]]:
    return _rows(conn, _BILL_QUERY + " ORDER BY accrual_day,id", ctx=ctx, end=day)


def _cards(conn: sqlite3.Connection, ctx: str, day: str) -> list[dict[str, Any]]:
    return _rows(conn, _CARD_QUERY + " ORDER BY day,id", ctx=ctx, end=day)


def _allocations(
    conn: sqlite3.Connection,
    ctx: str,
    day: str,
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(
        """
        SELECT r.*, i.loan_id AS allocated_loan_id FROM reconciliation_allocations r
        JOIN transactions t ON t.id = r.movement_id AND t.context_id = r.context_id
        LEFT JOIN loan_installments i ON r.target_type = 'LOAN_INSTALLMENT' AND i.id = r.target_id
        WHERE r.context_id = ? AND r.status = 'CONFIRMED'
          AND t.deleted_at IS NULL AND t.occurred_on <= ?
        ORDER BY r.movement_id, r.id
        """,
        (ctx, day),
    ):
        grouped[str(row["movement_id"])].append(dict(row))
    return grouped


def _loans(conn: sqlite3.Connection, ctx: str) -> list[dict[str, Any]]:
    return _rows(
        conn,
        "SELECT * FROM loans WHERE context_id = :ctx AND deleted_at IS NULL ORDER BY id",
        ctx=ctx,
    )


def _loan_principal(
    row: dict[str, Any],
    allocations: list[dict[str, Any]],
) -> list[tuple[str, int]]:
    if row["currency"] != "BRL":
        # Loan balances have no foreign-currency contract in the current schema.
        return []
    observed = [
        (str(r["allocated_loan_id"]), abs(_cents(r["amount_cents"])))
        for r in allocations
        if r["allocated_loan_id"] is not None and r["component_type"] == "PRINCIPAL"
    ]
    if not observed and row["loan_id"] is not None and row["principal_cents"]:
        observed.append((str(row["loan_id"]), abs(_cents(row["principal_cents"]))))
    return observed


def _investments(conn: sqlite3.Connection, ctx: str, day: str) -> list[dict[str, Any]]:
    return _rows(
        conn,
        """
        SELECT i.id, i.currency, i.applied_on,
          CASE WHEN i.last_market_value_cents IS NOT NULL AND substr(i.last_market_at, 1, 10) <= :end
               AND (MAX(m.occurred_on) IS NULL OR MAX(m.occurred_on) <= substr(i.last_market_at,1,10))
               THEN i.last_market_value_cents
               ELSE MAX(0,COALESCE(SUM(CASE m.movement_type WHEN 'APORTE' THEN m.amount_cents
                                      WHEN 'RESGATE' THEN -m.amount_cents ELSE 0 END),0))
          END AS balance_cents
        FROM investments i LEFT JOIN investment_movements m
          ON m.investment_id = i.id AND m.occurred_on <= :end AND m.movement_type IN ('APORTE','RESGATE')
        WHERE i.context_id = :ctx AND i.deleted_at IS NULL AND i.applied_on <= :end
        GROUP BY i.id ORDER BY i.currency,i.id
        """,
        ctx=ctx,
        end=day,
    )


def _linked_principals(
    row: dict[str, Any],
    allocations: list[dict[str, Any]],
    active_bills: dict[str, dict[str, Any]],
) -> list[tuple[str, int]]:
    # Preserve linked face value, using confirmed split components in preference to raw cash.
    result = [
        (str(r["target_id"]), abs(_cents(r["amount_cents"])))
        for r in allocations
        if r["target_type"] == "BILL"
        and r["component_type"] == "PRINCIPAL"
        and r["target_id"] in active_bills
        and active_bills[r["target_id"]]["currency"] == row["currency"]
    ]
    if (
        not result
        and (bill_id := row.get("bill_id")) in active_bills
        and active_bills[bill_id]["currency"] == row["currency"]
    ):
        remaining = (
            abs(_cents(row["amount_cents"]) - _cents(row["cash_transit"]))
            - _cents(row["actual_interest"])
            - _cents(row["iof_cents"])
            - _cents(row["fee_cents"])
        )
        if remaining > 0:
            result = [(str(bill_id), remaining)]
    return result


def _empty_dre() -> dict[str, int]:
    return dict.fromkeys(_DRE_KEYS, 0)


def _dre_totals(values: dict[str, int]) -> dict[str, int]:
    return {
        **values,
        "net_income_cents": (
            values["revenue_cents"]
            - values["deductions_cents"]
            - values["opex_cents"]
            - values["depreciation_cents"]
            + values["financial_income_cents"]
            - values["financial_expense_cents"]
        ),
    }


def _dre_sql() -> str:
    return (
        _MOVEMENT_CTE
        + ", obligations AS ("
        + _BILL_QUERY
        + "), card AS ("
        + _CARD_QUERY
        + """
    ), tx_acc AS (
        SELECT t.*,
           CASE WHEN t.cash_transit = 0 AND t.transfer_group_id IS NULL
                AND t.invoice_id IS NULL AND (t.loan_id IS NULL OR t.kind = 'FIN_EXPENSE')
                AND t.linked_principal = 0
                AND NOT EXISTS (
                    SELECT 1 FROM bills b WHERE b.id = t.bill_id AND b.context_id = t.context_id
                        AND b.deleted_at IS NULL AND b.status <> 'CANCELADO'
                )
                THEN t.kind
                WHEN t.cash_transit = 0 AND t.transfer_group_id IS NOT NULL
                AND t.transfer_nature IN ('PRO_LABORE', 'REEMBOLSO')
                THEN 'OPEX'
           END AS accrual_kind
        FROM tx t
    ), facts AS (
        SELECT accrual_day AS day, currency, kind,
           CASE WHEN kind='REVENUE' THEN
                    CASE WHEN direction='RECEIVABLE' THEN amount_cents ELSE -amount_cents END
                ELSE CASE WHEN direction='PAYABLE' THEN amount_cents ELSE -amount_cents END END AS cents,
           recognition_date IS NOT NULL AS explicit
        FROM obligations WHERE kind IN ('REVENUE','DEDUCTION','OPEX','FIN_EXPENSE')
        UNION ALL
        SELECT day, 'BRL', 'OPEX', amount_cents, 0 FROM card WHERE kind = 'OPEX'
        UNION ALL
        SELECT accrual_day, currency, accrual_kind,
           CASE WHEN accrual_kind='REVENUE' THEN amount_cents - CASE WHEN amount_cents > 0 THEN actual_interest ELSE 0 END
                ELSE -amount_cents - CASE WHEN amount_cents < 0 THEN actual_interest + iof_cents + fee_cents ELSE 0 END END,
           recognition_date IS NOT NULL
        FROM tx_acc WHERE accrual_kind IN ('REVENUE','DEDUCTION','OPEX')
        UNION ALL
        SELECT occurred_on, currency, 'FIN_INCOME', actual_interest, recognition_date IS NOT NULL
        FROM tx WHERE amount_cents > 0 AND actual_interest > 0 AND cash_transit <> amount_cents
        UNION ALL
        SELECT occurred_on, currency, 'FIN_EXPENSE',
             CASE WHEN accrual_kind = 'FIN_EXPENSE'
                  THEN CASE WHEN amount_cents < 0
                            THEN MAX(0, -amount_cents - ABS(principal_cents))
                            ELSE -amount_cents END
                  ELSE (CASE WHEN amount_cents < 0 AND cash_transit <> amount_cents THEN actual_interest ELSE 0 END)
                       + iof_cents + fee_cents END,
             recognition_date IS NOT NULL
        FROM tx_acc WHERE accrual_kind = 'FIN_EXPENSE' OR actual_interest > 0 OR iof_cents > 0 OR fee_cents > 0
    )
    SELECT SUBSTR(day,1,7) AS month, currency, kind, SUM(cents) AS total,
           COUNT(*) AS count, SUM(explicit) AS explicit
    FROM facts WHERE day BETWEEN :start AND :end AND cents <> 0
    GROUP BY month,currency,kind ORDER BY month,currency,kind
    """
    )


def generate_dre(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    start_month: str,
    end_month: str,
) -> dict[str, Any]:
    _, start, _ = month_bounds(start_month)
    _, last, end = month_bounds(end_month)
    if last < start:
        raise PfoError("VALIDATION_ERROR", "Mês final não pode anteceder o inicial.")
    columns = {
        "REVENUE": "revenue_cents",
        "DEDUCTION": "deductions_cents",
        "OPEX": "opex_cents",
        "FIN_INCOME": "financial_income_cents",
        "FIN_EXPENSE": "financial_expense_cents",
    }
    with transaction(conn):
        ctx = require_active_context(conn, context_id)
        if ctx != "PJ":
            raise PfoError("VALIDATION_ERROR", "A DRE gerencial é exclusiva do contexto PJ.")
        grouped: dict[str, dict[str, dict[str, int]]] = defaultdict(dict)
        count = explicit = 0
        for row in conn.execute(
            _dre_sql(), {"ctx": ctx, "start": start.isoformat(), "end": end.isoformat()}
        ):
            month = grouped[row["month"]].setdefault(row["currency"], _empty_dre())
            month[columns[row["kind"]]] += _cents(row["total"])
            count += _cents(row["count"])
            explicit += _cents(row["explicit"])
        assets = list_fixed_assets(conn, context_id=ctx)
        monthly = []
        totals: dict[str, dict[str, int]] = {"BRL": _empty_dre()}
        month_date = start
        while month_date <= last:
            month_id = month_date.isoformat()[:7]
            currencies = grouped[month_id]
            brl = currencies.setdefault("BRL", _empty_dre())
            brl["depreciation_cents"] = sum(
                compute_asset_depreciation_for_month(a, month_id) for a in assets
            )
            for currency, amounts in currencies.items():
                total = totals.setdefault(currency, _empty_dre())
                for key, value in amounts.items():
                    total[key] += value
            monthly.append(
                {
                    "month": month_id,
                    **_dre_totals(brl),
                    "by_currency": {key: _dre_totals(value) for key, value in currencies.items()},
                }
            )
            if month_date == last:
                break
            month_date = add_months(month_date, 1)
    basis_points = (explicit * 10_000 + count // 2) // count if count else None
    return {
        "context_id": ctx,
        "currency": "BRL",
        "start_month": start_month,
        "end_month": end_month,
        **_dre_totals(totals["BRL"]),
        "monthly": monthly,
        "by_currency": {key: _dre_totals(value) for key, value in totals.items()},
        "accrual_coverage": {
            "total_facts": count,
            "explicit_count": explicit,
            "fallback_count": count - explicit,
            "explicit_percent": (
                f"{basis_points // 100}.{basis_points % 100:02d}"
                if basis_points is not None
                else None
            ),
        },
    }


def generate_cash_view(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    start = parse_iso_date(start_date, field_name="start_date")
    end = parse_iso_date(end_date, field_name="end_date")
    if end < start:
        raise PfoError("VALIDATION_ERROR", "A data final não pode anteceder a inicial.")
    with transaction(conn):
        ctx = require_active_context(conn, context_id)
        values = {"BRL": dict.fromkeys(_CASH_KEYS, 0)}
        for row in conn.execute(
            _MOVEMENT_CTE
            + """
            SELECT currency,
                SUM(CASE WHEN amount_cents > 0 THEN amount_cents ELSE 0 END) AS inflows_cents,
                SUM(CASE WHEN amount_cents < 0 THEN -amount_cents ELSE 0 END) AS outflows_cents,
                SUM(amount_cents) AS net_cash_flow_cents,
                SUM(CASE WHEN cash_transit > 0 THEN cash_transit ELSE 0 END) AS transit_inflows_cents,
                SUM(CASE WHEN cash_transit < 0 THEN -cash_transit ELSE 0 END) AS transit_outflows_cents,
                SUM(cash_transit) AS transit_net_cents,
                SUM(CASE WHEN transfer_group_id IS NOT NULL OR kind = 'TRANSFER'
                    THEN amount_cents ELSE 0 END) AS transfers_net_cents
            FROM tx WHERE occurred_on BETWEEN :start AND :end GROUP BY currency ORDER BY currency
            """,
            {"ctx": ctx, "start": start.isoformat(), "end": end.isoformat()},
        ):
            values[str(row["currency"])] = {key: _cents(row[key]) for key in _CASH_KEYS}
    return {
        "context_id": ctx,
        "currency": "BRL",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        **values["BRL"],
        "by_currency": values,
    }


def _card_targets(conn: sqlite3.Connection, ctx: str) -> dict[tuple[str, str], str]:
    return {
        (str(kind), str(target)): str(card)
        for kind, target, card in conn.execute(
            """
        WITH cards AS (SELECT id FROM credit_cards WHERE context_id = ? AND deleted_at IS NULL)
        SELECT 'INVOICE', i.id, i.card_id FROM card_invoices i JOIN cards c ON c.id=i.card_id
        UNION ALL
        SELECT 'PURCHASE', p.id, p.card_id FROM card_purchases p JOIN cards c ON c.id=p.card_id
        WHERE p.deleted_at IS NULL
        UNION ALL
        SELECT 'INSTALLMENT', x.id, i.card_id FROM card_installments x
        JOIN card_invoices i ON i.id=x.invoice_id JOIN cards c ON c.id=i.card_id
        JOIN card_purchases p ON p.id=x.purchase_id AND p.card_id=c.id
        WHERE p.deleted_at IS NULL AND x.deleted_at IS NULL
        """,
            (ctx,),
        )
    }


def _card_principals(
    row: dict[str, Any],
    splits: list[dict[str, Any]],
    targets: dict[tuple[str, str], str],
    linked_principal: int,
) -> list[tuple[str, int]]:
    if row["currency"] != "BRL":
        return []
    explicit = [
        (targets[key], abs(_cents(s["amount_cents"])))
        for s in splits
        if s["component_type"] == "PRINCIPAL"
        and (key := (s["target_type"], s["target_id"])) in targets
    ]
    if explicit:
        return explicit
    direct = targets.get(("INVOICE", row["invoice_id"]))
    remaining = (
        abs(_cents(row["amount_cents"]) - _cents(row["cash_transit"]))
        - _cents(row["actual_interest"])
        - _cents(row["iof_cents"])
        - _cents(row["fee_cents"])
        - linked_principal
    )
    return [(direct, remaining)] if direct and remaining > 0 else []


def _fx_outstanding(conn: sqlite3.Connection, ctx: str, rows: list[dict[str, Any]]) -> Counter[str]:
    # The holding account for a dated FX pair is denominated in the observed source currency.
    source_currencies = {
        str(group): str(ccy)
        for group, ccy in conn.execute(
            """
        SELECT transfer_group_id, currency FROM transactions WHERE context_id = ? AND deleted_at IS NULL
            AND transfer_group_id IS NOT NULL AND fx_rate_decimal IS NOT NULL AND amount_cents < 0
        """,
            (ctx,),
        )
    }
    pending: Counter[str] = Counter()
    for row in rows:
        if row["fx_rate_decimal"] is None or row["transfer_group_id"] is None:
            continue
        native = source_currencies.get(str(row["transfer_group_id"]))
        if native is None:
            continue
        amount = _cents(row["amount_cents"])
        if amount < 0:
            pending[native] += -amount - _cents(row["iof_cents"]) - _cents(row["fee_cents"])
        elif row["base_amount_cents"] is not None:
            pending[native] -= _cents(row["base_amount_cents"])
    return pending


def generate_balance_sheet(
    conn: sqlite3.Connection, *, context_id: str, as_of_date: str
) -> dict[str, Any]:
    day = parse_iso_date(as_of_date, field_name="as_of_date").isoformat()
    with transaction(conn):
        ctx = require_active_context(conn, context_id)
        values: dict[str, dict[str, int]] = defaultdict(
            lambda: dict.fromkeys(_ASSET_KEYS + _LIABILITY_KEYS, 0)
        )
        banks = _bank_accounts(conn, ctx, day)
        for bank in banks:
            amount = _cents(bank["balance_cents"])
            values[bank["currency"]]["cash_cents"] += max(0, amount)
            values[bank["currency"]]["bank_overdraft_cents"] += max(0, -amount)

        obligations = {b["id"]: b for b in _bills(conn, ctx, day)}
        alloc = _allocations(conn, ctx, day)
        movements = _movements(conn, ctx, day)
        paid: Counter[str] = Counter()
        amortized: Counter[str] = Counter()
        transit: Counter[str] = _fx_outstanding(conn, ctx, movements)
        card_values: Counter[str] = Counter()
        cards = _card_targets(conn, ctx)
        for item in _cards(conn, ctx, day):
            card_values[item["card_id"]] += _cents(item["amount_cents"])
        for t in movements:
            sign = 1 if t["amount_cents"] > 0 else -1
            transit[t["currency"]] -= _cents(t["cash_transit"])
            splits = alloc.get(t["id"], [])
            bill_payments = _linked_principals(t, splits, obligations)
            for bill_id, amount in bill_payments:
                expected = 1 if obligations[bill_id]["direction"] == "RECEIVABLE" else -1
                paid[bill_id] += sign * expected * amount
            loan_payments = _loan_principal(t, splits)
            for loan_id, amount in loan_payments:
                amortized[loan_id] -= sign * amount
            for card_id, amount in _card_principals(
                t, splits, cards, sum(value for _, value in bill_payments + loan_payments)
            ):
                card_values[card_id] += sign * amount
        for b in obligations.values():
            open_cents = max(0, _cents(b["amount_cents"]) - paid[b["id"]])
            key = (
                "accounts_receivable_cents"
                if b["direction"] == "RECEIVABLE"
                else "accounts_payable_cents"
            )
            values[b["currency"]][key] += open_cents
        for value in card_values.values():
            values["BRL"]["card_payables_cents"] += max(0, value)
            values["BRL"]["card_credit_cents"] += max(0, -value)
        for inv in _investments(conn, ctx, day):
            values[inv["currency"]]["investments_cents"] += _cents(inv["balance_cents"])
        fixed = list_fixed_assets(conn, context_id=ctx)
        for asset in fixed:
            values["BRL"]["fixed_assets_net_cents"] += compute_asset_book_value_as_of(asset, day)[
                "net_book_value_cents"
            ]
        early_loans = {asset["loan_id"] for asset in fixed if asset["acquisition_date"] <= day}
        for loan in _loans(conn, ctx):
            if loan["id"] in early_loans or loan["start_date"] <= day:
                values["BRL"]["loan_principal_outstanding_cents"] += max(
                    0, _cents(loan["principal_cents"]) - amortized[loan["id"]]
                )
        for currency, balance in transit.items():
            values[currency]["transit_assets_cents"] += max(0, balance)
            values[currency]["transit_liabilities_cents"] += max(0, -balance)
        values["BRL"]  # Retain legacy BRL summary even with foreign accounts only.
        for entry in values.values():
            assets = sum(entry[key] for key in _ASSET_KEYS)
            liabilities = sum(entry[key] for key in _LIABILITY_KEYS)
            entry.update(
                total_assets_cents=assets,
                total_liabilities_cents=liabilities,
                equity_cents=assets - liabilities,
            )
        return {
            "context_id": ctx,
            "as_of_date": day,
            "currency": "BRL",
            **values["BRL"],
            "by_currency": dict(values),
            "bank_accounts": banks,
            "excluded_from_balance_sheet": ["credit_card_limits", "savings_goals"],
        }
