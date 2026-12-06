"""Exact local FX rates and two observed cash legs (FR-040, BR-033, NFR-019)."""

from __future__ import annotations

import sqlite3
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso, parse_iso_date, today_in_tz
from pfo.core.confirmation import compute_params_hash
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.idempotency import get_idempotent_result, save_idempotent_result
from pfo.core.money import parse_decimal_rate, validate_cents
from pfo.finance.accounts import normalize_currency
from pfo.storage.db import bump_db_revision, transaction

CURRENCY_SCALE = {"BRL": 2, "USD": 2, "EUR": 2, "GBP": 2}
MAX_SAFE_CENTS = 9_007_199_254_740_991
_RATE_TYPES = frozenset({"HISTORICAL", "VALUATION", "SCENARIO"})
_RATE_PRECISION = 30
_TRANSFER_COMMAND = "finance.fx.transfer"


def validate_safe_cents(
    value: object, *, field_name: str, allow_zero: bool = True, allow_negative: bool = False
) -> int:
    cents = validate_cents(
        value, field_name=field_name, allow_zero=allow_zero, allow_negative=allow_negative
    )
    if abs(cents) > MAX_SAFE_CENTS:
        raise PfoError(
            "VALIDATION_ERROR", f"Campo '{field_name}' acima da faixa segura em centavos."
        )
    return cents


def _decimal_rate(value: object) -> Decimal:
    if type(value) is int and abs(value) > MAX_SAFE_CENTS:
        raise PfoError("VALIDATION_ERROR", "Taxa cambial inteira acima da faixa segura.")
    if isinstance(value, str) and len(value) > 64:
        raise PfoError("VALIDATION_ERROR", "Taxa cambial decimal extensa demais.")
    rate = parse_decimal_rate(value)
    if rate <= 0:
        raise PfoError("VALIDATION_ERROR", "Taxa cambial deve ser positiva.")
    digits = rate.as_tuple().digits
    # Bound precision and exponent before entering fixed-point formatting/multiplication.
    if len(digits) > _RATE_PRECISION or not -18 <= rate.adjusted() <= 15:
        raise PfoError("VALIDATION_ERROR", "Taxa cambial decimal fora da faixa suportada.")
    return rate


def convert_cents(amount_cents: int, rate_decimal: str | int | Decimal) -> int:
    """Convert a signed amount between v2.1 currencies, which all use two decimal places."""
    amount = validate_safe_cents(amount_cents, field_name="amount_cents", allow_negative=True)
    rate = _decimal_rate(rate_decimal)
    with localcontext() as dc:
        dc.prec = _RATE_PRECISION + len(str(MAX_SAFE_CENTS))
        cents = int((Decimal(amount) * rate).to_integral_value(rounding=ROUND_HALF_EVEN))
    return validate_safe_cents(cents, field_name="converted_cents", allow_negative=True)


