"""Local Pix Automático authorization, billing cycle and attempt state machines."""

from __future__ import annotations

import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import format_utc_iso, now_utc_iso, parse_iso_date, parse_utc_iso, today_in_tz
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import validate_cents
from pfo.finance.bills import create_bill
from pfo.finance.instruments import (
    get_obligation,
    movement_reference,
    reconcile_obligation_settlement,
)
from pfo.storage.db import bump_db_revision, transaction

_PAID = {"PAGO_AUTOMATICO", "PAGO_AVULSO"}
_ATTEMPTS = {"PENDENTE", "FALHA", "LIQUIDADA", "DEVOLVIDA"}
_MAX_SAFE_CENTS = 2**53 - 1


def _positive_cents(value: object, field: str) -> int:
    cents = validate_cents(value, field_name=field, allow_zero=False)
    if cents > _MAX_SAFE_CENTS:
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' excede o limite de centavos.")
    return cents


def _lookup_authorization(
    conn: sqlite3.Connection, context_id: str, authorization_id: str
) -> sqlite3.Row:
    ctx = require_active_context(conn, context_id)
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM pix_auto_authorizations WHERE id = ? AND context_id = ? AND deleted_at IS NULL",
        (authorization_id, ctx),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Autorização não encontrada neste contexto.")
    return row


