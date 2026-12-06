"""Credit cards CRUD, real BEGIN IMMEDIATE limit lock, installments, and Brazilian cutoff (FR-009, FR-010, BR-002..BR-005)."""

from __future__ import annotations

import sqlite3
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso, parse_iso_date
from pfo.core.confirmation import compute_params_hash, require_confirmation
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.idempotency import get_idempotent_result, save_idempotent_result
from pfo.core.money import format_brl, split_installments, validate_cents
from pfo.finance.invoices import (
    compute_card_committed_cents,
    compute_first_invoice_month,
    get_or_create_invoice,
    shift_reference_month,
    validate_day_of_month,
)
from pfo.storage.db import bump_db_revision, transaction


def _build_card_status(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    card_id = str(row["id"])
    limit_total = int(row["limit_total_cents"])
    committed = compute_card_committed_cents(conn, card_id)
    available = max(0, limit_total - committed)
    over_limit = max(0, committed - limit_total)
    return {
        "id": card_id,
        "card_id": card_id,
        "context_id": str(row["context_id"]),
        "name": str(row["name"]),
        "closing_day": int(row["closing_day"]),
        "due_day": int(row["due_day"]),
        "limit_total_cents": limit_total,
        "limit_total_brl": format_brl(limit_total),
        "committed_cents": committed,
        "committed_brl": format_brl(committed),
        "limit_available_cents": available,
        "limit_available_brl": format_brl(available),
        "over_limit_cents": over_limit,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _fetch_purchase_installments(
    conn: sqlite3.Connection,
    purchase_id: str,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT ci.id, ci.purchase_id, ci.invoice_id, ci.installment_number,
               ci.amount_cents, ci.created_at,
               inv.reference_month, inv.closing_date, inv.due_date
        FROM card_installments ci
        JOIN card_invoices inv ON inv.id = ci.invoice_id
        WHERE ci.purchase_id = ? AND ci.deleted_at IS NULL
        ORDER BY ci.installment_number ASC, ci.id ASC
        """,
        (purchase_id,),
    ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "installment_number": int(r["installment_number"]),
            "amount_cents": int(r["amount_cents"]),
            "amount_brl": format_brl(int(r["amount_cents"])),
            "invoice_id": str(r["invoice_id"]),
            "reference_month": str(r["reference_month"]),
            "closing_date": str(r["closing_date"]),
            "due_date": str(r["due_date"]),
            "created_at": str(r["created_at"]),
        }
        for r in rows
    ]


def create_card(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    name: str,
    limit_total_cents: int,
    closing_day: int,
    due_day: int,
) -> dict[str, Any]:
    """Create a credit card in an active PF/PJ context."""
    ctx = require_active_context(conn, context_id)
    clean_name = name.strip() if isinstance(name, str) else ""
    if not clean_name:
        raise PfoError("VALIDATION_ERROR", "Nome do cartão é obrigatório.")
    limit_cents = validate_cents(
        limit_total_cents,
        field_name="limit_total_cents",
        allow_zero=True,
        allow_negative=False,
    )
    c_day = validate_day_of_month(closing_day, field_name="closing_day")
    d_day = validate_day_of_month(due_day, field_name="due_day")

    card_id = new_id("crd")
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        conn.execute(
            """
            INSERT INTO credit_cards
                (id, context_id, name, limit_total_cents, closing_day, due_day,
                 deleted_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (card_id, ctx, clean_name, limit_cents, c_day, d_day, now, now),
        )
        audit_id = record_audit(
            conn,
            entity_type="credit_cards",
            entity_id=card_id,
            action="CREATE",
            before=None,
            after={
                "id": card_id,
                "context_id": ctx,
                "name": clean_name,
                "limit_total_cents": limit_cents,
                "closing_day": c_day,
                "due_day": d_day,
            },
        )
    status = get_card_limit_status(conn, card_id)
    status["audit_id"] = audit_id
    return status


def get_card_limit_status(conn: sqlite3.Connection, card_id: str) -> dict[str, Any]:
    """Return card metadata plus real-time committed and available limit (BR-003, BR-004)."""
    row = conn.execute(
        """
        SELECT id, context_id, name, limit_total_cents, closing_day, due_day,
               deleted_at, created_at, updated_at
        FROM credit_cards
        WHERE id = ? AND deleted_at IS NULL
        """,
        (card_id,),
    ).fetchone()
    if row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Cartão '{card_id}' não encontrado.",
            details={"card_id": card_id},
        )
    require_active_context(conn, str(row["context_id"]))
    return _build_card_status(conn, row)


def list_cards(conn: sqlite3.Connection, *, context_id: str) -> dict[str, Any]:
    """List active credit cards in a given active context with limit metrics."""
    ctx = require_active_context(conn, context_id)
    rows = conn.execute(
        """
        SELECT id, context_id, name, limit_total_cents, closing_day, due_day,
               deleted_at, created_at, updated_at
        FROM credit_cards
        WHERE context_id = ? AND deleted_at IS NULL
        ORDER BY name ASC, id ASC
        """,
        (ctx,),
    ).fetchall()
    items: list[dict[str, Any]] = []
    total_limit = 0
    total_committed = 0
    total_available = 0
    for row in rows:
        item = _build_card_status(conn, row)
        total_limit += int(item["limit_total_cents"])
        total_committed += int(item["committed_cents"])
        total_available += int(item["limit_available_cents"])
        items.append(item)
    return {
        "context_id": ctx,
        "cards": items,
        "total_limit_cents": total_limit,
        "total_limit_brl": format_brl(total_limit),
        "total_committed_cents": total_committed,
        "total_committed_brl": format_brl(total_committed),
        "total_available_cents": total_available,
        "total_available_brl": format_brl(total_available),
    }


def update_card_limit(
    conn: sqlite3.Connection,
    *,
    card_id: str,
    limit_total_cents: int,
) -> dict[str, Any]:
    """Update a credit card's total limit; reducing below committed clamps available to 0 (BR-004, TC-004)."""
    new_limit = validate_cents(
        limit_total_cents,
        field_name="limit_total_cents",
        allow_zero=True,
        allow_negative=False,
    )
    with transaction(conn, immediate=True):
        row = conn.execute(
            """
            SELECT id, context_id, name, limit_total_cents, closing_day, due_day,
                   deleted_at, created_at, updated_at
            FROM credit_cards
            WHERE id = ? AND deleted_at IS NULL
            """,
            (card_id,),
        ).fetchone()
        if row is None:
            raise PfoError(
                "NOT_FOUND",
                f"Cartão '{card_id}' não encontrado.",
                details={"card_id": card_id},
            )
        require_active_context(conn, str(row["context_id"]))
        before = dict(row)
        now = now_utc_iso()
        conn.execute(
            """
            UPDATE credit_cards
            SET limit_total_cents = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_limit, now, card_id),
        )
        audit_id = record_audit(
            conn,
            entity_type="credit_cards",
            entity_id=card_id,
            action="LIMIT_UPDATE",
            before=before,
            after={
                **before,
                "limit_total_cents": new_limit,
                "updated_at": now,
            },
        )
    status = get_card_limit_status(conn, card_id)
    status["audit_id"] = audit_id
    return status


def delete_card(
    conn: sqlite3.Connection,
    *,
    card_id: str,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Soft-delete a credit card; requires confirm_token if active purchases exist."""
    row = conn.execute(
        """
        SELECT id, context_id, name, limit_total_cents, closing_day, due_day,
               deleted_at, created_at, updated_at
        FROM credit_cards
        WHERE id = ? AND deleted_at IS NULL
        """,
        (card_id,),
    ).fetchone()
    if row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Cartão '{card_id}' não encontrado.",
            details={"card_id": card_id},
        )
    require_active_context(conn, str(row["context_id"]))

    active_purchases = int(
        conn.execute(
            "SELECT COUNT(*) FROM card_purchases WHERE card_id = ? AND deleted_at IS NULL",
            (card_id,),
        ).fetchone()[0]
    )
    if active_purchases > 0:
        committed = compute_card_committed_cents(conn, card_id)
        require_confirmation(
            conn,
            token=confirm_token,
            operation="finance.card.delete",
            target_id=card_id,
            params={"card_id": card_id},
            impact={
                "active_purchases": active_purchases,
                "committed_cents": committed,
            },
        )

    now = now_utc_iso()
    with transaction(conn, immediate=True):
        card_row = conn.execute(
            """
            SELECT id, context_id, name, limit_total_cents, closing_day, due_day,
                   deleted_at, created_at, updated_at
            FROM credit_cards
            WHERE id = ? AND deleted_at IS NULL
            """,
            (card_id,),
        ).fetchone()
        if card_row is None:
            raise PfoError("NOT_FOUND", f"Cartão '{card_id}' não encontrado.")

        purchase_rows = conn.execute(
            """
            SELECT id, card_id, description, category, total_cents, installments_count,
                   purchase_date, deleted_at, created_at, updated_at
            FROM card_purchases
            WHERE card_id = ? AND deleted_at IS NULL
            ORDER BY id ASC
            """,
            (card_id,),
        ).fetchall()
        inst_rows = conn.execute(
            """
            SELECT ci.id, ci.purchase_id, ci.invoice_id, ci.installment_number,
                   ci.amount_cents, ci.deleted_at, ci.created_at
            FROM card_installments ci
            JOIN card_purchases cp ON cp.id = ci.purchase_id
            WHERE cp.card_id = ? AND cp.deleted_at IS NULL AND ci.deleted_at IS NULL
            ORDER BY ci.id ASC
            """,
            (card_id,),
        ).fetchall()

        card_before = dict(card_row)
        conn.execute(
            "UPDATE credit_cards SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, card_id),
        )
        if purchase_rows:
            conn.execute(
                """
                UPDATE card_installments
                SET deleted_at = ?
                WHERE deleted_at IS NULL
                  AND purchase_id IN (
                      SELECT id FROM card_purchases WHERE card_id = ? AND deleted_at IS NULL
                  )
                """,
                (now, card_id),
            )
            conn.execute(
                """
                UPDATE card_purchases
                SET deleted_at = ?, updated_at = ?
                WHERE card_id = ? AND deleted_at IS NULL
                """,
                (now, now, card_id),
            )
            cascade_children: list[dict[str, Any]] = [
                {"table": "card_purchases", "id": str(p["id"]), "snapshot": dict(p)}
                for p in purchase_rows
            ]
            cascade_children.extend(
                {"table": "card_installments", "id": str(i["id"]), "snapshot": dict(i)}
                for i in inst_rows
            )
            audit_id = record_audit(
                conn,
                entity_type="credit_cards",
                entity_id=card_id,
                action="CASCADE_DELETE",
                before={"entity": card_before, "cascade_children": cascade_children},
                after={
                    "card_id": card_id,
                    "deleted_at": now,
                    "deleted_purchases_count": len(purchase_rows),
                    "deleted_installments_count": len(inst_rows),
                },
            )
        else:
            audit_id = record_audit(
                conn,
                entity_type="credit_cards",
                entity_id=card_id,
                action="SOFT_DELETE",
                before=card_before,
                after={**card_before, "deleted_at": now, "updated_at": now},
            )
    return {
        "deleted": True,
        "card_id": card_id,
        "deleted_purchases_count": len(purchase_rows),
        "deleted_installments_count": len(inst_rows),
        "audit_id": audit_id,
    }


def create_purchase(
    conn: sqlite3.Connection,
    *,
    card_id: str,
    description: str,
    total_cents: int,
    installments_count: int = 1,
    purchase_date: str,
    category: str = "OUTROS",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Create a credit card purchase with BEGIN IMMEDIATE limit lock and Brazilian cutoff (BR-002..BR-005)."""
    clean_desc = description.strip() if isinstance(description, str) else ""
    if not clean_desc:
        raise PfoError("VALIDATION_ERROR", "Descrição da compra é obrigatória.")
    clean_cat = (
        category.strip().upper() if isinstance(category, str) and category.strip() else "OUTROS"
    )
    total = validate_cents(
        total_cents,
        field_name="total_cents",
        allow_zero=False,
        allow_negative=False,
    )
    parts = split_installments(total, installments_count)
    p_date = parse_iso_date(purchase_date, field_name="purchase_date")
    p_date_iso = p_date.isoformat()

    with transaction(conn, immediate=True):
        if idempotency_key:
            cached = get_idempotent_result(
                conn,
                key=idempotency_key,
                command="finance.card.purchase.create",
            )
            if cached is not None:
                return cached

        card = conn.execute(
            """
            SELECT id, context_id, name, limit_total_cents, closing_day, due_day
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

        limit_total = int(card["limit_total_cents"])
        committed = compute_card_committed_cents(conn, card_id)
        avail = max(0, limit_total - committed)
        if total > avail:
            shortfall = total - avail
            raise PfoError(
                "LIMITE_INSUFICIENTE",
                f"Limite insuficiente no cartão '{card['name']}': disponível {format_brl(avail)}, "
                f"solicitado {format_brl(total)} (faltam {format_brl(shortfall)}).",
                details={
                    "card_id": card_id,
                    "limit_total_cents": limit_total,
                    "committed_cents": committed,
                    "limit_available_cents": avail,
                    "requested_cents": total,
                    "shortfall_cents": shortfall,
                },
            )

        first_month = compute_first_invoice_month(p_date, int(card["closing_day"]))
        purchase_id = new_id("pur")
        now = now_utc_iso()
        conn.execute(
            """
            INSERT INTO card_purchases
                (id, card_id, description, category, total_cents, installments_count,
                 purchase_date, deleted_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                purchase_id,
                card_id,
                clean_desc,
                clean_cat,
                total,
                installments_count,
                p_date_iso,
                now,
                now,
            ),
        )

        installments_out: list[dict[str, Any]] = []
        for idx, part_cents in enumerate(parts, start=1):
            ref_month = shift_reference_month(first_month, idx - 1)
            inv = get_or_create_invoice(conn, card_id=card_id, reference_month=ref_month)
            inst_id = new_id("inst")
            conn.execute(
                """
                INSERT INTO card_installments
                    (id, purchase_id, invoice_id, installment_number, amount_cents,
                     deleted_at, created_at)
                VALUES (?, ?, ?, ?, ?, NULL, ?)
                """,
                (inst_id, purchase_id, str(inv["id"]), idx, part_cents, now),
            )
            installments_out.append(
                {
                    "id": inst_id,
                    "installment_number": idx,
                    "amount_cents": part_cents,
                    "amount_brl": format_brl(part_cents),
                    "invoice_id": str(inv["id"]),
                    "reference_month": ref_month,
                    "closing_date": str(inv["closing_date"]),
                    "due_date": str(inv["due_date"]),
                    "created_at": now,
                }
            )

        new_committed = compute_card_committed_cents(conn, card_id)
        new_avail = max(0, limit_total - new_committed)
        audit_id = record_audit(
            conn,
            entity_type="card_purchases",
            entity_id=purchase_id,
            action="CREATE",
            before=None,
            after={
                "id": purchase_id,
                "card_id": card_id,
                "description": clean_desc,
                "category": clean_cat,
                "total_cents": total,
                "installments_count": installments_count,
                "purchase_date": p_date_iso,
                "first_invoice_month": first_month,
                "installment_ids": [i["id"] for i in installments_out],
            },
        )
        result: dict[str, Any] = {
            "id": purchase_id,
            "purchase_id": purchase_id,
            "card_id": card_id,
            "context_id": ctx,
            "description": clean_desc,
            "category": clean_cat,
            "total_cents": total,
            "total_brl": format_brl(total),
            "installments_count": installments_count,
            "purchase_date": p_date_iso,
            "first_invoice_month": first_month,
            "installments": installments_out,
            "limit_total_cents": limit_total,
            "committed_cents": new_committed,
            "limit_available_cents": new_avail,
            "created_at": now,
            "updated_at": now,
            "audit_id": audit_id,
        }
        if idempotency_key:
            save_idempotent_result(
                conn,
                key=idempotency_key,
                command="finance.card.purchase.create",
                result=result,
            )
    return result


def list_purchases(
    conn: sqlite3.Connection,
    *,
    card_id: str | None = None,
    context_id: str | None = None,
) -> dict[str, Any]:
    """List active credit card purchases with their active installments."""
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

    clauses = ["cp.deleted_at IS NULL", "cc.deleted_at IS NULL", "ctx.is_active = 1"]
    params: list[Any] = []
    if card_id is not None:
        clauses.append("cp.card_id = ?")
        params.append(card_id)
    if ctx_filter is not None:
        clauses.append("cc.context_id = ?")
        params.append(ctx_filter)

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT cp.id, cp.card_id, cp.description, cp.category, cp.total_cents,
               cp.installments_count, cp.purchase_date, cp.created_at, cp.updated_at,
               cc.context_id AS context_id, cc.name AS card_name
        FROM card_purchases cp
        JOIN credit_cards cc ON cc.id = cp.card_id
        JOIN contexts ctx ON ctx.id = cc.context_id
        WHERE {where_sql}
        ORDER BY cp.purchase_date DESC, cp.id ASC
        """,
        params,
    ).fetchall()

    items: list[dict[str, Any]] = []
    total_sum = 0
    for row in rows:
        pid = str(row["id"])
        amt = int(row["total_cents"])
        total_sum += amt
        items.append(
            {
                "id": pid,
                "card_id": str(row["card_id"]),
                "card_name": str(row["card_name"]),
                "context_id": str(row["context_id"]),
                "description": str(row["description"]),
                "category": str(row["category"]),
                "total_cents": amt,
                "total_brl": format_brl(amt),
                "installments_count": int(row["installments_count"]),
                "purchase_date": str(row["purchase_date"]),
                "installments": _fetch_purchase_installments(conn, pid),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
            }
        )
    return {
        "card_id": card_id,
        "context_id": ctx_filter,
        "purchases": items,
        "total_cents": total_sum,
        "total_brl": format_brl(total_sum),
    }


def update_purchase(
    conn: sqlite3.Connection,
    *,
    purchase_id: str,
    description: str | None = None,
    category: str | None = None,
    total_cents: int | None = None,
    installments_count: int | None = None,
    purchase_date: str | None = None,
) -> dict[str, Any]:
    """Update a credit card purchase atomically, revalidating limit with BEGIN IMMEDIATE and reallocating installments if needed."""
    with transaction(conn, immediate=True):
        purchase_row = conn.execute(
            """
            SELECT id, card_id, description, category, total_cents, installments_count,
                   purchase_date, deleted_at, created_at, updated_at
            FROM card_purchases
            WHERE id = ? AND deleted_at IS NULL
            """,
            (purchase_id,),
        ).fetchone()
        if purchase_row is None:
            raise PfoError(
                "NOT_FOUND",
                f"Compra '{purchase_id}' não encontrada.",
                details={"purchase_id": purchase_id},
            )
        card_id = str(purchase_row["card_id"])
        card = conn.execute(
            """
            SELECT id, context_id, name, limit_total_cents, closing_day, due_day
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

        new_desc = (
            description.strip() if description is not None else str(purchase_row["description"])
        )
        if not new_desc:
            raise PfoError("VALIDATION_ERROR", "Descrição da compra não pode ser vazia.")
        new_cat = (
            category.strip().upper() or "OUTROS"
            if category is not None
            else str(purchase_row["category"])
        )
        old_total = int(purchase_row["total_cents"])
        new_total = (
            validate_cents(
                total_cents,
                field_name="total_cents",
                allow_zero=False,
                allow_negative=False,
            )
            if total_cents is not None
            else old_total
        )
        old_count = int(purchase_row["installments_count"])
        new_count = installments_count if installments_count is not None else old_count
        new_parts = split_installments(new_total, new_count)
        old_date_str = str(purchase_row["purchase_date"])
        new_date = (
            parse_iso_date(purchase_date, field_name="purchase_date")
            if purchase_date is not None
            else parse_iso_date(old_date_str, field_name="purchase_date")
        )
        new_date_iso = new_date.isoformat()

        limit_total = int(card["limit_total_cents"])
        if new_total > old_total:
            other_inst_row = conn.execute(
                """
                SELECT COALESCE(SUM(ci.amount_cents), 0) AS other_sum
                FROM card_installments ci
                JOIN card_purchases cp ON cp.id = ci.purchase_id
                WHERE cp.card_id = ?
                  AND cp.deleted_at IS NULL
                  AND ci.deleted_at IS NULL
                  AND cp.id != ?
                """,
                (card_id, purchase_id),
            ).fetchone()
            paid_row = conn.execute(
                "SELECT COALESCE(SUM(paid_cents), 0) AS total_paid FROM card_invoices WHERE card_id = ?",
                (card_id,),
            ).fetchone()
            other_sum = int(other_inst_row["other_sum"])
            total_paid = int(paid_row["total_paid"])
            projected_committed = max(0, (other_sum + new_total) - total_paid)
            if projected_committed > limit_total:
                current_committed = compute_card_committed_cents(conn, card_id)
                avail = max(0, limit_total - current_committed)
                shortfall = projected_committed - limit_total
                raise PfoError(
                    "LIMITE_INSUFICIENTE",
                    f"Limite insuficiente para atualizar compra no cartão '{card['name']}': "
                    f"disponível {format_brl(avail)}, faltam {format_brl(shortfall)}.",
                    details={
                        "card_id": card_id,
                        "purchase_id": purchase_id,
                        "limit_available_cents": avail,
                        "requested_cents": new_total,
                        "shortfall_cents": shortfall,
                    },
                )

        needs_reallocation = (
            new_total != old_total or new_count != old_count or new_date_iso != old_date_str
        )
        now = now_utc_iso()
        before_purchase = dict(purchase_row)
        cascade_children: list[dict[str, Any]] = []

        conn.execute(
            """
            UPDATE card_purchases
            SET description = ?, category = ?, total_cents = ?,
                installments_count = ?, purchase_date = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_desc, new_cat, new_total, new_count, new_date_iso, now, purchase_id),
        )

        if needs_reallocation:
            old_inst_rows = conn.execute(
                """
                SELECT id, purchase_id, invoice_id, installment_number,
                       amount_cents, deleted_at, created_at
                FROM card_installments
                WHERE purchase_id = ? AND deleted_at IS NULL
                ORDER BY installment_number ASC, id ASC
                """,
                (purchase_id,),
            ).fetchall()
            for r in old_inst_rows:
                cascade_children.append(
                    {"table": "card_installments", "id": str(r["id"]), "snapshot": dict(r)}
                )
            conn.execute(
                "UPDATE card_installments SET deleted_at = ? WHERE purchase_id = ? AND deleted_at IS NULL",
                (now, purchase_id),
            )
            first_month = compute_first_invoice_month(new_date, int(card["closing_day"]))
            for idx, part_cents in enumerate(new_parts, start=1):
                ref_month = shift_reference_month(first_month, idx - 1)
                inv = get_or_create_invoice(conn, card_id=card_id, reference_month=ref_month)
                inst_id = new_id("inst")
                conn.execute(
                    """
                    INSERT INTO card_installments
                        (id, purchase_id, invoice_id, installment_number, amount_cents,
                         deleted_at, created_at)
                    VALUES (?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (inst_id, purchase_id, str(inv["id"]), idx, part_cents, now),
                )
                cascade_children.append(
                    {
                        "table": "card_installments",
                        "id": inst_id,
                        "snapshot": {"deleted_at": now},
                    }
                )

        before_audit: dict[str, Any] = (
            {"entity": before_purchase, "cascade_children": cascade_children}
            if cascade_children
            else before_purchase
        )
        audit_id = record_audit(
            conn,
            entity_type="card_purchases",
            entity_id=purchase_id,
            action="UPDATE",
            before=before_audit,
            after={
                **before_purchase,
                "description": new_desc,
                "category": new_cat,
                "total_cents": new_total,
                "installments_count": new_count,
                "purchase_date": new_date_iso,
                "updated_at": now,
                "reallocated_installments": needs_reallocation,
            },
        )
        new_committed = compute_card_committed_cents(conn, card_id)
        new_avail = max(0, limit_total - new_committed)
        installments_out = _fetch_purchase_installments(conn, purchase_id)

    return {
        "id": purchase_id,
        "purchase_id": purchase_id,
        "card_id": card_id,
        "context_id": ctx,
        "description": new_desc,
        "category": new_cat,
        "total_cents": new_total,
        "total_brl": format_brl(new_total),
        "installments_count": new_count,
        "purchase_date": new_date_iso,
        "installments": installments_out,
        "limit_total_cents": limit_total,
        "committed_cents": new_committed,
        "limit_available_cents": new_avail,
        "updated_at": now,
        "audit_id": audit_id,
    }


def delete_purchase(
    conn: sqlite3.Connection,
    *,
    purchase_id: str,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Cascade soft-delete a card purchase and its installments with confirm_token and undo support (TC-015)."""
    purchase_row = conn.execute(
        """
        SELECT id, card_id, description, category, total_cents, installments_count,
               purchase_date, deleted_at, created_at, updated_at
        FROM card_purchases
        WHERE id = ? AND deleted_at IS NULL
        """,
        (purchase_id,),
    ).fetchone()
    if purchase_row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Compra '{purchase_id}' não encontrada.",
            details={"purchase_id": purchase_id},
        )
    card_id = str(purchase_row["card_id"])
    card = conn.execute(
        """
        SELECT id, context_id, name, limit_total_cents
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
    require_active_context(conn, str(card["context_id"]))

    preview_inst_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM card_installments WHERE purchase_id = ? AND deleted_at IS NULL",
            (purchase_id,),
        ).fetchone()[0]
    )
    require_confirmation(
        conn,
        token=confirm_token,
        operation="finance.card.purchase.delete",
        target_id=purchase_id,
        params={"purchase_id": purchase_id},
        impact={
            "card_id": card_id,
            "total_cents": int(purchase_row["total_cents"]),
            "installments_to_delete": preview_inst_count,
        },
    )

    now = now_utc_iso()
    with transaction(conn, immediate=True):
        locked_purchase = conn.execute(
            """
            SELECT id, card_id, description, category, total_cents, installments_count,
                   purchase_date, deleted_at, created_at, updated_at
            FROM card_purchases
            WHERE id = ? AND deleted_at IS NULL
            """,
            (purchase_id,),
        ).fetchone()
        if locked_purchase is None:
            raise PfoError(
                "NOT_FOUND",
                f"Compra '{purchase_id}' já foi excluída.",
                details={"purchase_id": purchase_id},
            )
        inst_rows = conn.execute(
            """
            SELECT id, purchase_id, invoice_id, installment_number,
                   amount_cents, deleted_at, created_at
            FROM card_installments
            WHERE purchase_id = ? AND deleted_at IS NULL
            ORDER BY installment_number ASC, id ASC
            """,
            (purchase_id,),
        ).fetchall()

        primary_snapshot = dict(locked_purchase)
        cascade_children = [
            {"table": "card_installments", "id": str(r["id"]), "snapshot": dict(r)}
            for r in inst_rows
        ]
        conn.execute(
            """
            UPDATE card_installments
            SET deleted_at = ?
            WHERE purchase_id = ? AND deleted_at IS NULL
            """,
            (now, purchase_id),
        )
        conn.execute(
            """
            UPDATE card_purchases
            SET deleted_at = ?, updated_at = ?
            WHERE id = ? AND deleted_at IS NULL
            """,
            (now, now, purchase_id),
        )
        audit_id = record_audit(
            conn,
            entity_type="card_purchases",
            entity_id=purchase_id,
            action="CASCADE_DELETE",
            before={"entity": primary_snapshot, "cascade_children": cascade_children},
            after={
                "purchase_id": purchase_id,
                "card_id": card_id,
                "deleted_at": now,
                "deleted_installments_count": len(inst_rows),
            },
        )
        limit_total = int(card["limit_total_cents"])
        committed = compute_card_committed_cents(conn, card_id)
        avail = max(0, limit_total - committed)

    return {
        "deleted": True,
        "purchase_id": purchase_id,
        "card_id": card_id,
        "deleted_installments_count": len(inst_rows),
        "released_cents": int(locked_purchase["total_cents"]),
        "limit_total_cents": limit_total,
        "committed_cents": committed,
        "limit_available_cents": avail,
        "audit_id": audit_id,
    }


def record_card_refund(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    purchase_id: str,
    amount_cents: int,
    refunded_on: str,
    invoice_id: str | None = None,
    description: str = "",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Record a credit against the original purchase without rewriting card history."""
    amount = validate_cents(amount_cents, allow_zero=False)
    day = parse_iso_date(refunded_on, field_name="refunded_on").isoformat()
    if not isinstance(description, str) or len(description) > 500:
        raise PfoError("VALIDATION_ERROR", "Descrição do estorno inválida (máximo 500 caracteres).")
    if idempotency_key is not None and (
        not isinstance(idempotency_key, str)
        or not idempotency_key.strip()
        or len(idempotency_key) > 200
    ):
        raise PfoError("VALIDATION_ERROR", "Chave de idempotência do estorno inválida.")
    op = "finance.cards.refund"
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        purchase = conn.execute(
            """
            SELECT p.card_id, p.total_cents, p.purchase_date
            FROM card_purchases p JOIN credit_cards c ON c.id = p.card_id
            WHERE p.id = ? AND c.context_id = ? AND p.deleted_at IS NULL AND c.deleted_at IS NULL
            """,
            (purchase_id, ctx),
        ).fetchone()
        if purchase is None:
            raise PfoError("NOT_FOUND", "Compra de cartão não encontrada neste contexto.")
        if day < purchase["purchase_date"]:
            raise PfoError("VALIDATION_ERROR", "O estorno não pode preceder a compra original.")
        if (
            invoice_id is not None
            and conn.execute(
                "SELECT 1 FROM card_invoices WHERE id = ? AND card_id = ?",
                (invoice_id, purchase["card_id"]),
            ).fetchone()
            is None
        ):
            raise PfoError(
                "VALIDATION_ERROR", "A fatura do estorno deve pertencer ao mesmo cartão."
            )
        cache_key = f"{op}:{ctx}:{idempotency_key.strip()}" if idempotency_key else None
        params_hash = compute_params_hash(
            {
                "purchase_id": purchase_id,
                "amount_cents": amount,
                "refunded_on": day,
                "invoice_id": invoice_id,
                "description": description.strip(),
            }
        )
        cached = get_idempotent_result(conn, key=cache_key, command=op) if cache_key else None
        if cached is not None:
            if cached["params_hash"] != params_hash:
                raise PfoError(
                    "VALIDATION_ERROR", "A chave de idempotência já identifica outro estorno."
                )
            original: dict[str, Any] = cached["refund"]
            return original

        already_refunded = sum(
            int(row[0])
            for row in conn.execute(
                "SELECT amount_cents FROM card_refunds WHERE purchase_id = ? AND deleted_at IS NULL",
                (purchase_id,),
            )
        )
        remaining = max(0, int(purchase["total_cents"]) - already_refunded)
        if amount > remaining:
            raise PfoError(
                "VALIDATION_ERROR",
                "Estorno excede o saldo restante da compra original.",
                details={"remaining_refundable_cents": remaining},
            )
        entity, now = new_id("refund"), now_utc_iso()
        conn.execute(
            """
            INSERT INTO card_refunds (id, purchase_id, invoice_id, amount_cents,
                                      refunded_on, description, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (entity, purchase_id, invoice_id, amount, day, description.strip(), now),
        )
        result = {
            "id": entity,
            "context_id": ctx,
            "purchase_id": purchase_id,
            "invoice_id": invoice_id,
            "amount_cents": amount,
            "refunded_on": day,
            "original_purchase_date": purchase["purchase_date"],
            "remaining_refundable_cents": remaining - amount,
        }
        record_audit(
            conn,
            entity_type="card_refunds",
            entity_id=entity,
            action="CREATE",
            before=None,
            after=result,
        )
        if cache_key:
            save_idempotent_result(
                conn,
                key=cache_key,
                command=op,
                result={"params_hash": params_hash, "refund": result},
            )
        bump_db_revision(conn)
        return result
