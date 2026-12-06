"""Import local COTAHIST TXT records as MARKET_PRICE drafts, never market history."""

from __future__ import annotations

import io
import sqlite3
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from pfo.core.errors import PfoError
from pfo.wealth.importers import (
    MAX_ROWS,
    ImportResult,
    ImportRow,
    invalid,
    read_local_input,
    stage_rows,
    warn,
)
from pfo.wealth.importers.csv_canonical import normalize_ticker

_WIDTH = 245
_MAX_SCANNED_LINES = 125_000
_PRICES = (
    ("open_decimal", 56),
    ("high_decimal", 69),
    ("low_decimal", 82),
    ("average_decimal", 95),
    ("close_decimal", 108),
)


def _quote(line: bytes) -> dict[str, Any]:
    ticker = normalize_ticker(line[12:24].decode("latin-1"))
    raw_day = line[2:10]
    if not raw_day.isdigit() or not line[10:12].isdigit() or not line[24:27].isdigit():
        raise invalid("Data ou código de mercado COTAHIST inválido.")
    try:
        quote_day = date(int(raw_day[:4]), int(raw_day[4:6]), int(raw_day[6:8])).isoformat()
    except ValueError:
        raise invalid("Data de cotação COTAHIST inválida.") from None
    prices: dict[str, str] = {}
    for field, start in _PRICES:
        raw = line[start : start + 13]
        if not raw.isdigit():
            raise invalid("Preço COTAHIST inválido.")
        # COTAHIST PRE* fields are integer hundredths in the original file.
        units, cents = divmod(int(raw), 100)
        prices[field] = format(Decimal(f"{units}.{cents:02d}"), "f")
    return {
        "record_kind": "MARKET_PRICE",
        "ticker": ticker,
        "price_date": quote_day,
        **prices,
        "source": "COTAHIST_LOCAL",
        "bdi_code": line[10:12].decode("ascii"),
        "market_code": line[24:27].decode("ascii"),
        "short_name": line[27:39].decode("latin-1").strip(),
    }


def _parse(data: bytes, selected: set[str] | None) -> tuple[list[ImportRow], list[str]]:
    warnings: list[str] = []
    rows: list[ImportRow] = []
    for number, raw in enumerate(io.BytesIO(data), start=1):
        if number > _MAX_SCANNED_LINES:
            raise invalid("COTAHIST excede o limite de linhas.")
        line = raw.removesuffix(b"\n").removesuffix(b"\r")
        if not line:
            continue
        location = f"Linha {number}"
        if len(line) != _WIDTH:
            warn(warnings, f"{location}: registro COTAHIST deve ter 245 bytes.")
            continue
        kind = line[:2]
        if kind in {b"00", b"99"}:
            continue
        if kind != b"01":
            warn(warnings, f"{location}: tipo de registro COTAHIST não reconhecido.")
            continue
        try:
            data_row = _quote(line)
        except PfoError as exc:
            warn(warnings, f"{location}: {exc.message}")
            continue
        if selected is not None and data_row["ticker"] not in selected:
            continue
        if len(rows) >= MAX_ROWS:
            raise invalid(
                "COTAHIST excede o limite de rascunhos por importação; filtre por ticker."
            )
        rows.append(
            ImportRow(
                location,
                data_row,
                {field: value for field, value in data_row.items() if field != "short_name"},
            )
        )
    return rows, warnings


def import_cotahist(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    file_path: str | Path,
    tickers: list[str] | None = None,
) -> ImportResult:
    """Stage exact fixed-width quotes from a local file; optional tickers scope the result."""
    if tickers is not None and (
        not isinstance(tickers, list)
        or len(tickers) > 1000
        or any(not isinstance(ticker, str) for ticker in tickers)
    ):
        raise invalid("Filtro tickers inválido ou acima do limite.")
    selected = {normalize_ticker(ticker) for ticker in tickers} if tickers is not None else None
    rows, warnings = _parse(read_local_input(conn, file_path), selected)
    return stage_rows(conn, context_id=context_id, origin="COTAHIST", rows=rows, warnings=warnings)
