"""Monthly soft budgeting with explicit purchase, installment and cash bases (FR-037)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import add_months, now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import validate_cents
from pfo.finance.accounts import VALID_CURRENCIES
from pfo.finance.dti import format_ratio, month_bounds
from pfo.storage.db import bump_db_revision, transaction

_BASES = frozenset({"COMPETENCIA_COMPRA", "PARCELA", "CAIXA"})
_ROLLOVERS = frozenset({"NONE", "CARRY_POSITIVE", "CARRY_SIGNED"})


def _setting(value: str, field: str, choices: frozenset[str]) -> str:
    if not isinstance(value, str) or value.strip().upper() not in choices:
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' inválido.")
    return value.strip().upper()


def create_envelope(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    category: str,
    basis: str,
    monthly_limit_cents: int,
    currency: str = "BRL",
    rollover_mode: str = "NONE",
) -> dict[str, Any]:
    if not isinstance(category, str) or not category.strip() or len(category) > 120:
        raise PfoError("VALIDATION_ERROR", "Informe uma categoria de até 120 caracteres.")
    cat = category.strip().upper()
    model = _setting(basis, "basis", _BASES)
    unit = _setting(currency, "currency", VALID_CURRENCIES)
    carry = _setting(rollover_mode, "rollover_mode", _ROLLOVERS)
    limit = validate_cents(monthly_limit_cents, field_name="monthly_limit_cents")
    if limit > 2**53 - 1:
        raise PfoError("VALIDATION_ERROR", "Limite mensal acima da faixa segura em centavos.")
    entity, now = new_id("env"), now_utc_iso()
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        conn.execute(
            """
            INSERT INTO budget_envelopes (id, context_id, category, basis, currency,
                monthly_limit_cents, rollover_mode, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (entity, ctx, cat, model, unit, limit, carry, now, now),
        )
        row = conn.execute("SELECT * FROM budget_envelopes WHERE id = ?", (entity,)).fetchone()
        result = dict(row)
        record_audit(
            conn,
            entity_type="budget_envelopes",
            entity_id=entity,
            action="CREATE",
            before=None,
            after=result,
        )
        bump_db_revision(conn)
        return result


def list_envelopes(conn: sqlite3.Connection, *, context_id: str) -> list[dict[str, Any]]:
    ctx = require_active_context(conn, context_id)
    return [
        dict(row)
        for row in conn.execute(
            """
            SELECT * FROM budget_envelopes WHERE context_id = ? AND deleted_at IS NULL
            ORDER BY category, currency, basis, id
            """,
            (ctx,),
        )
    ]


def delete_envelope(
    conn: sqlite3.Connection, *, context_id: str, envelope_id: str
) -> dict[str, Any]:
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        row = conn.execute(
            "SELECT * FROM budget_envelopes WHERE context_id = ? AND id = ? AND deleted_at IS NULL",
            (ctx, envelope_id),
        ).fetchone()
        if row is None:
            raise PfoError("NOT_FOUND", "Envelope não encontrado neste contexto.")
        now = now_utc_iso()
        conn.execute(
            "UPDATE budget_envelopes SET deleted_at = ?, updated_at = ? WHERE id = ? AND context_id = ?",
            (now, now, envelope_id, ctx),
        )
        record_audit(
            conn,
            entity_type="budget_envelopes",
            entity_id=envelope_id,
            action="SOFT_DELETE",
            before=dict(row),
            after={**dict(row), "deleted_at": now, "updated_at": now},
        )
        bump_db_revision(conn)
        return {"id": envelope_id, "deleted": True, "deleted_at": now}


@dataclass(frozen=True)
class _Spending:
    direct: int
    card: int
    refund_items: tuple[dict[str, Any], ...]

    @property
    def refunds(self) -> int:
        return sum(int(item["amount_cents"]) for item in self.refund_items)

    @property
    def net(self) -> int:
        return self.direct + self.card - self.refunds


