"""Physically isolated, read-only What-If scenarios (FR-038, BR-031)."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from pathlib import Path
from time import monotonic_ns
from typing import Any, NotRequired

from typing_extensions import TypedDict

from pfo.core.clock import parse_iso_date, today_in_tz
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import parse_decimal_rate, validate_cents
from pfo.finance.accounts import VALID_CURRENCIES
from pfo.finance.dti import calculate_dti, month_bounds
from pfo.finance.forecast import VALID_FORECAST_DAYS, compute_forecast
from pfo.storage.db import get_db_revision, maintenance_lock

_MAX_SAFE_CENTS = 2**53 - 1
_MAX_SCENARIO_ITEMS = 100
_MAX_DURATION_MS = 30_000
_BRL_VIEWS = ("accounts", "bills", "investments")


class ScenarioBill(TypedDict):
    description: str
    category: NotRequired[str]
    amount_cents: int
    due_date: str


class BillReschedule(TypedDict):
    bill_id: str
    scheduled_payment_date: str


@dataclass(frozen=True)
class _Budget:
    start_ns: int
    max_duration_ms: int

    def expired(self) -> bool:
        return monotonic_ns() - self.start_ns >= self.max_duration_ms * 1_000_000

    def remaining_ms(self) -> int:
        return max(0, self.max_duration_ms - (monotonic_ns() - self.start_ns) // 1_000_000)

    def check(self) -> None:
        if self.expired():
            raise PfoError(
                "VALIDATION_ERROR",
                "A simulação excedeu o tempo máximo.",
                details={"max_duration_ms": self.max_duration_ms},
            )

    def backup_progress(self, _status: int, _remaining: int, _total: int) -> None:
        self.check()

    def interrupt_sql(self) -> int:
        return int(self.expired())


def _copy_snapshot(path: Path, memory: sqlite3.Connection, budget: _Budget) -> None:
    if not path.is_file():
        raise PfoError("NOT_FOUND", "Banco de origem não encontrado para simulação.")
    budget.check()
    try:
        with (
            maintenance_lock(path, exclusive=False),
            closing(
                sqlite3.connect(
                    path.as_uri() + "?mode=ro",
                    uri=True,
                    timeout=30,
                    isolation_level=None,
                )
            ) as source,
        ):
            source.set_progress_handler(budget.interrupt_sql, 1000)
            source.execute(f"PRAGMA busy_timeout = {budget.remaining_ms()}")
            source.execute("PRAGMA query_only = ON")
            source.execute("BEGIN")
            # Pin one WAL read snapshot before the incremental backup starts.
            source.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchall()
            source.backup(memory, pages=256, progress=budget.backup_progress, sleep=0)
    except (OSError, sqlite3.Error) as exc:
        budget.check()
        if not path.is_file():
            raise PfoError("NOT_FOUND", "Banco de origem não encontrado para simulação.") from exc
        raise PfoError(
            "INTEGRITY_ERROR", "Não foi possível clonar o banco somente leitura."
        ) from exc
    budget.check()


def _isolated_sql(
    action: int,
    _name: str | None,
    function: str | None,
    _db: str | None,
    _source: str | None,
) -> int:
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (function or "").lower() in {
        "load_extension",
        "readfile",
        "writefile",
    }:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _text(value: object, field: str, *, max_length: int = 200) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' inválido.")
    return value.strip()


def _rate(raw: object) -> Decimal:
    if not isinstance(raw, (str, int, Decimal)) or type(raw) is bool or len(str(raw)) > 64:
        raise PfoError("VALIDATION_ERROR", "Informe uma taxa cambial decimal exata.")
    parsed = parse_decimal_rate(raw, field_name="fx_overrides")
    if parsed <= 0 or not -18 <= parsed.adjusted() <= 12 or len(parsed.as_tuple().digits) > 30:
        raise PfoError("VALIDATION_ERROR", "Taxa cambial de cenário fora da faixa suportada.")
    return parsed


def _scenario_rates(overrides: Mapping[str, str | int | Decimal]) -> dict[str, Decimal]:
    rates: dict[str, Decimal] = {}
    for raw_name, rate in overrides.items():
        currency = _text(raw_name, "moeda", max_length=7).upper().removesuffix("/BRL")
        if currency not in VALID_CURRENCIES - {"BRL"} or currency in rates:
            raise PfoError("VALIDATION_ERROR", "Informe uma única taxa por moeda para BRL.")
        rates[currency] = _rate(rate)
    return rates


def _record_scenario_rates(
    conn: sqlite3.Connection,
    day: str,
    overrides: dict[str, Decimal],
    budget: _Budget,
) -> None:
    for currency, rate in overrides.items():
        budget.check()
        pair = f"{currency}/BRL"
        conn.execute(
            """
            INSERT INTO fx_rates (id, pair, rate_type, ref_date, rate_decimal, source, quality, created_at)
            VALUES (?, ?, 'SCENARIO', ?, ?, 'WHAT_IF', 'ESTIMATIVA', ?)
            ON CONFLICT(pair, rate_type, ref_date) DO UPDATE SET
                rate_decimal = excluded.rate_decimal, source = excluded.source,
                quality = excluded.quality, created_at = excluded.created_at
            """,
            (f"what-if:fx:{pair}:{day}", pair, day, format(rate, "f"), f"{day}T00:00:00Z"),
        )


def _baseline_rates(conn: sqlite3.Connection, day: str) -> dict[str, Decimal]:
    rates: dict[str, Decimal] = {"BRL": Decimal(1)}
    for row in conn.execute(
        """
        SELECT pair, rate_decimal FROM fx_rates
        WHERE pair IN ('USD/BRL', 'EUR/BRL', 'GBP/BRL')
          AND rate_type IN ('VALUATION', 'HISTORICAL') AND ref_date <= ?
        ORDER BY pair, CASE rate_type WHEN 'VALUATION' THEN 0 ELSE 1 END, ref_date DESC, id
        """,
        (day,),
    ):
        currency = str(row["pair"])[:3]
        if currency not in rates:
            rates[currency] = _rate(row["rate_decimal"])
    return rates


def _convert(cents: int, rate: Decimal | None) -> int | None:
    if rate is None:
        return None
    with localcontext() as decimal_ctx:
        decimal_ctx.prec = 80
        exact = Decimal(cents) * rate
        return int(exact.to_integral_value(rounding=ROUND_HALF_EVEN))


def _native_accounts(
    conn: sqlite3.Connection, context_id: str, budget: _Budget
) -> list[dict[str, Any]]:
    accounts: list[dict[str, Any]] = []
    for row in conn.execute(
        """
        WITH movements AS (
            SELECT t.account_id, SUM(t.amount_cents) AS balance
            FROM transactions t JOIN accounts a ON a.id = t.account_id
            WHERE a.context_id = ? AND a.deleted_at IS NULL AND t.context_id = a.context_id
              AND t.currency = a.currency AND t.deleted_at IS NULL
            GROUP BY t.account_id
        ), reserves AS (
            SELECT g.account_id, SUM(g.allocated_cents) AS total
            FROM savings_goals g JOIN accounts a ON a.id = g.account_id
            WHERE a.context_id = ? AND a.deleted_at IS NULL AND g.context_id = a.context_id
              AND g.currency = a.currency AND g.deleted_at IS NULL
            GROUP BY g.account_id
        )
        SELECT a.id, a.currency, a.initial_balance_cents + COALESCE(m.balance, 0) AS balance,
               a.blocked_cents AS blocked, COALESCE(r.total, 0) AS reserved
        FROM accounts a LEFT JOIN movements m ON m.account_id = a.id
        LEFT JOIN reserves r ON r.account_id = a.id
        WHERE a.context_id = ? AND a.deleted_at IS NULL
        ORDER BY a.currency, a.id
        """,
        (context_id, context_id, context_id),
    ):
        budget.check()
        if any(type(row[field]) is not int for field in ("balance", "reserved", "blocked")):
            raise PfoError(
                "INTEGRITY_ERROR", "Saldo ou reserva no snapshot não está em centavos inteiros."
            )
        balance, reserved, blocked = int(row["balance"]), int(row["reserved"]), int(row["blocked"])
        accounts.append(
            {
                "account_id": row["id"],
                "currency": row["currency"],
                "balance_cents": balance,
                "reserved_cents": reserved,
                "blocked_cents": blocked,
                "free_balance_cents": balance - reserved - blocked,
            }
        )
    return accounts


def _valued(
    accounts: list[dict[str, Any]],
    rates: dict[str, Decimal],
    budget: _Budget,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    fields = ("balance", "reserved", "blocked", "free_balance")
    by_currency: dict[str, dict[str, Any]] = {}
    per_account: list[dict[str, Any]] = []
    for account in accounts:
        budget.check()
        currency = str(account["currency"])
        rate = rates.get(currency)
        total = by_currency.setdefault(
            currency, {"currency": currency, **{f"{key}_cents": 0 for key in fields}}
        )
        individual = dict(account)
        for key in fields:
            native = int(account[f"{key}_cents"])
            total[f"{key}_cents"] += native
            individual[f"{key}_brl_cents"] = _convert(native, rate)
        per_account.append(individual)
    for currency, totals in by_currency.items():
        rate = rates.get(currency)
        totals["rate_decimal"] = format(rate, "f") if rate is not None else None
        for key in fields:
            totals[f"{key}_brl_cents"] = _convert(int(totals[f"{key}_cents"]), rate)
    return per_account, by_currency


def _forecast_summary(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    days: int,
    day: date,
    budget: _Budget,
) -> dict[str, Any]:
    # The existing forecast aggregates nominal amounts without a currency dimension.
    # Give it a BRL-only view of the clone; report foreign positions separately.
    for table in _BRL_VIEWS:
        conn.execute(
            f"CREATE TEMP VIEW {table} AS SELECT * FROM main.{table} WHERE currency = 'BRL'"
        )
    conn.execute(
        """
        CREATE TEMP VIEW transactions AS
        SELECT t.* FROM main.transactions t JOIN main.accounts a
          ON a.id = t.account_id AND a.context_id = t.context_id
        WHERE t.currency = 'BRL' AND a.currency = 'BRL'
        """
    )
    report = compute_forecast(conn, context_id=context_id, days=days, reference_date=day)
    conn.execute("DROP VIEW temp.transactions")
    for table in _BRL_VIEWS:
        conn.execute(f"DROP VIEW temp.{table}")
    budget.check()
    return {
        "currency": "BRL",
        **{
            name: report[name]
            for name in (
                "start_balance_cents",
                "end_balance_cents",
                "total_inflows_cents",
                "total_outflows_cents",
                "total_bills_out_cents",
                "total_invoices_out_cents",
                "total_loans_out_cents",
                "end_date",
            )
        },
        "lowest_balance_cents": min(
            (int(item["end_balance_cents"]) for item in report["daily_series"]),
            default=int(report["start_balance_cents"]),
        ),
        "deficit_days_count": len(report["deficit_days"]),
    }


def _bill_edits(
    cancel: list[str],
    reschedule: list[BillReschedule],
) -> tuple[set[str], dict[str, str]]:
    cancellations = {_text(value, "bill_id") for value in cancel}
    dates: dict[str, str] = {}
    if len(cancellations) != len(cancel):
        raise PfoError("VALIDATION_ERROR", "Cancelamento repetido no cenário.")
    for item in reschedule:
        if not isinstance(item, dict) or item.keys() != {"bill_id", "scheduled_payment_date"}:
            raise PfoError("VALIDATION_ERROR", "Reprogramação de título inválida.")
        key = _text(item["bill_id"], "bill_id")
        if key in dates or key in cancellations:
            raise PfoError("VALIDATION_ERROR", "Alterações conflitantes para o mesmo título.")
        dates[key] = parse_iso_date(
            item["scheduled_payment_date"], field_name="scheduled_payment_date"
        ).isoformat()
    return cancellations, dates


def _bill_rows(items: list[ScenarioBill], direction: str) -> list[tuple[str, str, int, str]]:
    rows = []
    for item in items:
        if (
            not isinstance(item, dict)
            or not {"description", "amount_cents", "due_date"} <= item.keys()
            or item.keys() - {"description", "category", "amount_cents", "due_date"}
        ):
            raise PfoError("VALIDATION_ERROR", f"Movimento hipotético inválido para {direction}.")
        amount = validate_cents(item["amount_cents"], allow_zero=False)
        if amount > _MAX_SAFE_CENTS:
            raise PfoError("VALIDATION_ERROR", "Valor hipotético acima do limite seguro.")
        rows.append(
            (
                _text(item["description"], "description"),
                _text(item.get("category", "OUTROS"), "category", max_length=120).upper(),
                amount,
                parse_iso_date(item["due_date"], field_name="due_date").isoformat(),
            )
        )
    return rows


def _apply_bills(
    conn: sqlite3.Connection,
    *,
    ctx: str,
    as_of: str,
    cancellations: set[str],
    dates: dict[str, str],
    expenses: list[tuple[str, str, int, str]],
    incomes: list[tuple[str, str, int, str]],
    budget: _Budget,
) -> None:
    stamp = f"{as_of}T00:00:00Z"
    for key in sorted(cancellations | dates.keys()):
        budget.check()
        if key in cancellations:
            result = conn.execute(
                """
                UPDATE bills SET status = 'CANCELADO', updated_at = ?
                WHERE id = ? AND context_id = ? AND deleted_at IS NULL AND status NOT IN ('PAGO','CANCELADO')
                """,
                (stamp, key, ctx),
            )
        else:
            result = conn.execute(
                """
                UPDATE bills SET scheduled_payment_date = ?, updated_at = ?
                WHERE id = ? AND context_id = ? AND deleted_at IS NULL AND status NOT IN ('PAGO','CANCELADO')
                """,
                (dates[key], stamp, key, ctx),
            )
        if result.rowcount != 1:
            raise PfoError("NOT_FOUND", "Título aberto não encontrado no contexto da simulação.")

    for direction, rows in (("PAYABLE", expenses), ("RECEIVABLE", incomes)):
        for index, (description, category, amount, due) in enumerate(rows):
            budget.check()
            conn.execute(
                """
                INSERT INTO bills (id, context_id, direction, description, category,
                    amount_cents, due_date, status, currency, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDENTE', 'BRL', ?, ?)
                """,
                (
                    f"what-if:{ctx}:{direction}:{index}",
                    ctx,
                    direction,
                    description,
                    category,
                    amount,
                    due,
                    stamp,
                    stamp,
                ),
            )


def run_what_if(
    *,
    db_path: Path,
    context_id: str,
    reference_date: date | str | None = None,
    reference_month: str | None = None,
    days: int = 30,
    extra_monthly_debt_cents: int = 0,
    fx_overrides: Mapping[str, str | int | Decimal] | None = None,
    extra_expenses: list[ScenarioBill] | None = None,
    extra_incomes: list[ScenarioBill] | None = None,
    cancel_bill_ids: list[str] | None = None,
    reschedule_bills: list[BillReschedule] | None = None,
    max_duration_ms: int = 5000,
) -> dict[str, Any]:
    """Clone the source in read-only mode and compare two views of that single revision."""
    if type(max_duration_ms) is not int or not 1 <= max_duration_ms <= _MAX_DURATION_MS:
        raise PfoError("VALIDATION_ERROR", "max_duration_ms deve ser inteiro de 1 a 30000.")
    budget = _Budget(monotonic_ns(), max_duration_ms)
    if type(days) is not int or days not in VALID_FORECAST_DAYS:
        raise PfoError("VALIDATION_ERROR", "Horizonte deve ser 30, 60 ou 90 dias.")
    debt = validate_cents(extra_monthly_debt_cents, field_name="extra_monthly_debt_cents")
    if debt > _MAX_SAFE_CENTS:
        raise PfoError("VALIDATION_ERROR", "Dívida hipotética acima do limite seguro.")
    scenario_count = (
        len(extra_expenses or ())
        + len(extra_incomes or ())
        + len(cancel_bill_ids or ())
        + len(reschedule_bills or ())
        + len(fx_overrides or {})
        + int(debt > 0)
    )
    if scenario_count > _MAX_SCENARIO_ITEMS:
        raise PfoError("VALIDATION_ERROR", "O cenário aceita até 100 itens.")
    expenses = _bill_rows(extra_expenses or [], "PAYABLE")
    incomes = _bill_rows(extra_incomes or [], "RECEIVABLE")
    cancellations, dates = _bill_edits(cancel_bill_ids or [], reschedule_bills or [])
    overrides = _scenario_rates(fx_overrides or {})
    source = db_path.expanduser().resolve()

    with closing(sqlite3.connect(":memory:", isolation_level=None)) as memory:
        memory.row_factory = sqlite3.Row
        _copy_snapshot(source, memory, budget)
        # No further code can address the origin through SQLite.
        memory.execute("PRAGMA foreign_keys = ON")
        memory.execute("PRAGMA trusted_schema = OFF")
        memory.execute("PRAGMA temp_store = MEMORY")
        memory.set_authorizer(_isolated_sql)
        memory.set_progress_handler(budget.interrupt_sql, 1000)
        try:
            revision = get_db_revision(memory)
            ctx = require_active_context(memory, context_id)
            if reference_date is None:
                day = today_in_tz(get_timezone(memory))
            elif isinstance(reference_date, datetime):
                day = reference_date.date()
            elif isinstance(reference_date, date):
                day = reference_date
            else:
                day = parse_iso_date(reference_date, field_name="reference_date")
            if day > date.max - timedelta(days=days) or day.year < 1900:
                raise PfoError("VALIDATION_ERROR", "Data de referência fora da faixa da projeção.")
            as_of = day.isoformat()
            month, _, _ = month_bounds(as_of[:7] if reference_month is None else reference_month)
            rates = _baseline_rates(memory, as_of)
            positions = _native_accounts(memory, ctx, budget)
            base_accounts, base_balances = _valued(positions, rates, budget)
            base_forecast = _forecast_summary(
                memory, context_id=ctx, days=days, day=day, budget=budget
            )
            base_dti = calculate_dti(memory, context_id=ctx, reference_month=month)
            budget.check()

            _record_scenario_rates(memory, as_of, overrides, budget)
            _apply_bills(
                memory,
                ctx=ctx,
                as_of=as_of,
                cancellations=cancellations,
                dates=dates,
                expenses=expenses,
                incomes=incomes,
                budget=budget,
            )
            simulated_accounts, simulated_balances = _valued(
                positions, {**rates, **overrides}, budget
            )
            forecast = _forecast_summary(memory, context_id=ctx, days=days, day=day, budget=budget)
            dti = calculate_dti(
                memory,
                context_id=ctx,
                reference_month=month,
                extra_monthly_debt_cents=debt,
                fx_override=overrides,
            )
            budget.check()
        except sqlite3.Error as exc:
            budget.check()
            raise PfoError(
                "INTEGRITY_ERROR", "Não foi possível calcular o cenário no snapshot."
            ) from exc

    budget.check()
    return {
        "snapshot_revision": revision,
        "read_only_isolated": True,
        "context_id": ctx,
        "reference_date": as_of,
        "reference_month": month,
        "days": days,
        "baseline": {
            "forecast": base_forecast,
            "dti": base_dti,
            "balances": base_balances,
            "accounts": base_accounts,
        },
        "simulated": {
            "forecast": forecast,
            "dti": dti,
            "balances": simulated_balances,
            "accounts": simulated_accounts,
        },
        "deltas": {
            "end_balance_cents": forecast["end_balance_cents"] - base_forecast["end_balance_cents"],
            "lowest_balance_cents": forecast["lowest_balance_cents"]
            - base_forecast["lowest_balance_cents"],
            "contractual_debt_cents": dti["contractual_debt_cents"]
            - base_dti["contractual_debt_cents"],
        },
        "fx_scenario_conversions": {
            currency: {
                "pair": f"{currency}/BRL",
                **simulated_balances.get(currency, {}),
                "rate_decimal": format(rate, "f"),
            }
            for currency, rate in sorted(overrides.items())
        },
        "elapsed_ms": (monotonic_ns() - budget.start_ns) // 1_000_000,
    }
