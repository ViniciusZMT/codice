"""Hybrid free market-data adapter (BCB SGS CDI/SELIC/IPCA) with strict timeout & offline fallback (FR-020, NFR-009)."""

from __future__ import annotations

import sqlite3
from typing import Any

import httpx

from pfo.core.clock import now_utc_iso
from pfo.core.money import parse_decimal_rate
from pfo.storage.db import transaction

BCB_SERIES_IDS: dict[str, int] = {
    "CDI": 12,
    "SELIC": 11,
    "IPCA": 433,
}

BCB_URL_TEMPLATE = (
    "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{series_id}/dados/ultimos/1?formato=json"
)


def _load_cache(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    rows = conn.execute(
        "SELECT indicator, value_decimal, source, fetched_at FROM market_cache ORDER BY indicator ASC"
    ).fetchall()
    return {
        str(r["indicator"]): {
            "value_decimal": str(r["value_decimal"]),
            "source": str(r["source"]),
            "fetched_at": str(r["fetched_at"]),
        }
        for r in rows
    }


def sync_market_indicators(
    conn: sqlite3.Connection,
    *,
    indicators: list[str] | None = None,
    timeout_seconds: float = 5.0,
    max_retries: int = 2,
    offline: bool = False,
    http_client: httpx.Client | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Fetch public BCB indicators with 5s timeout, max 2 retries, and instant SQLite cache fallback."""
    requested = [i.strip().upper() for i in (indicators or ["CDI", "SELIC", "IPCA"])]
    warnings: list[str] = []
    cache = _load_cache(conn)
    results: dict[str, dict[str, str]] = {}
    online_count = 0

    own_client = http_client is None and not offline
    client = httpx.Client(timeout=timeout_seconds) if own_client else http_client
    try:
        for ind in requested:
            series_id = BCB_SERIES_IDS.get(ind)
            if series_id is None:
                warnings.append(f"Indicador desconhecido ignorado: {ind}")
                continue
            if offline or client is None:
                if ind in cache:
                    results[ind] = {**cache[ind], "mode": "OFFLINE_CACHE"}
                else:
                    results[ind] = {
                        "value_decimal": "0",
                        "source": "OFFLINE_NO_CACHE",
                        "fetched_at": "",
                        "mode": "OFFLINE_EMPTY",
                    }
                continue

            url = BCB_URL_TEMPLATE.format(series_id=series_id)
            fetched_val: str | None = None
            last_err: str | None = None
            for _attempt in range(max_retries + 1):
                try:
                    resp = client.get(url)
                    resp.raise_for_status()
                    payload = resp.json()
                    if isinstance(payload, list) and payload and "valor" in payload[-1]:
                        dec = parse_decimal_rate(str(payload[-1]["valor"]), field_name=ind)
                        fetched_val = str(dec)
                        break
                    last_err = "Formato inesperado da resposta BCB"
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    last_err = str(exc)

            if fetched_val is not None:
                now = now_utc_iso()
                with transaction(conn, immediate=True):
                    conn.execute(
                        """
                        INSERT INTO market_cache (indicator, value_decimal, source, fetched_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(indicator) DO UPDATE SET
                            value_decimal = excluded.value_decimal,
                            source = excluded.source,
                            fetched_at = excluded.fetched_at
                        """,
                        (ind, fetched_val, f"BCB_SGS_{series_id}", now),
                    )
                results[ind] = {
                    "value_decimal": fetched_val,
                    "source": f"BCB_SGS_{series_id}",
                    "fetched_at": now,
                    "mode": "ONLINE",
                }
                online_count += 1
            else:
                warnings.append(f"Fallback offline ativado para {ind} (falha de rede: {last_err}).")
                if ind in cache:
                    results[ind] = {**cache[ind], "mode": "OFFLINE_CACHE"}
                else:
                    results[ind] = {
                        "value_decimal": "0",
                        "source": "OFFLINE_NO_CACHE",
                        "fetched_at": "",
                        "mode": "OFFLINE_EMPTY",
                    }
    finally:
        if own_client and client is not None:
            client.close()

    if offline:
        warnings.append("Modo offline ativo: utilizando última marcação/cache local (NFR-009).")

    latest_cached = max(
        (v["fetched_at"] for v in results.values() if v["fetched_at"]), default=None
    )
    mode = "ONLINE" if online_count == len(results) and results else "OFFLINE_FALLBACK"
    return (
        {
            "mode": mode,
            "indicators": results,
            "offline_cached_at": latest_cached,
        },
        warnings,
    )
