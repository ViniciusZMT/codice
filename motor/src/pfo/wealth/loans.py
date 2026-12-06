"""Deterministic SAC/PRICE loan engine and non-destructive amortization simulator (FR-016..018, BR-012..014, TC-007, NFR-008)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import add_months, now_utc_iso, parse_iso_date
from pfo.core.confirmation import require_confirmation
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import format_brl, parse_decimal_rate, round_half_up_cents, validate_cents
from pfo.storage.db import transaction

VALID_SYSTEMS: frozenset[str] = frozenset({"SAC", "PRICE"})
VALID_INDEXERS: frozenset[str] = frozenset({"PREFIXADO", "TR", "IPCA", "CDI"})


@dataclass(frozen=True)
class ScheduleRow:
    seq: int
    due_date: str
    amortization_cents: int
    interest_cents: int
    fees_cents: int
    total_cents: int
    remaining_balance_cents: int


def _price_payment_decimal(
    principal_cents: int, rate_monthly: Decimal, term_months: int
) -> Decimal:
    """Exact Decimal PMT formula without float: P * r * (1+r)^n / ((1+r)^n - 1)."""
    p = Decimal(principal_cents)
    if rate_monthly == Decimal("0"):
        return p / Decimal(term_months)
    factor = (Decimal("1") + rate_monthly) ** term_months
    return p * (rate_monthly * factor) / (factor - Decimal("1"))


def estimate_monthly_rate_from_payment(
    *,
    principal_cents: int,
    term_months: int,
    system: str,
    target_first_payment_cents: int,
    fixed_fees_cents: int = 0,
) -> Decimal:
    """Estimate monthly rate via exact Decimal bisection when rate is omitted (BR-013 -> TAXA_ESTIMADA)."""
    net_target = target_first_payment_cents - fixed_fees_cents
    if net_target <= 0:
        raise PfoError(
            "VALIDATION_ERROR",
            "Parcela informada deve ser maior que os encargos fixos para estimar taxa.",
        )
    sys_upper = system.strip().upper()
    if sys_upper == "SAC":
        base_amort = Decimal(principal_cents) / Decimal(term_months)
        interest_est = Decimal(net_target) - base_amort
        if interest_est < Decimal("0"):
            raise PfoError(
                "VALIDATION_ERROR",
                "Parcela informada é inferior à amortização mínima do SAC.",
            )
        return (interest_est / Decimal(principal_cents)).quantize(Decimal("0.00000001"))

    # PRICE bisection on [0, 0.50]
    min_pmt = Decimal(principal_cents) / Decimal(term_months)
    if Decimal(net_target) < min_pmt:
        raise PfoError(
            "VALIDATION_ERROR",
            "Parcela informada é inferior à parcela mínima sem juros.",
        )
    low = Decimal("0")
    high = Decimal("0.50")
    target = Decimal(net_target)
    for _ in range(90):
        mid = (low + high) / Decimal("2")
        pmt = _price_payment_decimal(principal_cents, mid, term_months)
        if pmt < target:
            low = mid
        else:
            high = mid
    return ((low + high) / Decimal("2")).quantize(Decimal("0.00000001"))


def generate_schedule(
    *,
    principal_cents: int,
    rate_monthly: Decimal,
    term_months: int,
    system: str,
    fixed_fees_cents: int,
    first_due_date: date,
    due_day: int,
    fixed_sac_amort_cents: int | None = None,
    fixed_price_pmt_cents: int | None = None,
) -> list[ScheduleRow]:
    """Generate exact integer-cent SAC or PRICE schedule with 0-cent sum divergence (NFR-008)."""
    if principal_cents <= 0 or term_months < 1:
        return []
    sys_upper = system.strip().upper()
    if sys_upper not in VALID_SYSTEMS:
        raise PfoError("VALIDATION_ERROR", f"Sistema inválido: '{system}'. Use 'SAC' ou 'PRICE'.")

    rows: list[ScheduleRow] = []
    balance = principal_cents

    if sys_upper == "SAC":
        amort_base = (
            fixed_sac_amort_cents
            if fixed_sac_amort_cents is not None
            else round_half_up_cents(Decimal(principal_cents) / Decimal(term_months))
        )
        if amort_base <= 0:
            amort_base = 1
        seq = 1
        while balance > 0 and seq <= term_months + 1:
            interest = round_half_up_cents(Decimal(balance) * rate_monthly)
            amort = balance if seq == term_months or balance <= amort_base else amort_base
            balance -= amort
            due = add_months(first_due_date, seq - 1, preferred_day=due_day)
            rows.append(
                ScheduleRow(
                    seq=seq,
                    due_date=due.isoformat(),
                    amortization_cents=amort,
                    interest_cents=interest,
                    fees_cents=fixed_fees_cents,
                    total_cents=amort + interest + fixed_fees_cents,
                    remaining_balance_cents=balance,
                )
            )
            seq += 1
        return rows

    # PRICE
    pmt_cents = (
        fixed_price_pmt_cents
        if fixed_price_pmt_cents is not None
        else round_half_up_cents(_price_payment_decimal(principal_cents, rate_monthly, term_months))
    )
    seq = 1
    max_steps = term_months + 12  # safety cap for fixed-pmt term reduction
    while balance > 0 and seq <= max_steps:
        interest = round_half_up_cents(Decimal(balance) * rate_monthly)
        if fixed_price_pmt_cents is None and seq == term_months:
            amort = balance
        else:
            amort = pmt_cents - interest
            if amort <= 0:
                amort = balance
            if amort > balance:
                amort = balance
        balance -= amort
        due = add_months(first_due_date, seq - 1, preferred_day=due_day)
        rows.append(
            ScheduleRow(
                seq=seq,
                due_date=due.isoformat(),
                amortization_cents=amort,
                interest_cents=interest,
                fees_cents=fixed_fees_cents,
                total_cents=amort + interest + fixed_fees_cents,
                remaining_balance_cents=balance,
            )
        )
        seq += 1
    return rows


def _schedule_summary(rows: list[ScheduleRow]) -> dict[str, Any]:
    total_amort = sum(r.amortization_cents for r in rows)
    total_interest = sum(r.interest_cents for r in rows)
    total_fees = sum(r.fees_cents for r in rows)
    total_paid = sum(r.total_cents for r in rows)
    return {
        "installments_count": len(rows),
        "first_installment_cents": rows[0].total_cents if rows else 0,
        "last_installment_cents": rows[-1].total_cents if rows else 0,
        "total_amortization_cents": total_amort,
        "total_interest_cents": total_interest,
        "total_fees_cents": total_fees,
        "total_paid_cents": total_paid,
        "total_paid_brl": format_brl(total_paid),
    }


def create_loan(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    name: str,
    principal_cents: int,
    term_months: int,
    system: str,
    due_day: int,
    start_date: str,
    rate_monthly_decimal: str | Decimal | int | None = None,
    monthly_payment_cents: int | None = None,
    indexer: str = "PREFIXADO",
    fixed_fees_cents: int = 0,
) -> dict[str, Any]:
    """Create guided loan with mandatory completeness (FR-016, BR-013) and exact schedule."""
    ctx = require_active_context(conn, context_id)
    clean_name = name.strip() if isinstance(name, str) else ""
    if not clean_name:
        raise PfoError("VALIDATION_ERROR", "Nome do financiamento é obrigatório.")
    principal = validate_cents(
        principal_cents, field_name="principal_cents", allow_zero=False, allow_negative=False
    )
    fees = validate_cents(
        fixed_fees_cents, field_name="fixed_fees_cents", allow_zero=True, allow_negative=False
    )
    if isinstance(term_months, bool) or not isinstance(term_months, int) or term_months < 1:
        raise PfoError("VALIDATION_ERROR", "Prazo ('term_months') deve ser inteiro >= 1.")
    if isinstance(due_day, bool) or not isinstance(due_day, int) or not (1 <= due_day <= 31):
        raise PfoError("VALIDATION_ERROR", "Dia de vencimento ('due_day') deve estar entre 1 e 31.")
    sys_upper = system.strip().upper()
    if sys_upper not in VALID_SYSTEMS:
        raise PfoError("VALIDATION_ERROR", "Sistema deve ser 'SAC' ou 'PRICE'.")
    idx_upper = indexer.strip().upper()
    if idx_upper not in VALID_INDEXERS:
        raise PfoError("VALIDATION_ERROR", "Indexador deve ser PREFIXADO, TR, IPCA ou CDI.")

    first_due = parse_iso_date(start_date, field_name="start_date")
    is_rate_estimated = 0
    if rate_monthly_decimal is not None:
        rate = parse_decimal_rate(rate_monthly_decimal, field_name="rate_monthly_decimal")
        if rate < Decimal("0"):
            raise PfoError("VALIDATION_ERROR", "Taxa mensal não pode ser negativa.")
    elif monthly_payment_cents is not None:
        pmt_val = validate_cents(
            monthly_payment_cents,
            field_name="monthly_payment_cents",
            allow_zero=False,
            allow_negative=False,
        )
        rate = estimate_monthly_rate_from_payment(
            principal_cents=principal,
            term_months=term_months,
            system=sys_upper,
            target_first_payment_cents=pmt_val,
            fixed_fees_cents=fees,
        )
        is_rate_estimated = 1
    else:
        raise PfoError(
            "VALIDATION_ERROR",
            "Informe 'rate_monthly_decimal' ou 'monthly_payment_cents' para estimar taxa (BR-013).",
        )

    schedule = generate_schedule(
        principal_cents=principal,
        rate_monthly=rate,
        term_months=term_months,
        system=sys_upper,
        fixed_fees_cents=fees,
        first_due_date=first_due,
        due_day=due_day,
    )

    loan_id = new_id("lon")
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        conn.execute(
            """
            INSERT INTO loans
                (id, context_id, name, principal_cents, rate_monthly_decimal, is_rate_estimated,
                 system, indexer, term_months, fixed_fees_cents, due_day, start_date, deleted_at,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                loan_id,
                ctx,
                clean_name,
                principal,
                str(rate),
                is_rate_estimated,
                sys_upper,
                idx_upper,
                term_months,
                fees,
                due_day,
                first_due.isoformat(),
                now,
                now,
            ),
        )
        conn.executemany(
            """
            INSERT INTO loan_installments
                (id, loan_id, seq, due_date, amortization_cents, interest_cents, fees_cents,
                 remaining_balance_cents, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDENTE', ?)
            """,
            [
                (
                    new_id("lni"),
                    loan_id,
                    r.seq,
                    r.due_date,
                    r.amortization_cents,
                    r.interest_cents,
                    r.fees_cents,
                    r.remaining_balance_cents,
                    now,
                )
                for r in schedule
            ],
        )
        record_audit(
            conn,
            entity_type="loans",
            entity_id=loan_id,
            action="CREATE",
            before=None,
            after={
                "id": loan_id,
                "context_id": ctx,
                "name": clean_name,
                "principal_cents": principal,
                "system": sys_upper,
                "rate_monthly_decimal": str(rate),
                "is_rate_estimated": bool(is_rate_estimated),
                "term_months": term_months,
            },
        )

    return get_loan(conn, loan_id)


