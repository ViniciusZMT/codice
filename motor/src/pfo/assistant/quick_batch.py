"""ADR-052: atomic expense capture and integer impact, without online integrations."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from hashlib import sha256, sha512
from typing import Literal, NotRequired, TypedDict, cast

from pfo.core.clock import add_months, parse_iso_date
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.idempotency import get_idempotent_result, save_idempotent_result
from pfo.finance import accounts, bills, cards, envelopes
from pfo.finance.dti import month_bounds
from pfo.finance.fx import validate_safe_cents
from pfo.finance.parsers import detect_embedded_injection
from pfo.finance.rules import categorize_payload
from pfo.mail_guard.phishing_detector import detect_phishing
from pfo.storage.db import bump_db_revision, transaction
from pfo.storage.staging_store import create_staging_draft

MAX_BATCH_ITEMS = 50
_COMMAND = "finance.quick_batch"
_ACCOUNT_METHODS = frozenset({"DEBITO", "PIX", "DINHEIRO", "TRANSFERENCIA"})
_METHODS = _ACCOUNT_METHODS | {"CREDITO", "BOLETO"}
_REQUIRED = frozenset({"amount_cents", "date", "category", "payment_method", "description"})
_ALLOWED = _REQUIRED | {"account_id", "card_id", "currency"}
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

_Channel = Literal["CLI", "MCP"]
_Origin = Literal["MCP", "AUDIO"]
_EnvelopeStatus = Literal["OK", "ALERTA_80", "ALERTA_100", "SEM_ORCAMENTO", "SEM_ENVELOPE"]


class BatchImpact(TypedDict):
    reference_month: str
    category: str
    currency: str
    basis: str
    month_spent_before_cents: int
    batch_delta_cents: int
    month_total_cents: int
    envelope_id: str | None
    envelope_limit_cents: int | None
    envelope_pct: int | None
    envelope_status: _EnvelopeStatus
    avg_6m_status: Literal["OK", "INSUFFICIENT_HISTORY"]
    avg_6m_cents: int | None
    delta_vs_avg_6m_pct: int | None
    closed_months_count: int


class QuickBatchResult(TypedDict):
    batch_status: Literal["STAGED", "COMMITTED"]
    origin: NotRequired[_Origin]
    draft_ids: NotRequired[list[str]]
    created_ids: NotRequired[list[str]]
    items_count: int
    currency: str
    total_batch_cents: int
    impact_summary: list[BatchImpact]
    db_revision: int
    idempotent_replay: bool


@dataclass(frozen=True, slots=True)
class _Expense:
    amount_cents: int
    date: str
    category: str
    payment_method: str
    description: str
    account_id: str | None
    card_id: str | None
    currency: str

    def draft_payload(self, key: str) -> dict[str, object]:
        payload = {
            **asdict(self),
            "due_date": self.date,
            "direction": "PAYABLE",
            "manual_category_confirmed": True,
            "quick_batch_key": key,
        }
        return {name: value for name, value in payload.items() if value is not None}


def _invalid(field: str, message: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", message, details={"field": field})


def _bounded_text(value: object, field: str, limit: int) -> str:
    if (
        not isinstance(value, str)
        or len(value) > limit
        or not value.strip()
        or "\0" in value
        or any(unicodedata.category(char) == "Cs" for char in value)
    ):
        raise _invalid(field, f"Informe texto não vazio de até {limit} caracteres.")
    return value.strip()


def _optional_id(value: object, field: str) -> str | None:
    return None if value is None else _bounded_text(value, field, 200)


def _expense(value: object, index: int) -> _Expense:
    prefix = f"items[{index}]"
    if not isinstance(value, dict) or not _REQUIRED <= value.keys() <= _ALLOWED:
        raise _invalid(prefix, "Item de despesa inválido ou com campos não autorizados.")
    amount = validate_safe_cents(
        value["amount_cents"],
        field_name=f"{prefix}.amount_cents",
        allow_negative=False,
        allow_zero=False,
    )
    day_value = value["date"]
    if not isinstance(day_value, str) or not _DATE.fullmatch(day_value):
        raise _invalid(f"{prefix}.date", "Informe data no formato YYYY-MM-DD.")
    day = parse_iso_date(day_value, field_name=f"{prefix}.date").isoformat()
    month_bounds(day[:7])  # Reuse the envelope/card calendar range.
    category = _bounded_text(value["category"], f"{prefix}.category", 120).upper()
    if len(category) > 120:
        raise _invalid(f"{prefix}.category", "A categoria normalizada excede 120 caracteres.")
    method_value = value["payment_method"]
    if (
        not isinstance(method_value, str)
        or (method := method_value.strip().upper()) not in _METHODS
    ):
        raise _invalid(f"{prefix}.payment_method", "Meio de pagamento inválido.")
    account_id = _optional_id(value.get("account_id"), f"{prefix}.account_id")
    card_id = _optional_id(value.get("card_id"), f"{prefix}.card_id")
    if account_id is not None and method not in _ACCOUNT_METHODS:
        raise _invalid(f"{prefix}.account_id", "O meio de pagamento não aceita uma conta.")
    if card_id is not None and method != "CREDITO":
        raise _invalid(f"{prefix}.card_id", "O meio de pagamento não aceita um cartão.")
    raw_currency = value.get("currency", "BRL")
    if not isinstance(raw_currency, str):
        raise _invalid(f"{prefix}.currency", "Moeda inválida.")
    currency = accounts.normalize_currency(raw_currency)
    if card_id is not None and currency != "BRL":
        raise _invalid(f"{prefix}.currency", "O cartão local só registra compras em BRL.")
    return _Expense(
        amount,
        day,
        category,
        method,
        _bounded_text(value["description"], f"{prefix}.description", 200),
        account_id,
        card_id,
        currency,
    )


def _risk(payload: dict[str, object]) -> str:
    # Inspect human-provided narratives, not opaque internal identifiers or the replay key.
    text = "\n".join(str(payload[field]) for field in ("description", "category"))
    text = "".join(
        char for char in unicodedata.normalize("NFKC", text) if unicodedata.category(char) != "Cf"
    )
    verdict = detect_phishing(sender="mcp@local.invalid", subject="", body=text)
    if (
        verdict.prompt_injection_detected
        or detect_embedded_injection(text)
        or verdict.risk_level == "ALTO_GOLPE"
    ):
        raise PfoError("HIGH_RISK_BLOCKED", "Rascunho de alto risco.")
    return verdict.risk_level


def _check_card(conn: sqlite3.Connection, ctx: str, card_id: str) -> None:
    if (
        conn.execute(
            "SELECT 1 FROM credit_cards WHERE context_id = ? AND id = ? AND deleted_at IS NULL",
            (ctx, card_id),
        ).fetchone()
        is None
    ):
        raise PfoError("NOT_FOUND", "Cartão ativo não encontrado neste contexto.")


def _stage(conn: sqlite3.Connection, ctx: str, item: _Expense, key: str, origin: _Origin) -> str:
    payload = item.draft_payload(key)
    risk = _risk(payload)
    if item.card_id is not None:
        _check_card(conn, ctx, item.card_id)
    if item.account_id is not None:
        account = conn.execute(
            "SELECT currency FROM accounts WHERE context_id = ? AND id = ? AND deleted_at IS NULL",
            (ctx, item.account_id),
        ).fetchone()
        if account is None:
            raise PfoError("NOT_FOUND", "Conta ativa não encontrada neste contexto.")
        if account["currency"] != item.currency:
            raise _invalid("currency", "O item deve usar a moeda nativa da conta.")
    draft = create_staging_draft(
        conn,
        context_id=ctx,
        origin=origin,
        target_domain="FINANCE",
        payload=categorize_payload(conn, context_id=ctx, payload=payload),
        risk_level=risk,
        allow_mcp_origin=origin == "MCP",
    )
    return str(draft["id"])


def _commit(conn: sqlite3.Connection, ctx: str, item: _Expense) -> str:
    if item.card_id is not None:
        # create_purchase uses the card's context. Bind ownership before calling it.
        _check_card(conn, ctx, item.card_id)
        entity = cards.create_purchase(
            conn,
            card_id=item.card_id,
            installments_count=1,
            purchase_date=item.date,
            category=item.category,
            total_cents=item.amount_cents,
            description=item.description,
        )
    elif item.account_id is not None:
        entity = accounts.create_transaction(
            conn,
            context_id=ctx,
            account_id=item.account_id,
            amount_cents=-item.amount_cents,
            occurred_on=item.date,
            category=item.category,
            description=item.description,
            currency=item.currency,
        )
    else:
        entity = bills.create_bill(
            conn,
            context_id=ctx,
            direction="PAYABLE",
            due_date=item.date,
            amount_cents=item.amount_cents,
            category=item.category,
            description=item.description,
            currency=item.currency,
        )
    return str(entity["id"])


def _signed_pct(difference: int, divisor: int) -> int:
    sign = -1 if difference < 0 else 1
    return sign * ((abs(difference) * 100 + divisor // 2) // divisor)


def _projected_budget(total: int, limit: int | None) -> tuple[int | None, _EnvelopeStatus]:
    if limit is None:
        return None, "SEM_ENVELOPE"
    if limit == 0:
        return None, "SEM_ORCAMENTO"
    pct = (total * 100 + limit // 2) // limit
    if total >= limit:
        return pct, "ALERTA_100"
    if total * 100 >= limit * 80:
        return pct, "ALERTA_80"
    return pct, "OK"


def _earlier_months(start: date) -> list[str]:
    prior = [add_months(start, -offset) for offset in range(1, 7)]
    return [month.isoformat()[:7] for month in prior if month.year >= 1900]


def _impact_summary(
    conn: sqlite3.Connection, ctx: str, items: list[_Expense], currency: str
) -> list[BatchImpact]:
    # A group has one active BRL envelope at most in the output. When multiple exist,
    # keep the first in the established list_envelopes order (category/currency/basis/id).
    by_category: dict[str, dict[str, object]] = {}
    if currency == "BRL":
        cats = {item.category for item in items}
        for envelope in envelopes.list_envelopes(conn, context_id=ctx):
            category = str(envelope["category"])
            if envelope["currency"] == currency and category in cats:
                by_category.setdefault(category, envelope)
    deltas: dict[tuple[str, str], int] = defaultdict(int)
    for item in items:
        deltas[(item.date[:7], item.category)] += item.amount_cents

    cache: dict[tuple[str, str], int] = {}

    def spend(category: str, month: str) -> int:
        key = (category, month)
        if key not in cache:
            _, start, end = month_bounds(month)
            # The purchase basis is the default. Standalone bills do not count until
            # posted as spending; counting unpaid bills would double-count settlement.
            source = by_category.get(category) or {
                "context_id": ctx,
                "category": category,
                "currency": currency,
                "basis": "COMPETENCIA_COMPRA",
            }
            cache[key] = envelopes._spending(conn, source, month, start, end).net
        return cache[key]

    impacts: list[BatchImpact] = []
    for (month, category), delta in sorted(deltas.items()):
        selected = by_category.get(category)
        basis = "COMPETENCIA_COMPRA" if selected is None else str(selected["basis"])
        limit: int | None = None
        envelope_id = None
        if selected is not None:
            envelope_id = str(selected["id"])
            current = envelopes.get_envelope_status(
                conn,
                context_id=ctx,
                reference_month=month,
                envelope_id=envelope_id,
            )["envelopes"][0]
            limit = int(current["effective_limit_cents"])
            cache[(category, month)] = int(current["net_spent_cents"])
        before = spend(category, month)
        total = before + delta
        percent, budget_status = _projected_budget(total, limit)
        _, start, _ = month_bounds(month)
        closed = [
            value for prior in _earlier_months(start) if (value := spend(category, prior)) > 0
        ]
        avg = sum(closed) // len(closed) if len(closed) >= 2 else None
        impacts.append(
            {
                "reference_month": month,
                "category": category,
                "currency": currency,
                "basis": basis,
                "month_spent_before_cents": before,
                "batch_delta_cents": delta,
                "month_total_cents": total,
                "envelope_id": envelope_id,
                "envelope_limit_cents": limit,
                "envelope_pct": percent,
                "envelope_status": budget_status,
                "avg_6m_status": "OK" if avg is not None else "INSUFFICIENT_HISTORY",
                "avg_6m_cents": avg,
                "delta_vs_avg_6m_pct": None if avg is None else _signed_pct(total - avg, avg),
                "closed_months_count": len(closed),
            }
        )
    return impacts


def _fingerprint(
    ctx: str,
    items: list[_Expense],
    channel: _Channel,
    staged: bool,
    *,
    stage_only: bool | None = None,
) -> str:
    data: dict[str, object] = {
        "context_id": ctx,
        "items": [asdict(item) for item in items],
        "channel": channel,
        "staged": staged,
    }
    if stage_only is not None:
        data["stage_only"] = stage_only
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _storage_key(ctx: str, key: str) -> str:
    # This namespace is longer than the former 128-character user keys, so
    # a pre-hardening Quick Batch key cannot occupy a scoped slot.
    return f"{_COMMAND}:{ctx}:{sha512(key.encode()).hexdigest()}"


def _legacy_scoped_result(conn: sqlite3.Connection, ctx: str, key: str) -> object:
    # Old replies are still retryable, but SQLite exposes only an exact
    # command and owning profile. A legacy row in another profile is absent.
    row = conn.execute(
        """
        SELECT response_json FROM idempotency_keys
        WHERE key = ? AND command = ?
          AND CASE WHEN json_valid(response_json)
                   THEN json_extract(response_json, '$.context_id') END = ?
        """,
        (key, _COMMAND, ctx),
    ).fetchone()
    return None if row is None else json.loads(row["response_json"])


def _replay(
    conn: sqlite3.Connection, ctx: str, key: str, fingerprint: str
) -> QuickBatchResult | None:
    try:
        stored = get_idempotent_result(conn, key=key, command=_COMMAND)
    except PfoError as exc:
        if exc.code != "VALIDATION_ERROR":
            raise
        raise _invalid("idempotency_key", "Chave já usada em outra operação.") from exc
    return None if stored is None else _checked_replay(stored, ctx, fingerprint)


def _checked_replay(stored: object, ctx: str, fingerprint: str) -> QuickBatchResult:
    if not isinstance(stored, dict):
        raise PfoError("INTEGRITY_ERROR", "Resultado idempotente inválido.")
    if stored.get("context_id") != ctx or stored.get("request_hash") != fingerprint:
        raise _invalid("idempotency_key", "Chave já usada com um lote diferente.")
    result = stored.get("result")
    if not isinstance(result, dict):
        raise PfoError("INTEGRITY_ERROR", "Resultado idempotente inválido.")
    replay = cast(QuickBatchResult, result.copy())
    replay["idempotent_replay"] = True
    return replay


def run_quick_batch(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    items: object,
    idempotency_key: str,
    channel: _Channel = "CLI",
    stage_only: bool = False,
) -> QuickBatchResult:
    """Project the impact from the pre-write snapshot and atomically capture a batch.

    Channel is assigned by the caller's trusted transport, never by an MCP payload.
    Staging accepts BRL only until the human promotion path can preserve other currencies.
    """
    if channel not in ("CLI", "MCP") or not isinstance(stage_only, bool):
        raise _invalid("channel", "Canal ou modo de captura inválido.")
    staged = channel == "MCP" or stage_only
    key = _bounded_text(idempotency_key, "idempotency_key", 128)
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH_ITEMS:
        raise _invalid("items", f"Informe uma lista de 1 até {MAX_BATCH_ITEMS} despesas.")
    expenses = [_expense(value, index) for index, value in enumerate(items)]
    currency = expenses[0].currency
    if any(item.currency != currency for item in expenses):
        raise _invalid("currency", "Todas as despesas do lote devem usar a mesma moeda.")
    if staged and currency != "BRL":
        raise _invalid("currency", "A aprovação de rascunhos deste lote só preserva moeda BRL.")

    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        storage_key = _storage_key(ctx, key)
        fingerprint = _fingerprint(ctx, expenses, channel, staged, stage_only=stage_only)
        previous = _replay(conn, ctx, storage_key, fingerprint)
        if previous is not None:
            return previous
        legacy = _legacy_scoped_result(conn, ctx, key)
        if legacy is not None:
            # The legacy MCP adapter always used the default stage_only=False.
            # The old effective staging bit does not prove an explicit True.
            if channel == "MCP" and stage_only:
                raise _invalid("idempotency_key", "Chave já usada com um lote diferente.")
            return _checked_replay(legacy, ctx, _fingerprint(ctx, expenses, channel, staged))

        result: QuickBatchResult = {
            "batch_status": "STAGED" if staged else "COMMITTED",
            "items_count": len(expenses),
            "currency": currency,
            "total_batch_cents": sum(item.amount_cents for item in expenses),
            "impact_summary": _impact_summary(conn, ctx, expenses, currency),
            "db_revision": 0,
            "idempotent_replay": False,
        }
        if staged:
            origin: _Origin = "MCP" if channel == "MCP" else "AUDIO"
            result["origin"] = origin
            result["draft_ids"] = [_stage(conn, ctx, item, key, origin) for item in expenses]
        else:
            result["created_ids"] = [_commit(conn, ctx, item) for item in expenses]
        result["db_revision"] = bump_db_revision(conn)
        save_idempotent_result(
            conn,
            key=storage_key,
            command=_COMMAND,
            result={"context_id": ctx, "request_hash": fingerprint, "result": result},
        )
        return result
