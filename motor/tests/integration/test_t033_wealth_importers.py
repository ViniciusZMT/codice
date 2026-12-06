"""TC-033: exact offline B3 and COTAHIST imports with a quarantine boundary."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook
from openpyxl.utils.datetime import CALENDAR_MAC_1904

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.finance.staging import approve_staging_draft
from pfo.storage.db import connect, get_db_revision
from pfo.storage.migrator import apply_migrations
from pfo.wealth import importers
from pfo.wealth.importers import b3_xlsx
from pfo.wealth.importers.b3_xlsx import import_b3_xlsx
from pfo.wealth.importers.cotahist import import_cotahist
from pfo.wealth.importers.csv_canonical import import_csv
from pfo.wealth.instruments import add_instrument_alias, create_custody_account, create_instrument

_HEADERS = [
    "Data do Negócio",
    "Tipo de Movimentação",
    "Código de Negociação",
    "Instituição",
    "Quantidade",
    "Preço",
    "Valor",
    "Taxas",
    "IRRF",
]
_CANONICAL = (
    "event_type,ticker,trade_date,qty_decimal,unit_price_decimal,gross_cents,fees_cents,"
    "irrf_cents,broker_name,cost_status,evidence_ref\n"
    "BUY,PETR4,2026-02-03,0.12345678,12.3456,152,7,2,Corretora,KNOWN,\n"
)
_XML_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


@pytest.fixture
def bank(tmp_path: Path) -> Path:
    path = tmp_path / "approved" / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
    return path


@pytest.fixture
def conn(bank: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(bank)) as connection:
        yield connection


def _references(conn: sqlite3.Connection) -> tuple[str, str]:
    instrument = create_instrument(
        conn,
        name="Ação sintética",
        asset_class="ACOES",
        issuer="Fixture",
        tax_regime="RENDA_VARIAVEL",
    )["id"]
    add_instrument_alias(conn, instrument_id=instrument, ticker="PETR4", valid_from="2025-01-01")
    custody = create_custody_account(conn, context_id="PF", broker_name="Corretora")["id"]
    return instrument, custody


def _write_xlsx(path: Path, *, epoch1904: bool = False) -> None:
    workbook = Workbook()
    if epoch1904:
        workbook.epoch = CALENDAR_MAC_1904
    worksheet = workbook.active
    assert worksheet is not None
    worksheet.title = "Negociação"
    worksheet.append(_HEADERS)
    worksheet.append(
        [
            date(2026, 2, 3),
            "Compra",
            "PETR4",
            "Corretora",
            Decimal("0.12345678"),
            Decimal("12.3456"),
            "1,52",
            "0,07",
            "0,02",
        ]
    )
    workbook.save(path)
    workbook.close()


def _patch_zip(
    original: Path,
    destination: Path,
    transforms: dict[str, Callable[[bytes], bytes]],
    members: dict[str, bytes] | None = None,
) -> None:
    with zipfile.ZipFile(original) as source, zipfile.ZipFile(destination, "w") as output:
        for item in source.infolist():
            data = source.read(item)
            change = transforms.get(item.filename)
            output.writestr(item.filename, change(data) if change is not None else data)
        for key, data in (members or {}).items():
            output.writestr(key, data)


def _draft(conn: sqlite3.Connection, draft_id: str) -> tuple[sqlite3.Row, dict[str, Any]]:
    row = conn.execute("SELECT * FROM staging_drafts WHERE id = ?", (draft_id,)).fetchone()
    return row, json.loads(row["payload_json"])


def _cli(bank: Path, *args: str, payload: dict[str, Any]) -> tuple[Any, int]:
    return dispatch([*args, "--db", str(bank), "--json", json.dumps(payload)])


def test_tc033_xlsx_only_stages_then_confirmed_cli_writes_ledger(
    bank: Path,
    conn: sqlite3.Connection,
) -> None:
    instrument, custody = _references(conn)
    path = bank.parent / "b3.xlsx"
    _write_xlsx(path)
    revision = get_db_revision(conn)
    response, status = _cli(
        bank,
        "wealth",
        "import",
        "b3-xlsx",
        payload={
            "context": "PF",
            "file_path": path.name,
        },
    )
    assert status == 0 and response.contract_version == "5.0"
    assert response.data["imported_count"] == 1
    assert response.data["warnings"] == response.data["duplicates"] == []
    [draft_id] = response.data["draft_ids"]
    row, data = _draft(conn, draft_id)
    assert (row["origin"], row["target_domain"], row["status"]) == (
        "B3_XLSX",
        "WEALTH",
        "PENDENTE_CONFIRMACAO",
    )
    assert data["qty_decimal"] == "0.12345678"
    assert data["unit_price_decimal"] == "12.3456"
    assert (data["gross_cents"], data["fees_cents"], data["irrf_cents"]) == (152, 7, 2)
    assert data["trade_date"] == "2026-02-03"
    assert (data["instrument_id"], data["custody_id"]) == (instrument, custody)
    assert dict(data["payload"]["raw_row"])["Quantidade"] == "0.12345678"
    assert conn.execute("SELECT count(*) FROM investment_events").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM instrument_aliases").fetchone()[0] == 1
    assert get_db_revision(conn) == revision + 1
    assert (
        import_b3_xlsx(conn, context_id="PF", file_path=path)["duplicates"][0]["draft_id"]
        == draft_id
    )
    assert get_db_revision(conn) == revision + 1

    command = ("staging", "approve", "--idempotency-key", "T033-xlsx")
    demand, pending = _cli(bank, *command, payload={"draft_id": draft_id})
    assert pending != 0 and demand.error.code == "CONFIRMATION_REQUIRED"
    assert conn.execute("SELECT count(*) FROM investment_events").fetchone()[0] == 0
    approved, status = _cli(
        bank,
        *command,
        "--confirm-token",
        demand.error.details["confirm_token"],
        payload={"draft_id": draft_id},
    )
    assert status == 0 and approved.data["status"] == "APROVADO"
    posted = conn.execute("SELECT * FROM investment_events").fetchone()
    assert (posted["qty_decimal"], posted["unit_price_decimal"], posted["fees_cents"]) == (
        "0.12345678",
        "12.3456",
        7,
    )
    assert posted["custody_id"] == custody


def test_xlsx_preserves_xml_lexemes_1904_epoch_and_shared_strings(
    bank: Path,
    conn: sqlite3.Connection,
) -> None:
    _references(conn)
    seed, target = bank.parent / "seed.xlsx", bank.parent / "high-precision.xlsx"
    _write_xlsx(seed, epoch1904=True)
    quantity = "0.123456781234567812345678"

    def patch_sheet(xml: bytes) -> bytes:
        root = ET.fromstring(xml)
        cell = root.find(f".//{_XML_NS}c[@r='E2']/{_XML_NS}v")
        text = root.find(f".//{_XML_NS}c[@r='C2']")
        assert cell is not None and text is not None
        cell.text = quantity
        for old in list(text):
            text.remove(old)
        text.set("t", "s")
        ET.SubElement(text, f"{_XML_NS}v").text = "0"
        return ET.tostring(root, encoding="utf-8")

    shared = (
        b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b"<si><r><t>PE</t></r><r><t>TR4</t></r></si></sst>"
    )
    _patch_zip(
        seed, target, {"xl/worksheets/sheet1.xml": patch_sheet}, {"xl/sharedStrings.xml": shared}
    )
    result = import_b3_xlsx(conn, context_id="PF", file_path=target)
    [draft_id] = result["draft_ids"]
    _, data = _draft(conn, draft_id)
    assert data["qty_decimal"] == quantity
    assert data["ticker"] == "PETR4"
    assert data["trade_date"] == "2026-02-03"
    assert result["warnings"] == []


def test_canonical_csv_promotion_and_identical_trade_multiplicity(
    bank: Path,
    conn: sqlite3.Connection,
) -> None:
    _references(conn)
    lines = _CANONICAL.splitlines()
    content = _CANONICAL + lines[1] + "\n"
    result = import_csv(conn, context_id="PF", raw_content=content)
    assert result["imported_count"] == 2 and result["warnings"] == []
    assert import_csv(conn, context_id="PF", raw_content=content)["imported_count"] == 0
    assert [
        d["draft_id"] for d in import_csv(conn, context_id="PF", raw_content=content)["duplicates"]
    ] == result["draft_ids"]
    assert import_csv(conn, context_id="PJ", raw_content=content)["imported_count"] == 2
    row, parsed = _draft(conn, result["draft_ids"][0])
    assert row["origin"] == "CSV"
    assert dict(parsed["payload"]["raw_row"])["gross_cents"] == "152"
    assert conn.execute("SELECT count(*) FROM investment_events").fetchone()[0] == 0
    draft_args = {"draft_id": row["id"], "idempotency_key": "T033-canonical"}
    with pytest.raises(PfoError) as challenge:
        approve_staging_draft(conn, **draft_args)
    assert challenge.value.code == "CONFIRMATION_REQUIRED"
    assert (
        approve_staging_draft(
            conn, **draft_args, confirm_token=challenge.value.details["confirm_token"]
        )["status"]
        == "APROVADO"
    )
    assert conn.execute("SELECT count(*) FROM investment_events").fetchone()[0] == 1
    # A previously promoted source still deduplicates instead of opening another draft.
    assert (
        import_csv(conn, context_id="PF", raw_content=_CANONICAL)["duplicates"][0]["draft_id"]
        == row["id"]
    )


def test_b3_csv_cp1252_local_amount_and_product_code(
    bank: Path,
    conn: sqlite3.Connection,
) -> None:
    _references(conn)
    path = bank.parent / "movimentacao.csv"
    path.write_bytes(
        (
            "Entrada/Saída;Data;Movimentação;Produto;Instituição;Quantidade;Preço unitário;"
            "Valor da Operação;Emolumentos;IRRF\r\n"
            "Saída;03/02/2026;Venda;PETR4 - Empresa;Corretora;0,12345678;1.234,56;152,42;0,07;0,02\r\n"
            "Saída;31/02/2026;Venda;PETR4 - Empresa;Corretora;1;10,00;10,00;0;0\r\n"
        ).encode("cp1252")
    )
    response, code = _cli(
        bank,
        "wealth",
        "import",
        "csv",
        payload={
            "context_id": "PF",
            "file_path": "movimentacao.csv",
        },
    )
    assert code == 0 and response.data["imported_count"] == 1
    assert "Linha 3" in response.data["warnings"][0]
    row, payload = _draft(conn, response.data["draft_ids"][0])
    assert row["origin"] == "B3_CSV"
    assert (payload["event_type"], payload["ticker"], payload["trade_date"]) == (
        "SELL",
        "PETR4",
        "2026-02-03",
    )
    assert (payload["qty_decimal"], payload["unit_price_decimal"], payload["gross_cents"]) == (
        "0.12345678",
        "1234.56",
        15_242,
    )
    assert (payload["fees_cents"], payload["irrf_cents"]) == (7, 2)


def test_xlsx_and_canonical_csv_repeat_the_same_normalized_trade(
    bank: Path,
    conn: sqlite3.Connection,
) -> None:
    _references(conn)
    path = bank.parent / "b3.xlsx"
    _write_xlsx(path)
    xlsx = import_b3_xlsx(conn, context_id="PF", file_path=path)
    csv = import_csv(conn, context_id="PF", raw_content=_CANONICAL)
    assert csv["draft_ids"] == []
    assert csv["duplicates"][0]["draft_id"] == xlsx["draft_ids"][0]


def test_b3_transfer_without_acquisition_evidence_stays_cost_unknown(
    conn: sqlite3.Connection,
) -> None:
    _references(conn)
    result = import_csv(
        conn,
        context_id="PF",
        raw_content=(
            "Entrada/Saída;Data;Movimentação;Produto;Instituição;Quantidade;Valor\n"
            "Entrada;03/02/2026;Transferência - Liquidação;PETR4 - Empresa;"
            "Custódia não cadastrada;10;123,45\n"
        ),
    )
    [draft_id] = result["draft_ids"]
    _, draft = _draft(conn, draft_id)
    assert draft["event_type"] == "TRANSFER_IN"
    assert draft["cost_status"] == "COST_UNKNOWN"
    assert "custody_id" not in draft
    assert draft["payload"]["broker_name"] == "Custódia não cadastrada"
    assert "custódia não cadastrada" in result["warnings"][0]
    assert conn.execute("SELECT count(*) FROM custody_accounts").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM investment_events").fetchone()[0] == 0


def _quote(ticker: str, *, close: int = 12_345, day: bytes = b"20260203") -> bytes:
    line = bytearray(b" " * 245)
    line[:2] = b"01"
    line[2:10] = day
    line[10:12] = b"02"
    line[12:24] = ticker.encode("ascii").ljust(12)
    line[24:27] = b"010"
    line[27:39] = "AÇÃO".encode("latin-1").ljust(12)
    for offset, cents in ((56, 12_000), (69, 12_500), (82, 11_900), (95, 12_200), (108, close)):
        line[offset : offset + 13] = f"{cents:013}".encode()
    return bytes(line)


def test_cotahist_bytes_filter_warnings_and_no_generic_promotion(
    bank: Path,
    conn: sqlite3.Connection,
) -> None:
    path = bank.parent / "COTAHIST.txt"
    path.write_bytes(
        b"\r\n".join(
            [
                b"00" + b" " * 243,
                _quote("PETR4"),
                _quote("PETR4"),
                _quote("VALE3"),
                _quote("PETR4", day=b"20260231"),
                b"01short",
                b"99" + b" " * 243,
            ]
        )
    )
    response, status = _cli(
        bank,
        "wealth",
        "import",
        "cotahist",
        payload={
            "context": "PF",
            "file_path": path.name,
            "tickers": ["petr4"],
        },
    )
    assert status == 0 and response.data["imported_count"] == 1
    assert len(response.data["duplicates"]) == 1
    assert len(response.data["warnings"]) == 2
    row, data = _draft(conn, response.data["draft_ids"][0])
    assert row["origin"] == "COTAHIST" and row["target_domain"] == "WEALTH"
    assert data == {
        "record_kind": "MARKET_PRICE",
        "ticker": "PETR4",
        "price_date": "2026-02-03",
        "close_decimal": "123.45",
        "open_decimal": "120.00",
        "high_decimal": "125.00",
        "low_decimal": "119.00",
        "average_decimal": "122.00",
        "source": "COTAHIST_LOCAL",
        "bdi_code": "02",
        "market_code": "010",
        "short_name": "AÇÃO",
    }
    with pytest.raises(PfoError, match="quarentena"):
        approve_staging_draft(conn, draft_id=row["id"], idempotency_key="price")
    assert conn.execute("SELECT count(*) FROM investment_events").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM market_prices_history").fetchone()[0] == 0
    assert import_cotahist(conn, context_id="PF", file_path=path)["imported_count"] == 1


@pytest.mark.parametrize("verb", ["csv", "b3-xlsx", "cotahist"])
def test_cli_rejects_traversal_outside_base_and_links(
    bank: Path,
    verb: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inside = bank.parent / "local"
    inside.mkdir()
    local = inside / "local-input"
    local.write_text("fixture", encoding="ascii")
    outside = bank.parent.parent / "outside"
    outside.write_text("fixture", encoding="ascii")
    linked = bank.parent / "linked"
    try:
        linked.symlink_to(inside, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        # A Windows junction is also a real reparse point and needs no symlink privilege.
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(linked), str(inside)],
            capture_output=True,
            timeout=15,
            check=True,
        )
    leaf = bank.parent / "leaf"
    try:
        leaf.symlink_to(local)
    except OSError:
        if os.name != "nt":
            raise
        # Exercise the leaf lstat guard even without file-symlink privilege.
        leaf.write_bytes(local.read_bytes())
        real_lstat = Path.lstat

        def synthetic_symlink(candidate: Path) -> os.stat_result:
            info = real_lstat(candidate)
            return os.stat_result((stat.S_IFLNK, *tuple(info)[1:])) if candidate == leaf else info

        monkeypatch.setattr(Path, "lstat", synthetic_symlink)
    for path in (outside, "local/../local/local-input", linked / local.name, leaf):
        response, status = _cli(
            bank,
            "wealth",
            "import",
            verb,
            payload={
                "context_id": "PF",
                "file_path": str(path),
            },
        )
        assert status != 0 and response.error.code == "SECURITY_ERROR"


def test_import_limits_reject_before_staging(
    bank: Path,
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = bank.parent / "limit.xlsx"
    _write_xlsx(path)
    monkeypatch.setattr(importers, "MAX_FILE_BYTES", 16)
    with pytest.raises(PfoError, match="tamanho"):
        import_b3_xlsx(conn, context_id="PF", file_path=path)
    monkeypatch.setattr(importers, "MAX_FILE_BYTES", 25 * 1024 * 1024)
    monkeypatch.setattr(b3_xlsx, "MAX_EXPANDED_BYTES", 16)
    with pytest.raises(PfoError, match="descompactado"):
        import_b3_xlsx(conn, context_id="PF", file_path=path)
    with pytest.raises(PfoError, match="exatamente um"):
        import_csv(conn, context_id="PF", file_path=path, raw_content=_CANONICAL)
    assert conn.execute("SELECT count(*) FROM staging_drafts").fetchone()[0] == 0


def test_xlsx_disallows_nonstandard_compression_before_reading_xml(
    bank: Path,
    conn: sqlite3.Connection,
) -> None:
    path = bank.parent / "compression.xlsx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_BZIP2) as archive:
        archive.writestr("xl/workbook.xml", b"<book />")
    with pytest.raises(PfoError, match="Compactação"):
        import_b3_xlsx(conn, context_id="PF", file_path=path)
    assert conn.execute("SELECT count(*) FROM staging_drafts").fetchone()[0] == 0


def test_xlsx_formula_cells_and_external_relationships_are_not_processed(
    bank: Path,
    conn: sqlite3.Connection,
) -> None:
    _references(conn)
    calc = bank.parent / "formula.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(_HEADERS)
    sheet.append(["03/02/2026", "Compra", "PETR4", "Corretora", 1, "10,00", "=SUM(10)", "", ""])
    workbook.save(calc)
    workbook.close()
    result = import_b3_xlsx(conn, context_id="PF", file_path=calc)
    assert result["draft_ids"] == [] and "Fórmula ignorada" in result["warnings"][0]
    outside = bank.parent / "external.xlsx"

    def external_ref(xml: bytes) -> bytes:
        root = ET.fromstring(xml)
        rel = next(child for child in root if child.get("Type", "").endswith("/worksheet"))
        rel.set("TargetMode", "External")
        rel.set("Target", "https://example.invalid/worksheet.xml")
        return ET.tostring(root, encoding="utf-8")

    _patch_zip(calc, outside, {"xl/_rels/workbook.xml.rels": external_ref})
    with pytest.raises(PfoError) as denied:
        import_b3_xlsx(conn, context_id="PF", file_path=outside)
    assert denied.value.code == "SECURITY_ERROR"
    assert conn.execute("SELECT count(*) FROM staging_drafts").fetchone()[0] == 0


def test_duplicate_check_is_atomic_across_import_connections(
    bank: Path,
    conn: sqlite3.Connection,
) -> None:
    _references(conn)

    def run(_: int) -> importers.ImportResult:
        with closing(connect(bank)) as separate:
            return import_csv(separate, context_id="PF", raw_content=_CANONICAL)

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(run, range(2)))
    assert sorted(result["imported_count"] for result in results) == [0, 1]
    assert conn.execute("SELECT count(*) FROM staging_drafts").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM investment_events").fetchone()[0] == 0
