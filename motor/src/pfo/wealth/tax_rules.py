"""Versioned PF tax parameters and separate loss / IRRF ledgers (ADR-013)."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date
from typing import Any, NoReturn

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import format_utc_iso, now_utc_iso, parse_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import parse_decimal_rate, validate_cents
from pfo.storage.db import transaction

CONFIRMED = "CONFIRMED"
DRAFT_PENDING_REGULATION = "DRAFT_PENDING_REGULATION"
LOSS_BUCKET_TYPES = frozenset({"SWING_ACTIONS", "DAY_TRADE", "FII"})
_REGULATION_STATUSES = frozenset({CONFIRMED, DRAFT_PENDING_REGULATION})
_SQLITE_MIN = -(1 << 63)
_SQLITE_MAX = (1 << 63) - 1
_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_MONTH = re.compile(r"[0-9]{4}-[0-9]{2}")


def _invalid(message: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", message)


def _pf(conn: sqlite3.Connection, context_id: str) -> str:
    context = require_active_context(conn, context_id)
    if context != "PF":
        raise _invalid("As regras e os registros fiscais deste módulo são exclusivos de PF.")
    return context


def _code(value: str, label: str) -> str:
    normalized = value.strip().upper() if isinstance(value, str) else ""
    if _CODE.fullmatch(normalized) is None:
        raise _invalid(f"Código inválido para {label}.")
    return normalized


def _text(value: str, label: str, *, limit: int) -> str:
    normalized = value.strip() if isinstance(value, str) else ""
    if not normalized or len(normalized) > limit or any(ord(ch) < 32 for ch in normalized):
        raise _invalid(f"Texto inválido para {label}.")
    return normalized


def _day(value: str, label: str) -> str:
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise _invalid(f"Data inválida para {label}; use AAAA-MM-DD.")


def _month(value: str) -> str:
    if not isinstance(value, str) or _MONTH.fullmatch(value) is None:
        raise _invalid("Competência inválida; use AAAA-MM.")
    _day(f"{value}-01", "competência")
    return value


def _cents(value: object, label: str, *, signed: bool = False) -> int:
    amount = validate_cents(value, field_name=label, allow_negative=signed)
    if not _SQLITE_MIN <= amount <= _SQLITE_MAX:
        raise _invalid(f"{label} fora da faixa de centavos suportada.")
    return amount


def _check_params(value: Any, *, depth: int = 0) -> None:
    if depth > 16:
        raise _invalid("Parâmetros fiscais muito aninhados.")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise _invalid("Chaves de parâmetros fiscais devem ser texto.")
            if key.endswith("_cents"):
                _cents(item, key, signed=True)
            if key.endswith("_decimal"):
                if not isinstance(item, str) or len(item) > 64:
                    raise _invalid(f"{key} deve ser uma string decimal exata.")
                dec = parse_decimal_rate(item, field_name=key)
                if key.endswith("rate_decimal") and not 0 <= dec <= 1:
                    raise _invalid(f"{key} deve ser uma taxa entre zero e um.")
            _check_params(item, depth=depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_params(item, depth=depth + 1)
    elif value is not None and type(value) not in (bool, int, str):
        raise _invalid("Parâmetros fiscais devem ser JSON exato, sem números fracionários nativos.")


def _unsafe_json_number(_: str) -> NoReturn:
    raise PfoError("INTEGRITY_ERROR", "Parâmetro fiscal persistido não usa formato exato.")


def _rule_view(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["params"] = json.loads(
        row["params_json"], parse_float=_unsafe_json_number, parse_constant=_unsafe_json_number
    )
    return result


def list_tax_rules(
    conn: sqlite3.Connection,
    *,
    context_id: str = "PF",
    asset_scope: str | None = None,
    trigger_event: str | None = None,
    effective_on: str | None = None,
    include_drafts: bool = True,
) -> list[dict[str, Any]]:
    """List all versions or the effective version per scope and taxable event."""
    context = _pf(conn, context_id)
    asset = _code(asset_scope, "asset_scope") if asset_scope is not None else None
    event = _code(trigger_event, "trigger_event") if trigger_event is not None else None
    day = _day(effective_on, "effective_on") if effective_on is not None else None
    if type(include_drafts) is not bool:
        raise _invalid("include_drafts deve ser booleano.")
    if day is None:
        rows = conn.execute(
            """
            SELECT * FROM tax_rules_effective_from
            WHERE context_id = :context AND (:asset IS NULL OR asset_scope = :asset)
              AND (:event IS NULL OR trigger_event = :event)
              AND (:drafts OR regulation_status = 'CONFIRMED')
            ORDER BY asset_scope, trigger_event, effective_from, published_at, version, id
            """,
            {"context": context, "asset": asset, "event": event, "drafts": include_drafts},
        )
    else:
        # Once supplanted, a prior open interval doesn't revive on expiry of its successor.
        # Likewise, filtering drafts cannot silently resurrect a superseded confirmed rule.
        rows = conn.execute(
            """
            SELECT id, version, asset_scope, context_id, effective_from, effective_to,
                   trigger_event, legal_ref, regulation_status, params_json, published_at
            FROM (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY asset_scope, trigger_event
                    ORDER BY effective_from DESC, (regulation_status = 'CONFIRMED') DESC,
                             published_at DESC, version DESC, id DESC
                ) AS rank
                FROM tax_rules_effective_from
                WHERE context_id = :context AND effective_from <= :day
                  AND (:asset IS NULL OR asset_scope = :asset)
                  AND (:event IS NULL OR trigger_event = :event)
            )
            WHERE rank = 1 AND (effective_to IS NULL OR :day <= effective_to)
              AND (:drafts OR regulation_status = 'CONFIRMED')
            ORDER BY asset_scope, trigger_event
            """,
            {
                "context": context,
                "asset": asset,
                "event": event,
                "day": day,
                "drafts": include_drafts,
            },
        )
    return [_rule_view(row) for row in rows]


def resolve_tax_rule(
    conn: sqlite3.Connection,
    *,
    asset_scope: str,
    trigger_event: str,
    fact_date: str,
    context_id: str = "PF",
) -> dict[str, Any] | None:
    """Resolve by fact date. A visible draft is not authorization to apply its rate."""
    rows = list_tax_rules(
        conn,
        context_id=context_id,
        asset_scope=_code(asset_scope, "asset_scope"),
        trigger_event=_code(trigger_event, "trigger_event"),
        effective_on=_day(fact_date, "fact_date"),
    )
    return rows[0] if rows else None


def register_tax_rule(
    conn: sqlite3.Connection,
    *,
    version: str,
    asset_scope: str,
    effective_from: str,
    trigger_event: str,
    legal_ref: str,
    params: dict[str, Any],
    context_id: str = "PF",
    effective_to: str | None = None,
    regulation_status: str = CONFIRMED,
    published_at: str | None = None,
) -> dict[str, Any]:
    """Append a new effective rule without updating any historical row or closing."""
    start = _day(effective_from, "effective_from")
    end = _day(effective_to, "effective_to") if effective_to is not None else None
    status = _code(regulation_status, "regulation_status")
    if (end is not None and end < start) or status not in _REGULATION_STATUSES:
        raise _invalid("Vigência ou situação regulatória inválida.")
    if not isinstance(params, dict):
        raise _invalid("params deve ser um objeto JSON.")
    safe_params = dict(params)
    if status == DRAFT_PENDING_REGULATION:
        safe_params["status_flag"] = DRAFT_PENDING_REGULATION
    elif safe_params.get("status_flag") == DRAFT_PENDING_REGULATION:
        raise _invalid("Regra confirmada não pode conter flag de regulamentação pendente.")
    _check_params(safe_params)
    params_json = json.dumps(safe_params, ensure_ascii=False, sort_keys=True)
    if len(params_json) > 65_536:
        raise _invalid("Parâmetros fiscais acima do limite.")
    stamp = (
        format_utc_iso(parse_utc_iso(published_at)) if published_at is not None else now_utc_iso()
    )
    version = _text(version, "version", limit=80)
    asset = _code(asset_scope, "asset_scope")
    event = _code(trigger_event, "trigger_event")
    reference = _text(legal_ref, "legal_ref", limit=500)
    with transaction(conn, immediate=True):
        context = _pf(conn, context_id)
        previous = conn.execute(
            """
            SELECT * FROM tax_rules_effective_from
            WHERE context_id = ? AND asset_scope = ? AND trigger_event = ?
            ORDER BY effective_from DESC, (regulation_status = 'CONFIRMED') DESC,
                     published_at DESC, version DESC, id DESC LIMIT 1
            """,
            (context, asset, event),
        ).fetchone()
        if previous is not None:
            same_day = previous["effective_from"] == start
            if same_day and previous["version"] == version:
                old = _rule_view(previous)
                if (
                    old["effective_to"] == end
                    and old["regulation_status"] == status
                    and old["legal_ref"] == reference
                    and old["params"] == safe_params
                    and (published_at is None or old["published_at"] == stamp)
                ):
                    return old
                raise _invalid("Versão fiscal já registrada com outros parâmetros.")
            if start < previous["effective_from"] or (
                same_day
                and not (
                    previous["regulation_status"] == DRAFT_PENDING_REGULATION
                    and status == CONFIRMED
                )
            ):
                raise _invalid("Uma regra nova não pode reescrever o histórico de vigências.")
        rule_id = new_id("tax_rule")
        conn.execute(
            """
            INSERT INTO tax_rules_effective_from (
                id, version, asset_scope, context_id, effective_from, effective_to, trigger_event,
                legal_ref, regulation_status, params_json, published_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rule_id,
                version,
                asset,
                context,
                start,
                end,
                event,
                reference,
                status,
                params_json,
                stamp,
            ),
        )
        new_row = conn.execute(
            "SELECT * FROM tax_rules_effective_from WHERE id = ?", (rule_id,)
        ).fetchone()
        result = _rule_view(new_row)
        record_audit(
            conn,
            entity_type="tax_rules_effective_from",
            entity_id=rule_id,
            action="CREATE",
            before=None,
            after={key: value for key, value in result.items() if key != "params_json"},
        )
        return result


