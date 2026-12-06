"""FR-064: compare independent payment evidence without authorizing any payment."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from typing import Literal, NoReturn, TypedDict

from pfo.core.audit import new_id
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.auth_verifier import DomainAuth
from pfo.mail_guard.blob_store import record_mail_audit
from pfo.mail_guard.cnpj import normalize_cnpj, validate_cnpj
from pfo.storage.db import transaction

ExternalConfirmation = Literal[
    "BANK_CONFIRMED",
    "BENEFICIARY_UNVERIFIED",
    "BENEFICIARY_MISMATCH",
    "PORTAL_VERIFY_REQUIRED",
    "NOT_APPLICABLE",
]

_FISCAL_DOCS = frozenset({"NFE_XML", "NFCE_XML"})
_MAX_SQLITE_INT = (1 << 63) - 1
_EMAIL_CHANGE_TEXT_LIMIT = 65_536
_CHANGE = (
    r"\b(?:alter\w*|atuali[sz]\w*|troc\w*|substitu\w*|mud\w*|nov[ao]s?|"
    r"retific\w*|desconsider\w*)\b"
)
_PAYMENT_DETAIL = (
    r"\b(?:dados bancarios|conta(?: bancaria| corrente)?|agencia|"
    r"(?:chave )?pix|beneficiari[oa])\b"
)
_BANK_CHANGE = re.compile(
    rf"(?:{_CHANGE}[^.!?]{{0,100}}{_PAYMENT_DETAIL}|"
    rf"{_PAYMENT_DETAIL}[^.!?]{{0,100}}{_CHANGE})"
)


class BeneficiaryEvaluation(TypedDict):
    doc_id: str
    profile_id: str
    external_confirmation: ExternalConfirmation
    promotion_blocked: bool
    recommended_action: str
    reason_codes: tuple[str, ...]
    beneficiary_id: str | None
    bank_ref_id: str | None
    domain_auth: DomainAuth | None


def _require_profile(conn: sqlite3.Connection, profile_id: str) -> None:
    if profile_id not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    require_active_context(conn, profile_id)


def _text(value: object, field: str, *, limit: int = 200) -> str:
    if isinstance(value, str) and len(value) <= limit and value.isprintable() and value.strip():
        return value.strip()
    raise PfoError("VALIDATION_ERROR", "Campo textual inválido.", details={"field": field})


def _optional_text(value: object, field: str, *, limit: int = 200) -> str | None:
    return None if value is None else _text(value, field, limit=limit)


def _fold(value: str) -> str:
    text = unicodedata.normalize("NFKD", value.casefold())
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).split())


def detect_email_bank_change_attempt(text: str) -> bool:
    """Advisory only. A match calls for verify-out-of-band, never a registry write."""
    return bool(_BANK_CHANGE.search(_fold(text[:_EMAIL_CHANGE_TEXT_LIMIT])))


def _tax_id(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and len(value) <= 40:
        if validate_cnpj(value):
            return normalize_cnpj(value)
        cpf = re.sub(r"[.\s-]", "", value)
        if re.fullmatch(r"[0-9]{11}", cpf) and len(set(cpf)) > 1:
            for length in (9, 10):
                total = sum(
                    (ord(digit) - 48) * (length + 1 - index)
                    for index, digit in enumerate(cpf[:length])
                )
                if total * 10 % 11 % 10 != ord(cpf[length]) - 48:
                    break
            else:
                return cpf
    raise PfoError("VALIDATION_ERROR", "Informe CPF ou CNPJ válido em formato textual.")


def _cents(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is int and 0 <= value <= _MAX_SQLITE_INT:
        return value
    raise PfoError("VALIDATION_ERROR", "Valor inválido. Use centavos inteiros não negativos.")


def _blocked_change(
    conn: sqlite3.Connection,
    profile_id: str,
    *,
    actor: str,
    origin: str,
    bank_evidence: bool = False,
) -> None:
    if actor == "human" and origin == "local_cli":
        return
    code = (
        "BANK_EVIDENCE_MUTATION_BLOCKED"
        if bank_evidence
        else "BENEFICIARY_REGISTRY_MUTATION_BLOCKED"
    )
    actor_label = actor if actor in ("human", "agent", "system") else "system"
    record_mail_audit(
        conn,
        profile_id=profile_id,
        entity_type="mail_external_bank_refs" if bank_evidence else "mail_beneficiaries",
        entity_id="independent-evidence" if bank_evidence else "registry",
        action="BANK_EVIDENCE_CHANGE_BLOCKED" if bank_evidence else "BENEFICIARY_CHANGE_BLOCKED",
        actor=actor_label,
        details={"code": code, "recommended_action": "verify-out-of-band"},
    )
    raise PfoError(
        "SECURITY_ERROR",
        "Só o titular pelo canal humano local pode registrar essa evidência.",
        details={"code": code, "recommended_action": "verify-out-of-band"},
    )


def upsert_local_beneficiary(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    name: str,
    cnpj_cpf: str,
    bank_code: str | None = None,
    branch: str | None = None,
    account_number: str | None = None,
    pix_key: str | None = None,
    actor: str = "human",
    origin: str = "local_cli",
) -> str:
    """Set the whole local entry. Actor/origin describe the trusted caller, not email data."""
    _require_profile(conn, profile_id)
    _blocked_change(conn, profile_id, actor=actor, origin=origin)
    tax_id = _tax_id(cnpj_cpf)
    if tax_id is None:
        raise PfoError("VALIDATION_ERROR", "CPF ou CNPJ é obrigatório.")
    label = _text(name, "name")
    routing = (
        _optional_text(bank_code, "bank_code", limit=24),
        _optional_text(branch, "branch", limit=32),
        _optional_text(account_number, "account_number", limit=40),
        _optional_text(pix_key, "pix_key", limit=140),
    )
    with transaction(conn, immediate=True):
        _require_profile(conn, profile_id)
        before = conn.execute(
            "SELECT beneficiary_id FROM mail_beneficiaries WHERE profile_id=? AND cnpj_cpf=?",
            (profile_id, tax_id),
        ).fetchone()
        identifier = new_id("mben") if before is None else str(before[0])
        now = now_utc_iso()
        conn.execute(
            """INSERT INTO mail_beneficiaries (
                beneficiary_id, profile_id, name, cnpj_cpf, bank_code, branch, account_number,
                pix_key, updated_by, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'human', ?, ?)
            ON CONFLICT(profile_id, cnpj_cpf) DO UPDATE SET name=excluded.name,
                bank_code=excluded.bank_code, branch=excluded.branch,
                account_number=excluded.account_number, pix_key=excluded.pix_key,
                updated_by='human', updated_at=excluded.updated_at""",
            (identifier, profile_id, label, tax_id, *routing, now, now),
        )
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_beneficiary",
            entity_id=identifier,
            action="BENEFICIARY_CREATED" if before is None else "BENEFICIARY_UPDATED",
            actor="human",
            details={"source": "local_cli"},
        )
    return identifier


def _document(conn: sqlite3.Connection, profile_id: str, doc_id: str) -> sqlite3.Row:
    _require_profile(conn, profile_id)
    row: sqlite3.Row | None = conn.execute(
        """SELECT doc_type, issuer_cnpj, beneficiary_cnpj, amount_cents, payload_json
        FROM mail_extracted_docs WHERE profile_id=? AND doc_id=?""",
        (profile_id, _text(doc_id, "doc_id")),
    ).fetchone()
    if row is None:
        raise PfoError(
            "SECURITY_ERROR",
            "Documento indisponível no perfil autorizado.",
            details={"code": "DLP_PROFILE_BOUNDARY"},
        )
    return row


def _invalid_json_number(_: str) -> NoReturn:
    raise ValueError


def _document_payload(value: str) -> dict[str, object]:
    obj = json.loads(value, parse_float=_invalid_json_number, parse_constant=_invalid_json_number)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def _local_by_id(
    conn: sqlite3.Connection, profile_id: str, tax_id: str | None
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        """SELECT beneficiary_id, cnpj_cpf, name, pix_key, bank_code, branch, account_number
        FROM mail_beneficiaries WHERE profile_id=? AND updated_by='human' AND cnpj_cpf=?""",
        (profile_id, tax_id),
    ).fetchone()
    return row


def _bank_sources(
    conn: sqlite3.Connection,
    profile_id: str,
    doc_id: str,
    *,
    declaration: bool,
) -> sqlite3.Cursor:
    return conn.execute(
        """SELECT bank_ref_id, bank_beneficiary_cnpj, bank_beneficiary_name, bank_amount_cents,
                  bank.verified_at, bank.rowid AS sequence
        FROM mail_external_bank_refs AS bank WHERE profile_id=? AND doc_id=?
        AND EXISTS (
            SELECT 1 FROM mail_audit_events AS provenance
            WHERE provenance.profile_id=bank.profile_id
              AND provenance.entity_type='mail_bank_reference' AND provenance.entity_id=bank.bank_ref_id
              AND provenance.action='BANK_REFERENCE_DECLARED' AND provenance.actor='agent'
        ) = ?
        ORDER BY verified_at DESC, bank.rowid DESC""",
        (profile_id, doc_id, int(declaration)),
    )


def _evaluate(
    conn: sqlite3.Connection,
    *,
    doc: sqlite3.Row,
    profile_id: str,
    doc_id: str,
    domain_auth: DomainAuth | None,
) -> BeneficiaryEvaluation:
    result: BeneficiaryEvaluation = {
        "doc_id": doc_id,
        "profile_id": profile_id,
        "external_confirmation": "BENEFICIARY_UNVERIFIED",
        "promotion_blocked": True,
        "recommended_action": "verify-out-of-band",
        "reason_codes": (),
        "beneficiary_id": None,
        "bank_ref_id": None,
        "domain_auth": domain_auth,
    }
    kind = doc["doc_type"]
    if kind == "DTE_NOTICE":
        result["external_confirmation"] = "PORTAL_VERIFY_REQUIRED"
        result["recommended_action"] = "verify-official-portal"
        return result
    if kind in ("SINACOR", "TRIAGE_MANUAL"):
        result["external_confirmation"] = "NOT_APPLICABLE"
        result["promotion_blocked"] = False  # This axis is N/A, not permission to pay/promote.
        result["recommended_action"] = (
            "manual-triage" if kind == "TRIAGE_MANUAL" else "verify-brokerage-note"
        )
        return result

    bank = _bank_sources(conn, profile_id, doc_id, declaration=False).fetchone()
    if bank is not None:
        result["bank_ref_id"] = str(bank["bank_ref_id"])
    try:
        payload = _document_payload(doc["payload_json"])
        # T-048 uses beneficiary_cnpj for XML dest/CNPJ (the recipient of the goods).
        # Only emit/CNPJ identifies the putative payee of a fiscal document.
        declared = (
            doc["issuer_cnpj"]
            if kind in _FISCAL_DOCS
            else (
                doc["beneficiary_cnpj"]
                if doc["beneficiary_cnpj"] is not None
                else doc["issuer_cnpj"]
            )
        )
        doc_tax_id = _tax_id(declared)
        doc_amount = _cents(doc["amount_cents"])
        pix = _optional_text(payload.get("pix_key"), "pix_key", limit=140)
        doc_name = _optional_text(payload.get("beneficiary_name"), "beneficiary_name")
        bank_tax_id = _tax_id(bank["bank_beneficiary_cnpj"]) if bank is not None else None
        bank_amount = _cents(bank["bank_amount_cents"]) if bank is not None else None
        bank_name = (
            _optional_text(bank["bank_beneficiary_name"], "bank_beneficiary_name")
            if bank is not None
            else None
        )
        routing = {
            field: _optional_text(payload.get(field), field, limit=40)
            for field in ("bank_code", "branch", "account_number")
        }
    except (TypeError, ValueError, RecursionError, PfoError):
        result["reason_codes"] = ("INVALID_SOURCE_FIELDS",)
        return result

    # Prefer the declared tax ID. Pix alone identifies it only via a unique local entry.
    pix_ids = (
        [
            str(row[0])
            for row in conn.execute(
                """SELECT cnpj_cpf FROM mail_beneficiaries
                WHERE profile_id=? AND updated_by='human' AND pix_key=? LIMIT 2""",
                (profile_id, pix),
            )
        ]
        if pix is not None
        else []
    )
    doc_identity = doc_tax_id or (pix_ids[0] if len(pix_ids) == 1 else None)
    local = _local_by_id(conn, profile_id, doc_identity or bank_tax_id)
    missing: list[str] = []
    mismatches: list[str] = []
    if doc_identity is None:
        missing.append("DOCUMENT_BENEFICIARY_UNVERIFIED")
    if local is None:
        missing.append("LOCAL_BENEFICIARY_NOT_FOUND")
    else:
        result["beneficiary_id"] = str(local["beneficiary_id"])
        if pix is not None:
            if local["pix_key"] is None:
                missing.append("LOCAL_PIX_KEY_UNVERIFIED")
            elif pix != local["pix_key"]:
                mismatches.append("PIX_KEY_MISMATCH")
        for field, value in routing.items():
            if value is not None:
                if local[field] is None:
                    missing.append("LOCAL_" + field.upper() + "_UNVERIFIED")
                elif value != local[field]:
                    mismatches.append(field.upper() + "_MISMATCH")
    if len(pix_ids) > 1:
        missing.append("LOCAL_PIX_KEY_AMBIGUOUS")
    if (
        doc_tax_id is not None
        and any(value != doc_tax_id for value in pix_ids)
        and "PIX_KEY_MISMATCH" not in mismatches
    ):
        mismatches.append("PIX_KEY_MISMATCH")
    if bank is None:
        missing.append("BANK_REFERENCE_NOT_FOUND")
    elif bank_tax_id is None:
        missing.append("BANK_BENEFICIARY_UNVERIFIED")
    elif doc_identity is not None and bank_tax_id != doc_identity:
        mismatches.append("TAX_ID_MISMATCH")
    if doc_amount != bank_amount:
        if doc_amount is None or bank_amount is None:
            missing.append("AMOUNT_UNVERIFIED")
        else:
            mismatches.append("AMOUNT_MISMATCH")
    # Merchant names from BR Code are display labels, not legal identities.
    names = {
        _fold(name)
        for name in (doc_name, bank_name, local["name"] if local else None)
        if name is not None
    }
    if len(names) > 1:
        mismatches.append("BENEFICIARY_NAME_MISMATCH")
    declared_mismatches: set[str] = set()
    for claim in _bank_sources(conn, profile_id, doc_id, declaration=True):
        # A newer unverified claim can warn of a divergence, never fill a
        # trusted value or clear a prior warning. A human check supersedes it.
        if bank is not None and (claim["verified_at"], claim["sequence"]) <= (
            bank["verified_at"],
            bank["sequence"],
        ):
            break
        for code, expected, observed in (
            ("DECLARED_BANK_TAX_ID_MISMATCH", doc_identity, claim["bank_beneficiary_cnpj"]),
            ("DECLARED_BANK_AMOUNT_MISMATCH", doc_amount, claim["bank_amount_cents"]),
        ):
            if expected is not None and observed is not None and observed != expected:
                declared_mismatches.add(code)
        claimed_name = claim["bank_beneficiary_name"]
        if isinstance(claimed_name, str) and names and _fold(claimed_name) not in names:
            declared_mismatches.add("DECLARED_BANK_NAME_MISMATCH")
    mismatches.extend(sorted(declared_mismatches))

    result["reason_codes"] = tuple(mismatches + missing)
    if mismatches:
        result["external_confirmation"] = "BENEFICIARY_MISMATCH"
    elif not missing:
        result["external_confirmation"] = "BANK_CONFIRMED"
        result["promotion_blocked"] = False
        result["recommended_action"] = "review-confirmed-evidence"
    return result


def evaluate_beneficiary_three_sources(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    doc_id: str,
    domain_auth: DomainAuth | None = None,
) -> BeneficiaryEvaluation:
    """Read a consistent profile snapshot. Domain authentication cannot confer bank trust."""
    with transaction(conn):
        return _evaluate(
            conn,
            doc=_document(conn, profile_id, doc_id),
            profile_id=profile_id,
            doc_id=doc_id,
            domain_auth=domain_auth,
        )


def reconcile_doc_with_bank_ref(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    doc_id: str,
    bank_ref: str,
    bank_beneficiary_cnpj: str | None = None,
    bank_beneficiary_name: str | None = None,
    bank_amount_cents: int | None = None,
    actor: str = "human",
    origin: str = "local_cli",
    domain_auth: DomainAuth | None = None,
) -> BeneficiaryEvaluation:
    """Append trusted bank evidence or record a non-authoritative MCP declaration."""
    _require_profile(conn, profile_id)
    declaration = actor == "agent" and origin == "mcp"
    if not declaration:
        _blocked_change(conn, profile_id, actor=actor, origin=origin, bank_evidence=True)
    reference = _text(bank_ref, "bank_ref")
    tax_id = _tax_id(bank_beneficiary_cnpj)
    name = _optional_text(bank_beneficiary_name, "bank_beneficiary_name")
    amount = _cents(bank_amount_cents)
    with transaction(conn, immediate=True):
        doc = _document(conn, profile_id, doc_id)
        ref_id = new_id("mbref")
        conn.execute(
            """INSERT INTO mail_external_bank_refs (
                bank_ref_id, profile_id, doc_id, bank_ref, bank_beneficiary_cnpj,
                bank_beneficiary_name, bank_amount_cents, verified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (ref_id, profile_id, doc_id, reference, tax_id, name, amount, now_utc_iso()),
        )
        if declaration:
            record_mail_audit(
                conn,
                profile_id=profile_id,
                entity_type="mail_bank_reference",
                entity_id=ref_id,
                action="BANK_REFERENCE_DECLARED",
                actor="agent",
                details={"channel": "mcp", "independent_evidence": False, "doc_id": doc_id},
            )
            return _evaluate(
                conn, doc=doc, profile_id=profile_id, doc_id=doc_id, domain_auth=domain_auth
            )
        result = _evaluate(
            conn, doc=doc, profile_id=profile_id, doc_id=doc_id, domain_auth=domain_auth
        )
        status = result["external_confirmation"]
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_extracted_doc",
            entity_id=doc_id,
            action=(
                "BENEFICIARY_MISMATCH_BLOCKED"
                if status == "BENEFICIARY_MISMATCH"
                else "BENEFICIARY_RECONCILED"
            ),
            actor="human",
            details={
                "channel": "local_cli",
                "bank_evidence_id": ref_id,
                "external_confirmation": status,
                "promotion_blocked": result["promotion_blocked"],
                "reason_codes": result["reason_codes"],
            },
        )
        return result
