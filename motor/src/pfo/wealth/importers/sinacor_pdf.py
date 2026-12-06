"""Offline importer for one textual SINACOR spot-negotiation note layout."""

from __future__ import annotations

import io
import re
import sqlite3
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from time import monotonic_ns

import pypdf
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from pfo.core.errors import PfoError
from pfo.mail_guard.phishing_detector import detect_phishing
from pfo.wealth.importers import (
    ImportResult,
    ImportRow,
    invalid,
    read_local_input,
    stage_rows,
)

MAX_PDF_BYTES = 15 * 1024 * 1024
MAX_PDF_PAGES = 50
MAX_TEXT_CHARS = 2_000_000
MAX_PAGE_STREAM_BYTES = 2 * 1024 * 1024
MAX_TOTAL_STREAM_BYTES = 16 * 1024 * 1024
MAX_PARSE_SECONDS = 5
_MAX_TRADES = 10_000
_MAX_CENTS = 2**63 - 1

_DATE = r"[0-9]{2}/[0-9]{2}/[0-9]{4}"
_NUMBER = r"(?:[0-9]{1,3}(?:\.[0-9]{3})+|[0-9]+)(?:,[0-9]+)?"
_NOTE = (
    r"(?:(?:numero|n(?:r|o|[º°])?\.?)\s*(?:da\s+)?nota"
    r"|nota(?:\s+de\s+corretagem)?\s*[-:]?\s+(?:n[º°o.]|n[uú]mero)\.?)"
)
_PREGAO = r"data\s+(?:do\s+)?pregao"
_NOTE_LABEL = re.compile(rf"^{_NOTE}\s*[:#-]?\s*([0-9]{{1,20}})\b", re.I)
_DATE_LABEL = re.compile(rf"^{_PREGAO}\s*[:\-]?\s*({_DATE})\b", re.I)
_TABLE_HEADER = re.compile(rf"^{_NOTE}\s+(?:folha\s+)?{_PREGAO}\b", re.I)
_TABLE_VALUE = re.compile(rf"^([0-9]{{1,20}})(?:\s+[0-9]{{1,5}})?\s+({_DATE})\b")
_BROKER_LABEL = re.compile(
    r"^(?:corretora|nome\s+da\s+corretora|intermediario)\s*[:\-]\s*(.+)$", re.I
)
_TRADE_PREFIX = re.compile(r"^(?:1\s*-\s*)?BOVESPA\b")
_TRADE = re.compile(
    rf"^(?:1\s*-\s*)?BOVESPA\s+([CV])\s+(VISTA|FRACIONARIO)\s+"
    rf"([A-Z]{{4}}[0-9]{{1,2}}F?)(?:\s+(D))?\s+({_NUMBER})\s+(?:R\$\s*)?"
    rf"({_NUMBER})\s+(?:R\$\s*)?({_NUMBER})\s+([DC])(?:\s+(D))?$",
)
_FEE_LABELS = {
    "liquidacao": r"taxa\s+de\s+liquidacao",
    "emolumentos": r"emolumentos",
    "registro": r"taxa\s+de\s+registro",
    "corretagem": r"corretagem(?:\s*/\s*execucao)?",
    "iss": r"I\.?\s*S\.?\s*S\.?",
}
_FEE_PREFIX = (
    rf"^(?:{'|'.join(f'(?P<{name}>{expr})' for name, expr in _FEE_LABELS.items())})(?=\s|:|$)"
)
_FEES = re.compile(rf"{_FEE_PREFIX}\s*:?\s*(?:R\$\s*)?(?P<amount>{_NUMBER})\s*[DC]?$", re.I)
_IRRF_PREFIX = r"^I\.?\s*R\.?\s*R\.?\s*F\.?\s+s\s*/\s*operacoes\b"
_IRRF = re.compile(
    rf"{_IRRF_PREFIX}\s*[:,]?\s*"
    rf"(?:\(?base\s+(?:R\$\s*)?{_NUMBER}\)?\s+)?(?:R\$\s*)?({_NUMBER})\s*[DC]?$",
    re.I,
)
_SUMMARY_PREFIX = re.compile(rf"(?:{_FEE_PREFIX}|{_IRRF_PREFIX})", re.I)


@dataclass(frozen=True)
class SinacorNote:
    note_number: str
    trade_date: str
    total_fees_cents: int
    total_irrf_cents: int
    rows: list[ImportRow]


