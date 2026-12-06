"""Read only local XLSX XML. Numeric cells never pass through openpyxl or float."""

from __future__ import annotations

import io
import re
import sqlite3
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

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
from pfo.wealth.importers.csv_canonical import (
    MAX_CELL_CHARS,
    MAX_COLUMNS,
    Header,
    parse_trade_row,
    recognize_header,
)

MAX_XLSX_MEMBERS = 1024
MAX_XML_BYTES = 24 * 1024 * 1024
MAX_EXPANDED_BYTES = 64 * 1024 * 1024
_MAX_SHEETS = 32
_MAX_SHARED_STRINGS = 150_000
_MAX_HEADER_ROWS = 32
_SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_DOC_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_CELL_ADDRESS = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})")


def _vet_zip(archive: zipfile.ZipFile) -> None:
    entries = archive.infolist()
    if len(entries) > MAX_XLSX_MEMBERS or len(entries) != len({info.filename for info in entries}):
        raise invalid("Arquivo XLSX com estrutura ZIP inválida.")
    if any(
        entry.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED} or entry.flag_bits & 1
        for entry in entries
    ):
        raise invalid("Compactação ou criptografia XLSX não suportada.")
    if sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES:
        raise invalid("Conteúdo descompactado do XLSX excede o limite.")


def _read_xml(archive: zipfile.ZipFile, member: str) -> ET.Element:
    info = archive.getinfo(member)
    if info.file_size > MAX_XML_BYTES:
        raise invalid("Componente XML do XLSX excede o limite.")
    with archive.open(info) as stream:
        data = stream.read(MAX_XML_BYTES + 1)
    if len(data) > MAX_XML_BYTES:
        raise invalid("Componente XML do XLSX excede o limite.")
    xml = data.decode("utf-8-sig")
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise PfoError("SECURITY_ERROR", "XLSX com declaração XML externa ou de entidades.")
    return ET.fromstring(xml)


def _rich_text(element: ET.Element | None) -> str:
    if element is None:
        return ""
    return "".join(
        (child.text or "")
        for child in (
            *element.findall(f"{_SHEET}t"),
            *element.findall(f"{_SHEET}r/{_SHEET}t"),
        )
    )


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    root = _read_xml(archive, "xl/sharedStrings.xml")
    if len(root) > _MAX_SHARED_STRINGS:
        raise invalid("Área de textos compartilhados do XLSX excede o limite.")
    strings = [_rich_text(item) for item in root.findall(f"{_SHEET}si")]
    if any(len(value) > MAX_CELL_CHARS for value in strings):
        raise invalid("Texto compartilhado do XLSX acima do limite.")
    return strings


def _sheet_plan(archive: zipfile.ZipFile) -> tuple[bool, list[str]]:
    book = _read_xml(archive, "xl/workbook.xml")
    properties = book.find(f"{_SHEET}workbookPr")
    date1904 = properties is not None and properties.get("date1904", "").lower() in {"true", "1"}
    relationships = _read_xml(archive, "xl/_rels/workbook.xml.rels")
    by_id = {item.get("Id"): item for item in relationships.findall(f"{_REL}Relationship")}
    worksheets = book.findall(f"{_SHEET}sheets/{_SHEET}sheet")
    if len(worksheets) > _MAX_SHEETS or not worksheets:
        raise invalid("Quantidade de planilhas inválida ou acima do limite.")
    paths: list[str] = []
    for sheet in worksheets:
        reference = by_id.get(sheet.get(f"{_DOC_REL}id"))
        if reference is None:
            raise invalid("Referência de planilha ausente no XLSX.")
        if reference.get("TargetMode", "").lower() == "external":
            raise PfoError("SECURITY_ERROR", "Referência externa de planilha no XLSX.")
        if reference.get("Type", "").endswith("/chartsheet"):
            continue
        if not reference.get("Type", "").endswith("/worksheet"):
            raise invalid("Tipo de planilha não suportado.")
        raw_path = reference.get("Target", "")
        normalized = PurePosixPath(
            raw_path.lstrip("/") if raw_path.startswith("/") else "xl/" + raw_path
        )
        if (
            any(part in {"..", "."} for part in normalized.parts)
            or normalized.parts[:2] != ("xl", "worksheets")
            or "\\" in raw_path
            or ":" in raw_path
            or normalized.suffix != ".xml"
        ):
            raise PfoError("SECURITY_ERROR", "Referência de planilha fora do contêiner XLSX.")
        path = normalized.as_posix()
        if path in paths:
            raise invalid("Planilha repetida no índice do XLSX.")
        paths.append(path)
    return date1904, paths