def _lookup_cycle(conn: sqlite3.Connection, context_id: str, cycle_id: str) -> sqlite3.Row:
    ctx = require_active_context(conn, context_id)
    row: sqlite3.Row | None = conn.execute(
        """
        SELECT c.* FROM pix_auto_cycles c JOIN pix_auto_authorizations a ON a.id = c.authorization_id
        WHERE c.id = ? AND a.context_id = ? AND a.deleted_at IS NULL
        """,
        (cycle_id, ctx),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Ciclo não encontrado neste contexto.")
    return row


def _audit_state(
    conn: sqlite3.Connection,
    table: str,
    entity: str,
    *,
    context_id: str,
    status: str,
    previous: str | None = None,
) -> None:
    record_audit(
        conn,
        entity_type=table,
        entity_id=entity,
        action="CREATE" if previous is None else "UPDATE",
        before=None if previous is None else {"status": previous},
        after={"status": status, "context_id": context_id},
    )


def authorize_pix_auto(
    conn: sqlite3.Connection, *, context_id: str, creditor: str, max_cents: int | None = None
) -> dict[str, Any]:
    if not isinstance(creditor, str) or not creditor.strip() or len(creditor) > 200:
        raise PfoError("VALIDATION_ERROR", "Informe um credor de até 200 caracteres.")
    limit = _positive_cents(max_cents, "max_cents") if max_cents is not None else None
    entity, now = new_id("pixa"), now_utc_iso()
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        conn.execute(
            """
            INSERT INTO pix_auto_authorizations
                (id, context_id, creditor, max_cents, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'ATIVA', ?, ?)
            """,
            (entity, ctx, creditor.strip(), limit, now, now),
        )
        _audit_state(conn, "pix_auto_authorizations", entity, context_id=ctx, status="ATIVA")
        bump_db_revision(conn)
        return dict(_lookup_authorization(conn, ctx, entity))


def schedule_pix_auto_cycle(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    authorization_id: str,
    cycle_ref: str,
    scheduled_date: str,
    amount_cents: int,
    bill_id: str | None = None,
) -> dict[str, Any]:
    amount = _positive_cents(amount_cents, "amount_cents")
    scheduled = parse_iso_date(scheduled_date, field_name="scheduled_date").isoformat()
    ref = movement_reference(cycle_ref, "cycle_ref")
    if ref is None:
        raise PfoError("VALIDATION_ERROR", "Informe a referência do ciclo.")
    with transaction(conn, immediate=True):
        auth = _lookup_authorization(conn, context_id, authorization_id)
        ctx = str(auth["context_id"])
        existing = conn.execute(
            "SELECT * FROM pix_auto_cycles WHERE authorization_id = ? AND cycle_ref = ?",
            (authorization_id, ref),
        ).fetchall()
        if existing:
            row = existing[0]
            if (
                len(existing) != 1
                or row["amount_cents"] != amount
                or row["scheduled_date"] != scheduled
                or (bill_id is not None and row["bill_id"] != bill_id)
            ):
                raise PfoError(
                    "VALIDATION_ERROR", "A referência de ciclo já identifica outra cobrança."
                )
            return dict(row)
        if auth["status"] != "ATIVA":
            raise PfoError(
                "VALIDATION_ERROR", "A autorização não está ativa para agendar novos ciclos."
            )
        if auth["max_cents"] is not None and amount > auth["max_cents"]:
            raise PfoError("VALIDATION_ERROR", "Valor do ciclo excede o limite autorizado.")
        if bill_id is None:
            bill = create_bill(
                conn,
                context_id=ctx,
                direction="PAYABLE",
                description=f"Pix Automático: {auth['creditor']}",
                amount_cents=amount,
                due_date=scheduled,
                scheduled_payment_date=scheduled,
                category="PIX_AUTOMATICO",
            )
            bill_id = str(bill["id"])
        else:
            existing_bill = get_obligation(conn, ctx, bill_id)
            if (
                existing_bill["direction"] != "PAYABLE"
                or existing_bill["currency"] != "BRL"
                or existing_bill["amount_cents"] != amount
            ):
                raise PfoError(
                    "VALIDATION_ERROR",
                    "A obrigação vinculada não corresponde ao valor e à moeda do ciclo.",
                )
            if conn.execute(
                "SELECT id FROM pix_auto_cycles WHERE bill_id = ?", (bill_id,)
            ).fetchone():
                raise PfoError("VALIDATION_ERROR", "A obrigação já está vinculada a um ciclo.")
        entity, now = new_id("pixc"), now_utc_iso()
        conn.execute(
            """
            INSERT INTO pix_auto_cycles (id, authorization_id, bill_id, cycle_ref, scheduled_date,
                amount_cents, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'AGENDADO', ?, ?)
            """,
            (entity, authorization_id, bill_id, ref, scheduled, amount, now, now),
        )
        _audit_state(conn, "pix_auto_cycles", entity, context_id=ctx, status="AGENDADO")
        bump_db_revision(conn)
        return dict(_lookup_cycle(conn, ctx, entity))


def _update_cycle(conn: sqlite3.Connection, row: sqlite3.Row, context_id: str, status: str) -> bool:
    if row["status"] == status:
        return False
    conn.execute(
        "UPDATE pix_auto_cycles SET status = ?, updated_at = ? WHERE id = ?",
        (status, now_utc_iso(), row["id"]),
    )
    _audit_state(
        conn,
        "pix_auto_cycles",
        str(row["id"]),
        context_id=context_id,
        status=status,
        previous=str(row["status"]),
    )
    return True


def pay_cycle_adhoc(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    cycle_id: str,
    account_id: str,
    occurred_on: str | None = None,
    end_to_end_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        cycle = _lookup_cycle(conn, ctx, cycle_id)
        bill = get_obligation(conn, ctx, str(cycle["bill_id"]))
        when = occurred_on or today_in_tz(get_timezone(conn)).isoformat()
        settlement = reconcile_obligation_settlement(
            conn,
            context_id=ctx,
            bill_id=str(bill["id"]),
            account_id=account_id,
            amount_cents=int(cycle["amount_cents"]),
            occurred_on=when,
            end_to_end_id=end_to_end_id,
            idempotency_key=idempotency_key
            or (f"pix-adhoc:{cycle_id}" if not end_to_end_id else None),
        )
        if (
            cycle["status"] not in _PAID
            and settlement["bill_status"] == "PAGO"
            and _update_cycle(conn, cycle, ctx, "PAGO_AVULSO")
        ):
            bump_db_revision(conn)
        return {**dict(_lookup_cycle(conn, ctx, cycle_id)), "settlement": settlement}


def _attempt_time(conn: sqlite3.Connection, attempted_at: str | None) -> tuple[str, str]:
    value = now_utc_iso() if attempted_at is None else attempted_at
    if len(value) == 10:
        when = parse_iso_date(value, field_name="attempted_at").isoformat()
        return when, when
    timestamp = parse_utc_iso(value)
    return format_utc_iso(timestamp), timestamp.astimezone(
        ZoneInfo(get_timezone(conn))
    ).date().isoformat()


def record_pix_auto_attempt(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    cycle_id: str,
    attempt_number: int,
    status: str,
    attempted_at: str | None = None,
    account_id: str | None = None,
    end_to_end_id: str | None = None,
    refund_end_to_end_id: str | None = None,
    failure_reason: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    state = status.strip().upper()
    if (
        state not in _ATTEMPTS
        or type(attempt_number) is not int
        or not 1 <= attempt_number <= 2**31 - 1
    ):
        raise PfoError("VALIDATION_ERROR", "Estado ou número da tentativa inválido.")
    ext = movement_reference(end_to_end_id, "end_to_end_id")
    refund = movement_reference(refund_end_to_end_id, "refund_end_to_end_id")
    if refund is not None and state != "DEVOLVIDA":
        raise PfoError("VALIDATION_ERROR", "Identificador de devolução exige estado DEVOLVIDA.")
    if failure_reason is not None and (state != "FALHA" or len(failure_reason) > 500):
        raise PfoError(
            "VALIDATION_ERROR", "Motivo informado somente para falhas (até 500 caracteres)."
        )
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        cycle = _lookup_cycle(conn, ctx, cycle_id)
        prior = conn.execute(
            "SELECT * FROM pix_auto_attempts WHERE cycle_id = ? AND attempt_number = ?",
            (cycle_id, attempt_number),
        ).fetchall()
        if len(prior) > 1:
            raise PfoError("INTEGRITY_ERROR", "Número da tentativa duplicado para o ciclo.")
        previous = prior[0] if prior else None
        if previous is not None:
            current = previous["status"]
            if ext is not None and previous["end_to_end_id"] not in (None, ext):
                raise PfoError("VALIDATION_ERROR", "Tentativa já associada a outro movimento.")
            if current not in ("PENDENTE", state) and (current, state) != (
                "LIQUIDADA",
                "DEVOLVIDA",
            ):
                raise PfoError("VALIDATION_ERROR", "Transição de tentativa inválida.")
            if attempted_at is None and current == state:
                attempted_at = str(previous["attempted_at"])
            ext = ext or previous["end_to_end_id"]
        moment, day = _attempt_time(conn, attempted_at)
        settlement = None
        if state in ("LIQUIDADA", "DEVOLVIDA"):
            if account_id is None:
                raise PfoError(
                    "VALIDATION_ERROR", "Informe a conta do movimento efetivamente registrado."
                )
            if state == "DEVOLVIDA" and ext is None:
                raise PfoError("VALIDATION_ERROR", "Vincule a devolução ao end_to_end_id original.")
            event = ext if state == "LIQUIDADA" else refund
            settlement = reconcile_obligation_settlement(
                conn,
                context_id=ctx,
                bill_id=str(cycle["bill_id"]),
                account_id=account_id,
                amount_cents=int(cycle["amount_cents"]),
                occurred_on=day,
                movement_type="REFUND" if state == "DEVOLVIDA" else "SETTLEMENT",
                end_to_end_id=event,
                reverses_end_to_end_id=ext if state == "DEVOLVIDA" else None,
                idempotency_key=idempotency_key
                or f"pix-attempt:{cycle_id}:{attempt_number}:{state}",
            )
        changed = previous is None or any(
            previous[field] != value
            for field, value in (
                ("status", state),
                ("attempted_at", moment),
                ("end_to_end_id", ext),
                ("failure_reason", failure_reason),
            )
        )
        entity = new_id("pixt") if previous is None else str(previous["id"])
        if changed:
            conn.execute(
                """
                INSERT INTO pix_auto_attempts (id, cycle_id, attempt_number, attempted_at, status,
                    end_to_end_id, failure_reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET attempted_at = excluded.attempted_at,
                    status = excluded.status, end_to_end_id = excluded.end_to_end_id,
                    failure_reason = excluded.failure_reason
                """,
                (
                    entity,
                    cycle_id,
                    attempt_number,
                    moment,
                    state,
                    ext,
                    failure_reason,
                    now_utc_iso(),
                ),
            )
            _audit_state(
                conn,
                "pix_auto_attempts",
                entity,
                context_id=ctx,
                status=state,
                previous=str(previous["status"]) if previous is not None else None,
            )
        current_cycle_status = str(cycle["status"])
        updated = current_cycle_status
        if state == "LIQUIDADA" and settlement and settlement["bill_status"] == "PAGO":
            if current_cycle_status not in _PAID:
                updated = "PAGO_AUTOMATICO"
        elif state == "DEVOLVIDA" and settlement and settlement["bill_status"] != "PAGO":
            if current_cycle_status == "PAGO_AUTOMATICO":
                updated = "FALHOU"
        elif state == "FALHA" and current_cycle_status == "AGENDADO":
            updated = "FALHOU"
        elif state == "PENDENTE" and current_cycle_status == "FALHOU":
            auth = _lookup_authorization(conn, ctx, str(cycle["authorization_id"]))
            if auth["status"] == "ATIVA":
                updated = "AGENDADO"
        changed_cycle = _update_cycle(conn, cycle, ctx, updated)
        if changed or changed_cycle:
            bump_db_revision(conn)
        row = conn.execute("SELECT * FROM pix_auto_attempts WHERE id = ?", (entity,)).fetchone()
        return {**dict(row), "cycle_status": updated, "settlement": settlement}


def cancel_pix_auto(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    scope: str,
    authorization_id: str | None = None,
    cycle_id: str | None = None,
) -> dict[str, Any]:
    target = scope.strip().upper()
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        if target == "CYCLE" and cycle_id is not None and authorization_id is None:
            cycle = _lookup_cycle(conn, ctx, cycle_id)
            updated = str(cycle["status"]) if cycle["status"] in _PAID else "CANCELADO"
            if _update_cycle(conn, cycle, ctx, updated):
                bump_db_revision(conn)
            result = dict(_lookup_cycle(conn, ctx, cycle_id))
            auth = _lookup_authorization(conn, ctx, str(cycle["authorization_id"]))
            return {**result, "scope": target, "authorization_status": auth["status"]}
        if target == "AUTHORIZATION" and authorization_id is not None and cycle_id is None:
            auth = _lookup_authorization(conn, ctx, authorization_id)
            if auth["status"] != "CANCELADA":
                conn.execute(
                    "UPDATE pix_auto_authorizations SET status = 'CANCELADA', updated_at = ? WHERE id = ?",
                    (now_utc_iso(), authorization_id),
                )
                _audit_state(
                    conn,
                    "pix_auto_authorizations",
                    authorization_id,
                    context_id=ctx,
                    status="CANCELADA",
                    previous=str(auth["status"]),
                )
                bump_db_revision(conn)
            return {**dict(_lookup_authorization(conn, ctx, authorization_id)), "scope": target}
        raise PfoError(
            "VALIDATION_ERROR", "Informe o identificador correspondente ao escopo de cancelamento."
        )


def cycle_command(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    action: str = "schedule",
    authorization_id: str | None = None,
    cycle_ref: str | None = None,
    scheduled_date: str | None = None,
    amount_cents: int | None = None,
    bill_id: str | None = None,
    cycle_id: str | None = None,
    account_id: str | None = None,
    occurred_on: str | None = None,
    end_to_end_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    operation = action.strip().replace("_", "-").lower()
    if operation == "schedule":
        if (
            authorization_id is None
            or cycle_ref is None
            or scheduled_date is None
            or amount_cents is None
            or any(
                x is not None
                for x in (cycle_id, account_id, occurred_on, end_to_end_id, idempotency_key)
            )
        ):
            raise PfoError("VALIDATION_ERROR", "Campos incompatíveis com agendamento do ciclo.")
        return schedule_pix_auto_cycle(
            conn,
            context_id=context_id,
            authorization_id=authorization_id,
            cycle_ref=cycle_ref,
            scheduled_date=scheduled_date,
            amount_cents=amount_cents,
            bill_id=bill_id,
        )
    if operation == "pay-adhoc":
        if (
            cycle_id is None
            or account_id is None
            or any(
                x is not None
                for x in (authorization_id, cycle_ref, scheduled_date, amount_cents, bill_id)
            )
        ):
            raise PfoError("VALIDATION_ERROR", "Campos incompatíveis com pagamento avulso.")
        return pay_cycle_adhoc(
            conn,
            context_id=context_id,
            cycle_id=cycle_id,
            account_id=account_id,
            occurred_on=occurred_on,
            end_to_end_id=end_to_end_id,
            idempotency_key=idempotency_key,
        )
    raise PfoError("VALIDATION_ERROR", "Ação do ciclo inválida. Use schedule ou pay-adhoc.")
