"""Currency-native savings goals and free cash balances (FR-039, BR-032)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any, TypedDict

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso, parse_iso_date, today_in_tz
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import parse_decimal_rate, validate_cents
from pfo.finance.accounts import normalize_currency
from pfo.storage.db import bump_db_revision, transaction

_MAX_SAFE_CENTS = 2**53 - 1


class NativeBalance(TypedDict):
    currency: str
    eligible_balance_cents: int
    reserved_cents: int
    blocked_cents: int
    free_balance_cents: int
    is_negative_free_balance: bool
    scenario_equivalent_brl_cents: int | None
    scenario_rate_decimal: str | None


class AccountBalance(NativeBalance):
    account_id: str
    context_id: str


class FreeBalances(TypedDict):
    free_balances_by_account: list[AccountBalance]
    free_balances_by_currency: dict[str, NativeBalance]


def _cents(value: object, field: str, *, allow_zero: bool = True) -> int:
    cents = validate_cents(value, field_name=field, allow_zero=allow_zero)
    if cents > _MAX_SAFE_CENTS:
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' acima do limite seguro em centavos.")
    return cents


def _validate_id(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' obrigatório.")
    return value


def _get_goal(conn: sqlite3.Connection, goal_id: str) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT g.*
        FROM savings_goals g JOIN accounts a
            ON a.id = g.account_id AND a.context_id = g.context_id AND a.currency = g.currency
        WHERE g.id = ? AND g.deleted_at IS NULL AND a.deleted_at IS NULL
        """,
        (_validate_id(goal_id, "goal_id"),),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Cofrinho ativo não encontrado.")
    require_active_context(conn, str(row["context_id"]))
    return dict(row)


def _audit_state(goal: dict[str, Any] | None) -> dict[str, Any] | None:
    if goal is None:
        return None
    return {key: value for key, value in goal.items() if key != "name"}


def _audit_goal(
    conn: sqlite3.Connection,
    *,
    action: str,
    before: dict[str, Any] | None,
    after: dict[str, Any],
) -> None:
    record_audit(
        conn,
        entity_type="savings_goals",
        entity_id=str(after["id"]),
        action=action,
        before=_audit_state(before),
        after=_audit_state(after),
    )
    bump_db_revision(conn)


