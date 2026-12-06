"""Statement checkpoints report native currency differences without posting adjustments."""

from __future__ import annotations

import sqlite3
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso, parse_iso_date
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.finance.fx import validate_safe_cents
from pfo.storage.db import bump_db_revision, transaction


def _status(diff_cents: int) -> str:
    return "RECONCILED" if diff_cents == 0 else "DIVERGENT"


def create_checkpoint(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    account_id: str,
    statement_date: str,
    statement_balance_cents: int,
    source_ref: str | None = None,
    notes: str = "",
) -> dict[str, Any]:
    day = parse_iso_date(statement_date, field_name="statement_date").isoformat()
    stated = validate_safe_cents(
        statement_balance_cents, field_name="statement_balance_cents", allow_negative=True
    )
    if not isinstance(account_id, str) or not account_id.strip():
        raise PfoError("VALIDATION_ERROR", "Campo 'account_id' obrigatório.")
    if source_ref is not None and (not isinstance(source_ref, str) or len(source_ref) > 250):
        raise PfoError("VALIDATION_ERROR", "Campo 'source_ref' inválido.")
    if not isinstance(notes, str) or len(notes) > 2000:
        raise PfoError("VALIDATION_ERROR", "Campo 'notes' inválido.")
    ref = (source_ref.strip() or None) if source_ref is not None else None
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        account = conn.execute(
            """
            SELECT currency, initial_balance_cents FROM accounts
            WHERE id = ? AND context_id = ? AND deleted_at IS NULL
            """,
            (account_id, ctx),
        ).fetchone()
        if account is None:
            raise PfoError("NOT_FOUND", "Conta ativa não encontrada neste contexto.")
        currency = str(account["currency"])
        initial = account["initial_balance_cents"]
        if type(initial) is not int:
            raise PfoError("INTEGRITY_ERROR", "Saldo inicial inválido no razão.")
        calculated = initial
        trace: list[str] = []
        for leg in conn.execute(
            """
            SELECT id, amount_cents FROM transactions
            WHERE account_id = ? AND context_id = ? AND currency = ?
                AND deleted_at IS NULL AND occurred_on <= ?
            ORDER BY occurred_on, id
            """,
            (account_id, ctx, currency, day),
        ):
            amount = leg["amount_cents"]
            if type(amount) is not int:
                raise PfoError("INTEGRITY_ERROR", "Movimento inválido no razão.")
            calculated += amount
            trace.append(str(leg["id"]))
        calculated = validate_safe_cents(
            calculated, field_name="calculated_balance_cents", allow_negative=True
        )
        diff = validate_safe_cents(
            stated - calculated, field_name="diff_cents", allow_negative=True
        )
        checkpoint_id, now = new_id("stc"), now_utc_iso()
        conn.execute(
            """
            INSERT INTO statement_checkpoints (
                id, context_id, account_id, currency, statement_date, statement_balance_cents,
                calculated_balance_cents, diff_cents, source_ref, notes, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                checkpoint_id,
                ctx,
                account_id,
                currency,
                day,
                stated,
                calculated,
                diff,
                ref,
                notes.strip(),
                now,
            ),
        )
        result = {
            "id": checkpoint_id,
            "context_id": ctx,
            "account_id": account_id,
            "currency": currency,
            "statement_date": day,
            "statement_balance_cents": stated,
            "calculated_balance_cents": calculated,
            "diff_cents": diff,
            "status": _status(diff),
            "created_at": now,
            "included_transaction_count": len(trace),
            "traced_transaction_ids": trace,
        }
        audit_id = record_audit(
            conn,
            entity_type="statement_checkpoints",
            entity_id=checkpoint_id,
            action="CREATE",
            before=None,
            after=result,
        )
        bump_db_revision(conn)
        return {**result, "source_ref": ref, "notes": notes.strip(), "audit_id": audit_id}


def list_checkpoints(
    conn: sqlite3.Connection, *, context_id: str | None = None, account_id: str | None = None
) -> list[dict[str, Any]]:
    ctx = require_active_context(conn, context_id) if context_id is not None else None
    if account_id is not None and (not isinstance(account_id, str) or not account_id.strip()):
        raise PfoError("VALIDATION_ERROR", "Campo 'account_id' inválido.")
    rows = conn.execute(
        """
        SELECT s.* FROM statement_checkpoints s
        JOIN contexts c ON c.id = s.context_id AND c.is_active = 1
        WHERE (? IS NULL OR s.context_id = ?) AND (? IS NULL OR s.account_id = ?)
        ORDER BY s.statement_date DESC, s.created_at DESC, s.id
        """,
        (ctx, ctx, account_id, account_id),
    )
    return [{**dict(row), "status": _status(int(row["diff_cents"]))} for row in rows]
