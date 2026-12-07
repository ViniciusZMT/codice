"""Credit card invoices, Brazilian cutoff cycle calculation, and invoice payment (FR-009, FR-011, BR-003, BR-005)."""

from __future__ import annotations

import calendar
import re
import sqlite3
from datetime import date
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import add_months, now_utc_iso, parse_iso_date, today_in_tz
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.idempotency import get_idempotent_result, save_idempotent_result
from pfo.core.money import format_brl, validate_cents
from pfo.finance.accounts import compute_account_balance_cents
from pfo.storage.db import transaction

_REFERENCE_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")


def validate_day_of_month(value: object, *, field_name: str) -> int:
    """Strictly validate a calendar day in [1, 31], rejecting bool and float."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise PfoError(
            "VALIDATION_ERROR",
            f"Campo '{field_name}' deve ser inteiro entre 1 e 31.",
            details={"field": field_name, "received_type": type(value).__name__},
        )
    if value < 1 or value > 31:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Campo '{field_name}' deve estar entre 1 e 31.",
            details={"field": field_name, "value": value},
        )
    return value


def parse_reference_month(reference_month: str) -> tuple[int, int]:
    """Parse YYYY-MM strictly into (year, month)."""
    if not isinstance(reference_month, str):
        raise PfoError(
            "VALIDATION_ERROR",
            "Mês de referência deve ser string no formato YYYY-MM.",
            details={"reference_month": reference_month},
        )
    match = _REFERENCE_MONTH_RE.match(reference_month.strip())
    if match is None:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Mês de referência inválido: '{reference_month}' (use YYYY-MM).",
            details={"reference_month": reference_month},
        )
    year = int(match.group(1))
    month = int(match.group(2))
    if year < 1900 or month < 1 or month > 12:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Mês de referência fora do intervalo válido: '{reference_month}'.",
            details={"reference_month": reference_month},
        )
    return year, month


def compute_invoice_dates(reference_month: str, closing_day: int, due_day: int) -> tuple[str, str]:
    """Compute (closing_date, due_date) ISO strings for a card invoice reference_month (BR-005).

    - closing_date = min(closing_day, last_day_of_month) in reference_month.
    - due_date = if due_day <= closing_day, next month with min(due_day, last_day);
      otherwise same month with min(due_day, last_day).
    """
    year, month = parse_reference_month(reference_month)
    c_day = validate_day_of_month(closing_day, field_name="closing_day")
    d_day = validate_day_of_month(due_day, field_name="due_day")

    last_day = calendar.monthrange(year, month)[1]
    closing_dt = date(year, month, min(c_day, last_day))
    if d_day <= c_day:
        due_dt = add_months(closing_dt, 1, preferred_day=d_day)
    else:
        due_dt = date(year, month, min(d_day, last_day))
    return closing_dt.isoformat(), due_dt.isoformat()


def compute_first_invoice_month(purchase_date: date, closing_day: int) -> str:
    """Compute the YYYY-MM invoice reference_month for the 1st installment (BR-005).

    Brazilian credit card cutoff rule:
    - purchase_date.day < effective closing day -> same month (YYYY-MM)
    - purchase_date.day >= effective closing day -> next month
    """
    c_day = validate_day_of_month(closing_day, field_name="closing_day")
    last_day = calendar.monthrange(purchase_date.year, purchase_date.month)[1]
    effective_closing = min(c_day, last_day)
    if purchase_date.day < effective_closing:
        return f"{purchase_date.year:04d}-{purchase_date.month:02d}"
    next_month = add_months(
        date(purchase_date.year, purchase_date.month, 1),
        1,
        preferred_day=1,
    )
    return f"{next_month.year:04d}-{next_month.month:02d}"


def shift_reference_month(reference_month: str, offset_months: int) -> str:
    """Shift a YYYY-MM reference month by offset_months."""
    year, month = parse_reference_month(reference_month)
    shifted = add_months(date(year, month, 1), offset_months, preferred_day=1)
    return f"{shifted.year:04d}-{shifted.month:02d}"


def _resolve_reference_date(
    conn: sqlite3.Connection,
    reference_date: str | date | None,
) -> date:
    if reference_date is None:
        return today_in_tz(get_timezone(conn))
    if isinstance(reference_date, date):
        return reference_date
    return parse_iso_date(reference_date, field_name="reference_date")


def compute_card_committed_cents(conn: sqlite3.Connection, card_id: str) -> int:
    """Compute exact committed credit card balance in cents (BR-003, BR-004).

    committed_cents = max(
        0,
        SUM(active installments of active purchases)
        - SUM(active card refunds of active purchases)
        - SUM(invoice paid_cents),
    ).
    """
    inst_row = conn.execute(
        """
        SELECT COALESCE(SUM(ci.amount_cents), 0) AS total_installments
        FROM card_installments ci
        JOIN card_purchases cp ON cp.id = ci.purchase_id
        WHERE cp.card_id = ?
          AND cp.deleted_at IS NULL
          AND ci.deleted_at IS NULL
        """,
        (card_id,),
    ).fetchone()
    refund_row = conn.execute(
        """
        SELECT COALESCE(SUM(cr.amount_cents), 0) AS total_refunds
        FROM card_refunds cr
        JOIN card_purchases cp ON cp.id = cr.purchase_id
        WHERE cp.card_id = ?
          AND cp.deleted_at IS NULL
          AND cr.deleted_at IS NULL
        """,
        (card_id,),
    ).fetchone()
    paid_row = conn.execute(
        """
        SELECT COALESCE(SUM(paid_cents), 0) AS total_paid
        FROM card_invoices
        WHERE card_id = ?
        """,
        (card_id,),
    ).fetchone()
    total_installments = int(inst_row["total_installments"])
    total_refunds = int(refund_row["total_refunds"])
    total_paid = int(paid_row["total_paid"])
    return max(0, total_installments - total_refunds - total_paid)


def compute_invoice_total_cents(conn: sqlite3.Connection, invoice_id: str) -> int:
    """Sum active installment amounts belonging to active purchases for an invoice."""
    row = conn.execute(
        """
        SELECT COALESCE(SUM(ci.amount_cents), 0) AS total_cents
        FROM card_installments ci
        JOIN card_purchases cp ON cp.id = ci.purchase_id
        WHERE ci.invoice_id = ?
          AND ci.deleted_at IS NULL
          AND cp.deleted_at IS NULL
        """,
        (invoice_id,),
    ).fetchone()
    return int(row["total_cents"])


def compute_effective_invoice_status(
    *,
    total_cents: int,
    paid_cents: int,
    closing_date: str,
    due_date: str,
    reference_date: date,
) -> str:
    """Compute deterministic invoice status: ABERTA, FECHADA, PAGA, or VENCIDA."""
    closing_dt = parse_iso_date(closing_date, field_name="closing_date")
    due_dt = parse_iso_date(due_date, field_name="due_date")

    if total_cents > 0 and paid_cents >= total_cents:
        return "PAGA"
    if total_cents == 0:
        if paid_cents > 0:
            return "PAGA"
        return "FECHADA" if reference_date >= closing_dt else "ABERTA"
    if reference_date > due_dt:
        return "VENCIDA"
    if reference_date >= closing_dt:
        return "FECHADA"
    return "ABERTA"


def _format_invoice_row(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    ref_date: date,
    card_name: str,
    context_id: str,
) -> dict[str, Any]:
    invoice_id = str(row["id"])
    total_cents = compute_invoice_total_cents(conn, invoice_id)
    paid_cents = int(row["paid_cents"])
    remaining_cents = max(0, total_cents - paid_cents)
    effective_status = compute_effective_invoice_status(
        total_cents=total_cents,
        paid_cents=paid_cents,
        closing_date=str(row["closing_date"]),
        due_date=str(row["due_date"]),
        reference_date=ref_date,
    )
    inst_cnt_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM card_installments ci
        JOIN card_purchases cp ON cp.id = ci.purchase_id
        WHERE ci.invoice_id = ?
          AND ci.deleted_at IS NULL
          AND cp.deleted_at IS NULL
        """,
        (invoice_id,),
    ).fetchone()
    return {
        "id": invoice_id,
        "card_id": str(row["card_id"]),
        "card_name": card_name,
        "context_id": context_id,
        "reference_month": str(row["reference_month"]),
        "closing_date": str(row["closing_date"]),
        "due_date": str(row["due_date"]),
        "total_cents": total_cents,
        "total_brl": format_brl(total_cents),
        "paid_cents": paid_cents,
        "paid_brl": format_brl(paid_cents),
        "remaining_cents": remaining_cents,
        "remaining_brl": format_brl(remaining_cents),
        "status": effective_status,
        "stored_status": str(row["status"]),
        "installments_count": int(inst_cnt_row["cnt"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def get_or_create_invoice(
    conn: sqlite3.Connection,
    *,
    card_id: str,
    reference_month: str,
    reference_date: str | date | None = None,
) -> dict[str, Any]:
    """Fetch existing card invoice for (card_id, reference_month) or create it atomically."""
    year, month = parse_reference_month(reference_month)
    norm_month = f"{year:04d}-{month:02d}"
    ref_date = _resolve_reference_date(conn, reference_date)

    with transaction(conn, immediate=True):
        card = conn.execute(
            """
            SELECT id, context_id, name, closing_day, due_day
            FROM credit_cards
            WHERE id = ? AND deleted_at IS NULL
            """,
            (card_id,),
        ).fetchone()
        if card is None:
            raise PfoError(
                "NOT_FOUND",
                f"Cartão '{card_id}' não encontrado.",
                details={"card_id": card_id},
            )
        ctx = require_active_context(conn, str(card["context_id"]))

        existing = conn.execute(
            """
            SELECT id, card_id, reference_month, closing_date, due_date,
                   paid_cents, status, created_at, updated_at
            FROM card_invoices
            WHERE card_id = ? AND reference_month = ?
            """,
            (card_id, norm_month),
        ).fetchone()
        if existing is not None:
            return _format_invoice_row(
                conn,
                existing,
                ref_date=ref_date,
                card_name=str(card["name"]),
                context_id=ctx,
            )

        closing_date, due_date = compute_invoice_dates(
            norm_month,
            int(card["closing_day"]),
            int(card["due_day"]),
        )
        initial_status = compute_effective_invoice_status(
            total_cents=0,
            paid_cents=0,
            closing_date=closing_date,
            due_date=due_date,
            reference_date=ref_date,
        )
        inv_id = new_id("inv")
        now = now_utc_iso()
        conn.execute(
            """
            INSERT INTO card_invoices
                (id, card_id, reference_month, closing_date, due_date,
                 paid_cents, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (inv_id, card_id, norm_month, closing_date, due_date, initial_status, now, now),
        )
        record_audit(
            conn,
            entity_type="card_invoices",
            entity_id=inv_id,
            action="CREATE",
            before=None,
            after={
                "id": inv_id,
                "card_id": card_id,
                "reference_month": norm_month,
                "closing_date": closing_date,
                "due_date": due_date,
                "paid_cents": 0,
                "status": initial_status,
            },
        )
        created = conn.execute(
            """
            SELECT id, card_id, reference_month, closing_date, due_date,
                   paid_cents, status, created_at, updated_at
            FROM card_invoices
            WHERE id = ?
            """,
            (inv_id,),
        ).fetchone()
        assert created is not None
        return _format_invoice_row(
            conn,
            created,
            ref_date=ref_date,
            card_name=str(card["name"]),
            context_id=ctx,
        )


def get_invoice(
    conn: sqlite3.Connection,
    invoice_id: str,
    *,
    reference_date: str | date | None = None,
) -> dict[str, Any]:
    """Get a single invoice with calculated totals, remaining balance, and effective status."""
    ref_date = _resolve_reference_date(conn, reference_date)
    row = conn.execute(
        """
        SELECT ci.id, ci.card_id, ci.reference_month, ci.closing_date, ci.due_date,
               ci.paid_cents, ci.status, ci.created_at, ci.updated_at,
               cc.name AS card_name, cc.context_id AS context_id
        FROM card_invoices ci
        JOIN credit_cards cc ON cc.id = ci.card_id
        WHERE ci.id = ? AND cc.deleted_at IS NULL
        """,
        (invoice_id,),
    ).fetchone()
    if row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Fatura '{invoice_id}' não encontrada.",
            details={"invoice_id": invoice_id},
        )
    ctx = require_active_context(conn, str(row["context_id"]))
    return _format_invoice_row(
        conn,
        row,
        ref_date=ref_date,
        card_name=str(row["card_name"]),
        context_id=ctx,
    )


def list_invoices(
    conn: sqlite3.Connection,
    *,
    card_id: str | None = None,
    context_id: str | None = None,
    reference_date: str | date | None = None,
) -> dict[str, Any]:
    """List card invoices with computed total_cents, remaining_cents, and effective status."""
    ref_date = _resolve_reference_date(conn, reference_date)
    ctx_filter: str | None = None
    if context_id is not None:
        ctx_filter = require_active_context(conn, context_id)

    if card_id is not None:
        card = conn.execute(
            "SELECT id, context_id FROM credit_cards WHERE id = ? AND deleted_at IS NULL",
            (card_id,),
        ).fetchone()
        if card is None:
            raise PfoError(
                "NOT_FOUND",
                f"Cartão '{card_id}' não encontrado.",
                details={"card_id": card_id},
            )
        card_ctx = require_active_context(conn, str(card["context_id"]))
        if ctx_filter is not None and ctx_filter != card_ctx:
            raise PfoError(
                "VALIDATION_ERROR",
                f"Cartão '{card_id}' pertence ao contexto '{card_ctx}', não '{ctx_filter}'.",
                details={"card_id": card_id, "card_context": card_ctx, "context_id": ctx_filter},
            )
        ctx_filter = card_ctx

    clauses = ["cc.deleted_at IS NULL", "ctx.is_active = 1"]
    params: list[Any] = []
    if card_id is not None:
        clauses.append("ci.card_id = ?")
        params.append(card_id)
    if ctx_filter is not None:
        clauses.append("cc.context_id = ?")
        params.append(ctx_filter)

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT ci.id, ci.card_id, ci.reference_month, ci.closing_date, ci.due_date,
               ci.paid_cents, ci.status, ci.created_at, ci.updated_at,
               cc.name AS card_name, cc.context_id AS context_id
        FROM card_invoices ci
        JOIN credit_cards cc ON cc.id = ci.card_id
        JOIN contexts ctx ON ctx.id = cc.context_id
        WHERE {where_sql}
        ORDER BY ci.reference_month ASC, ci.due_date ASC, ci.id ASC
        """,
        params,
    ).fetchall()

    items: list[dict[str, Any]] = []
    total_amount_cents = 0
    total_paid_cents = 0
    total_remaining_cents = 0
    for row in rows:
        item = _format_invoice_row(
            conn,
            row,
            ref_date=ref_date,
            card_name=str(row["card_name"]),
            context_id=str(row["context_id"]),
        )
        total_amount_cents += int(item["total_cents"])
        total_paid_cents += int(item["paid_cents"])
        total_remaining_cents += int(item["remaining_cents"])
        items.append(item)

    return {
        "card_id": card_id,
        "context_id": ctx_filter,
        "reference_date": ref_date.isoformat(),
        "invoices": items,
        "total_amount_cents": total_amount_cents,
        "total_amount_brl": format_brl(total_amount_cents),
        "total_paid_cents": total_paid_cents,
        "total_paid_brl": format_brl(total_paid_cents),
        "total_remaining_cents": total_remaining_cents,
        "total_remaining_brl": format_brl(total_remaining_cents),
    }


def pay_invoice(
    conn: sqlite3.Connection,
    *,
    invoice_id: str,
    account_id: str,
    amount_cents: int | None = None,
    paid_on: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Pay a card invoice (full or partial), debit account, update paid_cents/status, release limit."""
    paid_date = (
        parse_iso_date(paid_on, field_name="paid_on")
        if paid_on is not None
        else today_in_tz(get_timezone(conn))
    )
    paid_date_iso = paid_date.isoformat()

    validated_amount: int | None = None
    if amount_cents is not None:
        validated_amount = validate_cents(
            amount_cents,
            field_name="amount_cents",
            allow_zero=False,
            allow_negative=False,
        )

    with transaction(conn, immediate=True):
        if idempotency_key:
            cached = get_idempotent_result(
                conn,
                key=idempotency_key,
                command="finance.invoice.pay",
            )
            if cached is not None:
                return cached

        inv_row = conn.execute(
            """
            SELECT ci.id, ci.card_id, ci.reference_month, ci.closing_date, ci.due_date,
                   ci.paid_cents, ci.status, ci.created_at, ci.updated_at,
                   cc.context_id AS card_context_id, cc.name AS card_name,
                   cc.limit_total_cents AS card_limit_total_cents
            FROM card_invoices ci
            JOIN credit_cards cc ON cc.id = ci.card_id
            WHERE ci.id = ? AND cc.deleted_at IS NULL
            """,
            (invoice_id,),
        ).fetchone()
        if inv_row is None:
            raise PfoError(
                "NOT_FOUND",
                f"Fatura '{invoice_id}' não encontrada.",
                details={"invoice_id": invoice_id},
            )
        card_ctx = require_active_context(conn, str(inv_row["card_context_id"]))

        acc_row = conn.execute(
            """
            SELECT id, context_id, name
            FROM accounts
            WHERE id = ? AND deleted_at IS NULL
            """,
            (account_id,),
        ).fetchone()
        if acc_row is None:
            raise PfoError(
                "NOT_FOUND",
                f"Conta '{account_id}' não encontrada.",
                details={"account_id": account_id},
            )
        acc_ctx = require_active_context(conn, str(acc_row["context_id"]))
        if acc_ctx != card_ctx:
            raise PfoError(
                "VALIDATION_ERROR",
                "Conta pagadora deve pertencer ao mesmo contexto (PF/PJ) do cartão (BR-011).",
                details={
                    "invoice_id": invoice_id,
                    "card_context": card_ctx,
                    "account_id": account_id,
                    "account_context": acc_ctx,
                },
            )

        total_cents = compute_invoice_total_cents(conn, invoice_id)
        old_paid_cents = int(inv_row["paid_cents"])
        remaining_cents = max(0, total_cents - old_paid_cents)
        if remaining_cents <= 0:
            raise PfoError(
                "VALIDATION_ERROR",
                "Fatura não possui saldo em aberto para pagamento.",
                details={
                    "invoice_id": invoice_id,
                    "total_cents": total_cents,
                    "paid_cents": old_paid_cents,
                },
            )

        pay_amt = remaining_cents if validated_amount is None else validated_amount
        if pay_amt > remaining_cents:
            raise PfoError(
                "VALIDATION_ERROR",
                f"Valor do pagamento ({format_brl(pay_amt)}) excede o saldo restante da fatura "
                f"({format_brl(remaining_cents)}).",
                details={
                    "invoice_id": invoice_id,
                    "requested_cents": pay_amt,
                    "remaining_cents": remaining_cents,
                },
            )

        now = now_utc_iso()
        tx_id = new_id("tx")
        card_id = str(inv_row["card_id"])
        card_name = str(inv_row["card_name"])
        ref_month = str(inv_row["reference_month"])
        tx_desc = f"Pagamento fatura {card_name} ({ref_month})"

        conn.execute(
            """
            INSERT INTO transactions
                (id, context_id, account_id, bill_id, invoice_id, transfer_group_id,
                 transfer_nature, description, category, amount_cents, occurred_on,
                 deleted_at, created_at)
            VALUES (?, ?, ?, NULL, ?, NULL, NULL, ?, 'PAGAMENTO_FATURA', ?, ?, NULL, ?)
            """,
            (tx_id, card_ctx, account_id, invoice_id, tx_desc, -pay_amt, paid_date_iso, now),
        )
        record_audit(
            conn,
            entity_type="transactions",
            entity_id=tx_id,
            action="CREATE",
            before=None,
            after={
                "id": tx_id,
                "context_id": card_ctx,
                "account_id": account_id,
                "invoice_id": invoice_id,
                "description": tx_desc,
                "category": "PAGAMENTO_FATURA",
                "amount_cents": -pay_amt,
                "occurred_on": paid_date_iso,
            },
        )

        new_paid_cents = old_paid_cents + pay_amt
        new_remaining_cents = max(0, total_cents - new_paid_cents)
        new_status = (
            "PAGA"
            if new_remaining_cents == 0
            else compute_effective_invoice_status(
                total_cents=total_cents,
                paid_cents=new_paid_cents,
                closing_date=str(inv_row["closing_date"]),
                due_date=str(inv_row["due_date"]),
                reference_date=paid_date,
            )
        )
        before_invoice_snap = {
            "id": str(inv_row["id"]),
            "card_id": card_id,
            "reference_month": ref_month,
            "closing_date": str(inv_row["closing_date"]),
            "due_date": str(inv_row["due_date"]),
            "paid_cents": old_paid_cents,
            "status": str(inv_row["status"]),
            "created_at": str(inv_row["created_at"]),
            "updated_at": str(inv_row["updated_at"]),
        }
        conn.execute(
            """
            UPDATE card_invoices
            SET paid_cents = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_paid_cents, new_status, now, invoice_id),
        )
        audit_id = record_audit(
            conn,
            entity_type="card_invoices",
            entity_id=invoice_id,
            action="PAY",
            before={
                "entity": before_invoice_snap,
                "cascade_children": [
                    {
                        "table": "transactions",
                        "id": tx_id,
                        "snapshot": {"deleted_at": now},
                    }
                ],
            },
            after={
                **before_invoice_snap,
                "paid_cents": new_paid_cents,
                "status": new_status,
                "updated_at": now,
                "transaction_id": tx_id,
                "amount_paid_cents": pay_amt,
            },
        )

        new_account_balance = compute_account_balance_cents(conn, account_id)
        limit_total_cents = int(inv_row["card_limit_total_cents"])
        committed_cents = compute_card_committed_cents(conn, card_id)
        limit_available_cents = max(0, limit_total_cents - committed_cents)

        result: dict[str, Any] = {
            "invoice_id": invoice_id,
            "card_id": card_id,
            "card_name": card_name,
            "reference_month": ref_month,
            "account_id": account_id,
            "transaction_id": tx_id,
            "amount_paid_cents": pay_amt,
            "amount_paid_brl": format_brl(pay_amt),
            "paid_on": paid_date_iso,
            "invoice_total_cents": total_cents,
            "invoice_paid_cents": new_paid_cents,
            "invoice_remaining_cents": new_remaining_cents,
            "invoice_status": new_status,
            "account_new_balance_cents": new_account_balance,
            "account_new_balance_brl": format_brl(new_account_balance),
            "card_limit_total_cents": limit_total_cents,
            "card_committed_cents": committed_cents,
            "card_limit_available_cents": limit_available_cents,
            "audit_id": audit_id,
        }
        if idempotency_key:
            save_idempotent_result(
                conn,
                key=idempotency_key,
                command="finance.invoice.pay",
                result=result,
            )
    return result
