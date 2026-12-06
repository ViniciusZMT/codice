"""Internal and cross-context PF<->PJ transfers with mirrored atomic entries (FR-006, BR-011, TC-018)."""

from __future__ import annotations

import sqlite3
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso, parse_iso_date
from pfo.core.confirmation import require_confirmation
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.idempotency import get_idempotent_result, save_idempotent_result
from pfo.core.money import format_brl
from pfo.finance.accounts import compute_account_balance_cents
from pfo.finance.fx import validate_safe_cents
from pfo.storage.db import bump_db_revision, transaction

CROSS_CONTEXT_NATURES: dict[str, str] = {
    "PRO_LABORE": (
        "Informativo (BR): Pró-labore representa remuneração do sócio-administrador "
        "(sujeito a INSS e tabela progressiva de IRRF conforme regime da empresa). "
        "Esta nota é meramente informativa e não substitui orientação de contador."
    ),
    "DISTRIBUICAO_LUCROS": (
        "Informativo (BR): Distribuição de lucros exige apuração contábil/fiscal regular "
        "e observância das regras vigentes de tributação societária. "
        "Esta nota é meramente informativa e não substitui orientação de contador."
    ),
    "APORTE": (
        "Informativo (BR): Aporte de capital/empréstimo do sócio (PF -> PJ) deve ser "
        "documentado na contabilidade societária para evitar confusão patrimonial. "
        "Esta nota é meramente informativa e não substitui orientação de contador."
    ),
    "REEMBOLSO": (
        "Informativo (BR): Reembolso de despesa exige comprovante fiscal em nome da empresa "
        "ou vínculo comprovado com a operação PJ. "
        "Esta nota é meramente informativa e não substitui orientação de contador."
    ),
}