def _cell_data(cell: ET.Element, shared: list[str]) -> tuple[str, bool]:
    kind = cell.get("t", "n")
    raw = cell.findtext(f"{_SHEET}v", default="")
    if kind == "inlineStr":
        return _rich_text(cell.find(f"{_SHEET}is")), False
    if kind == "s":
        if not re.fullmatch(r"[0-9]{1,8}", raw) or int(raw) >= len(shared):
            raise invalid("Índice de texto compartilhado inválido.")
        return shared[int(raw)], False
    if kind in {"b", "e"}:
        raise invalid("Célula booleana ou com erro não representa um lançamento.")
    if kind not in {"n", "str", "d"}:
        raise invalid("Tipo de célula não suportado.")
    return raw, kind == "n" and bool(raw)


def _row_values(row: ET.Element, shared: list[str]) -> tuple[list[str], frozenset[int]]:
    values: list[str] = []
    numbers: set[int] = set()
    used: set[int] = set()
    for cell in row.findall(f"{_SHEET}c"):
        addr = _CELL_ADDRESS.fullmatch(cell.get("r", ""))
        if addr is None:
            raise invalid("Endereço de célula inválido.")
        index = 0
        for letter in addr[1]:
            index = index * 26 + ord(letter) - ord("A") + 1
        if index > MAX_COLUMNS or index in used:
            raise invalid("Limite de colunas ultrapassado ou endereço repetido.")
        used.add(index)
        if cell.find(f"{_SHEET}f") is not None:
            raise invalid("Fórmula ignorada. Importe somente células com valores.")
        value, numeric = _cell_data(cell, shared)
        if len(value) > MAX_CELL_CHARS:
            raise invalid("Célula acima do limite.")
        values.extend([""] * (index - len(values)))
        values[index - 1] = value
        if numeric:
            numbers.add(index - 1)
    return values, frozenset(numbers)


def _rows(root: ET.Element) -> Iterator[ET.Element]:
    data = root.find(f"{_SHEET}sheetData")
    if data is not None:
        yield from data.iterfind(f"{_SHEET}row")


def _parse_xlsx(data: bytes) -> tuple[list[ImportRow], list[str]]:
    rows: list[ImportRow] = []
    warnings: list[str] = []
    found_header = False
    total_rows = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            _vet_zip(archive)
            epoch1904, worksheets = _sheet_plan(archive)
            shared = _shared_strings(archive)
            for sheet_no, member in enumerate(worksheets, start=1):
                header: Header | None = None
                for index, row in enumerate(_rows(_read_xml(archive, member)), start=1):
                    total_rows += 1
                    if total_rows > MAX_ROWS:
                        raise invalid("XLSX excede o limite de linhas.")
                    number = row.get("r", "")
                    location = f"Planilha {sheet_no}, linha {number if re.fullmatch(r'[0-9]{1,7}', number) else index}"
                    try:
                        values, numeric = _row_values(row, shared)
                    except PfoError as exc:
                        if header is not None:
                            warn(warnings, f"{location}: {exc.message}")
                        continue
                    if header is None:
                        if index > _MAX_HEADER_ROWS:
                            break
                        header = recognize_header(values, allow_canonical=False)
                        found_header |= header is not None
                    elif any(value.strip() for value in values):
                        try:
                            rows.append(
                                parse_trade_row(
                                    header,
                                    values,
                                    location=location,
                                    numeric_columns=numeric,
                                    date1904=epoch1904,
                                )
                            )
                        except PfoError as exc:
                            warn(warnings, f"{location}: {exc.message}")
    except (
        zipfile.BadZipFile,
        KeyError,
        UnicodeDecodeError,
        ET.ParseError,
        RuntimeError,
        NotImplementedError,
        EOFError,
        zlib.error,
    ):
        raise invalid("Arquivo XLSX inválido ou ilegível.") from None
    if not found_header:
        raise invalid("Cabeçalho de negociação ou movimentação B3 não encontrado.")
    return rows, warnings


def import_b3_xlsx(
    conn: sqlite3.Connection, *, context_id: str, file_path: str | Path
) -> ImportResult:
    """Stage a B3 XLSX uploaded by its owner, reading the numeric XML lexemes as text."""
    rows, warnings = _parse_xlsx(read_local_input(conn, file_path))
    return stage_rows(conn, context_id=context_id, origin="B3_XLSX", rows=rows, warnings=warnings)