class SinacorImportResult(ImportResult):
    note_number: str
    trade_date: str
    total_fees_cents: int
    total_irrf_cents: int


def fold_document_text(text: str) -> str:
    """Normalize Portuguese accents and horizontal whitespace without losing line breaks."""
    stripped = "".join(
        char
        for char in unicodedata.normalize("NFKD", text)
        if unicodedata.category(char) not in {"Mn", "Cf"}
    )
    return "\n".join(" ".join(line.split()) for line in stripped.splitlines())


def _brazilian_decimal(raw: str) -> Decimal:
    if len(raw) > 40 or re.fullmatch(_NUMBER, raw) is None:
        raise invalid("Número SINACOR fora do formato suportado.")
    return Decimal(raw.replace(".", "").replace(",", "."))


def _cents(raw: str) -> int:
    result = Fraction(_brazilian_decimal(raw)) * 100
    if result.denominator != 1 or not 0 <= result.numerator <= _MAX_CENTS:
        raise invalid("Valor SINACOR não representável em centavos.")
    return result.numerator


def _iso_date(raw: str) -> str:
    return datetime.strptime(raw, "%d/%m/%Y").date().isoformat()


def _allocate(cents: int, weights: list[int]) -> list[int]:
    """Largest remainder, breaking equal remainders by original trade order."""
    if cents == 0:
        return [0] * len(weights)
    denominator = sum(weights)
    if denominator <= 0:
        raise invalid("Resumo SINACOR tem valor sem negócios elegíveis para rateio.")
    shares, remainders = [], []
    for weight in weights:
        quota, remainder = divmod(cents * weight, denominator)
        shares.append(quota)
        remainders.append(remainder)
    leftover = cents - sum(shares)
    for i in sorted(range(len(weights)), key=lambda i: (-remainders[i], i))[:leftover]:
        shares[i] += 1
    return shares


def _single_value(values: set[str], field: str) -> str:
    if len(values) != 1:
        raise invalid(f"Cabeçalho SINACOR com {field} ausente ou ambíguo.")
    return values.pop()


def looks_like_sinacor(text: str) -> bool:
    return (
        re.search(
            r"(?im)^[^\S\r\n]*(?:nota[ \t]+de[ \t]+corretagem\b"
            r"|(?:1[ \t]*-[ \t]*)?bovespa[ \t]+[cv][ \t]+)",
            text,
        )
        is not None
    )


def reject_document_injection(*texts: str) -> None:
    """Apply the local deterministic detector. Never fetch links or run instructions."""
    if any(
        detect_phishing(sender="", subject="", body=text).prompt_injection_detected
        or re.search(r"\baprove\s+automaticamente\b", text, re.I)
        for text in texts
    ):
        raise PfoError("HIGH_RISK_BLOCKED", "Documento bloqueado pela política anti-injeção.")


