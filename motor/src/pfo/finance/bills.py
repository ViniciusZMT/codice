"""Finance Core: Bills (Payable/Receivable), Boletos, Recurrence, Rescheduling & Partial Settlement.

Implements FR-007, FR-008, BR-007, BR-008, TC-019, AC-007, AC-008.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import add_months, now_utc_iso, parse_iso_date, today_in_tz
from pfo.core.confirmation import require_confirmation
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.idempotency import get_idempotent_result, save_idempotent_result
from pfo.core.money import format_brl, validate_cents
from pfo.finance.accounts import compute_account_balance_cents, normalize_currency
from pfo.finance.fx import validate_safe_cents
from pfo.storage.db import bump_db_revision, transaction

VALID_DIRECTIONS: frozenset[str] = frozenset({"PAYABLE", "RECEIVABLE"})
VALID_STATUSES: frozenset[str] = frozenset({"PENDENTE", "PARCIAL", "PAGO", "VENCIDO", "CANCELADO"})
VALID_EFFECTIVE_STATUSES: frozenset[str] = VALID_STATUSES | frozenset({"VENCIDO_PROGRAMADO"})
VALID_RECURRENCE_RULES: frozenset[str] = frozenset({"WEEKLY", "MONTHLY", "YEARLY"})

_BILL_SELECT_COLS = """
    id, context_id, direction, description, category, amount_cents, paid_cents,
    due_date, scheduled_payment_date, status, barcode, recurrence_rule,
    deleted_at, created_at, updated_at, currency, recognition_date