def _text(value: object, field: str, *, maximum: int = 160, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' deve ser texto.")
    clean = value.strip()
    if (
        len(clean) > maximum
        or (clean and not clean.isprintable())
        or (not clean and not allow_empty)
    ):
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' inválido.")
    return clean


def _read_rate(
    conn: sqlite3.Connection, *, pair: str, rate_type: str, day: str
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM fx_rates WHERE pair = ? AND rate_type = ? AND ref_date = ?",
        (pair, rate_type, day),
    ).fetchone()
    return dict(row) if row is not None else None


def set_fx_rate(
    conn: sqlite3.Connection,
    *,
    pair: str,
    rate_type: str,
    ref_date: str,
    rate_decimal: str | int | Decimal,
    source: str = "MANUAL",
    quality: str = "OFICIAL",
) -> dict[str, Any]:
    parts = _text(pair, "pair", maximum=7).upper().split("/")
    if (
        len(parts) != 2
        or any(currency not in CURRENCY_SCALE for currency in parts)
        or parts[0] == parts[1]
    ):
        raise PfoError(
            "VALIDATION_ERROR", "Par cambial inválido. Use duas moedas distintas, como USD/BRL."
        )
    canonical_pair = "/".join(parts)
    mode = _text(rate_type, "rate_type").upper()
    if mode not in _RATE_TYPES:
        raise PfoError("VALIDATION_ERROR", "Tipo de taxa cambial inválido.")
    rate = _decimal_rate(rate_decimal)
    # Keep stored scenario/valuation quotes compatible with Forecast and What-If readers.
    if mode != "HISTORICAL" and rate.adjusted() > 12:
        raise PfoError("VALIDATION_ERROR", "Taxa de avaliação ou cenário acima da faixa suportada.")
    rate_text = format(rate, "f")
    day = parse_iso_date(ref_date, field_name="ref_date").isoformat()
    origin = _text(source, "source")
    confidence = _text(quality, "quality")
    with transaction(conn, immediate=True):
        before = _read_rate(conn, pair=canonical_pair, rate_type=mode, day=day)
        rate_id = str(before["id"]) if before is not None else new_id("fx")
        now = now_utc_iso()
        conn.execute(
            """
            INSERT INTO fx_rates (id, pair, rate_type, ref_date, rate_decimal, source, quality, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(pair, rate_type, ref_date) DO UPDATE SET
                rate_decimal = excluded.rate_decimal, source = excluded.source, quality = excluded.quality
            """,
            (rate_id, canonical_pair, mode, day, rate_text, origin, confidence, now),
        )
        after = _read_rate(conn, pair=canonical_pair, rate_type=mode, day=day)
        assert after is not None
        record_audit(
            conn,
            entity_type="fx_rates",
            entity_id=rate_id,
            action="RATE_SET",
            before=before,
            after=after,
        )
        bump_db_revision(conn)
    return after


def _observed_rate(
    source_cents: int, dest_cents: int, source_currency: str, dest_currency: str
) -> str:
    with localcontext() as dc:
        dc.prec = _RATE_PRECISION
        dc.rounding = ROUND_HALF_EVEN
        source = Decimal(source_cents).scaleb(-CURRENCY_SCALE[source_currency])
        dest = Decimal(dest_cents).scaleb(-CURRENCY_SCALE[dest_currency])
        rate = format(source / dest, "f")
    whole, _, fraction = rate.partition(".")
    return f"{whole}.{fraction.ljust(2, '0')}"


def _account_currency(conn: sqlite3.Connection, *, context_id: str, account_id: str) -> str:
    row = conn.execute(
        "SELECT currency FROM accounts WHERE id = ? AND context_id = ? AND deleted_at IS NULL",
        (account_id, context_id),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Conta ativa não encontrada neste contexto.")
    return normalize_currency(row["currency"])


def _store_first_observation(
    conn: sqlite3.Connection, *, pair: str, day: str, rate: str, now: str
) -> bool:
    # The catalog has one slot per pair/type/day, but each ledger leg retains its own observed rate.
    cursor = conn.execute(
        """
        INSERT INTO fx_rates (id, pair, rate_type, ref_date, rate_decimal, source, quality, created_at)
        VALUES (?, ?, 'HISTORICAL', ?, ?, 'TRANSFER_OBSERVED', 'OBSERVADA', ?)
        ON CONFLICT(pair, rate_type, ref_date) DO NOTHING
        """,
        (new_id("fx"), pair, day, rate, now),
    )
    return cursor.rowcount == 1


def create_fx_transfer(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    source_account_id: str,
    dest_account_id: str,
    source_amount_cents: int,
    dest_amount_cents: int,
    iof_cents: int = 0,
    fee_cents: int = 0,
    source_date: str | None = None,
    dest_date: str | None = None,
    description: str = "",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Record an observed exchange without submitting a transfer to a bank."""
    src_id = _text(source_account_id, "source_account_id")
    dst_id = _text(dest_account_id, "dest_account_id")
    if src_id == dst_id:
        raise PfoError("VALIDATION_ERROR", "Contas de origem e destino devem ser distintas.")
    src = validate_safe_cents(
        source_amount_cents, field_name="source_amount_cents", allow_zero=False
    )
    dst = validate_safe_cents(dest_amount_cents, field_name="dest_amount_cents", allow_zero=False)
    iof = validate_safe_cents(iof_cents, field_name="iof_cents")
    fee = validate_safe_cents(fee_cents, field_name="fee_cents")
    total = validate_safe_cents(src + iof + fee, field_name="source_total_cents")
    desc = _text(description, "description", maximum=200, allow_empty=True)
    key = _text(idempotency_key, "idempotency_key") if idempotency_key is not None else None
    src_date = (
        parse_iso_date(source_date, field_name="source_date").isoformat()
        if source_date is not None
        else None
    )
    dst_date = (
        parse_iso_date(dest_date, field_name="dest_date").isoformat()
        if dest_date is not None
        else None
    )

    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        request_hash = compute_params_hash(
            {
                "context_id": ctx,
                "source_account_id": src_id,
                "dest_account_id": dst_id,
                "source_amount_cents": src,
                "dest_amount_cents": dst,
                "iof_cents": iof,
                "fee_cents": fee,
                "source_date": src_date,
                "dest_date": dst_date,
                "description": desc,
            }
        )
        if key is not None:
            cached = get_idempotent_result(conn, key=key, command=_TRANSFER_COMMAND)
            if cached is not None:
                if cached.get("params_hash") != request_hash:
                    raise PfoError(
                        "VALIDATION_ERROR", "Chave de idempotência já usada com outros dados."
                    )
                result: dict[str, Any] = cached["result"]
                return result

        src_ccy = _account_currency(conn, context_id=ctx, account_id=src_id)
        dst_ccy = _account_currency(conn, context_id=ctx, account_id=dst_id)
        if src_ccy == dst_ccy:
            raise PfoError(
                "VALIDATION_ERROR", "Para contas da mesma moeda, use finance transfer create."
            )
        source_day = src_date or today_in_tz(get_timezone(conn)).isoformat()
        dest_day = dst_date or source_day
        rate = _observed_rate(src, dst, src_ccy, dst_ccy)
        pair = f"{dst_ccy}/{src_ccy}"
        group = new_id("fxtr")
        transit = new_id("fxtransit") if source_day != dest_day else None
        out_id, in_id, now = new_id("tx"), new_id("tx"), now_utc_iso()
        tx_description = desc or f"Câmbio {src_ccy} → {dst_ccy}"
        conn.executemany(
            """
            INSERT INTO transactions (
                id, context_id, account_id, transfer_group_id, transfer_nature,
                description, category, amount_cents, occurred_on, currency,
                base_amount_cents, fx_rate_decimal, iof_cents, fee_cents, economic_event_type,
                transit_group_id, created_at
            )
            VALUES (?, ?, ?, ?, 'INTERNA', ?, 'TRANSFERENCIA', ?, ?, ?, ?, ?, ?, ?, 'TRANSFER', ?, ?)
            """,
            [
                (
                    out_id,
                    ctx,
                    src_id,
                    group,
                    tx_description,
                    -total,
                    source_day,
                    src_ccy,
                    -total if src_ccy == "BRL" else None,
                    rate,
                    iof,
                    fee,
                    transit,
                    now,
                ),
                (
                    in_id,
                    ctx,
                    dst_id,
                    group,
                    tx_description,
                    dst,
                    dest_day,
                    dst_ccy,
                    src,
                    rate,
                    0,
                    0,
                    transit,
                    now,
                ),
            ],
        )
        catalog_written = _store_first_observation(
            conn, pair=pair, day=source_day, rate=rate, now=now
        )
        result = {
            "context_id": ctx,
            "transfer_group_id": group,
            "transit_group_id": transit,
            "in_transit": transit is not None,
            "source_account_id": src_id,
            "dest_account_id": dst_id,
            "source_transaction_id": out_id,
            "dest_transaction_id": in_id,
            "source_currency": src_ccy,
            "dest_currency": dst_ccy,
            "source_date": source_day,
            "dest_date": dest_day,
            "source_amount_cents": src,
            "source_debit_cents": -total,
            "dest_amount_cents": dst,
            "iof_cents": iof,
            "fee_cents": fee,
            "pair": pair,
            "fx_rate_decimal": rate,
            "historical_catalog_written": catalog_written,
        }
        result["audit_id"] = record_audit(
            conn,
            entity_type="transactions",
            entity_id=out_id,
            action="FX_TRANSFER",
            before=None,
            after=result,
        )
        if key is not None:
            save_idempotent_result(
                conn,
                key=key,
                command=_TRANSFER_COMMAND,
                result={"params_hash": request_hash, "result": result},
            )
        bump_db_revision(conn)
    return result