def parse_sinacor_text(raw_text: str) -> SinacorNote:
    """Parse note metadata, spot trades and net-exact external fees without writing."""
    if not isinstance(raw_text, str) or not raw_text.strip() or len(raw_text) > MAX_TEXT_CHARS:
        raise invalid("Texto SINACOR vazio ou acima do limite de extração.")
    folded = fold_document_text(raw_text)
    reject_document_injection(raw_text, folded)
    source_lines = raw_text.splitlines()
    lines = folded.split("\n")
    if any(len(line) > 4_000 for line in lines):
        raise invalid("Linha SINACOR excede o limite de extração.")
    note_numbers: set[str] = set()
    dates: set[str] = set()
    brokers: dict[str, str] = {}
    trades: list[tuple[str, str, str, str, int, str, bool]] = []
    totals: dict[str, int] = {}
    for index, line in enumerate(lines):
        if match := _NOTE_LABEL.match(line):
            note_numbers.add(match[1])
        if match := _DATE_LABEL.match(line):
            dates.add(match[1])
        if (
            _TABLE_HEADER.match(line)
            and index + 1 < len(lines)
            and (match := _TABLE_VALUE.match(lines[index + 1]))
        ):
            note_numbers.add(match[1])
            dates.add(match[2])
        if match := _BROKER_LABEL.fullmatch(line):
            # Keep the diacritics and original presentation of the broker's name.
            source = re.split(r"\s*[:\-\uFF1A\uFF0D]\s*", source_lines[index].strip(), maxsplit=1)[
                -1
            ]
            if len(source) > 500:
                raise invalid("Nome da corretora SINACOR excede o limite.")
            brokers.setdefault(match[1].casefold(), source)
        if _TRADE_PREFIX.match(line.upper()):
            trade = _TRADE.fullmatch(line.upper())
            if trade is None or len(trades) >= _MAX_TRADES:
                raise invalid(f"Negócio SINACOR não suportado na linha {index + 1}.")
            side, market, ticker, early_day, qty_raw, price_raw, gross_raw, dc, late_day = (
                trade.groups()
            )
            quantity = _brazilian_decimal(qty_raw)
            price = _brazilian_decimal(price_raw)
            gross = _cents(gross_raw)
            if quantity <= 0 or price <= 0 or gross <= 0 or (side == "C") != (dc == "D"):
                raise invalid(f"Negócio SINACOR inconsistente na linha {index + 1}.")
            trades.append(
                (
                    "BUY" if side == "C" else "SELL",
                    ticker,
                    format(quantity, "f"),
                    format(price, "f"),
                    gross,
                    market,
                    bool(early_day or late_day),
                )
            )
        if fee := _FEES.fullmatch(line):
            field = next(key for key in _FEE_LABELS if fee[key] is not None)
            amount = _cents(fee["amount"])
        elif irrf := _IRRF.fullmatch(line):
            field, amount = "irrf", _cents(irrf[1])
        elif _SUMMARY_PREFIX.match(line):
            raise invalid("Resumo financeiro SINACOR no formato não suportado.")
        else:
            continue
        if field in totals and totals[field] != amount:
            raise invalid("Resumo financeiro SINACOR ambíguo.")
        totals[field] = amount

    if not trades:
        raise invalid("Nenhum negócio VISTA ou FRACIONÁRIO da família SINACOR suportada.")
    note = _single_value(note_numbers, "número da nota")
    try:
        trade_date = _iso_date(_single_value(dates, "data do pregão"))
    except ValueError:
        raise invalid("Data do pregão SINACOR inválida.") from None
    broker_key = _single_value(set(brokers), "corretora")
    total_fees = sum(totals.get(field, 0) for field in _FEE_LABELS)
    total_irrf = totals.get("irrf", 0)
    if total_fees > _MAX_CENTS:
        raise invalid("Taxas SINACOR fora da faixa suportada.")
    fees = _allocate(total_fees, [trade[4] for trade in trades])
    taxes = _allocate(total_irrf, [t[4] if t[0] == "SELL" else 0 for t in trades])
    rows = []
    for index, (kind, ticker, qty, price_text, gross, market, day_trade) in enumerate(trades, 1):
        rows.append(
            ImportRow(
                location=f"Negócio {index}",
                payload={
                    "event_type": kind,
                    "ticker": ticker,
                    "trade_date": trade_date,
                    "qty_decimal": qty,
                    "unit_price_decimal": price_text,
                    "gross_cents": gross,
                    "fees_cents": fees[index - 1],
                    "irrf_cents": taxes[index - 1],
                    "cost_status": "KNOWN",
                    "evidence_ref": f"sinacor:{note}:{trade_date}",
                    "payload": {
                        "note_number": note,
                        "broker_name": brokers[broker_key],
                        "trade_index": index,
                        "market": market,
                        "day_trade": day_trade,
                    },
                },
                identity={
                    "kind": "SINACOR",
                    "note_number": str(int(note)),
                    "trade_date": trade_date,
                    "broker": broker_key,
                    "trade_index": index,
                },
            )
        )
    return SinacorNote(note, trade_date, total_fees, total_irrf, rows)