def _bucket_type(value: str) -> str:
    bucket = _code(value, "bucket_type")
    if bucket not in LOSS_BUCKET_TYPES:
        raise _invalid("Use uma cesta SWING_ACTIONS, DAY_TRADE ou FII.")
    return bucket


def record_loss_bucket(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    bucket_type: str,
    month_ref: str,
    opening_cents: int,
    delta_cents: int,
    closing_cents: int,
) -> dict[str, Any]:
    """Append one month for one basket, carrying only that basket's prior closing."""
    bucket = _bucket_type(bucket_type)
    month = _month(month_ref)
    opening = _cents(opening_cents, "opening_cents")
    delta = _cents(delta_cents, "delta_cents", signed=True)
    closing = _cents(closing_cents, "closing_cents")
    if closing != opening + delta:
        raise _invalid("Fechamento da cesta deve ser igual à abertura mais o delta.")

    with transaction(conn, immediate=True):
        context = _pf(conn, context_id)
        same = conn.execute(
            """
            SELECT * FROM loss_carryforward_buckets
            WHERE context_id = ? AND bucket_type = ? AND month_ref = ?
            """,
            (context, bucket, month),
        ).fetchone()
        if same is not None:
            if (same["opening_cents"], same["delta_cents"], same["closing_cents"]) == (
                opening,
                delta,
                closing,
            ):
                return dict(same)
            raise _invalid("A competência desta cesta já está registrada com outros valores.")
        previous = conn.execute(
            """
            SELECT month_ref, closing_cents FROM loss_carryforward_buckets
            WHERE context_id = ? AND bucket_type = ? ORDER BY month_ref DESC LIMIT 1
            """,
            (context, bucket),
        ).fetchone()
        if previous is not None and (
            month <= previous["month_ref"] or opening != previous["closing_cents"]
        ):
            raise _invalid("A abertura deve seguir o último fechamento da mesma cesta.")
        bucket_id = new_id("tax_loss")
        result = {
            "id": bucket_id,
            "context_id": context,
            "bucket_type": bucket,
            "month_ref": month,
            "opening_cents": opening,
            "delta_cents": delta,
            "closing_cents": closing,
            "created_at": now_utc_iso(),
        }
        conn.execute(
            """
            INSERT INTO loss_carryforward_buckets (
                id, context_id, bucket_type, month_ref, opening_cents, delta_cents, closing_cents,
                created_at
            ) VALUES (
                :id, :context_id, :bucket_type, :month_ref, :opening_cents, :delta_cents,
                :closing_cents, :created_at
            )
            """,
            result,
        )
        record_audit(
            conn,
            entity_type="loss_carryforward_buckets",
            entity_id=bucket_id,
            action="CREATE",
            before=None,
            after=result,
        )
        return result