"""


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


def compute_next_due_date(due_date: date | str, recurrence_rule: str) -> date:
    """Compute the next deterministic due date for WEEKLY, MONTHLY, or YEARLY recurrence."""
    base = (
        due_date if isinstance(due_date, date) else parse_iso_date(due_date, field_name="due_date")
    )
    rule = recurrence_rule.strip().upper()
    if rule == "WEEKLY":
        return base + timedelta(days=7)
    if rule == "MONTHLY":
        return add_months(base, 1)
    if rule == "YEARLY":
        return add_months(base, 12)
    raise PfoError(
        "VALIDATION_ERROR",
        f"Regra de recorrência inválida: '{recurrence_rule}'. Use WEEKLY, MONTHLY ou YEARLY.",
        details={"recurrence_rule": recurrence_rule},
    )


def effective_bill_status(row_dict: Mapping[str, Any], reference_date: date) -> str:
    """Compute effective status distinguishing overdue unscheduled vs overdue rescheduled (BR-007)."""
    status = str(row_dict["status"])
    if status in ("PENDENTE", "PARCIAL", "VENCIDO"):
        raw_due = row_dict["due_date"]
        due = (
            raw_due.date()
            if isinstance(raw_due, datetime)
            else raw_due
            if isinstance(raw_due, date)
            else parse_iso_date(str(raw_due), field_name="due_date")
        )
        if due < reference_date:
            raw_sched = row_dict.get("scheduled_payment_date")
            if raw_sched is not None and str(raw_sched).strip() != "":
                sched = (
                    raw_sched.date()
                    if isinstance(raw_sched, datetime)
                    else raw_sched
                    if isinstance(raw_sched, date)
                    else parse_iso_date(str(raw_sched), field_name="scheduled_payment_date")
                )
                if sched >= reference_date:
                    return "VENCIDO_PROGRAMADO"
            return "VENCIDO"
    return status


def _serialize_bill(row: Mapping[str, Any], reference_date: date) -> dict[str, Any]:
    amount_cents = int(row["amount_cents"])
    paid_cents = int(row["paid_cents"])
    remaining_cents = amount_cents - paid_cents
    eff_status = effective_bill_status(row, reference_date)
    currency = str(row["currency"])
    return {
        "id": str(row["id"]),
        "context_id": str(row["context_id"]),
        "direction": str(row["direction"]),
        "description": str(row["description"]),
        "category": str(row["category"]),
        "amount_cents": amount_cents,
        "currency": currency,
        "recognition_date": row["recognition_date"],
        "amount_brl": format_brl(amount_cents) if currency == "BRL" else None,
        "paid_cents": paid_cents,
        "paid_brl": format_brl(paid_cents) if currency == "BRL" else None,
        "remaining_cents": remaining_cents,
        "remaining_brl": format_brl(remaining_cents) if currency == "BRL" else None,
        "due_date": str(row["due_date"]),
        "scheduled_payment_date": (
            str(row["scheduled_payment_date"])
            if row["scheduled_payment_date"] is not None
            else None
        ),
        "status": str(row["status"]),
        "effective_status": eff_status,
        "barcode": str(row["barcode"]) if row["barcode"] is not None else None,
        "recurrence_rule": (
            str(row["recurrence_rule"]) if row["recurrence_rule"] is not None else None
        ),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _fetch_active_bill_row(conn: sqlite3.Connection, bill_id: str) -> dict[str, Any]:
    row = conn.execute(
        f"SELECT {_BILL_SELECT_COLS} FROM bills WHERE id = ? AND deleted_at IS NULL",
        (bill_id,),
    ).fetchone()
    if row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Conta/boleto '{bill_id}' não encontrado.",
            details={"bill_id": bill_id},
        )
    return dict(row)


def create_bill(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    direction: str,
    description: str,
    amount_cents: int,
    due_date: str,
    category: str = "OUTROS",
    scheduled_payment_date: str | None = None,
    barcode: str | None = None,
    recurrence_rule: str | None = None,
    reference_date: date | str | None = None,
    currency: str = "BRL",
    recognition_date: str | None = None,
) -> dict[str, Any]:
    """Create a payable or receivable bill inside an active PF/PJ context."""
    native = normalize_currency(currency)
    dir_norm = direction.strip().upper() if isinstance(direction, str) else ""
    if dir_norm not in VALID_DIRECTIONS:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Direção inválida: '{direction}'. Use 'PAYABLE' ou 'RECEIVABLE'.",
            details={"direction": direction},
        )
    clean_desc = description.strip() if isinstance(description, str) else ""
    if not clean_desc:
        raise PfoError("VALIDATION_ERROR", "Descrição da conta/boleto é obrigatória.")
    clean_cat = (
        category.strip().upper() if isinstance(category, str) and category.strip() else "OUTROS"
    )
    amt = validate_safe_cents(
        amount_cents,
        field_name="amount_cents",
        allow_zero=False,
        allow_negative=False,
    )
    due_dt = parse_iso_date(due_date, field_name="due_date")
    due_iso = due_dt.isoformat()
    recognized = (
        parse_iso_date(recognition_date, field_name="recognition_date").isoformat()
        if recognition_date is not None
        else None
    )
    sched_iso = (
        parse_iso_date(scheduled_payment_date, field_name="scheduled_payment_date").isoformat()
        if scheduled_payment_date is not None and scheduled_payment_date.strip() != ""
        else None
    )
    clean_barcode = barcode.strip() if isinstance(barcode, str) and barcode.strip() else None

    rec_norm: str | None = None
    if recurrence_rule is not None and recurrence_rule.strip() != "":
        candidate = recurrence_rule.strip().upper()
        if candidate not in VALID_RECURRENCE_RULES:
            raise PfoError(
                "VALIDATION_ERROR",
                f"Regra de recorrência inválida: '{recurrence_rule}'. Use WEEKLY, MONTHLY ou YEARLY.",
                details={"recurrence_rule": recurrence_rule},
            )
        rec_norm = candidate

    ref_dt = _resolve_reference_date(conn, reference_date)
    initial_status = "VENCIDO" if (reference_date is not None and due_dt < ref_dt) else "PENDENTE"

    bill_id = new_id("bill")
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        conn.execute(
            """
            INSERT INTO bills (
                id, context_id, direction, description, category, amount_cents, paid_cents,
                due_date, scheduled_payment_date, status, barcode, recurrence_rule,
                deleted_at, created_at, updated_at, currency, recognition_date
            )
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
            """,
            (
                bill_id,
                ctx,
                dir_norm,
                clean_desc,
                clean_cat,
                amt,
                due_iso,
                sched_iso,
                initial_status,
                clean_barcode,
                rec_norm,
                now,
                now,
                native,
                recognized,
            ),
        )
        record_audit(
            conn,
            entity_type="bills",
            entity_id=bill_id,
            action="CREATE",
            before=None,
            after={
                "id": bill_id,
                "context_id": ctx,
                "direction": dir_norm,
                "description": clean_desc,
                "category": clean_cat,
                "amount_cents": amt,
                "currency": native,
                "recognition_date": recognized,
                "paid_cents": 0,
                "due_date": due_iso,
                "scheduled_payment_date": sched_iso,
                "status": initial_status,
                "barcode": clean_barcode,
                "recurrence_rule": rec_norm,
                "deleted_at": None,
                "created_at": now,
                "updated_at": now,
            },
        )
        bump_db_revision(conn)
    return get_bill(conn, bill_id, reference_date=ref_dt)


def get_bill(
    conn: sqlite3.Connection,
    bill_id: str,
    *,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    """Fetch an active bill with computed remaining_cents, BRL strings, and effective_status."""
    row = _fetch_active_bill_row(conn, bill_id)
    require_active_context(conn, str(row["context_id"]))
    ref_dt = _resolve_reference_date(conn, reference_date)
    return _serialize_bill(dict(row), ref_dt)


def list_bills(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    status: str | None = None,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    """List active bills for a context with optional effective_status filter."""
    ctx = require_active_context(conn, context_id)
    ref_dt = _resolve_reference_date(conn, reference_date)
    status_filter: str | None = None
    if status is not None:
        status_filter = status.strip().upper()
        if status_filter not in VALID_EFFECTIVE_STATUSES:
            raise PfoError(
                "VALIDATION_ERROR",
                f"Status inválido para filtro: '{status}'.",
                details={"status": status},
            )

    rows = conn.execute(
        f"""
        SELECT {_BILL_SELECT_COLS}
        FROM bills
        WHERE context_id = ? AND deleted_at IS NULL
        ORDER BY COALESCE(scheduled_payment_date, due_date) ASC, due_date ASC, id ASC
        """,
        (ctx,),
    ).fetchall()

    items: list[dict[str, Any]] = []
    totals_by_currency: dict[str, dict[str, int]] = {}

    for row in rows:
        item = _serialize_bill(dict(row), ref_dt)
        if status_filter is not None and item["effective_status"] != status_filter:
            continue
        items.append(item)
        totals = totals_by_currency.setdefault(
            item["currency"], {"amount_cents": 0, "paid_cents": 0, "remaining_cents": 0}
        )
        for field in totals:
            totals[field] += int(item[field])

    brl = totals_by_currency.get("BRL", {})
    total_amount_cents = brl.get("amount_cents", 0)
    total_paid_cents = brl.get("paid_cents", 0)
    total_remaining_cents = brl.get("remaining_cents", 0)

    return {
        "context_id": ctx,
        "reference_date": ref_dt.isoformat(),
        "bills": items,
        "count": len(items),
        "total_amount_cents": total_amount_cents,
        "total_amount_brl": format_brl(total_amount_cents),
        "total_paid_cents": total_paid_cents,
        "total_paid_brl": format_brl(total_paid_cents),
        "total_remaining_cents": total_remaining_cents,
        "total_remaining_brl": format_brl(total_remaining_cents),
        "totals_by_currency": totals_by_currency,
    }


def update_bill(
    conn: sqlite3.Connection,
    *,
    bill_id: str,
    description: str | None = None,
    category: str | None = None,
    amount_cents: int | None = None,
    due_date: str | None = None,
    scheduled_payment_date: str | None = None,
    barcode: str | None = None,
    recurrence_rule: str | None = None,
    status: str | None = None,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    """Update bill fields atomically with validation and full audit trail."""
    ref_dt = _resolve_reference_date(conn, reference_date)
    with transaction(conn, immediate=True):
        row = _fetch_active_bill_row(conn, bill_id)
        require_active_context(conn, str(row["context_id"]))
        before = dict(row)
        paid_cents = int(row["paid_cents"])

        new_desc = str(row["description"])
        if description is not None:
            new_desc = description.strip()
            if not new_desc:
                raise PfoError("VALIDATION_ERROR", "Descrição da conta/boleto não pode ser vazia.")

        new_cat = str(row["category"])
        if category is not None:
            new_cat = category.strip().upper()
            if not new_cat:
                raise PfoError("VALIDATION_ERROR", "Categoria da conta/boleto não pode ser vazia.")

        new_amount = int(row["amount_cents"])
        if amount_cents is not None:
            new_amount = validate_cents(
                amount_cents,
                field_name="amount_cents",
                allow_zero=False,
                allow_negative=False,
            )
            if new_amount < paid_cents:
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Valor da conta não pode ser inferior ao valor já pago.",
                    details={"amount_cents": new_amount, "paid_cents": paid_cents},
                )

        new_due = (
            parse_iso_date(due_date, field_name="due_date").isoformat()
            if due_date is not None
            else str(row["due_date"])
        )

        new_sched: str | None = (
            str(row["scheduled_payment_date"])
            if row["scheduled_payment_date"] is not None
            else None
        )
        if scheduled_payment_date is not None:
            new_sched = (
                parse_iso_date(
                    scheduled_payment_date, field_name="scheduled_payment_date"
                ).isoformat()
                if scheduled_payment_date.strip() != ""
                else None
            )

        new_barcode: str | None = str(row["barcode"]) if row["barcode"] is not None else None
        if barcode is not None:
            new_barcode = barcode.strip() or None

        new_rec: str | None = (
            str(row["recurrence_rule"]) if row["recurrence_rule"] is not None else None
        )
        if recurrence_rule is not None:
            if recurrence_rule.strip() == "":
                new_rec = None
            else:
                rec_candidate = recurrence_rule.strip().upper()
                if rec_candidate not in VALID_RECURRENCE_RULES:
                    raise PfoError(
                        "VALIDATION_ERROR",
                        f"Regra de recorrência inválida: '{recurrence_rule}'.",
                        details={"recurrence_rule": recurrence_rule},
                    )
                new_rec = rec_candidate

        new_status = str(row["status"])
        if status is not None:
            new_status = status.strip().upper()
            if new_status not in VALID_STATUSES:
                raise PfoError(
                    "VALIDATION_ERROR",
                    f"Status inválido: '{status}'.",
                    details={"status": status},
                )
            if new_status == "CANCELADO" and paid_cents > 0:
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Não é possível cancelar boleto com pagamentos ativos; estorne os pagamentos antes.",
                    details={"bill_id": bill_id, "paid_cents": paid_cents},
                )
            if new_status == "PAGO" and paid_cents < new_amount:
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Use pay_bill para liquidar o saldo restante antes de marcar como PAGO.",
                    details={"bill_id": bill_id, "remaining_cents": new_amount - paid_cents},
                )
        elif amount_cents is not None and paid_cents > 0:
            new_status = "PAGO" if paid_cents == new_amount else "PARCIAL"

        now = now_utc_iso()
        conn.execute(
            """
            UPDATE bills
            SET description = ?, category = ?, amount_cents = ?, due_date = ?,
                scheduled_payment_date = ?, barcode = ?, recurrence_rule = ?,
                status = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                new_desc,
                new_cat,
                new_amount,
                new_due,
                new_sched,
                new_barcode,
                new_rec,
                new_status,
                now,
                bill_id,
            ),
        )
        after = {
            **before,
            "description": new_desc,
            "category": new_cat,
            "amount_cents": new_amount,
            "due_date": new_due,
            "scheduled_payment_date": new_sched,
            "barcode": new_barcode,
            "recurrence_rule": new_rec,
            "status": new_status,
            "updated_at": now,
        }
        record_audit(
            conn,
            entity_type="bills",
            entity_id=bill_id,
            action="UPDATE",
            before=before,
            after=after,
        )
    return get_bill(conn, bill_id, reference_date=ref_dt)


