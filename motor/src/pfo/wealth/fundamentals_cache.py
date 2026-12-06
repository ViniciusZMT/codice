"""Isolated cache of public fundamentals; URLs are provenance, never fetched here."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import unquote, urlsplit

from pfo.core.audit import record_audit
from pfo.core.clock import now_utc, parse_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import parse_decimal_rate
from pfo.storage.db import transaction
from pfo.wealth.instruments import get_instrument
from pfo.wealth.ledger import rebuild_positions
from pfo.wealth.research_sanitizer import PUBLIC_B3_TICKERS

_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", re.ASCII)
_TLD = re.compile(r"(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})\Z", re.ASCII)
_NUMERIC_METRICS = frozenset(
    {
        "lpa",
        "vpa",
        "dy_pct",
        "dy_5y_pct",
        "p_l",
        "p_vp",
        "expense_ratio_pct",
        "payout_pct",
        "avg_div_5y_decimal",
        "current_price_decimal",
        "roe_pct",
        "roic_pct",
        "net_margin_pct",
        "revenue_growth_pct",
        "ebitda_margin_pct",
        "ev_ebitda",
        "net_debt_ebitda",
        "market_cap_decimal",
    }
)
_METRIC_ALIASES = {
    "pl": "p_l",
    "pvp": "p_vp",
    "price_decimal": "current_price_decimal",
    "sector_name": "sector",
}
_OUTLIERS = {
    "dy_pct": (0, 100),
    "dy_5y_pct": (0, 100),
    "p_l": (None, 500),
    "p_vp": (None, 100),
    "expense_ratio_pct": (0, 10),
    "payout_pct": (0, 300),
}
_SECTORS = {
    "banco": "BANCOS",
    "bancos": "BANCOS",
    "energia": "ENERGIA",
    "energia eletrica": "ENERGIA",
    "energia_eletrica": "ENERGIA",
    "saneamento": "SANEAMENTO",
    "seguro": "SEGUROS",
    "seguros": "SEGUROS",
    "telecom": "TELECOMUNICACOES",
    "telecomunicacoes": "TELECOMUNICACOES",
    "tecnologia": "TECNOLOGIA",
    "mineracao": "MINERACAO",
    "industria": "INDUSTRIA",
    "consumo": "CONSUMO",
}
_QUERIES = (
    "{ticker} indicadores fundamentalistas lucro por ação valor patrimonial proventos",
    "{ticker} relações com investidores teses cartas públicas fatos relevantes",
)


def _invalid(message: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", message)


def _exact(value: object, field: str) -> Decimal:
    if isinstance(value, str) and (
        len(value) > 80
        or not re.fullmatch(r"[+-]?\d+(?:[.,]\d+)?(?:[Ee][+-]?\d+)?", value.strip(), re.ASCII)
    ):
        raise _invalid(f"Número decimal inválido em '{field}'.")
    result = parse_decimal_rate(value, field_name=field)
    exponent = result.as_tuple().exponent
    if not isinstance(exponent, int) or not -28 <= exponent <= 18 or abs(result.adjusted()) > 28:
        raise _invalid(f"Número fora da precisão suportada em '{field}'.")
    return result if result else Decimal(0)


def _metrics(values: object) -> dict[str, str]:
    if not isinstance(values, dict) or not 1 <= len(values) <= 40:
        raise _invalid("Informe um objeto não vazio de métricas públicas.")
    result: dict[str, str] = {}
    for field, value in values.items():
        if not isinstance(field, str) or len(field) > 40:
            raise _invalid("Identificador de métrica inválido.")
        key = field.lower().strip()
        key = _METRIC_ALIASES.get(key, key)
        if key in result:
            raise _invalid("Métrica duplicada após normalização.")
        if key in _NUMERIC_METRICS:
            result[key] = format(_exact(value, key), "f")
        elif key == "sector" and isinstance(value, str) and 1 <= len(value) <= 80:
            term = "".join(
                ch
                for ch in unicodedata.normalize("NFKD", value.strip().casefold())
                if not unicodedata.combining(ch)
            )
            result[key] = _SECTORS.get(term, "OUTROS")
        else:
            raise _invalid("Métrica pública não suportada ou setor inválido.")
    return result


def _anomalies(metrics: dict[str, str]) -> list[str]:
    alerts = []
    for name, (low, high) in _OUTLIERS.items():
        if name in metrics:
            number = Decimal(metrics[name])
            if (low is not None and number < low) or number > high:
                alerts.append(name)
    return sorted(alerts)


def _public_https(value: str) -> str:
    error = _invalid("source_url deve ser uma URL HTTPS pública válida, sem dados de acesso.")
    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or not value.isascii():
        raise error
    if any(c.isspace() or not c.isprintable() for c in value) or "\\" in value:
        raise error
    if re.search(r"%(?![0-9a-fA-F]{2})", value):
        raise error
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").removesuffix(".")
        port = parts.port
    except ValueError as exc:
        raise error from exc
    if (
        parts.scheme != "https"
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
        or parts.query
        or port not in (None, 443)
        or "." not in host
        or len(host) > 253
        or not _TLD.fullmatch(host.rsplit(".", 1)[1])
        or not all(_HOST_LABEL.fullmatch(label) for label in host.split("."))
        or host.endswith((".local", ".internal", ".localhost"))
    ):
        raise error
    # Inspect the normalized identifier only. This never resolves, fetches or follows URLs.
    path = parts.path
    try:
        for _ in range(6):
            decoded = unquote(path, errors="strict") if "%" in path else path
            if decoded == path:
                break
            path = decoded
    except UnicodeError as exc:
        raise error from exc
    if "%" in path or any(not c.isprintable() for c in path):
        raise error
    condensed = "".join(
        ch for ch in unicodedata.normalize("NFKD", f"{host}/{path}".lower()) if ch.isalnum()
    )
    b3_host = host == "b3.com.br" or host.endswith((".b3.com.br", ".bmfbovespa.com.br"))
    private_b3_path = b3_host and (
        host.split(".", 1)[0] in ("investidor", "cei", "areadoinvestidor")
        or "serieshistoricas" in condensed
    )
    if private_b3_path or any(marker in condensed for marker in ("cotahist", "areadoinvestidor")):
        raise _invalid("Área do Investidor e COTAHIST só admitem importação manual (BR-044).")
    return value


def _at(value: str | None, *, day_end: bool = False) -> datetime:
    if value is None:
        return now_utc()
    if not isinstance(value, str) or len(value) > 48:
        raise _invalid("Informe data ISO ou timestamp ISO-8601 com fuso horário.")
    try:
        if day_end and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return datetime.combine(date.fromisoformat(value), time.max, tzinfo=UTC)
        return parse_utc_iso(value)
    except (ValueError, OverflowError, PfoError) as exc:
        raise _invalid("Informe data ISO ou timestamp ISO-8601 com fuso horário.") from exc


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _snapshot_view(row: sqlite3.Row, at: datetime) -> dict[str, Any]:
    metrics = json.loads(row["metrics_json"])
    return {
        "instrument_id": row["instrument_id"],
        "metrics": metrics,
        "source_name": row["source_name"],
        "source_url": row["source_url"],
        "fetched_at": row["fetched_at"],
        "expires_at": row["expires_at"],
        "is_expired": at >= _at(row["expires_at"]),
        "status": row["anomaly_status"],
        "anomaly_status": row["anomaly_status"],
        "anomalies": _anomalies(metrics),
    }


def ingest_fundamentals(
    conn: sqlite3.Connection,
    *,
    instrument_id: str,
    metrics: dict[str, Any],
    source_name: str,
    source_url: str,
    fetched_at: str | None = None,
    ttl_hours: int = 168,
) -> dict[str, Any]:
    """Cache exact inputs, auditing only operational metadata, never financial facts."""
    if (
        not isinstance(source_name, str)
        or not (1 <= len(source_name.strip()) <= 160)
        or not source_name.isprintable()
    ):
        raise _invalid("Informe um nome público e não vazio para source_name.")
    normalized = _metrics(metrics)
    source = _public_https(source_url)
    if type(ttl_hours) is not int or not 1 <= ttl_hours <= 24 * 365:
        raise _invalid("ttl_hours deve ser inteiro de 1 a 8760.")
    captured = _at(fetched_at)
    try:
        expires = captured + timedelta(hours=ttl_hours)
    except OverflowError as exc:
        raise _invalid("TTL excede o intervalo suportado.") from exc
    state = "ANOMALY_CHECK_REQUIRED" if _anomalies(normalized) else "OK"
    when = _iso(captured)
    with transaction(conn, immediate=True):
        asset = get_instrument(conn, instrument_id=instrument_id)["id"]
        previous = conn.execute(
            "SELECT anomaly_status FROM asset_fundamentals_cache WHERE instrument_id = ? AND fetched_at = ?",
            (asset, when),
        ).fetchone()
        row = conn.execute(
            """
            INSERT INTO asset_fundamentals_cache
                (instrument_id, metrics_json, source_name, source_url, fetched_at, expires_at, anomaly_status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (instrument_id, fetched_at) DO UPDATE SET
                metrics_json = excluded.metrics_json, source_name = excluded.source_name,
                source_url = excluded.source_url, expires_at = excluded.expires_at,
                anomaly_status = excluded.anomaly_status
            RETURNING *
            """,
            (
                asset,
                json.dumps(normalized, sort_keys=True),
                source_name.strip(),
                source,
                when,
                _iso(expires),
                state,
            ),
        ).fetchone()
        record_audit(
            conn,
            entity_type="asset_fundamentals_cache",
            entity_id=asset,
            action="CACHE_INGEST",
            before=dict(previous) if previous else None,
            after={"fetched_at": when, "expires_at": _iso(expires), "anomaly_status": state},
        )
        return _snapshot_view(row, now_utc())


def _as_of_snapshot(conn: sqlite3.Connection, asset: str, at: datetime) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM asset_fundamentals_cache WHERE instrument_id = ? AND fetched_at <= ? ORDER BY fetched_at DESC LIMIT 1",
        (asset, _iso(at)),
    ).fetchone()
    return _snapshot_view(row, at) if row is not None else None


def get_fundamentals(
    conn: sqlite3.Connection,
    *,
    instrument_id: str,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Return the most recent known public snapshot at the cutoff, even if expired."""
    at = _at(as_of, day_end=True)
    with transaction(conn):
        asset = get_instrument(conn, instrument_id=instrument_id)["id"]
        result = _as_of_snapshot(conn, asset, at)
        if result is None:
            raise PfoError("NOT_FOUND", "Não há snapshot de fundamentos no recorte solicitado.")
        return result


def build_fundamentals_research_queries(
    conn: sqlite3.Connection,
    *,
    context_id: str,
) -> dict[str, Any]:
    """Use only exact public B3 identifiers and fixed phrases, with no network access."""
    with transaction(conn):
        context = require_active_context(conn, context_id)
        cutoff = now_utc().date().isoformat()
        holdings = rebuild_positions(conn, context_id=context, as_of_date=cutoff)["positions"]
        assets = {
            position["instrument_id"] for position in holdings if position["qty_decimal"] != "0"
        }
        tickers = {
            row["ticker"].upper()
            for row in conn.execute(
                "SELECT instrument_id, ticker FROM instrument_aliases WHERE valid_from <= ? AND (valid_to IS NULL OR valid_to >= ?)",
                (cutoff, cutoff),
            )
            if row["instrument_id"] in assets
            and row["ticker"].isascii()
            and row["ticker"].upper() in PUBLIC_B3_TICKERS
        }
        return {
            "suggested_queries": [
                template.format(ticker=ticker)
                for ticker in sorted(tickers)
                for template in _QUERIES
            ],
            "privacy_guarantee": "Somente códigos do catálogo público e frases fixas, sem dados do titular ou da posição (BR-017).",
        }
