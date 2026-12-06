"""T-048 fiscal layout regressions using safe, local and synthetic attachments."""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import html
import io
import json
import sqlite3
import zipfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.mail_guard import (
    compute_cnpj_dv,
    compute_nfe_access_key_dv,
    ensure_mail_account,
    ingest_raw_mime_stream,
    normalize_cnpj,
    validate_cnpj,
    validate_nfe_access_key,
)
from pfo.mail_guard.extractors import (
    PersistedDocument,
    extract_and_persist_attachment_docs,
    extract_docs_from_sandbox_result,
)
from pfo.mail_guard.sandbox_worker import run_sandbox_parse_bytes
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

_ISSUER = "12ABC34501DE35"
_RECIPIENT = "11222333000181"
_CPF = "11122233396"
_NFE_NS = "http://www.portalfiscal.inf.br/nfe"
_PORTAL_SENTINEL = "private-text-fixture-never-stored-78624"


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    with closing(connect(tmp_path / "pfo.db")) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, tmp_path


def _key(model: str = "55", *, cnpj: str = _ISSUER, cuf: str = "35", aamm: str = "2612") -> str:
    base = cuf + aamm + cnpj + model + "007" + "000000042" + "1" + "01234567"
    return base + compute_nfe_access_key_dv(base)


def _xml(
    model: str = "55",
    *,
    amount: str = "1234567890123.45",
    issuer: str = _ISSUER,
    key: str | None = None,
    wrapped: bool = True,
    installments: bool = True,
) -> bytes:
    access = key or _key(model)
    to = f"<CNPJ>{_RECIPIENT}</CNPJ>" if model == "55" else f"<CPF>{_CPF}</CPF>"
    installments_xml = (
        "<cobr><dup><nDup>002</nDup><dVenc>2027-01-20</dVenc></dup>"
        "<dup><nDup>001</nDup><dVenc>2026-12-20</dVenc></dup></cobr>"
        if installments
        else ""
    )
    invoice = (
        f'<NFe xmlns="{_NFE_NS}"><infNFe Id="NFe{access}" versao="4.00">'
        f"<ide><cUF>35</cUF><mod>{model}</mod><serie>7</serie><nNF>42</nNF>"
        "<dhEmi>2026-12-04T23:58:30-03:00</dhEmi><tpEmis>1</tpEmis></ide>"
        f"<emit><CNPJ>{issuer}</CNPJ><xNome>{_PORTAL_SENTINEL}</xNome></emit>"
        f"<dest>{to}</dest><total><ICMSTot><vNF>{amount}</vNF></ICMSTot></total>"
        f"{installments_xml}</infNFe></NFe>"
    )
    if wrapped:
        invoice = (
            f'<nfeProc xmlns="{_NFE_NS}" versao="4.00">{invoice}'
            f"<protNFe><infProt><chNFe>{access}</chNFe><cStat>100</cStat></infProt></protNFe>"
            "</nfeProc>"
        )
    return ('<?xml version="1.0" encoding="UTF-8"?>' + invoice).encode()


def _ingest(
    conn: sqlite3.Connection,
    base: Path,
    payload: bytes,
    *,
    mime: str,
    filename: str,
    profile: str = "PF",
    suffix: str = "one",
) -> tuple[str, str]:
    account = ensure_mail_account(conn, profile_id=profile, email_address="owner@fixture.invalid")
    message = (
        b"From: Mail test <sender@fixture.invalid>\r\n"
        b"Date: Fri, 4 Dec 2026 10:00:00 -0300\r\n"
        + f"Subject: Fixture {suffix}\r\nContent-Type: {mime}\r\n".encode()
        + f'Content-Disposition: attachment; filename="{filename}"\r\n'.encode()
        + b"Content-Transfer-Encoding: base64\r\n\r\n"
        + base64.encodebytes(payload)
    )
    outcome = ingest_raw_mime_stream(
        conn,
        base,
        profile_id=profile,
        account_id=account,
        stream=io.BytesIO(message),
    )
    message_pk = outcome["message_pk"]
    attachment = conn.execute(
        "SELECT attachment_pk FROM mail_attachments WHERE message_pk=? AND profile_id=?",
        (message_pk, profile),
    ).fetchone()[0]
    return message_pk, attachment


