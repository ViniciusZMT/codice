"""Stable investment instruments, time-bounded aliases and scoped custody (FR-044)."""

from __future__ import annotations

import sqlite3
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc, now_utc_iso, parse_iso_date
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.finance.accounts import normalize_currency
from pfo.storage.db import transaction

_ASSET_CLASSES = frozenset(
    {
        "RENDA_FIXA_CDB",
        "RENDA_FIXA_LCI_LCA",
        "TESOURO_DIRETO",
        "ACOES",
        "ETF_ACOES",
        "ETF_EXTERIOR",
        "FIIS",
        "CRIPTO",
        "EXTERIOR",
        "PREVIDENCIA",
        "OUTROS",
    }
)
_TAX_REGIMES = frozenset(
    {
        "REGRESSIVO_RF",
        "ISENTO",
        "RENDA_VARIAVEL",
        "FII",
        "ETF_ACOES",
        "CRIPTO",
        "EXTERIOR",
        "PGBL",
        "VGBL",
        "PJ",
    }
)
_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def _text(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' exige um texto não vazio.")
    return value.strip()


def _choice(value: str, field: str, allowed: frozenset[str]) -> str:
    normalized = _text(value, field).upper()
    if normalized not in allowed:
        raise PfoError("VALIDATION_ERROR", f"Valor inválido no campo '{field}'.")
    return normalized


def _ticker(value: str) -> str:
    return _text(value, "ticker").translate(_ASCII_UPPER)


def create_instrument(
    conn: sqlite3.Connection,
    *,
    asset_class: str,
    name: str,
    issuer: str,
    tax_regime: str,
    currency: str = "BRL",
    conglomerate_id: str | None = None,
    fgc_eligible: bool = False,
) -> dict[str, Any]:
    """Create a catalog instrument. Its ID does not change when its ticker does."""
    asset = _choice(asset_class, "asset_class", _ASSET_CLASSES)
    tax = _choice(tax_regime, "tax_regime", _TAX_REGIMES)
    clean_name = _text(name, "name")
    clean_issuer = _text(issuer, "issuer")
    native = normalize_currency(currency)
    if type(fgc_eligible) is not bool:
        raise PfoError("VALIDATION_ERROR", "Campo 'fgc_eligible' exige um booleano.")
    conglomerate = (
        _text(conglomerate_id, "conglomerate_id") if conglomerate_id is not None else None
    )
    instrument_id = new_id("inst")
    with transaction(conn, immediate=True):
        if (
            conglomerate is not None
            and conn.execute(
                "SELECT 1 FROM financial_conglomerates WHERE id = ?", (conglomerate,)
            ).fetchone()
            is None
        ):
            raise PfoError("NOT_FOUND", "Conglomerado financeiro não encontrado.")
        conn.execute(
            """
            INSERT INTO instruments
                (id, asset_class, name, issuer, conglomerate_id, fgc_eligible,
                 currency, tax_regime, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                instrument_id,
                asset,
                clean_name,
                clean_issuer,
                conglomerate,
                int(fgc_eligible),
                native,
                tax,
                now_utc_iso(),
            ),
        )
        record_audit(
            conn,
            entity_type="instruments",
            entity_id=instrument_id,
            action="CREATE",
            before=None,
            after={"asset_class": asset, "currency": native, "tax_regime": tax},
        )
        return get_instrument(conn, instrument_id=instrument_id)


def get_instrument(conn: sqlite3.Connection, *, instrument_id: str) -> dict[str, Any]:
    """Retrieve a catalog record by its stable key."""
    key = _text(instrument_id, "instrument_id")
    row = conn.execute("SELECT * FROM instruments WHERE id = ?", (key,)).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Instrumento não encontrado.")
    return dict(row)


def list_instruments(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute("SELECT * FROM instruments ORDER BY name COLLATE NOCASE, id")
    ]


def add_instrument_alias(
    conn: sqlite3.Connection,
    *,
    instrument_id: str,
    ticker: str,
    valid_from: str,
    valid_to: str | None = None,
) -> dict[str, Any]:
    """Add a ticker over an inclusive window, without introducing ambiguity."""
    key = _text(instrument_id, "instrument_id")
    symbol = _ticker(ticker)
    start = parse_iso_date(valid_from, field_name="valid_from").isoformat()
    end = (
        parse_iso_date(valid_to, field_name="valid_to").isoformat()
        if valid_to is not None
        else None
    )
    if end is not None and end < start:
        raise PfoError("VALIDATION_ERROR", "'valid_to' deve ser igual ou posterior a 'valid_from'.")
    alias_id = new_id("alias")
    with transaction(conn, immediate=True):
        get_instrument(conn, instrument_id=key)
        overlap = conn.execute(
            """
            SELECT 1 FROM instrument_aliases
            WHERE ticker = ? AND valid_from <= ? AND (valid_to IS NULL OR valid_to >= ?)
            LIMIT 1
            """,
            (symbol, end or "9999-12-31", start),
        ).fetchone()
        if overlap is not None:
            raise PfoError(
                "AMBIGUOUS_TARGET", "Já existe alias para o ticker no período informado."
            )
        conn.execute(
            """
            INSERT INTO instrument_aliases (id, instrument_id, ticker, valid_from, valid_to)
            VALUES (?, ?, ?, ?, ?)
            """,
            (alias_id, key, symbol, start, end),
        )
        record_audit(
            conn,
            entity_type="instrument_aliases",
            entity_id=alias_id,
            action="CREATE",
            before=None,
            after={"instrument_id": key, "valid_from": start, "valid_to": end},
        )
    return {
        "id": alias_id,
        "instrument_id": key,
        "ticker": symbol,
        "valid_from": start,
        "valid_to": end,
    }


def resolve_instrument_by_ticker(
    conn: sqlite3.Connection, ticker: str, *, on_date: str | None = None
) -> dict[str, Any] | None:
    """Resolve the instrument on the given inclusive date (UTC today by default)."""
    symbol = _ticker(ticker)
    on = (
        parse_iso_date(on_date, field_name="on_date").isoformat()
        if on_date is not None
        else now_utc().date().isoformat()
    )
    rows = conn.execute(
        """
        SELECT DISTINCT instrument_id FROM instrument_aliases
        WHERE ticker = ? AND valid_from <= ? AND (valid_to IS NULL OR valid_to >= ?)
        LIMIT 2
        """,
        (symbol, on, on),
    ).fetchall()
    if len(rows) > 1:
        # A historical import can contain collisions without enough evidence to merge IDs.
        raise PfoError("AMBIGUOUS_TARGET", "Ticker aponta para mais de um instrumento nessa data.")
    if not rows:
        return None
    return get_instrument(conn, instrument_id=str(rows[0][0]))


def create_custody_account(
    conn: sqlite3.Connection, *, context_id: str, broker_name: str
) -> dict[str, Any]:
    """Create an active custody account for one PF/PJ context."""
    broker = _text(broker_name, "broker_name")
    custody_id = new_id("cust")
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        if (
            conn.execute(
                """
            SELECT 1 FROM custody_accounts
            WHERE context_id = ? AND broker_name = ? AND deleted_at IS NULL
            """,
                (ctx, broker),
            ).fetchone()
            is not None
        ):
            raise PfoError("VALIDATION_ERROR", "Já existe custódia ativa para esta instituição.")
        conn.execute(
            "INSERT INTO custody_accounts (id, context_id, broker_name, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (custody_id, ctx, broker, now, now),
        )
        record_audit(
            conn,
            entity_type="custody_accounts",
            entity_id=custody_id,
            action="CREATE",
            before=None,
            after={"context_id": ctx},
        )
    return {
        "id": custody_id,
        "context_id": ctx,
        "broker_name": broker,
        "deleted_at": None,
        "created_at": now,
        "updated_at": now,
    }


def list_custody_accounts(conn: sqlite3.Connection, *, context_id: str) -> list[dict[str, Any]]:
    ctx = require_active_context(conn, context_id)
    return [
        dict(row)
        for row in conn.execute(
            """
            SELECT * FROM custody_accounts WHERE context_id = ? AND deleted_at IS NULL
            ORDER BY broker_name, id
            """,
            (ctx,),
        )
    ]


def delete_custody_account(
    conn: sqlite3.Connection, *, context_id: str, custody_id: str
) -> dict[str, Any]:
    """Soft-delete the account without removing references from historical events."""
    key = _text(custody_id, "custody_id")
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        now = now_utc_iso()
        updated = conn.execute(
            """
            UPDATE custody_accounts SET deleted_at = ?, updated_at = ?
            WHERE context_id = ? AND id = ? AND deleted_at IS NULL
            RETURNING *
            """,
            (now, now, ctx, key),
        ).fetchone()
        if updated is None:
            raise PfoError("NOT_FOUND", "Conta de custódia não encontrada no contexto.")
        record_audit(
            conn,
            entity_type="custody_accounts",
            entity_id=key,
            action="SOFT_DELETE",
            before={"context_id": ctx, "deleted_at": None},
            after={"context_id": ctx, "deleted_at": now},
        )
        return dict(updated)