def reschedule_bill(
    conn: sqlite3.Connection,
    *,
    bill_id: str,
    scheduled_payment_date: str,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    """Set scheduled_payment_date without mutating original due_date (FR-007, BR-007)."""
    sched_iso = parse_iso_date(
        scheduled_payment_date, field_name="scheduled_payment_date"
    ).isoformat()
    ref_dt = _resolve_reference_date(conn, reference_date)
    with transaction(conn, immediate=True):
        row = _fetch_active_bill_row(conn, bill_id)
        require_active_context(conn, str(row["context_id"]))
        if str(row["status"]) in ("PAGO", "CANCELADO"):
            raise PfoError(
                "VALIDATION_ERROR",
                f"Não é possível reprogramar boleto com status '{row['status']}'.",
                details={"bill_id": bill_id, "status": str(row["status"])},
            )
        before = dict(row)
        now = now_utc_iso()
        conn.execute(
            """
            UPDATE bills
            SET scheduled_payment_date = ?, updated_at = ?
            WHERE id = ?
            """,
            (sched_iso, now, bill_id),
        )
        after = {
            **before,
            "scheduled_payment_date": sched_iso,
            "updated_at": now,
        }
        record_audit(
            conn,
            entity_type="bills",
            entity_id=bill_id,
            action="RESCHEDULE",
            before=before,
            after=after,
        )
    return get_bill(conn, bill_id, reference_date=ref_dt)


def pay_bill(
    conn: sqlite3.Connection,
    *,
    bill_id: str,
    account_id: str,
    amount_cents: int | None = None,
    paid_on: str | None = None,
    idempotency_key: str | None = None,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    """Settle a bill partially or in full, creating a linked ledger transaction (FR-008, TC-019)."""
    ref_dt = _resolve_reference_date(conn, reference_date)
    occ_date = (
        parse_iso_date(paid_on, field_name="paid_on").isoformat()
        if paid_on is not None
        else ref_dt.isoformat()
    )

    with transaction(conn, immediate=True):
        if idempotency_key:
            cached = get_idempotent_result(conn, key=idempotency_key, command="finance.bill.pay")
            if cached is not None:
                return cached
        bill_row = _fetch_active_bill_row(conn, bill_id)
        bill_ctx = require_active_context(conn, str(bill_row["context_id"]))
        current_status = str(bill_row["status"])
        if current_status in ("PAGO", "CANCELADO"):
            raise PfoError(
                "VALIDATION_ERROR",
                f"Boleto '{bill_id}' está '{current_status}' e não aceita novos pagamentos.",
                details={"bill_id": bill_id, "status": current_status},
            )

        acc_row = conn.execute(
            "SELECT context_id, currency FROM accounts WHERE id = ? AND deleted_at IS NULL",
            (account_id,),
        ).fetchone()
        if acc_row is None:
            raise PfoError(
                "NOT_FOUND",
                f"Conta '{account_id}' não encontrada.",
                details={"account_id": account_id},
            )
        acc_ctx = require_active_context(conn, str(acc_row["context_id"]))
        if acc_ctx != bill_ctx:
            raise PfoError(
                "VALIDATION_ERROR",
                f"Conta '{account_id}' pertence ao contexto '{acc_ctx}', mas o boleto pertence a '{bill_ctx}'.",
                details={"bill_context_id": bill_ctx, "account_context_id": acc_ctx},
            )
        currency = str(bill_row["currency"])
        if acc_row["currency"] != currency:
            raise PfoError(
                "VALIDATION_ERROR",
                "A conta e o boleto devem estar na mesma moeda.",
                details={"account_currency": acc_row["currency"], "bill_currency": currency},
            )

        total_amount = int(bill_row["amount_cents"])
        current_paid = int(bill_row["paid_cents"])
        remaining = total_amount - current_paid
        if remaining <= 0:
            raise PfoError(
                "VALIDATION_ERROR",
                f"Boleto '{bill_id}' já está totalmente quitado.",
                details={"bill_id": bill_id},
            )

        if amount_cents is None:
            pay_amt = remaining
        else:
            pay_amt = validate_safe_cents(
                amount_cents,
                field_name="amount_cents",
                allow_zero=False,
                allow_negative=False,
            )
            if pay_amt > remaining:
                raise PfoError(
                    "VALIDATION_ERROR",
                    f"Pagamento ({pay_amt}) excede o saldo restante ({remaining}) do boleto '{bill_id}'.",
                    details={"amount_cents": pay_amt, "remaining_cents": remaining},
                )

        pay_amt = validate_safe_cents(pay_amt, field_name="amount_cents", allow_zero=False)
        direction = str(bill_row["direction"])
        tx_amount_cents = -pay_amt if direction == "PAYABLE" else pay_amt
        tx_id = new_id("tx")
        now = now_utc_iso()

        conn.execute(
            """
            INSERT INTO transactions (
                id, context_id, account_id, bill_id, invoice_id, transfer_group_id,
                transfer_nature, description, category, amount_cents, occurred_on,
                deleted_at, created_at, currency, base_amount_cents
            )
            VALUES (?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, NULL, ?, ?, ?)
            """,
            (
                tx_id,
                bill_ctx,
                account_id,
                bill_id,
                str(bill_row["description"]),
                str(bill_row["category"]),
                tx_amount_cents,
                occ_date,
                now,
                currency,
                tx_amount_cents if currency == "BRL" else None,
            ),
        )

        before_bill = dict(bill_row)
        new_paid = current_paid + pay_amt
        new_status = "PAGO" if new_paid == total_amount else "PARCIAL"
        conn.execute(
            """
            UPDATE bills
            SET paid_cents = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_paid, new_status, now, bill_id),
        )
        after_bill = {
            **before_bill,
            "paid_cents": new_paid,
            "status": new_status,
            "updated_at": now,
        }

        cascade_children: list[dict[str, Any]] = [
            {"table": "transactions", "id": tx_id, "snapshot": {"deleted_at": now}}
        ]

        next_bill_id: str | None = None
        recurrence_rule = (
            str(bill_row["recurrence_rule"]) if bill_row["recurrence_rule"] is not None else None
        )
        if new_status == "PAGO" and recurrence_rule is not None:
            next_due_iso = compute_next_due_date(
                str(bill_row["due_date"]), recurrence_rule
            ).isoformat()
            existing_next = conn.execute(
                """
                SELECT id FROM bills
                WHERE context_id = ? AND direction = ? AND description = ?
                  AND amount_cents = ? AND due_date = ? AND recurrence_rule = ?
                  AND currency = ? AND deleted_at IS NULL
                """,
                (
                    bill_ctx,
                    direction,
                    str(bill_row["description"]),
                    total_amount,
                    next_due_iso,
                    recurrence_rule,
                    currency,
                ),
            ).fetchone()
            if existing_next is None:
                next_bill_id = new_id("bill")
                conn.execute(
                    """
                    INSERT INTO bills (
                        id, context_id, direction, description, category, amount_cents,
                        paid_cents, due_date, scheduled_payment_date, status, barcode,
                        recurrence_rule, deleted_at, created_at, updated_at, currency
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?, NULL, 'PENDENTE', NULL, ?, NULL, ?, ?, ?)
                    """,
                    (
                        next_bill_id,
                        bill_ctx,
                        direction,
                        str(bill_row["description"]),
                        str(bill_row["category"]),
                        total_amount,
                        next_due_iso,
                        recurrence_rule,
                        now,
                        now,
                        currency,
                    ),
                )
                record_audit(
                    conn,
                    entity_type="bills",
                    entity_id=next_bill_id,
                    action="CREATE",
                    before=None,
                    after={
                        "id": next_bill_id,
                        "context_id": bill_ctx,
                        "direction": direction,
                        "description": str(bill_row["description"]),
                        "category": str(bill_row["category"]),
                        "amount_cents": total_amount,
                        "currency": currency,
                        "paid_cents": 0,
                        "due_date": next_due_iso,
                        "scheduled_payment_date": None,
                        "status": "PENDENTE",
                        "barcode": None,
                        "recurrence_rule": recurrence_rule,
                        "deleted_at": None,
                        "created_at": now,
                        "updated_at": now,
                    },
                )
                cascade_children.append(
                    {"table": "bills", "id": next_bill_id, "snapshot": {"deleted_at": now}}
                )

        audit_id = record_audit(
            conn,
            entity_type="bills",
            entity_id=bill_id,
            action="PAY",
            before={"entity": before_bill, "cascade_children": cascade_children},
            after={
                "entity": after_bill,
                "transaction_id": tx_id,
                "account_id": account_id,
                "paid_amount_cents": pay_amt,
                "currency": currency,
                "next_recurring_bill_id": next_bill_id,
            },
        )

        new_balance = compute_account_balance_cents(conn, account_id)
        bill_data = get_bill(conn, bill_id, reference_date=ref_dt)
        next_bill_data = (
            get_bill(conn, next_bill_id, reference_date=ref_dt)
            if next_bill_id is not None
            else None
        )
        result: dict[str, Any] = {
            "transaction_id": tx_id,
            "bill": bill_data,
            "account_id": account_id,
            "paid_amount_cents": pay_amt,
            "currency": currency,
            "paid_amount_brl": format_brl(pay_amt) if currency == "BRL" else None,
            "account_new_balance_cents": new_balance,
            "account_new_balance_brl": format_brl(new_balance) if currency == "BRL" else None,
            "occurred_on": occ_date,
            "next_recurring_bill": next_bill_data,
            "audit_id": audit_id,
        }
        if idempotency_key:
            save_idempotent_result(
                conn,
                key=idempotency_key,
                command="finance.bill.pay",
                result=result,
            )
        bump_db_revision(conn)
    return result


def delete_bill_payment(
    conn: sqlite3.Connection,
    *,
    transaction_id: str,
    confirm_token: str | None = None,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    """Soft-delete a bill payment transaction and restore bill paid_cents/status (FR-008, BR-008, TC-019)."""
    tx_row = conn.execute(
        """
        SELECT id, context_id, account_id, bill_id, invoice_id, transfer_group_id,
               transfer_nature, description, category, amount_cents, occurred_on,
               deleted_at, created_at
        FROM transactions
        WHERE id = ? AND deleted_at IS NULL
        """,
        (transaction_id,),
    ).fetchone()
    if tx_row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Pagamento/transação '{transaction_id}' não encontrado.",
            details={"transaction_id": transaction_id},
        )
    if tx_row["bill_id"] is None:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Transação '{transaction_id}' não está vinculada a uma conta/boleto.",
            details={"transaction_id": transaction_id},
        )
    bill_id = str(tx_row["bill_id"])
    bill_row = _fetch_active_bill_row(conn, bill_id)
    require_active_context(conn, str(tx_row["context_id"]))
    require_active_context(conn, str(bill_row["context_id"]))

    paid_delta = abs(int(tx_row["amount_cents"]))
    require_confirmation(
        conn,
        token=confirm_token,
        operation="finance.bill.unpay",
        target_id=transaction_id,
        params={"transaction_id": transaction_id, "bill_id": bill_id},
        impact={
            "transaction_id": transaction_id,
            "bill_id": bill_id,
            "account_id": str(tx_row["account_id"]),
            "reversal_amount_cents": paid_delta,
        },
    )

    ref_dt = _resolve_reference_date(conn, reference_date)
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        fresh_tx = conn.execute(
            """
            SELECT id, context_id, account_id, bill_id, invoice_id, transfer_group_id,
                   transfer_nature, description, category, amount_cents, occurred_on,
                   deleted_at, created_at
            FROM transactions
            WHERE id = ? AND deleted_at IS NULL
            """,
            (transaction_id,),
        ).fetchone()
        if fresh_tx is None:
            raise PfoError(
                "NOT_FOUND",
                f"Pagamento/transação '{transaction_id}' já foi estornado.",
                details={"transaction_id": transaction_id},
            )
        fresh_bill = _fetch_active_bill_row(conn, bill_id)
        before_tx = dict(fresh_tx)
        before_bill = dict(fresh_bill)

        current_paid = int(before_bill["paid_cents"])
        if current_paid < paid_delta:
            raise PfoError(
                "INTEGRITY_ERROR",
                f"Inconsistência ao estornar pagamento '{transaction_id}': paid_cents ({current_paid}) < valor ({paid_delta}).",
                details={"bill_id": bill_id, "paid_cents": current_paid, "delta": paid_delta},
            )
        new_paid = current_paid - paid_delta
        total_amount = int(before_bill["amount_cents"])
        due_dt = parse_iso_date(str(before_bill["due_date"]), field_name="due_date")
        if new_paid == 0:
            new_status = "VENCIDO" if due_dt < ref_dt else "PENDENTE"
        elif new_paid < total_amount:
            new_status = "PARCIAL"
        else:
            new_status = "PAGO"

        conn.execute(
            "UPDATE transactions SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
            (now, transaction_id),
        )
        conn.execute(
            """
            UPDATE bills
            SET paid_cents = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_paid, new_status, now, bill_id),
        )

        after_bill = {
            **before_bill,
            "paid_cents": new_paid,
            "status": new_status,
            "updated_at": now,
        }
        audit_id = record_audit(
            conn,
            entity_type="transactions",
            entity_id=transaction_id,
            action="CASCADE_DELETE",
            before={
                "entity": before_tx,
                "cascade_children": [
                    {"table": "bills", "id": bill_id, "snapshot": before_bill},
                ],
            },
            after={
                "entity": {**before_tx, "deleted_at": now},
                "bill_after": after_bill,
            },
        )

        account_id = str(before_tx["account_id"])
        new_balance = compute_account_balance_cents(conn, account_id)
        restored_bill = get_bill(conn, bill_id, reference_date=ref_dt)
        currency = str(restored_bill["currency"])
        bump_db_revision(conn)

    return {
        "reversed": True,
        "transaction_id": transaction_id,
        "bill_id": bill_id,
        "account_id": account_id,
        "reversed_amount_cents": paid_delta,
        "currency": currency,
        "reversed_amount_brl": format_brl(paid_delta) if currency == "BRL" else None,
        "account_new_balance_cents": new_balance,
        "account_new_balance_brl": format_brl(new_balance) if currency == "BRL" else None,
        "bill": restored_bill,
        "audit_id": audit_id,
    }


def delete_bill(
    conn: sqlite3.Connection,
    *,
    bill_id: str,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Soft-delete a bill; if payments exist, require confirm_token and cascade-delete transactions."""
    bill_row = _fetch_active_bill_row(conn, bill_id)
    require_active_context(conn, str(bill_row["context_id"]))

    linked_txs = conn.execute(
        """
        SELECT id, context_id, account_id, bill_id, invoice_id, transfer_group_id,
               transfer_nature, description, category, amount_cents, occurred_on,
               deleted_at, created_at
        FROM transactions
        WHERE bill_id = ? AND deleted_at IS NULL
        ORDER BY created_at ASC, id ASC
        """,
        (bill_id,),
    ).fetchall()

    paid_cents = int(bill_row["paid_cents"])
    if paid_cents > 0 or linked_txs:
        require_confirmation(
            conn,
            token=confirm_token,
            operation="finance.bill.delete",
            target_id=bill_id,
            params={"bill_id": bill_id},
            impact={
                "bill_id": bill_id,
                "paid_cents": paid_cents,
                "linked_transactions": len(linked_txs),
            },
        )

    now = now_utc_iso()
    with transaction(conn, immediate=True):
        fresh_bill = _fetch_active_bill_row(conn, bill_id)
        before_bill = dict(fresh_bill)
        fresh_txs = conn.execute(
            """
            SELECT id, context_id, account_id, bill_id, invoice_id, transfer_group_id,
                   transfer_nature, description, category, amount_cents, occurred_on,
                   deleted_at, created_at
            FROM transactions
            WHERE bill_id = ? AND deleted_at IS NULL
            ORDER BY created_at ASC, id ASC
            """,
            (bill_id,),
        ).fetchall()

        conn.execute(
            "UPDATE bills SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, bill_id),
        )

        cascaded_tx_ids: list[str] = []
        affected_accounts: set[str] = set()
        if fresh_txs:
            conn.execute(
                "UPDATE transactions SET deleted_at = ? WHERE bill_id = ? AND deleted_at IS NULL",
                (now, bill_id),
            )
            cascade_children = [
                {"table": "transactions", "id": str(tx["id"]), "snapshot": dict(tx)}
                for tx in fresh_txs
            ]
            cascaded_tx_ids = [str(tx["id"]) for tx in fresh_txs]
            affected_accounts = {str(tx["account_id"]) for tx in fresh_txs}
            audit_id = record_audit(
                conn,
                entity_type="bills",
                entity_id=bill_id,
                action="CASCADE_DELETE",
                before={"entity": before_bill, "cascade_children": cascade_children},
                after={
                    **before_bill,
                    "deleted_at": now,
                    "updated_at": now,
                    "cascaded_transaction_ids": cascaded_tx_ids,
                },
            )
        else:
            audit_id = record_audit(
                conn,
                entity_type="bills",
                entity_id=bill_id,
                action="SOFT_DELETE",
                before=before_bill,
                after={**before_bill, "deleted_at": now, "updated_at": now},
            )

        updated_balances = {
            acc_id: compute_account_balance_cents(conn, acc_id)
            for acc_id in sorted(affected_accounts)
        }

    return {
        "deleted": True,
        "bill_id": bill_id,
        "cascaded_transaction_ids": cascaded_tx_ids,
        "updated_account_balances_cents": updated_balances,
        "audit_id": audit_id,
    }