def create_goal(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    account_id: str,
    name: str,
    target_cents: int,
    allocated_cents: int = 0,
    target_date: str | None = None,
    currency: str | None = None,
) -> dict[str, Any]:
    clean_name = name.strip() if isinstance(name, str) else ""
    if not clean_name or not clean_name.isprintable() or len(clean_name) > 200:
        raise PfoError("VALIDATION_ERROR", "Informe um nome de cofrinho de até 200 caracteres.")
    target = _cents(target_cents, "target_cents")
    allocated = _cents(allocated_cents, "allocated_cents")
    due = (
        parse_iso_date(target_date, field_name="target_date").isoformat()
        if target_date is not None
        else None
    )
    requested = normalize_currency(currency) if currency is not None else None
    account = _validate_id(account_id, "account_id")
    goal_id, now = new_id("goal"), now_utc_iso()

    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        row = conn.execute(
            "SELECT currency FROM accounts WHERE id = ? AND context_id = ? AND deleted_at IS NULL",
            (account, ctx),
        ).fetchone()
        if row is None:
            raise PfoError("NOT_FOUND", "Conta ativa não encontrada neste contexto.")
        native = str(row["currency"])
        if requested is not None and requested != native:
            raise PfoError("VALIDATION_ERROR", "O cofrinho deve usar a moeda nativa da conta.")
        conn.execute(
            """
            INSERT INTO savings_goals (
                id, context_id, account_id, currency, name, target_cents, allocated_cents,
                target_date, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (goal_id, ctx, account, native, clean_name, target, allocated, due, now, now),
        )
        result = _get_goal(conn, goal_id)
        _audit_goal(conn, action="CREATE", before=None, after=result)
    return result


def _change_allocation(
    conn: sqlite3.Connection, *, goal_id: str, amount_cents: int, withdraw: bool
) -> dict[str, Any]:
    amount = _cents(amount_cents, "amount_cents", allow_zero=False)
    with transaction(conn, immediate=True):
        before = _get_goal(conn, goal_id)
        prior = int(before["allocated_cents"])
        if withdraw and amount > prior:
            raise PfoError("VALIDATION_ERROR", "Retirada maior que a reserva do cofrinho.")
        allocated = _cents(prior - amount if withdraw else prior + amount, "allocated_cents")
        now = now_utc_iso()
        conn.execute(
            "UPDATE savings_goals SET allocated_cents = ?, updated_at = ? WHERE id = ?",
            (allocated, now, goal_id),
        )
        after = {**before, "allocated_cents": allocated, "updated_at": now}
        _audit_goal(conn, action="WITHDRAW" if withdraw else "ALLOCATE", before=before, after=after)
    return after


def allocate_goal(conn: sqlite3.Connection, *, goal_id: str, amount_cents: int) -> dict[str, Any]:
    return _change_allocation(conn, goal_id=goal_id, amount_cents=amount_cents, withdraw=False)


def withdraw_goal(conn: sqlite3.Connection, *, goal_id: str, amount_cents: int) -> dict[str, Any]:
    return _change_allocation(conn, goal_id=goal_id, amount_cents=amount_cents, withdraw=True)


def list_goals(
    conn: sqlite3.Connection,
    *,
    context_id: str | None = None,
    account_id: str | None = None,
    currency: str | None = None,
) -> list[dict[str, Any]]:
    ctx = require_active_context(conn, context_id) if context_id is not None else None
    account = _validate_id(account_id, "account_id") if account_id is not None else None
    native = normalize_currency(currency) if currency is not None else None
    return [
        dict(row)
        for row in conn.execute(
            """
            SELECT g.* FROM savings_goals g
            JOIN accounts a
                ON a.id = g.account_id AND a.context_id = g.context_id AND a.currency = g.currency
            JOIN contexts c ON c.id = g.context_id AND c.is_active = 1
            WHERE g.deleted_at IS NULL AND a.deleted_at IS NULL
                AND (? IS NULL OR g.context_id = ?)
                AND (? IS NULL OR g.account_id = ?)
                AND (? IS NULL OR g.currency = ?)
            ORDER BY g.context_id, g.currency, g.account_id, g.name, g.id
            """,
            (ctx, ctx, account, account, native, native),
        )
    ]


def delete_goal(conn: sqlite3.Connection, *, goal_id: str) -> dict[str, Any]:
    with transaction(conn, immediate=True):
        before = _get_goal(conn, goal_id)
        now = now_utc_iso()
        conn.execute(
            "UPDATE savings_goals SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, goal_id),
        )
        after = {**before, "deleted_at": now, "updated_at": now}
        _audit_goal(conn, action="SOFT_DELETE", before=before, after=after)
    return {"id": goal_id, "deleted": True, "deleted_at": now}


def _rate(value: object) -> Decimal:
    if not isinstance(value, (str, int, Decimal)) or type(value) is bool or len(str(value)) > 64:
        raise PfoError("VALIDATION_ERROR", "Informe uma taxa cambial decimal exata.")
    rate = parse_decimal_rate(value)
    if rate <= 0 or not -18 <= rate.adjusted() <= 12 or len(rate.as_tuple().digits) > 30:
        raise PfoError("VALIDATION_ERROR", "Taxa cambial fora da faixa suportada.")
    return rate


def _scenario_rates(
    conn: sqlite3.Connection,
    *,
    reference_date: date,
    currencies: set[str],
    overrides: Mapping[str, str | int | Decimal] | None,
) -> dict[str, Decimal]:
    rates = {"BRL": Decimal(1)}
    for key, value in (overrides or {}).items():
        if not isinstance(key, str):
            raise PfoError("VALIDATION_ERROR", "Informe a moeda estrangeira como texto.")
        native = normalize_currency(key.strip().upper().removesuffix("/BRL"))
        if native in rates:
            raise PfoError("VALIDATION_ERROR", "Informe uma única taxa por moeda estrangeira.")
        rates[native] = _rate(value)

    if currencies - rates.keys():
        for row in conn.execute(
            """
            SELECT pair, rate_decimal
            FROM fx_rates
            WHERE rate_type IN ('SCENARIO', 'VALUATION')
                AND pair IN ('USD/BRL', 'EUR/BRL', 'GBP/BRL')
                AND ref_date <= ?
            ORDER BY CASE rate_type WHEN 'SCENARIO' THEN 0 ELSE 1 END, ref_date DESC, id
            """,
            (reference_date.isoformat(),),
        ):
            native = str(row["pair"])[:3]
            if native in currencies and native not in rates:
                rates[native] = _rate(row["rate_decimal"])
    return rates


def _balance(
    currency: str, eligible: int, reserved: int, blocked: int, rate: Decimal | None
) -> NativeBalance:
    free = eligible - reserved - blocked
    equivalent = None
    if rate is not None:
        with localcontext() as dc:
            dc.prec = 80
            equivalent = int((Decimal(free) * rate).to_integral_value(rounding=ROUND_HALF_EVEN))
    return {
        "currency": currency,
        "eligible_balance_cents": eligible,
        "reserved_cents": reserved,
        "blocked_cents": blocked,
        "free_balance_cents": free,
        "is_negative_free_balance": free < 0,
        "scenario_equivalent_brl_cents": equivalent,
        "scenario_rate_decimal": format(rate, "f") if rate is not None else None,
    }


def summarize_free_balances(accounts: Iterable[AccountBalance]) -> dict[str, NativeBalance]:
    """Group native amounts only by identical currency; convert once on each total."""
    groups: dict[str, list[AccountBalance]] = {}
    for account in accounts:
        groups.setdefault(account["currency"], []).append(account)
    return {
        native: _balance(
            native,
            sum(a["eligible_balance_cents"] for a in group),
            sum(a["reserved_cents"] for a in group),
            sum(a["blocked_cents"] for a in group),
            Decimal(rate) if (rate := group[0]["scenario_rate_decimal"]) is not None else None,
        )
        for native, group in sorted(groups.items())
    }


def compute_free_balances(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    scenario_fx_rates: Mapping[str, str | int | Decimal] | None = None,
    reference_date: date | None = None,
) -> FreeBalances:
    """Report current physical cash and its signed, native availability without moving money."""
    ctx = require_active_context(conn, context_id)
    rows = conn.execute(
        """
        WITH active_accounts AS (
            SELECT id, currency, initial_balance_cents, blocked_cents
            FROM accounts WHERE context_id = ? AND deleted_at IS NULL
        ), reserves AS (
            SELECT g.account_id, SUM(g.allocated_cents) AS reserved
            FROM savings_goals g
            JOIN active_accounts a ON a.id = g.account_id AND a.currency = g.currency
            WHERE g.context_id = ? AND g.deleted_at IS NULL
            GROUP BY g.account_id
        )
        SELECT a.id, a.currency, a.initial_balance_cents, a.blocked_cents,
            COALESCE(r.reserved, 0) AS reserved,
            COALESCE((
                SELECT SUM(t.amount_cents)
                FROM transactions t
                WHERE t.account_id = a.id AND t.context_id = ? AND t.currency = a.currency
                    AND t.deleted_at IS NULL
            ), 0) AS movements
        FROM active_accounts a LEFT JOIN reserves r ON r.account_id = a.id
        ORDER BY a.currency, a.id
        """,
        (ctx, ctx, ctx),
    ).fetchall()
    rates = _scenario_rates(
        conn,
        reference_date=reference_date or today_in_tz(get_timezone(conn)),
        currencies={str(row["currency"]) for row in rows},
        overrides=scenario_fx_rates,
    )
    by_account: list[AccountBalance] = []
    for row in rows:
        native = str(row["currency"])
        balance = _balance(
            native,
            int(row["initial_balance_cents"]) + int(row["movements"]),
            int(row["reserved"]),
            int(row["blocked_cents"]),
            rates.get(native),
        )
        by_account.append({**balance, "account_id": str(row["id"]), "context_id": ctx})
    return {
        "free_balances_by_account": by_account,
        "free_balances_by_currency": summarize_free_balances(by_account),
    }