def create_transfer(
    conn: sqlite3.Connection,
    *,
    from_account_id: str,
    to_account_id: str,
    amount_cents: int,
    occurred_on: str,
    transfer_nature: str | None = None,
    description: str = "",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Create atomic mirrored transfer between accounts; enforce transfer_nature on PF<->PJ."""
    if from_account_id == to_account_id:
        raise PfoError(
            "VALIDATION_ERROR",
            "Conta de origem e destino devem ser diferentes.",
        )
    amt = validate_safe_cents(
        amount_cents,
        field_name="amount_cents",
        allow_zero=False,
        allow_negative=False,
    )
    occ_date = parse_iso_date(occurred_on, field_name="occurred_on").isoformat()

    with transaction(conn, immediate=True):
        if idempotency_key:
            cached = get_idempotent_result(
                conn, key=idempotency_key, command="finance.transfer.create"
            )
            if cached is not None:
                return cached
        src = conn.execute(
            "SELECT context_id, currency FROM accounts WHERE id = ? AND deleted_at IS NULL",
            (from_account_id,),
        ).fetchone()
        dst = conn.execute(
            "SELECT context_id, currency FROM accounts WHERE id = ? AND deleted_at IS NULL",
            (to_account_id,),
        ).fetchone()
        if src is None:
            raise PfoError("NOT_FOUND", f"Conta de origem '{from_account_id}' não encontrada.")
        if dst is None:
            raise PfoError("NOT_FOUND", f"Conta de destino '{to_account_id}' não encontrada.")

        src_ctx = require_active_context(conn, str(src["context_id"]))
        dst_ctx = require_active_context(conn, str(dst["context_id"]))
        currency = str(src["currency"])
        if dst["currency"] != currency:
            raise PfoError(
                "VALIDATION_ERROR", "Contas em moedas distintas exigem finance fx transfer."
            )
        is_cross_context = src_ctx != dst_ctx

        if is_cross_context:
            nat = transfer_nature.strip().upper() if isinstance(transfer_nature, str) else ""
            if nat not in CROSS_CONTEXT_NATURES:
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Movimentação PF<->PJ exige 'transfer_nature' válida: "
                    "PRO_LABORE, DISTRIBUICAO_LUCROS, APORTE ou REEMBOLSO (BR-011).",
                    details={"from_context": src_ctx, "to_context": dst_ctx},
                )
            guidance = CROSS_CONTEXT_NATURES[nat]
        else:
            nat = (
                transfer_nature.strip().upper()
                if isinstance(transfer_nature, str) and transfer_nature.strip()
                else "INTERNA"
            )
            if nat != "INTERNA" and nat not in CROSS_CONTEXT_NATURES:
                raise PfoError("VALIDATION_ERROR", f"Natureza de transferência inválida: '{nat}'.")
            guidance = None

        group_id = new_id("trf")
        tx_out_id = new_id("tx")
        tx_in_id = new_id("tx")
        now = now_utc_iso()
        desc = description.strip() or f"Transferência {nat} ({src_ctx}->{dst_ctx})"

        conn.executemany(
            """
            INSERT INTO transactions
                (id, context_id, account_id, bill_id, invoice_id, transfer_group_id,
                 transfer_nature, description, category, amount_cents, occurred_on, created_at,
                 currency, base_amount_cents, economic_event_type)
            VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, 'TRANSFERENCIA', ?, ?, ?, ?, ?, 'TRANSFER')
            """,
            [
                (
                    tx_out_id,
                    src_ctx,
                    from_account_id,
                    group_id,
                    nat,
                    desc,
                    -amt,
                    occ_date,
                    now,
                    currency,
                    -amt if currency == "BRL" else None,
                ),
                (
                    tx_in_id,
                    dst_ctx,
                    to_account_id,
                    group_id,
                    nat,
                    desc,
                    amt,
                    occ_date,
                    now,
                    currency,
                    amt if currency == "BRL" else None,
                ),
            ],
        )

        audit_id = record_audit(
            conn,
            entity_type="transactions",
            entity_id=tx_out_id,
            action="CREATE",
            before=None,
            after={
                "transfer_group_id": group_id,
                "transfer_nature": nat,
                "out_tx_id": tx_out_id,
                "in_tx_id": tx_in_id,
                "amount_cents": amt,
                "currency": currency,
            },
        )

        from_balance = compute_account_balance_cents(conn, from_account_id)
        to_balance = compute_account_balance_cents(conn, to_account_id)
        result: dict[str, Any] = {
            "transfer_group_id": group_id,
            "is_cross_context": is_cross_context,
            "transfer_nature": nat,
            "amount_cents": amt,
            "currency": currency,
            "amount_brl": format_brl(amt) if currency == "BRL" else None,
            "occurred_on": occ_date,
            "out_transaction_id": tx_out_id,
            "in_transaction_id": tx_in_id,
            "from_context_id": src_ctx,
            "to_context_id": dst_ctx,
            "from_new_balance_cents": from_balance,
            "to_new_balance_cents": to_balance,
            "tax_guidance_note": guidance,
            "audit_id": audit_id,
        }
        if idempotency_key:
            save_idempotent_result(
                conn,
                key=idempotency_key,
                command="finance.transfer.create",
                result=result,
            )
        bump_db_revision(conn)
    return result


def reverse_transfer(
    conn: sqlite3.Connection,
    *,
    transfer_group_id: str,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Atomically reverse (soft-delete) both mirrored legs of a transfer (TC-018)."""
    rows = conn.execute(
        """
        SELECT id, context_id, account_id, transfer_group_id, transfer_nature,
               amount_cents, occurred_on, deleted_at
        FROM transactions
        WHERE transfer_group_id = ? AND deleted_at IS NULL
        ORDER BY amount_cents ASC
        """,
        (transfer_group_id,),
    ).fetchall()
    if not rows:
        raise PfoError(
            "NOT_FOUND",
            f"Transferência '{transfer_group_id}' não encontrada ou já estornada.",
        )

    for r in rows:
        require_active_context(conn, str(r["context_id"]))

    require_confirmation(
        conn,
        token=confirm_token,
        operation="finance.transfer.delete",
        target_id=transfer_group_id,
        params={"transfer_group_id": transfer_group_id},
        impact={"transactions_to_reverse": len(rows)},
    )

    now = now_utc_iso()
    with transaction(conn, immediate=True):
        primary = dict(rows[0])
        cascade = [
            {"table": "transactions", "id": str(r["id"]), "snapshot": dict(r)} for r in rows[1:]
        ]
        conn.execute(
            "UPDATE transactions SET deleted_at = ? WHERE transfer_group_id = ? AND deleted_at IS NULL",
            (now, transfer_group_id),
        )
        audit_id = record_audit(
            conn,
            entity_type="transactions",
            entity_id=str(primary["id"]),
            action="CASCADE_DELETE",
            before={"entity": primary, "cascade_children": cascade},
            after={"transfer_group_id": transfer_group_id, "deleted_at": now},
        )
        updated_balances = {
            str(r["account_id"]): compute_account_balance_cents(conn, str(r["account_id"]))
            for r in rows
        }
        bump_db_revision(conn)

    return {
        "reversed": True,
        "transfer_group_id": transfer_group_id,
        "reversed_transaction_ids": [str(r["id"]) for r in rows],
        "updated_balances_cents": updated_balances,
        "audit_id": audit_id,
    }
