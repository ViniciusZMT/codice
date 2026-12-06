"""Brazilian document extraction over structured sandbox results, never raw MIME."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal, TypedDict

from pfo.core.audit import new_id
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.finance.instruments import parse_boleto, parse_brcode
from pfo.mail_guard.blob_store import record_mail_audit
from pfo.mail_guard.cnpj import normalize_cnpj, validate_cnpj, validate_nfe_access_key
from pfo.mail_guard.conflicts import detect_and_record_conflicts
from pfo.mail_guard.ingestion import correlate_business_key
from pfo.mail_guard.sandbox_worker import (
    JsonValue,
    ParseStatus,
    SandboxResult,
    parse_attachment_in_sandbox,
)
from pfo.storage.db import transaction
from pfo.wealth.importers.sinacor_pdf import (
    fold_document_text,
    looks_like_sinacor,
    parse_sinacor_text,
)

DocType = Literal["NFE_XML", "NFCE_XML", "BOLETO", "PIX_BRCODE", "SINACOR", "TRIAGE_MANUAL"]
_Xml = dict[str, JsonValue]
_MAX_DOCS = 256
_TEXT_LIMIT = 256_000
_FIELD_LIMIT = 4096
_MAX_CENTS = 2**63 - 1
_NFE_NS = "http://www.portalfiscal.inf.br/nfe"
_MIME = re.compile(r"[a-z0-9!#$&^_.+-]{1,64}/[a-z0-9!#$&^_.+-]{1,64}")
_DEST_CNPJ = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z0-9]{2}\.[A-Za-z0-9]{3}\.[A-Za-z0-9]{3}/"
    r"[A-Za-z0-9]{4}-[0-9]{2}|[A-Za-z0-9]{12}[0-9]{2})(?![A-Za-z0-9])"
)
_BENEFICIARY = re.compile(r"\b(?:benefici[áa]rio|cedente)\b", re.I)
_OTHER_PARTY = re.compile(
    r"\b(?:pagador|sacado|emitente|sacador|avalista|linha digit[áa]vel|c[óo]digo de barras)\b", re.I
)
_LAYOUT_MANUAL = re.compile(
    r"^\W*(?:contrato\b|nfs[ -]?e\b|nota fiscal (?:eletronica )?de servi[cç]os\b)",
    re.I,
)
_DASH_OR_SPACE = r"[ \t\r\n-]{1,4}"
_BANK_LINE = (
    r"[0-9]{5}\.?[0-9]{5}"
    + _DASH_OR_SPACE
    + r"[0-9]{5}\.?[0-9]{6}"
    + _DASH_OR_SPACE
    + r"[0-9]{5}\.?[0-9]{6}"
    + _DASH_OR_SPACE
    + r"[0-9]"
    + _DASH_OR_SPACE
    + r"[0-9]{14}"
)
_COLLECTION_LINE = rf"(?:[0-9]{{11}}[ .\t-]?[0-9]{_DASH_OR_SPACE}){{3}}[0-9]{{11}}[ .\t-]?[0-9]"
_BOLETO_CODES = re.compile(
    rf"(?<![A-Za-z0-9])(?:{_BANK_LINE}|{_COLLECTION_LINE}|[0-9]{{44}}(?:[0-9]{{3,4}})?)(?![A-Za-z0-9])"
)
_BOLETO_LABEL = re.compile(
    r"^\s*(?:linha digit[áa]vel|c[óo]digo de barras|boleto)\s*[:\-]\s*([0-9.\t -]{44,120})\s*$",
    re.I,
)
_PIX_BEGIN = re.compile(r"(?<![A-Za-z0-9])000201")
_PIX_END = re.compile(r"6304[0-9A-Fa-f]{4}")
_TXID = re.compile(r"[A-Za-z0-9]{1,35}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DATE_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})?"
)
_AMOUNT = re.compile(r"[0-9]{1,15}(?:\.[0-9]{1,2})?")


class ExtractedDoc(TypedDict):
    doc_type: DocType
    business_key: str | None
    issuer_cnpj: str | None
    beneficiary_cnpj: str | None
    amount_cents: int | None
    due_date: str | None
    recommended_action: str
    payload: dict[str, JsonValue]


class PersistedDocument(ExtractedDoc):
    doc_id: str
    created: bool
    existing_business_key_doc_ids: tuple[str, ...]


class AttachmentExtraction(TypedDict):
    parse_status: ParseStatus
    documents: list[PersistedDocument]
    opened_conflict_ids: tuple[str, ...]


class _DocumentInvalid(Exception):
    """A safe, fixed reason. Never include source values in this exception."""


def _safe_mime(mime: str) -> str:
    return mime if _MIME.fullmatch(mime) else "application/octet-stream"


def _doc(
    doc_type: DocType,
    *,
    business_key: str | None = None,
    issuer_cnpj: str | None = None,
    beneficiary_cnpj: str | None = None,
    amount_cents: int | None = None,
    due_date: str | None = None,
    recommended_action: str,
    payload: dict[str, JsonValue],
) -> ExtractedDoc:
    return {
        "doc_type": doc_type,
        "business_key": business_key,
        "issuer_cnpj": issuer_cnpj,
        "beneficiary_cnpj": beneficiary_cnpj,
        "amount_cents": amount_cents,
        "due_date": due_date,
        "recommended_action": recommended_action,
        "payload": payload,
    }


def _triage(mime: str, reason: str) -> ExtractedDoc:
    return _doc(
        "TRIAGE_MANUAL",
        recommended_action="manual-triage",
        payload={"mime_type": _safe_mime(mime), "reason": reason},
    )


def _tag(node: _Xml) -> tuple[str, str]:
    value = node.get("tag")
    if not isinstance(value, str) or not 1 <= len(value) <= 512:
        raise _DocumentInvalid("XML_SCHEMA_UNSUPPORTED")
    namespace, _, name = value.rpartition("}")
    return namespace.removeprefix("{"), name


def _children(node: _Xml, namespace: str, name: str) -> Iterator[_Xml]:
    children = node.get("children")
    if not isinstance(children, list) or len(children) > 4000:
        raise _DocumentInvalid("XML_STRUCTURE_INVALID")
    for child in children:
        if not isinstance(child, dict):
            raise _DocumentInvalid("XML_STRUCTURE_INVALID")
        ns, local_name = _tag(child)
        if local_name == name:
            if ns != namespace:
                raise _DocumentInvalid("XML_NAMESPACE_MISMATCH")
            yield child


def _child(node: _Xml, namespace: str, name: str, *, required: bool = True) -> _Xml | None:
    children = _children(node, namespace, name)
    result = next(children, None)
    if (result is None and required) or next(children, None) is not None:
        raise _DocumentInvalid("NFE_STRUCTURE_INVALID")
    return result


def _required_child(node: _Xml, namespace: str, name: str) -> _Xml:
    child = _child(node, namespace, name)
    if child is None:
        raise _DocumentInvalid("NFE_STRUCTURE_INVALID")
    return child


def _value(node: _Xml, namespace: str, name: str, *, required: bool = True) -> str | None:
    child = _child(node, namespace, name, required=required)
    if child is None:
        return None
    raw = child.get("text")
    if (
        not isinstance(raw, str)
        or not 1 <= len(raw.strip()) <= _FIELD_LIMIT
        or child.get("children") != []
    ):
        raise _DocumentInvalid("NFE_STRUCTURE_INVALID")
    return raw.strip()


def _cnpj(value: str | None) -> str:
    if value is None or not validate_cnpj(value):
        raise _DocumentInvalid("NFE_CNPJ_INVALID")
    return normalize_cnpj(value)


def _cpf(value: str) -> str:
    if len(value) > 40:
        raise _DocumentInvalid("NFE_CPF_INVALID")
    cpf = re.sub(r"[.\s-]", "", value)
    if not re.fullmatch(r"[0-9]{11}", cpf) or len(set(cpf)) == 1:
        raise _DocumentInvalid("NFE_CPF_INVALID")
    for length in (9, 10):
        total = sum((ord(c) - 48) * (length + 1 - at) for at, c in enumerate(cpf[:length]))
        if (total * 10) % 11 % 10 != ord(cpf[length]) - 48:
            raise _DocumentInvalid("NFE_CPF_INVALID")
    return cpf


def _date(value: str, *, allow_time: bool = False) -> str:
    try:
        if _DATE.fullmatch(value):
            return date.fromisoformat(value).isoformat()
        if allow_time and _DATE_TIME.fullmatch(value):
            return datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        pass
    raise _DocumentInvalid("NFE_DATE_INVALID")


def _amount(value: str | None) -> int:
    if value is None or not _AMOUNT.fullmatch(value):
        raise _DocumentInvalid("NFE_AMOUNT_INVALID")
    parsed = int(Decimal(value) * 100)
    if not 0 <= parsed <= _MAX_CENTS:
        raise _DocumentInvalid("NFE_AMOUNT_INVALID")
    return parsed


def _nf_doc(root: _Xml, namespace: str, name: str) -> ExtractedDoc:
    note = _required_child(root, namespace, "NFe") if name == "nfeProc" else root
    info = _required_child(note, namespace, "infNFe")
    attrs = info.get("attributes")
    if not isinstance(attrs, dict) or not isinstance(raw_id := attrs.get("Id"), str):
        raise _DocumentInvalid("NFE_KEY_INVALID")
    try:
        key = validate_nfe_access_key(raw_id)
    except PfoError:
        raise _DocumentInvalid("NFE_KEY_INVALID") from None

    emit = _required_child(info, namespace, "emit")
    issuer = _cnpj(_value(emit, namespace, "CNPJ"))
    if issuer != key.cnpj:
        raise _DocumentInvalid("NFE_KEY_ISSUER_MISMATCH")
    ide = _required_child(info, namespace, "ide")
    labels = {
        "cUF": key.cuf,
        "mod": key.model,
        "serie": key.series,
        "nNF": key.invoice_number,
        "tpEmis": key.emission_type,
        "cNF": key.numeric_code,
        "cDV": key.check_digit,
    }
    for label, expected in labels.items():
        value = _value(ide, namespace, label, required=False)
        if value is not None and (
            not re.fullmatch(r"[0-9]+", value) or value.zfill(len(expected)) != expected
        ):
            raise _DocumentInvalid("NFE_KEY_METADATA_MISMATCH")
    emitted = _value(ide, namespace, "dhEmi", required=False)
    if emitted is None:
        emitted = _value(ide, namespace, "dEmi", required=False)
    issue_date = _date(emitted, allow_time=True) if emitted is not None else None
    if issue_date is not None and issue_date[2:4] + issue_date[5:7] != key.aamm:
        raise _DocumentInvalid("NFE_KEY_DATE_MISMATCH")

    if (
        name == "nfeProc"
        and (prot := _child(root, namespace, "protNFe", required=False)) is not None
    ):
        protocol = _required_child(prot, namespace, "infProt")
        prot_key = _value(protocol, namespace, "chNFe", required=False)
        if prot_key is not None and prot_key != key.access_key:
            raise _DocumentInvalid("NFE_PROTOCOL_KEY_MISMATCH")

    beneficiary = cpf = None
    if (destination := _child(info, namespace, "dest", required=False)) is not None:
        cnpj_text = _value(destination, namespace, "CNPJ", required=False)
        cpf_text = _value(destination, namespace, "CPF", required=False)
        if cnpj_text is not None and cpf_text is not None:
            raise _DocumentInvalid("NFE_RECIPIENT_AMBIGUOUS")
        beneficiary = _cnpj(cnpj_text) if cnpj_text is not None else None
        cpf = _cpf(cpf_text) if cpf_text is not None else None

    total = _required_child(info, namespace, "total")
    icms = _required_child(total, namespace, "ICMSTot")
    cents = _amount(_value(icms, namespace, "vNF"))
    installments: set[str] = set()
    if (billing := _child(info, namespace, "cobr", required=False)) is not None:
        for dup in _children(billing, namespace, "dup"):
            if (when := _value(dup, namespace, "dVenc", required=False)) is not None:
                installments.add(_date(when))
    dates: list[JsonValue] = list(sorted(installments))
    due = min(installments) if installments else issue_date
    due_source = (
        "billing_installment"
        if installments
        else ("issue_date_fallback" if issue_date is not None else None)
    )
    return _doc(
        "NFE_XML" if key.model == "55" else "NFCE_XML",
        business_key=("nfe:" if key.model == "55" else "nfce:") + key.access_key,
        issuer_cnpj=issuer,
        beneficiary_cnpj=beneficiary,
        amount_cents=cents,
        due_date=due,
        recommended_action="verify-fiscal-document",
        payload={
            "access_key": key.access_key,
            "model": key.model,
            "issue_date": issue_date,
            "recipient_cpf": cpf,
            "due_date_source": due_source,
            "installment_due_dates": dates,
        },
    )


def _xml_doc(data: dict[str, JsonValue], mime: str) -> ExtractedDoc:
    try:
        root = data.get("root")
        if not isinstance(root, dict):
            return _triage(mime, "XML_STRUCTURE_INVALID")
        ns, local = _tag(root)
        if ns not in (_NFE_NS, "") or local not in ("NFe", "nfeProc"):
            return _triage(mime, "LAYOUT_NOT_HOMOLOGATED")
        return _nf_doc(root, ns, local)
    except _DocumentInvalid as exc:
        return _triage(mime, str(exc))


def _cents(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= _MAX_CENTS else None


def _safe_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        return None
    return value if all(unicodedata.category(char)[0] != "C" for char in value) else None


def _beneficiary(text: str) -> tuple[str | None, str | None]:
    lines = text.splitlines()
    parties: set[str] = set()
    invalid = False
    for at, line in enumerate(lines):
        if (marker := _BENEFICIARY.search(line)) is None:
            continue
        for segment in (line[marker.end() :], *lines[at + 1 : at + 3]):
            stop = _OTHER_PARTY.search(segment)
            snippet = segment[: stop.start()] if stop is not None else segment
            for match in _DEST_CNPJ.finditer(snippet):
                if validate_cnpj(match[0]):
                    parties.add(normalize_cnpj(match[0]))
                else:
                    invalid = True
            if stop is not None:
                break
    if len(parties) > 1:
        return None, "BENEFICIARY_CNPJ_AMBIGUOUS"
    if invalid:
        return None, "BENEFICIARY_CNPJ_INVALID"
    return next(iter(parties), None), None


def _boletos(text: str, *, ref: date | str | None) -> list[ExtractedDoc]:
    candidates = dict.fromkeys(match[0] for match in _BOLETO_CODES.finditer(text))
    for line in text.splitlines():
        if match := _BOLETO_LABEL.fullmatch(line):
            candidates.setdefault(match[1], None)
    validated: dict[str, tuple[str, str | None, str | None, int | None]] = {}
    for index, code in enumerate(candidates):
        if index == _MAX_DOCS:
            raise _DocumentInvalid("PAYMENT_CANDIDATE_LIMIT")
        digits = re.sub(r"[.\s-]", "", code)
        if len(digits) == 44:
            try:
                validate_nfe_access_key(digits)
            except PfoError:
                pass
            else:
                continue  # A numeric fiscal key is not a boleto barcode.
        try:
            parsed = parse_boleto(code, reference_date=ref)
        except PfoError:
            continue
        barcode = _safe_text(parsed.get("barcode_44"), 44)
        kind = _safe_text(parsed.get("kind"), 32)
        if barcode is None or kind is None:
            continue
        validated.setdefault(
            barcode,
            (
                kind,
                _safe_text(parsed.get("bank_code"), 3),
                _safe_text(parsed.get("due_date"), 10),
                _cents(parsed.get("amount_cents")),
            ),
        )
    if not validated:
        return []
    beneficiary, problem = _beneficiary(text)
    if len(validated) > 1 and beneficiary is not None:
        beneficiary, problem = None, "BENEFICIARY_CNPJ_UNSCOPED"
    return [
        _doc(
            "BOLETO",
            business_key="boleto:" + barcode,
            beneficiary_cnpj=beneficiary,
            amount_cents=amount,
            due_date=due,
            recommended_action="verify-payment-instrument",
            payload={
                "barcode_44": barcode,
                "kind": kind,
                "bank_code": bank,
                "beneficiary_status": problem,
            },
        )
        for barcode, (kind, bank, due, amount) in validated.items()
    ]


def _pix_codes(text: str) -> Iterator[str]:
    for index, start in enumerate(_PIX_BEGIN.finditer(text)):
        if index >= 64:
            raise _DocumentInvalid("PAYMENT_CANDIDATE_LIMIT")
        area = text[start.start() : start.start() + 4096]
        for suffix_at, ending in enumerate(_PIX_END.finditer(area)):
            if suffix_at >= 16:
                break
            yield area[: ending.end()].replace("\r", "").replace("\n", "")


def _pix(text: str) -> list[ExtractedDoc]:
    result = []
    seen: set[str] = set()
    for code in _pix_codes(text):
        if code in seen:
            continue
        seen.add(code)
        try:
            parsed = parse_brcode(code)
        except PfoError:
            continue
        merchant = _safe_text(parsed.get("merchant_name"), 99)
        if merchant is None:
            continue
        key = _safe_text(parsed.get("pix_key"), 99)
        txid = _safe_text(parsed.get("pix_txid"), 99)
        identifier = (
            txid
            if txid is not None and _TXID.fullmatch(txid)
            else hashlib.sha256(code.encode()).hexdigest()
        )
        result.append(
            _doc(
                "PIX_BRCODE",
                business_key="pix:" + identifier,
                amount_cents=_cents(parsed.get("amount_cents")),
                recommended_action="verify-payment-instrument",
                payload={
                    "pix_key": key,
                    "txid": txid,
                    "merchant_name": merchant,
                    "kind": _safe_text(parsed.get("kind"), 32),
                },
            )
        )
    return result


def _text_docs(data: dict[str, JsonValue], mime: str, ref: date | str | None) -> list[ExtractedDoc]:
    if data.get("active_content_detected") is True:
        return [_triage(mime, "ACTIVE_PDF_CONTENT")]
    source = data.get("text")
    if not isinstance(source, str) or not 1 <= len(source) <= _TEXT_LIMIT:
        return [_triage(mime, "TEXT_UNAVAILABLE")]
    folded = fold_document_text(source)
    if any(_LAYOUT_MANUAL.match(line) for line in folded.splitlines()[:8]):
        return [_triage(mime, "LAYOUT_NOT_HOMOLOGATED")]
    if looks_like_sinacor(folded):
        try:
            note = parse_sinacor_text(source)
        except PfoError as exc:
            reason = (
                "DOCUMENT_INJECTION_BLOCKED"
                if exc.code == "HIGH_RISK_BLOCKED"
                else "SINACOR_MALFORMED"
            )
            return [_triage(mime, reason)]
        return [
            _doc(
                "SINACOR",
                business_key=f"sinacor:{note.trade_date}:{note.note_number}",
                recommended_action="verify-brokerage-note",
                payload={
                    "note_number": note.note_number,
                    "trade_date": note.trade_date,
                    "total_fees_cents": note.total_fees_cents,
                    "total_irrf_cents": note.total_irrf_cents,
                    "operation_count": len(note.rows),
                },
            )
        ]
    try:
        docs = [*_boletos(source, ref=ref), *_pix(source)]
    except _DocumentInvalid as exc:
        return [_triage(mime, str(exc))]
    return docs or [_triage(mime, "LAYOUT_NOT_HOMOLOGATED")]


def _one(mime: str, data: dict[str, JsonValue], *, ref: date | str | None) -> list[ExtractedDoc]:
    if mime in {"application/xml", "text/xml"}:
        return [_xml_doc(data, mime)]
    if mime in {"text/plain", "text/html", "application/pdf"}:
        return _text_docs(data, mime, ref)
    return [_triage(mime, "LAYOUT_NOT_HOMOLOGATED")]


def extract_docs_from_sandbox_result(
    result: SandboxResult,
    *,
    reference_date: date | str | None = None,
) -> list[ExtractedDoc]:
    """Map a verified sandbox response to review candidates, without reading any source bytes."""
    status = result["parse_status"]
    mime = _safe_mime(result["mime_type"])
    if status in ("LOCKED", "SANDBOX_REJECTED"):
        return []
    if status != "PARSED":
        return [_triage(mime, "FORMAT_UNSUPPORTED")]
    if mime != "application/zip":
        docs = _one(mime, result["data"], ref=reference_date)
        return docs if len(docs) <= _MAX_DOCS else [_triage(mime, "DOCUMENT_LIMIT")]
    entries = result["data"].get("entries")
    if not isinstance(entries, list) or len(entries) > 64:
        return [_triage(mime, "ZIP_STRUCTURE_INVALID")]
    docs = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return [_triage(mime, "ZIP_STRUCTURE_INVALID")]
        entry_mime, data = entry.get("mime_type"), entry.get("data")
        if not isinstance(entry_mime, str) or not isinstance(data, dict):
            return [_triage(mime, "ZIP_STRUCTURE_INVALID")]
        extracted = (
            _one(entry_mime, data, ref=reference_date)
            if entry.get("parse_status") == "PARSED"
            else [_triage(entry_mime, "ZIP_ENTRY_NOT_PARSED")]
        )
        for doc in extracted:
            doc["payload"]["entry_index"] = index
        docs.extend(extracted)
        if len(docs) > _MAX_DOCS:
            return [_triage(mime, "DOCUMENT_LIMIT")]
    return docs or [_triage(mime, "LAYOUT_NOT_HOMOLOGATED")]


@dataclass(frozen=True, slots=True)
class _Source:
    sha256: str
    blob_rel_path: str
    received_at: str


def _source(conn: sqlite3.Connection, profile: str, message: str, attachment: str) -> _Source:
    if profile not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    require_active_context(conn, profile)
    row = conn.execute(
        """SELECT a.sha256, a.blob_rel_path, m.received_at FROM mail_attachments a
        JOIN mail_messages m ON m.message_pk=a.message_pk AND m.profile_id=a.profile_id
        WHERE a.profile_id=? AND a.message_pk=? AND a.attachment_pk=?""",
        (profile, message, attachment),
    ).fetchone()
    if row is None:
        raise PfoError(
            "SECURITY_ERROR",
            "Anexo não pertence à mensagem do perfil autorizado.",
            details={"code": "DLP_PROFILE_BOUNDARY"},
        )
    return _Source(str(row[0]), str(row[1]), str(row[2]))


def _persist(
    conn: sqlite3.Connection,
    *,
    doc: ExtractedDoc,
    profile: str,
    message: str,
    attachment: str,
) -> PersistedDocument:
    payload = json.dumps(
        doc["payload"], ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    values = (
        profile,
        message,
        attachment,
        doc["doc_type"],
        doc["business_key"],
        doc["issuer_cnpj"],
        doc["beneficiary_cnpj"],
        doc["amount_cents"],
        doc["due_date"],
        doc["recommended_action"],
        payload,
    )
    existing = conn.execute(
        """SELECT doc_id FROM mail_extracted_docs WHERE profile_id=? AND message_pk=? AND attachment_pk=?
        AND doc_type=? AND business_key IS ? AND issuer_cnpj IS ? AND beneficiary_cnpj IS ?
        AND amount_cents IS ? AND due_date IS ? AND recommended_action=? AND payload_json=?
        ORDER BY created_at, doc_id LIMIT 1""",
        values,
    ).fetchone()
    doc_id = new_id("mdoc") if existing is None else str(existing[0])
    if existing is None:
        conn.execute(
            """INSERT INTO mail_extracted_docs (
                profile_id, message_pk, attachment_pk, doc_type, business_key, issuer_cnpj,
                beneficiary_cnpj, amount_cents, due_date, recommended_action, payload_json, doc_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*values, doc_id, now_utc_iso()),
        )
    return {
        **doc,
        "doc_id": doc_id,
        "created": existing is None,
        "existing_business_key_doc_ids": (),
    }