def _spending(
    conn: sqlite3.Connection,
    envelope: dict[str, Any],
    month: str,
    start: date,
    end: date,
) -> _Spending:
    ctx, cat, unit, model = (
        envelope["context_id"],
        envelope["category"],
        envelope["currency"],
        envelope["basis"],
    )
    day_params = (start.isoformat(), end.isoformat())
    direct = sum(
        -int(row[0])
        for row in conn.execute(
            """
            SELECT amount_cents FROM transactions
            WHERE context_id = ? AND category = ? AND currency = ?
              AND amount_cents < 0 AND deleted_at IS NULL AND invoice_id IS NULL
              AND transfer_group_id IS NULL AND is_transit = 0
              AND COALESCE(economic_event_type, '') NOT IN ('TRANSFER','TRANSIT')
              AND occurred_on BETWEEN ? AND ?
            """,
            (ctx, cat, unit, *day_params),
        )
    )
    # The current card model records a single native currency, BRL.
    if unit != "BRL":
        return _Spending(direct, 0, ())
    card = 0
    if model == "COMPETENCIA_COMPRA":
        card = sum(
            int(row[0])
            for row in conn.execute(
                """
                SELECT p.total_cents FROM card_purchases p JOIN credit_cards c ON c.id = p.card_id
                WHERE c.context_id = ? AND p.category = ?
                  AND c.deleted_at IS NULL AND p.deleted_at IS NULL AND p.purchase_date BETWEEN ? AND ?
                """,
                (ctx, cat, *day_params),
            )
        )
    elif model == "PARCELA":
        card = sum(
            int(row[0])
            for row in conn.execute(
                """
                SELECT i.amount_cents
                FROM card_installments i JOIN card_purchases p ON p.id = i.purchase_id
                JOIN card_invoices f ON f.id = i.invoice_id AND f.card_id = p.card_id
                JOIN credit_cards c ON c.id = p.card_id
                WHERE c.context_id = ? AND p.category = ? AND f.reference_month = ?
                  AND c.deleted_at IS NULL AND p.deleted_at IS NULL AND i.deleted_at IS NULL
                """,
                (ctx, cat, month),
            )
        )
    refunds = tuple(
        dict(row)
        for row in conn.execute(
            """
            SELECT r.id, r.purchase_id, p.purchase_date AS original_purchase_date,
                   r.amount_cents, r.refunded_on
            FROM card_refunds r JOIN card_purchases p ON p.id = r.purchase_id
            JOIN credit_cards c ON c.id = p.card_id
            WHERE c.context_id = ? AND p.category = ? AND r.refunded_on BETWEEN ? AND ?
              AND r.deleted_at IS NULL AND p.deleted_at IS NULL AND c.deleted_at IS NULL
            ORDER BY r.refunded_on, r.id
            """,
            (ctx, cat, *day_params),
        )
    )
    return _Spending(direct, card, refunds)


def get_envelope_status(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    reference_month: str,
    envelope_id: str | None = None,
) -> dict[str, Any]:
    """Read a consistent month snapshot. Budget thresholds never gate writes."""
    month, start, end = month_bounds(reference_month)
    with transaction(conn):
        ctx = require_active_context(conn, context_id)
        if envelope_id is None:
            envelopes = list_envelopes(conn, context_id=ctx)
        else:
            row = conn.execute(
                "SELECT * FROM budget_envelopes WHERE context_id = ? AND id = ? AND deleted_at IS NULL",
                (ctx, envelope_id),
            ).fetchone()
            if row is None:
                raise PfoError("NOT_FOUND", "Envelope não encontrado neste contexto.")
            envelopes = [dict(row)]

        statuses = []
        for envelope in envelopes:
            spent = _spending(conn, envelope, month, start, end)
            base = int(envelope["monthly_limit_cents"])
            previous_net: int | None = None
            rollover = 0
            if base > 0 and envelope["rollover_mode"] != "NONE":
                prev_month = add_months(start, -1)
                # The previous date precedes the card calendar lower bound only for Jan/1900.
                if prev_month.year >= 1900:
                    prev_key, prev_start, prev_end = month_bounds(prev_month.isoformat()[:7])
                    previous_net = _spending(conn, envelope, prev_key, prev_start, prev_end).net
                    remaining = base - previous_net
                    rollover = (
                        max(0, remaining)
                        if envelope["rollover_mode"] == "CARRY_POSITIVE"
                        else remaining
                    )
            effective = max(0, base + rollover)
            net = spent.net
            if effective == 0:
                state = "SEM_ORCAMENTO"
            elif net >= effective:
                state = "ALERTA_100"
            elif net * 100 >= effective * 80:
                state = "ALERTA_80"
            else:
                state = "OK"
            statuses.append(
                {
                    **envelope,
                    "reference_month": month,
                    "effective_limit_cents": effective,
                    "rollover_cents": rollover,
                    "previous_net_spent_cents": previous_net,
                    "direct_spent_cents": spent.direct,
                    "card_spent_cents": spent.card,
                    "gross_spent_cents": spent.direct + spent.card,
                    "refunds_cents": spent.refunds,
                    "refund_items": list(spent.refund_items),
                    "net_spent_cents": net,
                    "spent_cents": net,
                    "status": state,
                    "utilization_percent": format_ratio(net, effective, percent=True),
                    "over_budget_cents": max(0, net - effective),
                }
            )
        return {"context_id": ctx, "reference_month": month, "envelopes": statuses}
