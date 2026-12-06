"""Canonical/B3 trading text normalization. All numeric inputs remain exact."""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any

from pfo.core.errors import PfoError
from pfo.wealth.importers import (
    MAX_FILE_BYTES,
    MAX_ROWS,
    ImportResult,
    ImportRow,
    invalid,
    read_local_input,
    stage_rows,
    warn,
)

MAX_COLUMNS = 100
MAX_CELL_CHARS = 8192
_HEADER_SCAN = 32
_MAX_SQLITE_CENTS = (1 << 63) - 1
_DECIMAL = re.compile(r"[+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_BRAZILIAN = re.compile(r"[+]?(?:[0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+),[0-9]+")
_TICKER = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,23}")
_PRODUCT_TICKER = re.compile(r"^([A-Z0-9][A-Z0-9._-]{0,23})\s+[-\u2013\u2014]\s*\S")
_EVENTS = frozenset(
    {
        "BUY",
        "SELL",
        "TRANSFER_IN",
        "TRANSFER_OUT",
        "SPLIT",
        "INPLIT",
        "BONUS",
        "SUBSCRIPTION",
        "RIGHTS_SELL",
        "FII_AMORTIZATION",
        "CORPORATE_REORG",
        "DIVIDEND",
        "JCP",
        "REDEMPTION",
        "INTEREST",
    }
)
_B3_EVENTS = {
    "compra": "BUY",
    "venda": "SELL",
    "dividendo": "DIVIDEND",
    "dividendos": "DIVIDEND",
    "juros sobre capital proprio": "JCP",
    "jcp": "JCP",
    "juros": "INTEREST",
    "rendimento": "INTEREST",
    "rendimentos": "INTEREST",
    "resgate": "REDEMPTION",
    "amortizacao": "FII_AMORTIZATION",
    "bonificacao": "BONUS",
    "bonificacao em ativos": "BONUS",
    "subscricao": "SUBSCRIPTION",
}
_NEEDS_QTY = frozenset(
    {
        "BUY",
        "SELL",
        "TRANSFER_IN",
        "TRANSFER_OUT",
        "BONUS",
        "SUBSCRIPTION",
        "REDEMPTION",
        "SPLIT",
        "INPLIT",
    }
)
_CANONICAL_COLUMNS = {
    key.replace("_", " "): key
    for key in (
        "event_type",
        "ticker",
        "trade_date",
        "qty_decimal",
        "unit_price_decimal",
        "gross_cents",
        "fees_cents",
        "irrf_cents",
        "broker_name",
        "cost_status",
        "evidence_ref",
        "settle_date",
        "payment_date",
        "ex_date",
    )
}
_B3_COLUMNS = {
    "data do negocio": "trade_date",
    "data": "trade_date",
    "data do movimento": "trade_date",
    "data de liquidacao": "settle_date",
    "tipo de movimentacao": "event_type",
    "movimentacao": "event_type",
    "tipo": "event_type",
    "compra venda": "event_type",
    "entrada saida": "direction",
    "codigo de negociacao": "ticker",
    "codigo negociacao": "ticker",
    "codigo do ativo": "ticker",
    "produto": "product",
    "instituicao": "broker_name",
    "corretora": "broker_name",
    "quantidade": "qty_decimal",
    "preco": "unit_price_decimal",
    "preco unitario": "unit_price_decimal",
    "preco unitario r": "unit_price_decimal",
    "valor": "gross",
    "valor da operacao": "gross",
    "valor da operacao r": "gross",
    "valor total": "gross",
    "valor r": "gross",
    "taxas": "fees",
    "emolumentos": "exchange_fee",
    "taxas emolumentos": "fees",
    "taxas r": "fees",
    "emolumentos r": "exchange_fee",
    "corretagem": "broker_fee",
    "irrf": "irrf",
    "irrf r": "irrf",
}


def _header_key(text: str) -> str:
    plain = "".join(
        char
        for char in unicodedata.normalize("NFKD", text.casefold())
        if not unicodedata.combining(char)
    )
    return " ".join(re.findall(r"[a-z0-9]+", plain))


@dataclass(frozen=True)
class Header:
    labels: tuple[str, ...]
    columns: dict[str, int]
    canonical: bool


def recognize_header(labels: Sequence[str], *, allow_canonical: bool) -> Header | None:
    normalized = [_header_key(label) for label in labels]
    for canonical, mapping in ((True, _CANONICAL_COLUMNS), (False, _B3_COLUMNS)):
        if canonical and not allow_canonical:
            continue
        columns: dict[str, int] = {}
        collision = False
        for index, name in enumerate(normalized):
            field = mapping.get(name)
            if field is not None:
                if field in columns:
                    collision = True
                columns[field] = index
        if {"event_type", "trade_date"} <= columns.keys() and (
            {"ticker", "product"} & columns.keys()
        ):
            if collision or len(labels) > MAX_COLUMNS:
                raise invalid("Cabeçalho de importação ambíguo ou grande demais.")
            return Header(tuple(labels), columns, canonical)
    return None


def normalize_ticker(value: str) -> str:
    code = value.strip().upper()
    if not _TICKER.fullmatch(code):
        raise invalid("Ticker ausente ou inválido.")
    return code


def _number(raw: str, *, localized: bool) -> Decimal:
    value = raw.strip()
    if localized:
        value = value.removeprefix("R$").strip()
        if "," in value and _BRAZILIAN.fullmatch(value):
            value = value.replace(".", "").replace(",", ".")
    if len(value) > 100 or not _DECIMAL.fullmatch(value):
        raise invalid("Valor decimal ausente ou inválido.")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise invalid("Valor decimal inválido.") from None
    parts = parsed.as_tuple()
    if (
        not isinstance(parts.exponent, int)
        or not -24 <= parts.exponent <= 24
        or len(parts.digits) > 38
        or parsed.adjusted() > 37
    ):
        raise invalid("Valor decimal fora da faixa suportada.")
    return parsed


def _decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _check_cents(count: int) -> int:
    if not 0 <= count <= _MAX_SQLITE_CENTS:
        raise invalid("Valor em centavos fora da faixa suportada.")
    return count


def _canonical_cents(value: str) -> int:
    if len(value) > 20 or re.fullmatch(r"[+]?[0-9]+", value) is None:
        raise invalid("Campos *_cents exigem inteiros em centavos.")
    return _check_cents(int(value))


def _trade_date(text: str, *, excel_epoch_1904: bool | None = None) -> str:
    try:
        if excel_epoch_1904 is not None:
            serial = _number(text, localized=False)
            if serial != int(serial) or serial > date.max.toordinal():
                raise ValueError
            days = int(serial)
            if excel_epoch_1904:
                return (date(1904, 1, 1) + timedelta(days=days)).isoformat()
            if days == 60:  # Excel's fictitious 1900-02-29 is not a real trade date.
                raise ValueError
            return (date(1899, 12, 31) + timedelta(days=days - int(days > 60))).isoformat()
        if re.fullmatch(r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}", text):
            return datetime.strptime(text, "%d/%m/%Y").date().isoformat()
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
            return date.fromisoformat(text).isoformat()
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T00:00:00(?:\.0+)?", text):
            return date.fromisoformat(text[:10]).isoformat()
    except (OverflowError, ValueError):
        pass
    raise invalid("Data de operação inválida.")


def _event_kind(value: str, direction: str, *, canonical: bool) -> str:
    direct = value.upper()
    if direct in _EVENTS:
        return direct
    if not canonical:
        normalized = _header_key(value)
        if normalized in _B3_EVENTS:
            return _B3_EVENTS[normalized]
        if normalized in {"transferencia", "transferencia liquidacao", "transferencia de custodia"}:
            movement = {"entrada": "TRANSFER_IN", "saida": "TRANSFER_OUT"}.get(
                _header_key(direction)
            )
            if movement:
                return movement
    raise invalid("Tipo de movimentação não reconhecido ou sem direção.")


def parse_trade_row(
    header: Header,
    values: Sequence[str],
    *,
    location: str,
    numeric_columns: frozenset[int] = frozenset(),
    date1904: bool = False,
) -> ImportRow:
    if any(value.strip() for value in values[len(header.labels) :]) or any(
        len(value) > MAX_CELL_CHARS or "\x00" in value for value in values
    ):
        raise invalid("Linha com campos excedentes ou inválidos.")

    def get(field: str) -> str:
        index = header.columns.get(field)
        return values[index].strip() if index is not None and index < len(values) else ""

    def exact(field: str) -> Decimal:
        return _number(
            get(field),
            localized=not header.canonical and header.columns.get(field) not in numeric_columns,
        )

    def day(field: str) -> str:
        return _trade_date(
            get(field),
            excel_epoch_1904=date1904 if header.columns.get(field) in numeric_columns else None,
        )

    ticker = get("ticker")
    if not ticker:
        product = get("product").upper()
        match = _PRODUCT_TICKER.match(product)
        ticker = match[1] if match else product
    ticker = normalize_ticker(ticker)
    kind = _event_kind(get("event_type"), get("direction"), canonical=header.canonical)
    trade_date = day("trade_date")
    qty = exact("qty_decimal") if get("qty_decimal") else Decimal(0)
    if qty <= 0 and kind in _NEEDS_QTY:
        raise invalid("Quantidade deve ser positiva para esse evento.")
    price = exact("unit_price_decimal") if get("unit_price_decimal") else None
    gross_field = "gross_cents" if header.canonical else "gross"
    if get(gross_field):
        gross = (
            _canonical_cents(get(gross_field))
            if header.canonical
            else _check_cents(round(Fraction(exact(gross_field)) * 100))
        )
    else:
        gross = (
            _check_cents(round(Fraction(qty) * Fraction(price) * 100)) if price is not None else 0
        )

    def cents(field: str) -> int:
        cents_field = field + "_cents" if header.canonical else field
        value = get(cents_field)
        if not value:
            return 0
        return (
            _canonical_cents(value)
            if header.canonical
            else _check_cents(round(Fraction(exact(cents_field)) * 100))
        )

    fees = (
        cents("fees")
        if header.canonical or get("fees")
        else _check_cents(cents("exchange_fee") + cents("broker_fee"))
    )
    cost = get("cost_status").upper()
    if cost not in {"", "KNOWN", "COST_UNKNOWN", "PENDING_PROOF"}:
        raise invalid("Status de custo inválido.")
    if kind in {"BUY", "SUBSCRIPTION"} and not get(gross_field) and price is None:
        if cost == "KNOWN":
            raise invalid("Compra declarada com custo conhecido sem valor ou preço.")
        cost = cost or "COST_UNKNOWN"
    if kind == "TRANSFER_IN" and not cost:
        cost = (
            "KNOWN"
            if header.canonical and (get(gross_field) or price is not None)
            else "COST_UNKNOWN"
        )
    broker = get("broker_name")
    evidence = get("evidence_ref")
    if len(broker) > 500 or len(evidence) > 500:
        raise invalid("Instituição ou referência de evidência longa demais.")
    # Keep raw spelling, value and order. A list also keeps identical column
    # names, without exposing a raw string as a typed *_cents property to the ledger.
    raw_row = [
        [label, values[index] if index < len(values) else ""]
        for index, label in enumerate(header.labels)
        if label
    ]
    detail: dict[str, Any] = {"raw_row": raw_row}
    if broker:
        detail["broker_name"] = broker
    for key in ("payment_date", "ex_date"):
        if get(key):
            detail[key] = day(key)
    data: dict[str, Any] = {
        "event_type": kind,
        "ticker": ticker,
        "trade_date": trade_date,
        "qty_decimal": _decimal_text(qty),
        "unit_price_decimal": _decimal_text(price) if price is not None else None,
        "gross_cents": gross,
        "fees_cents": fees,
        "irrf_cents": cents("irrf"),
        "cost_status": cost or "KNOWN",
        "payload": detail,
    }
    if get("settle_date"):
        settlement = day("settle_date")
        if settlement < trade_date:
            raise invalid("Liquidação anterior à operação.")
        data["settle_date"] = settlement
    if evidence:
        data["evidence_ref"] = evidence
    identity = {key: value for key, value in data.items() if key != "payload"}
    identity["broker_name"] = " ".join(broker.casefold().split())
    identity.update(
        {key: value for key, value in detail.items() if key in {"payment_date", "ex_date"}}
    )
    return ImportRow(location, data, identity)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return data.decode("cp1252")
        except UnicodeDecodeError:
            raise invalid("Codificação do CSV não reconhecida.") from None


def _parse_csv(content: str) -> tuple[bool, list[ImportRow], list[str]]:
    if "\x00" in content:
        raise invalid("CSV contém caracteres inválidos.")
    for delimiter in (";", "\t", ","):
        reader = csv.reader(io.StringIO(content, newline=""), delimiter=delimiter, strict=True)
        header = None
        try:
            for _ in range(_HEADER_SCAN):
                labels = next(reader, None)
                if labels is None:
                    break
                header = recognize_header(labels, allow_canonical=True)
                if header is not None:
                    break
        except csv.Error:
            continue
        if header is None:
            continue
        warnings: list[str] = []
        rows: list[ImportRow] = []
        try:
            for count, values in enumerate(reader, start=1):
                if count > MAX_ROWS:
                    raise invalid("CSV excede o limite de linhas.")
                if not any(value.strip() for value in values):
                    continue
                location = f"Linha {reader.line_num}"
                try:
                    rows.append(parse_trade_row(header, values, location=location))
                except PfoError as exc:
                    warn(warnings, f"{location}: {exc.message}")
        except csv.Error:
            raise invalid("CSV malformado ou campo acima do limite defensivo.") from None
        return header.canonical, rows, warnings
    raise invalid("Cabeçalho CSV canônico ou B3 não encontrado.")


def import_csv(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    file_path: str | Path | None = None,
    raw_content: str | None = None,
) -> ImportResult:
    """Import a bounded canonical or B3 CSV with no final ledger writes."""
    if (file_path is None) == (raw_content is None):
        raise invalid("Informe exatamente um de file_path ou raw_content.")
    if raw_content is not None:
        if not isinstance(raw_content, str):
            raise invalid("O conteúdo bruto CSV deve ser texto.")
        try:
            size = (
                len(raw_content.encode("utf-8"))
                if len(raw_content) <= MAX_FILE_BYTES
                else MAX_FILE_BYTES + 1
            )
        except UnicodeEncodeError:
            raise invalid("CSV contém caracteres inválidos.") from None
        if size > MAX_FILE_BYTES:
            raise invalid("CSV excede o limite de tamanho.")
        content = raw_content.removeprefix("\ufeff")
    else:
        assert file_path is not None
        content = _decode(read_local_input(conn, file_path))
    canonical, rows, warnings = _parse_csv(content)
    return stage_rows(
        conn,
        context_id=context_id,
        origin="CSV" if canonical else "B3_CSV",
        rows=rows,
        warnings=warnings,
    )