def _persist_parsed_attachment(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    message_pk: str,
    attachment_pk: str,
    source: _Source,
    parsed: SandboxResult,
) -> AttachmentExtraction:
    # Boleto epoch selection follows the original received date, not today's clock.
    try:
        received = date.fromisoformat(source.received_at[:10])
    except ValueError:
        raise PfoError("INTEGRITY_ERROR", "Data local da mensagem inválida.") from None
    extracted = extract_docs_from_sandbox_result(parsed, reference_date=received)
    with transaction(conn, immediate=True):
        if _source(conn, profile_id, message_pk, attachment_pk) != source:
            raise PfoError("INTEGRITY_ERROR", "A referência do anexo mudou durante a extração.")
        docs = [
            _persist(
                conn, doc=doc, profile=profile_id, message=message_pk, attachment=attachment_pk
            )
            for doc in extracted
        ]
        opened: list[str] = []
        for doc in docs:
            if (key := doc["business_key"]) is not None:
                doc["existing_business_key_doc_ids"] = tuple(
                    doc_id
                    for doc_id in correlate_business_key(
                        conn, profile_id=profile_id, business_key=key
                    )
                    if doc_id != doc["doc_id"]
                )
                opened.extend(
                    detect_and_record_conflicts(
                        conn, profile_id=profile_id, incoming_doc_id=doc["doc_id"]
                    )
                )
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_attachment",
            entity_id=attachment_pk,
            action="ATTACHMENT_DOCS_EXTRACTED",
            actor="system",
            details={
                "parse_status": parsed["parse_status"],
                "documents_count": len(docs),
                "inserted_count": sum(doc["created"] for doc in docs),
                "manual_triage_count": sum(doc["doc_type"] == "TRIAGE_MANUAL" for doc in docs),
                "opened_conflict_count": len(opened),
            },
        )
    return {
        "parse_status": parsed["parse_status"],
        "documents": docs,
        "opened_conflict_ids": tuple(opened),
    }


def extract_and_persist_attachment_docs(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    message_pk: str,
    attachment_pk: str,
) -> AttachmentExtraction:
    """Extract evidence candidates. Protected PDFs require the local unlock service."""
    source = _source(conn, profile_id, message_pk, attachment_pk)
    parsed = parse_attachment_in_sandbox(
        conn, base_dir, profile_id=profile_id, attachment_pk=attachment_pk
    )
    return _persist_parsed_attachment(
        conn,
        profile_id=profile_id,
        message_pk=message_pk,
        attachment_pk=attachment_pk,
        source=source,
        parsed=parsed,
    )