def _extract_pdf_text(content: bytes) -> str:
    parts: list[str] = []
    length = 0
    total_stream = 0
    deadline = monotonic_ns() + MAX_PARSE_SECONDS * 1_000_000_000

    def check_time() -> None:
        if monotonic_ns() >= deadline:
            raise invalid("Tempo limite para extrair texto do PDF SINACOR excedido.")

    configure = getattr(pypdf, "apply_configuration", None)
    if configure is None:
        raise invalid(
            "A versão local do leitor PDF não oferece os limites de extração necessários."
        )
    try:
        # Scoped decoder limits apply before materializing compressed streams and
        # nested form objects, not just after extracting a page's text.
        with configure(
            disable_legacy_handling=True,
            maximum_declared_stream_length=MAX_PDF_BYTES,
            array_based_stream_maximum_output_length=MAX_PAGE_STREAM_BYTES,
            zlib_maximum_output_length=MAX_PAGE_STREAM_BYTES,
            brotli_maximum_output_length=MAX_PAGE_STREAM_BYTES,
            lzw_maximum_output_length=MAX_PAGE_STREAM_BYTES,
            run_length_maximum_output_length=MAX_PAGE_STREAM_BYTES,
            stream_decoding_work_maximum_length=MAX_PAGE_STREAM_BYTES * 4,
            stream_parsing_work_maximum_count=200_000,
            xform_maximum_invocations_per_extraction=64,
            page_tree_maximum_entries=2_000,
            jbig2dec_binary=None,
        ):
            reader = PdfReader(io.BytesIO(content), strict=True)
            check_time()
            if reader.is_encrypted:
                raise invalid("PDF SINACOR criptografado não suportado.")
            if len(reader.pages) > MAX_PDF_PAGES:
                raise invalid("Arquivo PDF SINACOR excede o limite de 50 páginas.")
            for page in reader.pages:
                check_time()
                stream = page.get_contents()
                page_bytes = len(stream.get_data()) if stream is not None else 0
                total_stream += page_bytes
                if page_bytes > MAX_PAGE_STREAM_BYTES or total_stream > MAX_TOTAL_STREAM_BYTES:
                    raise invalid("Fluxo de conteúdo SINACOR acima do limite de leitura.")
                check_time()
                page_chars = 0
                text_limit_reached = False

                def on_text(
                    text: str, *_: object, remaining: int = MAX_TEXT_CHARS - length
                ) -> None:
                    nonlocal page_chars, text_limit_reached
                    check_time()
                    page_chars += len(text)
                    if page_chars > remaining:
                        text_limit_reached = True
                        raise invalid("Texto SINACOR acima do limite de extração.")

                part = page.extract_text(visitor_text=on_text) or ""
                check_time()
                length += len(part) + 1
                if text_limit_reached or length > MAX_TEXT_CHARS:
                    raise invalid("Texto SINACOR acima do limite de extração.")
                parts.append(part)
    except (
        PyPdfError,
        ValueError,
        TypeError,
        OSError,
        LookupError,
        OverflowError,
        RecursionError,
        AttributeError,
        NotImplementedError,
    ):
        raise invalid("Não foi possível extrair texto do PDF SINACOR local.") from None
    return "\n".join(parts)


def _pdf_worker() -> None:
    """Contiguous input and output over pipes only; no DB or input path in the child."""
    content = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
    if len(content) > MAX_PDF_BYTES:
        raise invalid("PDF SINACOR acima do limite de entrada.")
    sys.stdout.buffer.write(_extract_pdf_text(content).encode("utf-8"))


def _pdf_text(content: bytes) -> str:
    # The watchdog is outside the parser so that it can stop a single expensive
    # decoder call even if no Python visitor runs before the budget is exhausted.
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "from pfo.wealth.importers.sinacor_pdf import _pdf_worker; _pdf_worker()",
            ],
            input=content,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=MAX_PARSE_SECONDS,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise invalid("Tempo limite para extrair texto do PDF SINACOR excedido.") from exc
    except OSError as exc:
        raise invalid("Leitor de PDF SINACOR indisponível.") from exc
    if result.returncode or len(result.stdout) > MAX_TEXT_CHARS * 4:
        raise invalid("PDF SINACOR inválido ou acima dos limites de extração.")
    try:
        part = result.stdout.decode("utf-8")
    except UnicodeError as exc:
        raise invalid("Texto do PDF SINACOR inválido.") from exc
    if len(part) > MAX_TEXT_CHARS:
        raise invalid("Texto SINACOR acima do limite de extração.")
    return part


def import_sinacor_pdf(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    file_path: str | Path | None = None,
    raw_text: str | None = None,
) -> SinacorImportResult:
    if (file_path is None) == (raw_text is None):
        raise invalid("Informe exatamente uma origem: file_path ou raw_text.")
    if file_path is not None:
        raw_text = _pdf_text(read_local_input(conn, file_path, max_bytes=MAX_PDF_BYTES))
    assert raw_text is not None
    note = parse_sinacor_text(raw_text)
    staged = stage_rows(
        conn, context_id=context_id, origin="SINACOR_PDF", rows=note.rows, warnings=[]
    )
    return {
        **staged,
        "note_number": note.note_number,
        "trade_date": note.trade_date,
        "total_fees_cents": note.total_fees_cents,
        "total_irrf_cents": note.total_irrf_cents,
    }