def get_loan(conn: sqlite3.Connection, loan_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM loans WHERE id = ? AND deleted_at IS NULL",
        (loan_id,),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", f"Financiamento '{loan_id}' não encontrado.")
    require_active_context(conn, str(row["context_id"]))
    inst_rows = conn.execute(
        """
        SELECT id, seq, due_date, amortization_cents, interest_cents, fees_cents,
               remaining_balance_cents, status
        FROM loan_installments
        WHERE loan_id = ? AND status != 'CANCELADO'
        ORDER BY seq ASC
        """,
        (loan_id,),
    ).fetchall()
    pending = [r for r in inst_rows if str(r["status"]) == "PENDENTE"]
    outstanding = sum(int(r["amortization_cents"]) for r in pending)
    total_remaining_interest = sum(int(r["interest_cents"]) for r in pending)
    return {
        "id": str(row["id"]),
        "context_id": str(row["context_id"]),
        "name": str(row["name"]),
        "principal_cents": int(row["principal_cents"]),
        "outstanding_principal_cents": outstanding,
        "outstanding_principal_brl": format_brl(outstanding),
        "rate_monthly_decimal": str(row["rate_monthly_decimal"]),
        "is_rate_estimated": bool(row["is_rate_estimated"]),
        "rate_label": "TAXA_ESTIMADA" if int(row["is_rate_estimated"]) == 1 else "TAXA_INFORMADA",
        "system": str(row["system"]),
        "indexer": str(row["indexer"]),
        "term_months": int(row["term_months"]),
        "pending_installments_count": len(pending),
        "remaining_interest_cents": total_remaining_interest,
        "fixed_fees_cents": int(row["fixed_fees_cents"]),
        "due_day": int(row["due_day"]),
        "start_date": str(row["start_date"]),
        "next_installment": (
            {
                "seq": int(pending[0]["seq"]),
                "due_date": str(pending[0]["due_date"]),
                "total_cents": (
                    int(pending[0]["amortization_cents"])
                    + int(pending[0]["interest_cents"])
                    + int(pending[0]["fees_cents"])
                ),
            }
            if pending
            else None
        ),
    }


def list_loans(conn: sqlite3.Connection, *, context_id: str) -> dict[str, Any]:
    ctx = require_active_context(conn, context_id)
    rows = conn.execute(
        "SELECT id FROM loans WHERE context_id = ? AND deleted_at IS NULL ORDER BY created_at ASC",
        (ctx,),
    ).fetchall()
    items = [get_loan(conn, str(r["id"])) for r in rows]
    total_outstanding = sum(int(it["outstanding_principal_cents"]) for it in items)
    return {
        "context_id": ctx,
        "loans": items,
        "total_outstanding_cents": total_outstanding,
        "total_outstanding_brl": format_brl(total_outstanding),
    }


def update_loan(
    conn: sqlite3.Connection,
    *,
    loan_id: str,
    name: str | None = None,
    fixed_fees_cents: int | None = None,
    indexer: str | None = None,
) -> dict[str, Any]:
    with transaction(conn, immediate=True):
        row = conn.execute(
            "SELECT * FROM loans WHERE id = ? AND deleted_at IS NULL",
            (loan_id,),
        ).fetchone()
        if row is None:
            raise PfoError("NOT_FOUND", f"Financiamento '{loan_id}' não encontrado.")
        require_active_context(conn, str(row["context_id"]))
        before = dict(row)
        new_name = name.strip() if name is not None else str(row["name"])
        if not new_name:
            raise PfoError("VALIDATION_ERROR", "Nome do financiamento não pode ser vazio.")
        new_fees = (
            validate_cents(fixed_fees_cents, field_name="fixed_fees_cents", allow_zero=True)
            if fixed_fees_cents is not None
            else int(row["fixed_fees_cents"])
        )
        new_indexer = indexer.strip().upper() if indexer is not None else str(row["indexer"])
        if new_indexer not in VALID_INDEXERS:
            raise PfoError("VALIDATION_ERROR", f"Indexador inválido: '{new_indexer}'.")
        now = now_utc_iso()
        conn.execute(
            "UPDATE loans SET name = ?, fixed_fees_cents = ?, indexer = ?, updated_at = ? WHERE id = ?",
            (new_name, new_fees, new_indexer, now, loan_id),
        )
        if fixed_fees_cents is not None:
            conn.execute(
                "UPDATE loan_installments SET fees_cents = ? WHERE loan_id = ? AND status = 'PENDENTE'",
                (new_fees, loan_id),
            )
        record_audit(
            conn,
            entity_type="loans",
            entity_id=loan_id,
            action="UPDATE",
            before=before,
            after={
                **before,
                "name": new_name,
                "fixed_fees_cents": new_fees,
                "indexer": new_indexer,
                "updated_at": now,
            },
        )
    return get_loan(conn, loan_id)


def delete_loan(
    conn: sqlite3.Connection,
    *,
    loan_id: str,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM loans WHERE id = ? AND deleted_at IS NULL",
        (loan_id,),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", f"Financiamento '{loan_id}' não encontrado.")
    require_active_context(conn, str(row["context_id"]))

    require_confirmation(
        conn,
        token=confirm_token,
        operation="wealth.loan.delete",
        target_id=loan_id,
        params={"loan_id": loan_id},
        impact={"loan_name": str(row["name"])},
    )

    now = now_utc_iso()
    with transaction(conn, immediate=True):
        before = dict(row)
        conn.execute(
            "UPDATE loans SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, loan_id),
        )
        audit_id = record_audit(
            conn,
            entity_type="loans",
            entity_id=loan_id,
            action="SOFT_DELETE",
            before=before,
            after={**before, "deleted_at": now},
        )
    return {"deleted": True, "loan_id": loan_id, "audit_id": audit_id}


def _compute_amortization_scenarios(
    conn: sqlite3.Connection,
    *,
    loan_id: str,
    extra_payment_cents: int,
) -> tuple[sqlite3.Row, list[sqlite3.Row], list[ScheduleRow], list[ScheduleRow], list[ScheduleRow]]:
    extra = validate_cents(
        extra_payment_cents,
        field_name="extra_payment_cents",
        allow_zero=False,
        allow_negative=False,
    )
    row = conn.execute(
        "SELECT * FROM loans WHERE id = ? AND deleted_at IS NULL",
        (loan_id,),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", f"Financiamento '{loan_id}' não encontrado.")
    require_active_context(conn, str(row["context_id"]))

    pending_rows = conn.execute(
        """
        SELECT * FROM loan_installments
        WHERE loan_id = ? AND status = 'PENDENTE'
        ORDER BY seq ASC
        """,
        (loan_id,),
    ).fetchall()
    if not pending_rows:
        raise PfoError("VALIDATION_ERROR", "Financiamento não possui parcelas pendentes.")

    outstanding = sum(int(r["amortization_cents"]) for r in pending_rows)
    if extra > outstanding:
        raise PfoError(
            "VALIDATION_ERROR",
            "Valor de amortização extra excede o saldo devedor atual.",
            details={"outstanding_cents": outstanding, "extra_payment_cents": extra},
        )

    rate = parse_decimal_rate(str(row["rate_monthly_decimal"]))
    system = str(row["system"])
    fees = int(row["fixed_fees_cents"])
    due_day = int(row["due_day"])
    first_due = parse_iso_date(str(pending_rows[0]["due_date"]))
    remaining_months = len(pending_rows)

    baseline = [
        ScheduleRow(
            seq=int(r["seq"]),
            due_date=str(r["due_date"]),
            amortization_cents=int(r["amortization_cents"]),
            interest_cents=int(r["interest_cents"]),
            fees_cents=int(r["fees_cents"]),
            total_cents=int(r["amortization_cents"])
            + int(r["interest_cents"])
            + int(r["fees_cents"]),
            remaining_balance_cents=int(r["remaining_balance_cents"]),
        )
        for r in pending_rows
    ]

    new_principal = outstanding - extra
    if new_principal == 0:
        return row, pending_rows, baseline, [], []

    # Strategy 1: REDUCE_TERM (keep current amortization pace / PMT, finish earlier)
    if system == "SAC":
        current_amort = int(pending_rows[0]["amortization_cents"])
        reduce_term_rows = generate_schedule(
            principal_cents=new_principal,
            rate_monthly=rate,
            term_months=remaining_months,
            system="SAC",
            fixed_fees_cents=fees,
            first_due_date=first_due,
            due_day=due_day,
            fixed_sac_amort_cents=current_amort,
        )
    else:
        current_pmt = int(pending_rows[0]["amortization_cents"]) + int(
            pending_rows[0]["interest_cents"]
        )
        reduce_term_rows = generate_schedule(
            principal_cents=new_principal,
            rate_monthly=rate,
            term_months=remaining_months,
            system="PRICE",
            fixed_fees_cents=fees,
            first_due_date=first_due,
            due_day=due_day,
            fixed_price_pmt_cents=current_pmt,
        )

    # Strategy 2: REDUCE_INSTALLMENT (same remaining_months, lower monthly payment)
    reduce_inst_rows = generate_schedule(
        principal_cents=new_principal,
        rate_monthly=rate,
        term_months=remaining_months,
        system=system,
        fixed_fees_cents=fees,
        first_due_date=first_due,
        due_day=due_day,
    )

    return row, pending_rows, baseline, reduce_term_rows, reduce_inst_rows


def simulate_amortization(
    conn: sqlite3.Connection,
    *,
    loan_id: str,
    extra_payment_cents: int,
) -> dict[str, Any]:
    """Read-only, non-destructive amortization simulator comparing term vs installment (FR-017, BR-014, TC-007)."""
    row, _pending, baseline, reduce_term_rows, reduce_inst_rows = _compute_amortization_scenarios(
        conn, loan_id=loan_id, extra_payment_cents=extra_payment_cents
    )
    base_sum = _schedule_summary(baseline)
    term_sum = _schedule_summary(reduce_term_rows)
    inst_sum = _schedule_summary(reduce_inst_rows)

    term_interest_saved = base_sum["total_interest_cents"] - term_sum["total_interest_cents"]
    inst_interest_saved = base_sum["total_interest_cents"] - inst_sum["total_interest_cents"]
    months_saved = base_sum["installments_count"] - term_sum["installments_count"]
    monthly_relief = base_sum["first_installment_cents"] - inst_sum["first_installment_cents"]

    tips: list[str] = [
        f"Reduzir prazo economiza {format_brl(term_interest_saved)} em juros e elimina {months_saved} parcela(s).",
        f"Reduzir parcela economiza {format_brl(inst_interest_saved)} em juros e alivia o caixa imediato em {format_brl(monthly_relief)}/mês.",
    ]
    if term_interest_saved > inst_interest_saved:
        diff = term_interest_saved - inst_interest_saved
        tips.append(
            f"Se o caixa mensal estiver folgado, reduzir prazo gera {format_brl(diff)} a mais de economia líquida em juros."
        )

    return {
        "loan_id": str(row["id"]),
        "system": str(row["system"]),
        "extra_payment_cents": extra_payment_cents,
        "extra_payment_brl": format_brl(extra_payment_cents),
        "non_destructive": True,
        "baseline": base_sum,
        "reduce_term": {
            **term_sum,
            "months_saved": months_saved,
            "interest_saved_cents": term_interest_saved,
            "interest_saved_brl": format_brl(term_interest_saved),
        },
        "reduce_installment": {
            **inst_sum,
            "monthly_relief_cents": monthly_relief,
            "monthly_relief_brl": format_brl(monthly_relief),
            "interest_saved_cents": inst_interest_saved,
            "interest_saved_brl": format_brl(inst_interest_saved),
        },
        "interest_saved_cents": term_interest_saved,
        "tips": tips,
    }


def apply_amortization(
    conn: sqlite3.Connection,
    *,
    loan_id: str,
    extra_payment_cents: int,
    strategy: str,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Apply confirmed extraordinary amortization and rebuild pending installments (FR-017, FR-018, BR-014)."""
    strat = strategy.strip().upper()
    if strat not in ("REDUCE_TERM", "REDUCE_INSTALLMENT"):
        raise PfoError(
            "VALIDATION_ERROR",
            "Estratégia deve ser 'REDUCE_TERM' ou 'REDUCE_INSTALLMENT'.",
        )
    row, pending_rows, baseline, reduce_term_rows, reduce_inst_rows = (
        _compute_amortization_scenarios(
            conn, loan_id=loan_id, extra_payment_cents=extra_payment_cents
        )
    )
    chosen = reduce_term_rows if strat == "REDUCE_TERM" else reduce_inst_rows

    require_confirmation(
        conn,
        token=confirm_token,
        operation="wealth.loan.apply-amortization",
        target_id=loan_id,
        params={
            "loan_id": loan_id,
            "extra_payment_cents": extra_payment_cents,
            "strategy": strat,
        },
        impact={
            "old_pending_installments": len(baseline),
            "new_pending_installments": len(chosen),
        },
    )

    now = now_utc_iso()
    first_seq = int(pending_rows[0]["seq"])
    with transaction(conn, immediate=True):
        conn.execute(
            "UPDATE loan_installments SET status = 'CANCELADO' WHERE loan_id = ? AND status = 'PENDENTE'",
            (loan_id,),
        )
        conn.executemany(
            """
            INSERT INTO loan_installments
                (id, loan_id, seq, due_date, amortization_cents, interest_cents, fees_cents,
                 remaining_balance_cents, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDENTE', ?)
            """,
            [
                (
                    new_id("lni"),
                    loan_id,
                    first_seq + idx,
                    r.due_date,
                    r.amortization_cents,
                    r.interest_cents,
                    r.fees_cents,
                    r.remaining_balance_cents,
                    now,
                )
                for idx, r in enumerate(chosen)
            ],
        )
        audit_id = record_audit(
            conn,
            entity_type="loans",
            entity_id=loan_id,
            action="UPDATE",
            before={"pending_count": len(baseline), "summary": _schedule_summary(baseline)},
            after={
                "strategy": strat,
                "extra_payment_cents": extra_payment_cents,
                "pending_count": len(chosen),
                "summary": _schedule_summary(chosen),
            },
        )
    return {
        "applied": True,
        "loan_id": str(row["id"]),
        "strategy": strat,
        "extra_payment_cents": extra_payment_cents,
        "new_schedule_summary": _schedule_summary(chosen),
        "audit_id": audit_id,
    }