def get_loss_buckets(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    bucket_type: str | None = None,
    up_to_month: str | None = None,
) -> list[dict[str, Any]]:
    context = _pf(conn, context_id)
    bucket = _bucket_type(bucket_type) if bucket_type is not None else None
    month = _month(up_to_month) if up_to_month is not None else None
    rows = conn.execute(
        """
        SELECT * FROM loss_carryforward_buckets
        WHERE context_id = :context AND (:bucket IS NULL OR bucket_type = :bucket)
          AND (:month IS NULL OR month_ref <= :month)
        ORDER BY month_ref, bucket_type
        """,
        {"context": context, "bucket": bucket, "month": month},
    )
    return [dict(row) for row in rows]


def manage_loss_buckets(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    action: str = "list",
    month_ref: str | None = None,
    bucket_type: str | None = None,
    opening_cents: int | None = None,
) -> list[dict[str, Any]] | dict[str, Any]:
    """CLI boundary. Operators can seed an opening balance, not alter a monthly close."""
    if action == "seed-opening":
        if month_ref is None or bucket_type is None or opening_cents is None:
            raise _invalid("seed-opening exige bucket_type, month_ref e opening_cents.")
        return record_loss_bucket(
            conn,
            context_id=context_id,
            bucket_type=bucket_type,
            month_ref=month_ref,
            opening_cents=opening_cents,
            delta_cents=0,
            closing_cents=opening_cents,
        )
    if action != "list" or opening_cents is not None:
        raise _invalid("Use action=list ou action=seed-opening.")
    return get_loss_buckets(
        conn, context_id=context_id, bucket_type=bucket_type, up_to_month=month_ref
    )