def _pdf(*lines: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=700, height=500)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        }
    )
    stream = DecodedStreamObject()
    encoded = [
        line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("cp1252")
        for line in lines
    ]
    stream.set_data(
        b"BT /F1 12 Tf 18 TL 30 450 Td "
        + b" T* ".join(b"(" + line + b") Tj" for line in encoded)
        + b" ET"
    )
    page.replace_contents(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_tc045_cnpj_legacy_official_alpha_and_check_digits() -> None:
    assert compute_cnpj_dv("12ABC34501DE") == "35"
    assert compute_cnpj_dv("112223330001") == "81"
    assert normalize_cnpj(" 12.abc.345/01de-35 ") == _ISSUER
    assert validate_cnpj("12.ABC.345/01DE-35")
    assert validate_cnpj("11.222.333/0001-81")
    assert not any(validate_cnpj(str(digit) * 14) for digit in range(10))
    for invalid in (
        "12ABC34501DE34",
        "11222333000199",
        "12ABC34501DE",
        "12ABC34501DE3E",
        "\uff11\uff12ABC34501DE35",
        "12AB\u212a34501DE35",
    ):
        assert not validate_cnpj(invalid)
    alpha = validate_nfe_access_key(" NFe " + _key()[:19] + "\n" + _key()[19:])
    assert alpha.access_key == _key() and len(alpha.access_key) == 44
    assert (alpha.cuf, alpha.aamm, alpha.cnpj, alpha.model, alpha.series) == (
        "35",
        "2612",
        _ISSUER,
        "55",
        "007",
    )
    assert (alpha.invoice_number, alpha.emission_type, alpha.numeric_code) == (
        "000000042",
        "1",
        "01234567",
    )
    assert validate_nfe_access_key(_key(cnpj=_RECIPIENT)).cnpj == _RECIPIENT
    bad_dv = _key()[:-1] + ("1" if _key()[-1] == "0" else "0")
    for invalid_key in (
        bad_dv,
        _key("57"),
        _key(cuf="99"),
        _key(aamm="2613"),
        _key(cnpj="12ABC34501DE34"),
    ):
        with pytest.raises(PfoError, match="inválid"):
            validate_nfe_access_key(invalid_key)


@pytest.mark.parametrize(
    ("model", "expected_type", "due", "source"),
    [
        ("55", "NFE_XML", "2026-12-20", "billing_installment"),
        ("65", "NFCE_XML", "2026-12-04", "issue_date_fallback"),
    ],
)
def test_tc045_fiscal_xml_to_sqlite_exact_money_text_identifiers(
    bank: tuple[sqlite3.Connection, Path],
    model: str,
    expected_type: str,
    due: str,
    source: str,
) -> None:
    conn, base = bank
    raw = _xml(model, wrapped=model == "55", installments=model == "55")
    message, attachment = _ingest(conn, base, raw, mime="application/xml", filename="nota.xml")
    result = extract_and_persist_attachment_docs(
        conn,
        base,
        profile_id="PF",
        message_pk=message,
        attachment_pk=attachment,
    )
    assert result["parse_status"] == "PARSED"
    [doc] = result["documents"]
    assert doc["doc_type"] == expected_type and doc["issuer_cnpj"] == _ISSUER
    assert doc["amount_cents"] == 123456789012345 and doc["due_date"] == due
    assert doc["payload"]["due_date_source"] == source
    assert doc["beneficiary_cnpj"] == (_RECIPIENT if model == "55" else None)
    assert doc["payload"]["recipient_cpf"] == (_CPF if model == "65" else None)
    prefix = "nfe:" if model == "55" else "nfce:"
    assert doc["business_key"] == prefix + _key(model)
    row = conn.execute(
        """SELECT typeof(issuer_cnpj), typeof(business_key), typeof(amount_cents), payload_json
           FROM mail_extracted_docs WHERE doc_id=?""",
        (doc["doc_id"],),
    ).fetchone()
    assert tuple(row)[:3] == ("text", "text", "integer")
    assert _PORTAL_SENTINEL not in row["payload_json"]
    assert json.loads(row["payload_json"])["access_key"] == _key(model)
    if model == "55":
        assert doc["payload"]["installment_due_dates"] == ["2026-12-20", "2027-01-20"]
    audit = conn.execute(
        "SELECT details_json FROM mail_audit_events WHERE action='ATTACHMENT_DOCS_EXTRACTED'"
    ).fetchone()[0]
    assert all(mark not in audit for mark in (_ISSUER, _CPF, _key(model), _PORTAL_SENTINEL))


def test_malformed_fiscal_layout_has_no_promotable_fields() -> None:
    bad_key = _key()[:-1] + ("1" if _key()[-1] == "0" else "0")
    for raw, reason in [
        (_xml(key=bad_key), "NFE_KEY_INVALID"),
        (_xml(issuer=_RECIPIENT), "NFE_KEY_ISSUER_MISMATCH"),
        (_xml(amount="10.001"), "NFE_AMOUNT_INVALID"),
    ]:
        parsed = run_sandbox_parse_bytes(raw, mime_type="application/xml")
        assert parsed["parse_status"] == "PARSED"
        [doc] = extract_docs_from_sandbox_result(parsed)
        assert doc["doc_type"] == "TRIAGE_MANUAL"
        assert doc["payload"]["reason"] == reason
        assert doc["recommended_action"] == "manual-triage"
        assert doc["business_key"] is doc["amount_cents"] is doc["issuer_cnpj"] is None


def _bank_line() -> tuple[str, str]:
    # Synthetic FEBRABAN-format fixture; not a payable instrument or an actual account.
    digits = "0019" + "1680" + "0000123456" + "0000000000000000000000001"
    weights = [2 + at % 8 for at in range(len(digits))]
    dv = 11 - sum(int(c) * weight for c, weight in zip(digits[::-1], weights, strict=True)) % 11
    barcode = digits[:4] + str(1 if dv in (0, 10, 11) else dv) + digits[4:]
    fields = (barcode[:4] + barcode[19:24], barcode[24:34], barcode[34:44])
    blocks = []
    for field in fields:
        products = [
            int(char) * (2 if at % 2 == 0 else 1) for at, char in enumerate(reversed(field))
        ]
        blocks.append(
            field + str(-sum(divmod(value, 10)[0] + value % 10 for value in products) % 10)
        )
    line = " ".join([f"{part[:5]}.{part[5:]}" for part in blocks] + [barcode[4], barcode[5:19]])
    return barcode, line


@pytest.mark.parametrize("kind", ["BOLETO_47", "BARRAS_44", "ARRECADACAO_48"])
def test_boleto_pdf_validates_47_48_and_44_digits(
    bank: tuple[sqlite3.Connection, Path],
    kind: str,
) -> None:
    conn, base = bank
    barcode, line = _bank_line()
    if kind == "ARRECADACAO_48":
        code = "81770000000 0 01093659970 2 41131079703 9 00143370831 8"
        expected = "".join("".join(code.split())[i : i + 11] for i in range(0, 48, 12))
    else:
        code = line if kind == "BOLETO_47" else barcode
        expected = barcode
    pdf = _pdf(
        "Boleto de teste",
        f"Linha digitável: {code}",
        "Beneficiário CNPJ: 12.ABC.345/01DE-35",
        "Pagador CNPJ: 11.222.333/0001-81",
    )
    message, attachment = _ingest(conn, base, pdf, mime="application/pdf", filename="pagamento.pdf")
    result = extract_and_persist_attachment_docs(
        conn,
        base,
        profile_id="PF",
        message_pk=message,
        attachment_pk=attachment,
    )
    [doc] = result["documents"]
    assert doc["doc_type"] == "BOLETO" and doc["beneficiary_cnpj"] == _ISSUER
    assert doc["payload"]["kind"] == kind and doc["business_key"] == "boleto:" + expected
    if kind == "ARRECADACAO_48":
        assert doc["amount_cents"] is None and doc["due_date"] is None
    else:
        assert doc["amount_cents"] == 123456 and doc["due_date"] == "2027-01-03"


def _pix(txid: str) -> str:
    def field(tag: str, value: str) -> str:
        return f"{tag}{len(value):02}{value}"

    raw = (
        "000201"
        + field("26", field("00", "br.gov.bcb.pix") + field("01", "pix@fixture.invalid"))
        + field("52", "0000")
        + field("53", "986")
        + field("54", "125.90")
        + field("58", "BR")
        + field("59", "Loja Fixture")
        + field("60", "SAO PAULO")
        + field("62", field("05", txid))
        + "6304"
    )
    return raw + f"{binascii.crc_hqx(raw.encode(), 0xFFFF):04X}"


@pytest.mark.parametrize("txid", ["Fixture42", "***"])
def test_brcode_pix_uses_worker_html_and_checks_crc(txid: str) -> None:
    code = _pix(txid)
    sample = f"<p>Pix Copia e Cola</p><p>{html.escape(code)}</p>".encode()
    parsed = run_sandbox_parse_bytes(sample, mime_type="text/html")
    [doc] = extract_docs_from_sandbox_result(parsed)
    assert doc["doc_type"] == "PIX_BRCODE" and doc["amount_cents"] == 12590
    suffix = txid if txid != "***" else hashlib.sha256(code.encode()).hexdigest()
    assert doc["business_key"] == "pix:" + suffix
    assert doc["payload"]["pix_key"] == "pix@fixture.invalid"
    assert doc["payload"]["txid"] == txid and doc["payload"]["merchant_name"] == "Loja Fixture"
    bad = sample.replace(
        code.encode(), (code[:-4] + ("0000" if code[-4:] != "0000" else "0001")).encode()
    )
    [unknown] = extract_docs_from_sandbox_result(
        run_sandbox_parse_bytes(bad, mime_type="text/html")
    )
    assert unknown["doc_type"] == "TRIAGE_MANUAL" and unknown["amount_cents"] is None


def test_sinacor_pdf_uses_shared_parser_and_preserves_structured_totals(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = bank
    raw = _pdf(
        "Nota de corretagem",
        "Número da nota: 42",
        "Data do pregão: 04/12/2026",
        "Corretora: Fixture CTVM",
        "1-BOVESPA C VISTA PETR4 1 10,00 10,00 D",
        "1-BOVESPA V VISTA PETR4 2 10,00 20,00 C",
        "Taxa de liquidação: 1,23",
        "Emolumentos: 0,04",
        "Corretagem: 2,15",
        "I.R.R.F. s/ operações: 0,05",
    )
    message, attachment = _ingest(
        conn, base, raw, mime="application/pdf", filename="corretagem.pdf"
    )
    result = extract_and_persist_attachment_docs(
        conn,
        base,
        profile_id="PF",
        message_pk=message,
        attachment_pk=attachment,
    )
    [doc] = result["documents"]
    assert doc["doc_type"] == "SINACOR" and doc["business_key"] == "sinacor:2026-12-04:42"
    assert doc["payload"] == {
        "note_number": "42",
        "trade_date": "2026-12-04",
        "total_fees_cents": 342,
        "total_irrf_cents": 5,
        "operation_count": 2,
    }


def test_manual_triage_includes_unknown_xml_and_contract_without_inventing_payments(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = bank
    for name, mime, source in [
        ("servico.xml", "application/xml", b'<Nfse xmlns="urn:municipal"><vNF>99.90</vNF></Nfse>'),
        (
            "contrato.pdf",
            "application/pdf",
            _pdf("Contrato de teste", "Valor R$ 100,00", "Exemplo:", _bank_line()[0]),
        ),
    ]:
        message, attachment = _ingest(conn, base, source, mime=mime, filename=name, suffix=name)
        [doc] = extract_and_persist_attachment_docs(
            conn,
            base,
            profile_id="PF",
            message_pk=message,
            attachment_pk=attachment,
        )["documents"]
        assert doc["doc_type"] == "TRIAGE_MANUAL" and doc["recommended_action"] == "manual-triage"
        assert doc["amount_cents"] is doc["due_date"] is doc["business_key"] is None
        assert set(doc["payload"]) == {"mime_type", "reason"}


def test_dtd_is_blocked_before_extraction_without_constructing_external_entity_payload(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = bank
    # Harmless declaration triggers the same boundary as any DTD with external entities.
    raw = _xml(wrapped=False).replace(b"?>", b"?><!DOCTYPE NFe>", 1)
    message, attachment = _ingest(conn, base, raw, mime="application/xml", filename="nota.xml")
    result = extract_and_persist_attachment_docs(
        conn,
        base,
        profile_id="PF",
        message_pk=message,
        attachment_pk=attachment,
    )
    assert result == {
        "parse_status": "SANDBOX_REJECTED",
        "documents": [],
        "opened_conflict_ids": (),
    }
    assert conn.execute("SELECT COUNT(*) FROM mail_extracted_docs").fetchone()[0] == 0
    sandbox_audit = conn.execute(
        "SELECT details_json FROM mail_audit_events WHERE action='SANDBOX_PARSE'"
    ).fetchone()[0]
    assert "XML_DTD_XXE_BLOCKED" in sandbox_audit


def test_replay_and_conflict_candidates_remain_profile_local_and_append_only(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, base = bank
    a = _ingest(
        conn, base, _xml(amount="10.20"), mime="application/xml", filename="same.xml", suffix="a"
    )
    b = _ingest(
        conn, base, _xml(amount="10.90"), mime="application/xml", filename="same.xml", suffix="b"
    )
    pj = _ingest(
        conn,
        base,
        _xml(amount="10.20"),
        mime="application/xml",
        filename="same.xml",
        profile="PJ",
        suffix="a",
    )

    def extract(source: tuple[str, str], profile: str = "PF") -> PersistedDocument:
        [document] = extract_and_persist_attachment_docs(
            conn,
            base,
            profile_id=profile,
            message_pk=source[0],
            attachment_pk=source[1],
        )["documents"]
        return document

    with pytest.raises(PfoError) as cross:
        extract(pj)
    assert cross.value.details == {"code": "DLP_PROFILE_BOUNDARY"}
    with pytest.raises(PfoError) as wrong_parent:
        extract((b[0], a[1]))
    assert wrong_parent.value.details == {"code": "DLP_PROFILE_BOUNDARY"}
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM mail_audit_events WHERE action='SANDBOX_PARSE'"
        ).fetchone()[0]
        == 0
    )
    first, second, independent = extract(a), extract(b), extract(pj, "PJ")
    replay = extract(a)
    assert first["amount_cents"] == 1020 and second["amount_cents"] == 1090
    assert second["existing_business_key_doc_ids"] == (first["doc_id"],)
    assert independent["existing_business_key_doc_ids"] == ()
    assert replay["existing_business_key_doc_ids"] == (second["doc_id"],)
    assert replay["doc_id"] == first["doc_id"] and replay["created"] is False
    assert conn.execute("SELECT COUNT(*) FROM mail_extracted_docs").fetchone()[0] == 3
    [conflict] = conn.execute(
        "SELECT profile_id, status, existing_doc_id, incoming_doc_id, diff_summary_json FROM mail_doc_conflicts"
    ).fetchall()
    assert tuple(conflict)[:4] == ("PF", "OPEN", first["doc_id"], second["doc_id"])
    assert json.loads(conflict["diff_summary_json"]) == {
        "amount_cents": {"existing": 1020, "incoming": 1090}
    }
    events = conn.execute(
        "SELECT profile_id, details_json FROM mail_audit_events WHERE action='ATTACHMENT_DOCS_EXTRACTED' ORDER BY rowid"
    ).fetchall()
    assert [event["profile_id"] for event in events] == ["PF", "PF", "PJ", "PF"]
    assert [json.loads(event["details_json"])["inserted_count"] for event in events] == [1, 1, 1, 0]


def test_zip_uses_structured_worker_entries() -> None:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("readme.txt", "Local fixture")
        archive.writestr("nota.xml", _xml())
    result = extract_docs_from_sandbox_result(
        run_sandbox_parse_bytes(data.getvalue(), mime_type="application/zip")
    )
    assert [doc["doc_type"] for doc in result] == ["TRIAGE_MANUAL", "NFE_XML"]
    assert [doc["payload"]["entry_index"] for doc in result] == [0, 1]


def test_read_only_extractor_ignores_rejected_and_active_worker_responses() -> None:
    sample = run_sandbox_parse_bytes(_pdf("Boleto", _bank_line()[0]), mime_type="application/pdf")
    assert extract_docs_from_sandbox_result(sample)[0]["doc_type"] == "BOLETO"
    active = copy.deepcopy(sample)
    active["data"]["active_content_detected"] = True
    assert extract_docs_from_sandbox_result(active)[0]["payload"]["reason"] == "ACTIVE_PDF_CONTENT"
    rejected = copy.deepcopy(sample)
    rejected["parse_status"] = "SANDBOX_REJECTED"
    assert extract_docs_from_sandbox_result(rejected) == []