def _credit_view(data: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    return {**dict(data), "available_cents": data["amount_cents"] - data["consumed_cents"]}


def record_irrf_credit(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    month_ref: str,
    amount_cents: int,
    source_event_id: str | None = None,
) -> dict[str, Any]:
    """Insert actual withholding, idempotently when there is a source event."""
    month = _month(month_ref)
    amount = _cents(amount_cents, "amount_cents")
    event_id = (
        _text(source_event_id, "source_event_id", limit=128)
        if source_event_id is not None
        else None
    )
    with transaction(conn, immediate=True):
        context = _pf(conn, context_id)
        if event_id is not None:
            event = conn.execute(
                "SELECT 1 FROM investment_events WHERE id = ? AND context_id = ?",
                (event_id, context),
            ).fetchone()
            if event is None:
                raise PfoError(
                    "NOT_FOUND", "Evento de origem do crédito não localizado no contexto."
                )
            existing = conn.execute(
                "SELECT * FROM irrf_credits_ledger WHERE source_event_id = ? AND context_id = ?",
                (event_id, context),
            ).fetchone()
            if existing is not None:
                if existing["month_ref"] == month and existing["amount_cents"] == amount:
                    return _credit_view(existing)
                raise _invalid("Evento de origem já registrado com outra competência ou valor.")
        credit_id = new_id("tax_irrf")
        result = {
            "id": credit_id,
            "context_id": context,
            "month_ref": month,
            "source_event_id": event_id,
            "amount_cents": amount,
            "consumed_cents": 0,
            "created_at": now_utc_iso(),
        }
        conn.execute(
            """
            INSERT INTO irrf_credits_ledger (
                id, context_id, month_ref, source_event_id, amount_cents, consumed_cents, created_at
            ) VALUES (
                :id, :context_id, :month_ref, :source_event_id, :amount_cents, :consumed_cents,
                :created_at
            )
            """,
            result,
        )
        record_audit(
            conn,
            entity_type="irrf_credits_ledger",
            entity_id=credit_id,
            action="CREATE",
            before=None,
            after=result,
        )
        return _credit_view(result)


def get_irrf_credits(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    month_ref: str | None = None,
    only_available: bool = False,
) -> list[dict[str, Any]]:
    context = _pf(conn, context_id)
    month = _month(month_ref) if month_ref is not None else None
    if type(only_available) is not bool:
        raise _invalid("only_available deve ser booleano.")
    rows = conn.execute(
        """
        SELECT * FROM irrf_credits_ledger
        WHERE context_id = :context AND (:month IS NULL OR month_ref = :month)
          AND (NOT :available OR consumed_cents < amount_cents)
        ORDER BY month_ref, created_at, id
        """,
        {"context": context, "month": month, "available": only_available},
    )
    return [_credit_view(row) for row in rows]


def consume_irrf_credits(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    month_ref: str,
    amount_cents: int,
    credit_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Consume existing credits oldest first, never from a future competence.

    Selection by tax modality/eligibility belongs to the caller of this ledger service.
    Pass credit_ids to constrain allocation to its eligible set. This service does not
    calculate tax or write a closing.
    """
    month = _month(month_ref)
    requested = _cents(amount_cents, "amount_cents")
    if credit_ids is not None and not isinstance(credit_ids, list):
        raise _invalid("credit_ids deve ser uma lista.")
    selected = (
        {_text(credit_id, "credit_ids", limit=128) for credit_id in credit_ids}
        if credit_ids is not None
        else None
    )
    remaining = requested
    allocations: list[dict[str, Any]] = []
    with transaction(conn, immediate=True):
        context = _pf(conn, context_id)
        rows = conn.execute(
            """
            SELECT * FROM irrf_credits_ledger WHERE context_id = ? AND month_ref <= ?
            ORDER BY month_ref, created_at, id
            """,
            (context, month),
        ).fetchall()
        if selected is not None:
            rows = [row for row in rows if row["id"] in selected]
            if {row["id"] for row in rows} != selected:
                raise _invalid(
                    "Crédito selecionado não pertence ao contexto ou à competência elegível."
                )
        for row in rows:
            if remaining == 0:
                break
            applied = min(remaining, row["amount_cents"] - row["consumed_cents"])
            if applied == 0:
                continue
            before = dict(row)
            after = {**before, "consumed_cents": row["consumed_cents"] + applied}
            conn.execute(
                "UPDATE irrf_credits_ledger SET consumed_cents = ? WHERE id = ? AND context_id = ?",
                (after["consumed_cents"], row["id"], context),
            )
            record_audit(
                conn,
                entity_type="irrf_credits_ledger",
                entity_id=row["id"],
                action="CONSUME",
                before=before,
                after=after,
            )
            allocations.append(
                {
                    "credit_id": row["id"],
                    "source_event_id": row["source_event_id"],
                    "amount_cents": applied,
                }
            )
            remaining -= applied
    return {
        "context_id": context,
        "month_ref": month,
        "requested_cents": requested,
        "consumed_cents": requested - remaining,
        "remaining_cents": remaining,
        "allocations": allocations,
    }
