"""FR-059: independent trust axes, append-only history and bound human decisions."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, TypedDict, TypeVar

from pfo.core.audit import new_id
from pfo.core.clock import format_utc_iso, now_utc, parse_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.auth_verifier import DnsTxtResolver, DomainAuth, verify_message_auth
from pfo.mail_guard.blob_store import record_mail_audit
from pfo.mail_guard.reconciler import ExternalConfirmation, evaluate_beneficiary_three_sources
from pfo.storage.db import transaction

DocIntegrity = Literal[
    "CONFLICT_DETECTED", "MALFORMED", "ENCRYPTED_LOCKED", "UNSUPPORTED_LAYOUT", "HOMOLOGATED_OK"
]
HumanAuthorization = Literal["PENDING", "APPROVED_BOUND", "REJECTED", "EXPIRED"]
HumanDecision = Literal["APPROVED_BOUND", "REJECTED"]

_DOMAINS: tuple[DomainAuth, ...] = (
    "VERIFIED_PASS",
    "CLAIM_UNVERIFIED",
    "SOFT_FAIL",
    "HARD_FAIL",
    "IDN_CONFUSABLE",
)
_INTEGRITIES: tuple[DocIntegrity, ...] = (
    "CONFLICT_DETECTED",
    "MALFORMED",
    "ENCRYPTED_LOCKED",
    "UNSUPPORTED_LAYOUT",
    "HOMOLOGATED_OK",
)
_EXTERNALS: tuple[ExternalConfirmation, ...] = (
    "BENEFICIARY_MISMATCH",
    "BENEFICIARY_UNVERIFIED",
    "PORTAL_VERIFY_REQUIRED",
    "BANK_CONFIRMED",
    "NOT_APPLICABLE",
)
_HUMAN_STATES: tuple[HumanAuthorization, ...] = ("PENDING", "APPROVED_BOUND", "REJECTED", "EXPIRED")
_AXIS_VALUES = {
    "domain_auth": _DOMAINS,
    "doc_integrity": _INTEGRITIES,
    "external_confirmation": _EXTERNALS,
    "human_authorization": _HUMAN_STATES,
}
_HOMOLOGATED = frozenset({"NFE_XML", "NFCE_XML", "BOLETO", "PIX_BRCODE", "SINACOR", "DTE_NOTICE"})
_BAD_LAYOUT = frozenset(
    {
        "MALFORMED",
        "DOCUMENT_INJECTION_BLOCKED",
        "SINACOR_MALFORMED",
        "XML_STRUCTURE_INVALID",
        "XML_NAMESPACE_MISMATCH",
        "ZIP_STRUCTURE_INVALID",
        "NFE_STRUCTURE_INVALID",
        "NFE_CNPJ_INVALID",
        "NFE_CPF_INVALID",
        "NFE_DATE_INVALID",
        "NFE_AMOUNT_INVALID",
        "NFE_KEY_INVALID",
        "NFE_KEY_ISSUER_MISMATCH",
        "NFE_KEY_METADATA_MISMATCH",
        "NFE_KEY_DATE_MISMATCH",
        "NFE_PROTOCOL_KEY_MISMATCH",
        "NFE_RECIPIENT_AMBIGUOUS",
    }
)
_TRIAGE_CODES = _BAD_LAYOUT | {
    "XML_SCHEMA_UNSUPPORTED",
    "LAYOUT_NOT_HOMOLOGATED",
    "ACTIVE_PDF_CONTENT",
    "TEXT_UNAVAILABLE",
    "PAYMENT_CANDIDATE_LIMIT",
    "FORMAT_UNSUPPORTED",
    "DOCUMENT_LIMIT",
    "ZIP_ENTRY_NOT_PARSED",
}
_PARSER_STATES = ("PENDING", "PARSED", "UNSUPPORTED", "LOCKED", "SANDBOX_REJECTED")
_REVIEW_ACTIONS = (
    "manual-triage",
    "verify-fiscal-document",
    "verify-payment-instrument",
    "verify-brokerage-note",
    "verify-official-portal",
)
_EXTERNAL_REASONS = frozenset(
    {
        "INVALID_SOURCE_FIELDS",
        "DOCUMENT_BENEFICIARY_UNVERIFIED",
        "LOCAL_BENEFICIARY_NOT_FOUND",
        "LOCAL_PIX_KEY_UNVERIFIED",
        "PIX_KEY_MISMATCH",
        "LOCAL_PIX_KEY_AMBIGUOUS",
        "BANK_REFERENCE_NOT_FOUND",
        "BANK_BENEFICIARY_UNVERIFIED",
        "TAX_ID_MISMATCH",
        "AMOUNT_UNVERIFIED",
        "AMOUNT_MISMATCH",
        "BENEFICIARY_NAME_MISMATCH",
        *(f"{field}_MISMATCH" for field in ("BANK_CODE", "BRANCH", "ACCOUNT_NUMBER")),
        *(f"LOCAL_{field}_UNVERIFIED" for field in ("BANK_CODE", "BRANCH", "ACCOUNT_NUMBER")),
    }
)
_FIELDS = frozenset(
    {
        "amount_cents",
        "due_date",
        "doc_type",
        "issuer_cnpj",
        "beneficiary_cnpj",
        "payload.pix_key",
        "payload.barcode_44",
        "payload.recipient_cpf",
    }
)
_AUDIT_ACTIONS = frozenset(
    {
        "INGESTED",
        "DEDUPLICATED",
        "AUTH_VERIFIED",
        "SANDBOX_PARSE",
        "ATTACHMENT_DOCS_EXTRACTED",
        "DOC_CONFLICT_OPENED",
        "DOC_CONFLICT_RESOLVED",
        "DTE_NOTICE_CLASSIFIED",
        "PDF_UNLOCK_SUCCEEDED",
        "PDF_UNLOCK_FAILED",
        "MESSAGE_SUPPRESSED_LOCALLY",
        "MESSAGE_UNSUPPRESSED_LOCALLY",
        "BENEFICIARY_RECONCILED",
        "BENEFICIARY_MISMATCH_BLOCKED",
        "TRUST_ASSESSMENT_RECORDED",
        "TRUST_AXIS_CHANGED",
        "HUMAN_AUTHORIZATION_RECORDED",
        "HUMAN_AUTHORIZATION_BLOCKED",
    }
)
_HASH = re.compile(r"[a-fA-F0-9]{64}")
_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_DNS = re.compile(r"(?=.{1,253}$)(?:[a-z0-9_-]{1,63}\.)*[a-z0-9_-]{1,63}", re.ASCII | re.I)
_MIME = re.compile(r"[a-z0-9!#$&^_.+-]{1,64}/[a-z0-9!#$&^_.+-]{1,64}")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_T = TypeVar("_T", bound=str)


class TrustAssessment(TypedDict):
    assessment_id: str | None
    profile_id: str
    message_pk: str
    assessed_at: str | None
    domain_auth: DomainAuth
    doc_integrity: DocIntegrity
    external_confirmation: ExternalConfirmation
    human_authorization: HumanAuthorization
    promotion_allowed: bool
    bound_hash: str
    evidence: dict[str, object]


class MessageTrustReport(TrustAssessment):
    assessment_stale: bool
    current_bound_hash: str
    attachments: list[dict[str, object]]
    documents: list[dict[str, object]]
    open_conflicts: list[dict[str, object]]
    flags: dict[str, bool]
    audit_trail: list[dict[str, object]]


def _object(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def _read_json(value: object) -> dict[str, object] | None:
    if isinstance(value, str):
        try:
            decoded = json.loads(value, parse_float=str, parse_constant=str)
            return decoded if isinstance(decoded, dict) else None
        except (ValueError, RecursionError):
            pass
    return None


def _one_of(value: object, choices: tuple[_T, ...], default: _T) -> _T:
    return next((name for name in choices if name == value), default)


def _enum(value: object, options: Sequence[str]) -> str | None:
    return value if isinstance(value, str) and value in options else None


def _allowed(value: object, options: frozenset[str] | set[str]) -> list[str]:
    return [item for item in _list(value) if isinstance(item, str) and item in options]


def _matching(value: object, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _int(value: object) -> int | None:
    return value if type(value) is int else None


def _authentication(value: object) -> dict[str, object]:
    """Project evidence by field, never copy raw headers or arbitrary verifier extras."""
    fields = _object(value)
    claims: list[dict[str, object]] = []
    for item in _list(fields.get("observed_at_delivery"))[:8]:
        claim = _object(item)
        results = (
            "pass",
            "fail",
            "softfail",
            "neutral",
            "none",
            "policy",
            "temperror",
            "permerror",
        )
        methods = {
            name: state
            for name, status in _object(claim.get("methods")).items()
            if name in ("dkim", "dmarc", "spf") and (state := _enum(status, results)) is not None
        }
        claims.append(
            {
                "authserv_id": _matching(claim.get("authserv_id"), _DNS),
                "trusted_boundary": claim.get("trusted_boundary") is True,
                "methods": methods,
            }
        )
    verified = _object(fields.get("cryptographically_verified"))
    dkim: list[dict[str, object]] = []
    for item in _list(verified.get("dkim"))[:8]:
        detail = _object(item)
        dkim.append(
            {
                "signing_domain": _matching(detail.get("signing_domain"), _DNS),
                "algorithm": _enum(detail.get("algorithm"), ("rsa-sha256", "ed25519-sha256")),
                "status": _enum(
                    detail.get("status"),
                    (
                        "PASS",
                        "PARTIAL_BODY_LENGTH",
                        "BODY_HASH_MISMATCH",
                        "SIGNATURE_MISMATCH",
                        "INVALID_OR_UNAVAILABLE_PUBLIC_KEY",
                        "INVALID_SIGNATURE_TAGS",
                        "EXPIRED_SIGNATURE",
                    ),
                ),
                "aligned": detail.get("aligned") is True,
                "partial_body_length_rejected": detail.get("partial_body_length_rejected") is True,
                "body_length_tag": _int(detail.get("body_length_tag")),
                "covered_unsubscribe_fields": _allowed(
                    detail.get("covered_unsubscribe_fields"),
                    {"list-unsubscribe", "list-unsubscribe-post"},
                ),
            }
        )
    dmarc = _object(verified.get("dmarc"))
    heuristic = _object(fields.get("heuristic"))
    return {
        "observed_at_delivery": claims,
        "cryptographically_verified": {
            "dkim": dkim,
            "dmarc": {
                "tree_walk_queries": [
                    domain
                    for item in _list(dmarc.get("tree_walk_queries"))[:80]
                    if (domain := _matching(item, _DNS)) is not None
                    and domain.startswith("_dmarc.")
                ],
                "policy_domain": _matching(dmarc.get("policy_domain"), _DNS),
                "organizational_domain": _matching(dmarc.get("organizational_domain"), _DNS),
                "effective_policy": _enum(
                    dmarc.get("effective_policy"), ("none", "quarantine", "reject")
                ),
                "adkim": _enum(dmarc.get("adkim"), ("r", "s")),
                "aligned_dkim": dmarc.get("aligned_dkim") is True,
                "dns_indeterminate": dmarc.get("dns_indeterminate") is True,
            },
        },
        "heuristic": {
            "author_domain": _matching(heuristic.get("author_domain"), _DNS),
            "author_idn_findings": _allowed(
                heuristic.get("author_idn_findings"),
                {
                    "INVISIBLE_OR_BIDI_CONTROL",
                    "MIXED_SCRIPT",
                    "CONFUSABLE_SKELETON",
                },
            ),
            "signing_domains_flagged": _int(heuristic.get("signing_domains_flagged")) or 0,
            "malformed_or_missing_from": heuristic.get("malformed_or_missing_from") is True,
        },
        "unsub_dkim_aligned": fields.get("unsub_dkim_aligned") is True,
    }


def _message(conn: sqlite3.Connection, profile_id: str, message_pk: str) -> sqlite3.Row:
    if profile_id not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    if _matching(message_pk, _ID) is None:
        raise PfoError("VALIDATION_ERROR", "Identificador da mensagem inválido.")
    require_active_context(conn, profile_id)
    row: sqlite3.Row | None = conn.execute(
        """SELECT account_id, raw_sha256, blob_rel_path, sender_address, received_at, subject_sanitized,
            has_list_unsub, unsub_dkim_aligned, suppressed_locally FROM mail_messages
        WHERE profile_id=? AND message_pk=?""",
        (profile_id, message_pk),
    ).fetchone()
    if row is None:
        raise PfoError(
            "SECURITY_ERROR",
            "Mensagem indisponível no perfil autorizado.",
            details={"code": "DLP_PROFILE_BOUNDARY"},
        )
    return row


def _triage_reason(row: sqlite3.Row) -> str | None:
    payload = _read_json(row["payload_json"])
    if (
        payload is None
        or payload.get("malformed") is True
        or payload.get("parse_status") == "MALFORMED"
    ):
        return "MALFORMED"
    reason = payload.get("reason")
    return reason if isinstance(reason, str) and reason in _TRIAGE_CODES else None


def _integrity(
    attachments: list[sqlite3.Row], docs: list[sqlite3.Row], open_conflict: bool
) -> tuple[DocIntegrity, list[str]]:
    states = {row["parse_status"] for row in attachments}
    reasons = {_triage_reason(doc) for doc in docs}
    signals = (
        ("CONFLICT_DETECTED", open_conflict),
        ("MALFORMED", "SANDBOX_REJECTED" in states or not reasons.isdisjoint(_BAD_LAYOUT)),
        ("ENCRYPTED_LOCKED", "LOCKED" in states),
        (
            "UNSUPPORTED_LAYOUT",
            bool(states.intersection({"UNSUPPORTED", "PENDING"}))
            or any(doc["doc_type"] == "TRIAGE_MANUAL" for doc in docs)
            or not any(doc["doc_type"] in _HOMOLOGATED for doc in docs),
        ),
    )
    found = [signal for signal, present in signals if present]
    return _one_of(found[0], _INTEGRITIES, "MALFORMED") if found else "HOMOLOGATED_OK", found


@dataclass(frozen=True, slots=True)
class _Snapshot:
    attachments: list[sqlite3.Row]
    docs: list[sqlite3.Row]
    conflicts: list[sqlite3.Row]
    doc_integrity: DocIntegrity
    integrity_signals: list[str]
    external_confirmation: ExternalConfirmation
    external_documents: list[dict[str, object]]
    bound_hash: str


def _binding(value: object) -> str:
    try:
        data = json.dumps(
            value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (ValueError, TypeError, RecursionError):
        raise PfoError(
            "INTEGRITY_ERROR", "Estado local inválido para vincular autorização."
        ) from None
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def _snapshot(
    conn: sqlite3.Connection, profile_id: str, message_pk: str, message: sqlite3.Row
) -> _Snapshot:
    params = (profile_id, message_pk)
    attachments = conn.execute(
        """SELECT attachment_pk, filename_sanitized, mime_type_detected, size_bytes, sha256,
            blob_rel_path, is_encrypted_pdf, parse_status FROM mail_attachments
        WHERE profile_id=? AND message_pk=? ORDER BY attachment_pk""",
        params,
    ).fetchall()
    docs = conn.execute(
        """SELECT doc_id, attachment_pk, doc_type, business_key, issuer_cnpj, beneficiary_cnpj,
            amount_cents, due_date, recommended_action, payload_json FROM mail_extracted_docs
        WHERE profile_id=? AND message_pk=? ORDER BY doc_id""",
        params,
    ).fetchall()
    conflicts = conn.execute(
        """SELECT c.conflict_id, c.existing_doc_id, c.incoming_doc_id, c.status, c.diff_summary_json,
            c.resolved_by, c.resolved_at FROM mail_doc_conflicts c
        JOIN mail_extracted_docs e ON e.profile_id=c.profile_id AND e.doc_id=c.existing_doc_id
        JOIN mail_extracted_docs i ON i.profile_id=c.profile_id AND i.doc_id=c.incoming_doc_id
        WHERE c.profile_id=? AND ? IN (e.message_pk, i.message_pk) ORDER BY c.conflict_id""",
        params,
    ).fetchall()
    integrity, signals = _integrity(
        attachments, docs, any(row["status"] == "OPEN" for row in conflicts)
    )
    external: list[dict[str, object]] = []
    links: list[object] = []
    observed: set[ExternalConfirmation] = set()
    for doc in docs:
        doc_id: str = doc["doc_id"]
        decision = evaluate_beneficiary_three_sources(conn, profile_id=profile_id, doc_id=doc_id)
        state = decision["external_confirmation"]
        observed.add(state)
        external.append(
            {
                "doc_id": doc_id,
                "external_confirmation": state,
                "reason_codes": list(decision["reason_codes"]),
            }
        )
        # The selected independent evidence is bound too. New bank observations
        # or edits to the relevant registry cannot inherit a previous approval.
        bank = conn.execute(
            """SELECT bank_ref_id, bank_ref, bank_beneficiary_cnpj, bank_beneficiary_name,
                bank_amount_cents, verified_at FROM mail_external_bank_refs
            WHERE profile_id=? AND doc_id=? AND bank_ref_id=?""",
            (profile_id, doc_id, decision["bank_ref_id"]),
        ).fetchone()
        beneficiary = conn.execute(
            """SELECT beneficiary_id, name, cnpj_cpf, bank_code, branch, account_number,
                pix_key, updated_by, updated_at FROM mail_beneficiaries
            WHERE profile_id=? AND beneficiary_id=?""",
            (profile_id, decision["beneficiary_id"]),
        ).fetchone()
        links.append(
            (
                doc_id,
                state,
                decision["reason_codes"],
                list(bank) if bank is not None else None,
                list(beneficiary) if beneficiary is not None else None,
            )
        )
    highest = next((state for state in _EXTERNALS if state in observed), _EXTERNALS[-1])
    bound = _binding(
        {
            "version": "mail-trust-binding-v1",
            "profile_id": profile_id,
            "message_pk": message_pk,
            "message": [
                message[field]
                for field in (
                    "account_id",
                    "raw_sha256",
                    "blob_rel_path",
                    "sender_address",
                    "received_at",
                    "subject_sanitized",
                )
            ],
            "attachments": [list(row) for row in attachments],
            "docs": [list(row) for row in docs],
            "conflicts": [list(row) for row in conflicts],
            "external_links": links,
        }
    )
    return _Snapshot(attachments, docs, conflicts, integrity, signals, highest, external, bound)


def _external_evidence(rows: object) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for item in _list(rows):
        row = _object(item)
        doc_id = _matching(row.get("doc_id"), _ID)
        state = _enum(row.get("external_confirmation"), _EXTERNALS)
        if doc_id is not None and state is not None:
            result.append(
                {
                    "doc_id": doc_id,
                    "external_confirmation": state,
                    "reason_codes": _allowed(row.get("reason_codes"), _EXTERNAL_REASONS),
                }
            )
    return result


def _utc(value: object) -> datetime | None:
    if isinstance(value, str) and 1 <= len(value) <= 48:
        try:
            return parse_utc_iso(value)
        except (PfoError, OverflowError, ValueError):
            pass
    return None


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class _Human:
    status: HumanAuthorization = "PENDING"
    expires_at: str | None = None
    reason_provided: bool = False

    def evidence(self) -> dict[str, object]:
        return {"expires_at": self.expires_at, "reason_provided": self.reason_provided}


def _promotable(
    doc: DocIntegrity, external: ExternalConfirmation, human: HumanAuthorization
) -> bool:
    return doc == "HOMOLOGATED_OK" and external == "BANK_CONFIRMED" and human == "APPROVED_BOUND"


def _latest(conn: sqlite3.Connection, profile_id: str, message_pk: str) -> TrustAssessment | None:
    row = conn.execute(
        """SELECT a.* FROM mail_trust_assessments a
        JOIN mail_messages m ON m.message_pk=a.message_pk
        WHERE m.profile_id=? AND m.message_pk=? ORDER BY a.rowid DESC LIMIT 1""",
        (profile_id, message_pk),
    ).fetchone()
    if row is None:
        return None
    payload = _read_json(row["evidence_json"])
    bound = _matching(payload.get("bound_hash"), _HASH) if payload is not None else None
    if payload is None or bound is None:
        raise PfoError("INTEGRITY_ERROR", "Avaliação persistida sem vínculo válido.")
    doc = _one_of(row["doc_integrity"], _INTEGRITIES, "MALFORMED")
    external = _one_of(row["external_confirmation"], _EXTERNALS, "BENEFICIARY_UNVERIFIED")
    human = _one_of(row["human_authorization"], _HUMAN_STATES, "PENDING")
    human_meta = _object(payload.get("human"))
    expiry = human_meta.get("expires_at")
    if expiry is not None and _utc(expiry) is None:
        raise PfoError("INTEGRITY_ERROR", "Validade da decisão humana persistida inválida.")
    return {
        "assessment_id": _matching(row["assessment_id"], _ID),
        "profile_id": profile_id,
        "message_pk": message_pk,
        "assessed_at": _iso(_utc(row["assessed_at"])),
        "domain_auth": _one_of(row["domain_auth"], _DOMAINS, "CLAIM_UNVERIFIED"),
        "doc_integrity": doc,
        "external_confirmation": external,
        "human_authorization": human,
        "promotion_allowed": _promotable(doc, external, human),
        "bound_hash": bound.lower(),
        "evidence": {
            "authentication": _authentication(payload.get("authentication")),
            "integrity_signals": _allowed(payload.get("integrity_signals"), set(_INTEGRITIES)),
            "external_documents": _external_evidence(payload.get("external_documents")),
            "human": {
                "expires_at": _iso(_utc(expiry)),
                "reason_provided": human_meta.get("reason_provided") is True,
            },
        },
    }


def _current_human(previous: TrustAssessment | None, bound_hash: str, now: datetime) -> _Human:
    if previous is None or not hmac.compare_digest(previous["bound_hash"], bound_hash):
        return _Human()
    status = previous["human_authorization"]
    payload = _object(previous["evidence"].get("human"))
    expiry = _utc(payload.get("expires_at"))
    if expiry is not None and expiry <= now and status in ("APPROVED_BOUND", "REJECTED"):
        status = "EXPIRED"
    return _Human(status, _iso(expiry), payload.get("reason_provided") is True)


def _project(
    *,
    profile_id: str,
    message_pk: str,
    snapshot: _Snapshot,
    domain: DomainAuth,
    authentication: object,
    authorization: _Human,
    assessment_id: str | None = None,
    assessed_at: str | None = None,
) -> TrustAssessment:
    return {
        "assessment_id": assessment_id,
        "profile_id": profile_id,
        "message_pk": message_pk,
        "assessed_at": assessed_at,
        "domain_auth": domain,
        "doc_integrity": snapshot.doc_integrity,
        "external_confirmation": snapshot.external_confirmation,
        "human_authorization": authorization.status,
        "promotion_allowed": _promotable(
            snapshot.doc_integrity, snapshot.external_confirmation, authorization.status
        ),
        "bound_hash": snapshot.bound_hash,
        "evidence": {
            "authentication": _authentication(authentication),
            "integrity_signals": snapshot.integrity_signals,
            "external_documents": _external_evidence(snapshot.external_documents),
            "human": authorization.evidence(),
        },
    }


def _append(
    conn: sqlite3.Connection,
    assessment: TrustAssessment,
    previous: TrustAssessment | None,
    *,
    actor: str,
) -> None:
    profile_id, message_pk = assessment["profile_id"], assessment["message_pk"]
    values = {
        "domain_auth": assessment["domain_auth"],
        "doc_integrity": assessment["doc_integrity"],
        "external_confirmation": assessment["external_confirmation"],
        "human_authorization": assessment["human_authorization"],
    }
    payload = {**assessment["evidence"], "bound_hash": assessment["bound_hash"]}
    conn.execute(
        """INSERT INTO mail_trust_assessments(assessment_id, message_pk, domain_auth, doc_integrity,
            external_confirmation, human_authorization, evidence_json, assessed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            assessment["assessment_id"],
            assessment["message_pk"],
            assessment["domain_auth"],
            assessment["doc_integrity"],
            assessment["external_confirmation"],
            assessment["human_authorization"],
            json.dumps(payload, ensure_ascii=True, allow_nan=False),
            assessment["assessed_at"],
        ),
    )
    record_mail_audit(
        conn,
        profile_id=profile_id,
        entity_type="mail_message",
        entity_id=message_pk,
        action="TRUST_ASSESSMENT_RECORDED",
        actor=actor,
        details={"assessment_id": assessment["assessment_id"], **values},
    )
    if previous is not None:
        prior = {
            "domain_auth": previous["domain_auth"],
            "doc_integrity": previous["doc_integrity"],
            "external_confirmation": previous["external_confirmation"],
            "human_authorization": previous["human_authorization"],
        }
        for field, value in values.items():
            if prior[field] != value:
                record_mail_audit(
                    conn,
                    profile_id=profile_id,
                    entity_type="mail_message",
                    entity_id=message_pk,
                    action="TRUST_AXIS_CHANGED",
                    actor=actor,
                    details={
                        "assessment_id": assessment["assessment_id"],
                        "axis": field,
                        "previous": prior[field],
                        "current": value,
                    },
                )


def assess_message_trust(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    message_pk: str,
    dns_resolver: DnsTxtResolver | None = None,
    trusted_authserv_ids: Sequence[str] = (),
    now_epoch_seconds: int | None = None,
) -> TrustAssessment:
    """Verify the sealed MIME outside the writer lock, then append one consistent assessment."""
    source = _message(conn, profile_id, message_pk)
    auth = verify_message_auth(
        conn,
        base_dir,
        profile_id=profile_id,
        message_pk=message_pk,
        dns_resolver=dns_resolver,
        trusted_authserv_ids=trusted_authserv_ids,
        now_epoch_seconds=now_epoch_seconds,
    )
    with transaction(conn, immediate=True):
        current = _message(conn, profile_id, message_pk)
        if any(
            current[name] != source[name] for name in ("raw_sha256", "blob_rel_path", "account_id")
        ):
            raise PfoError("INTEGRITY_ERROR", "A origem da mensagem mudou durante a verificação.")
        snapshot = _snapshot(conn, profile_id, message_pk, current)
        previous = _latest(conn, profile_id, message_pk)
        now = now_utc()
        assessment = _project(
            profile_id=profile_id,
            message_pk=message_pk,
            snapshot=snapshot,
            domain=auth["domain_auth"],
            authentication=auth,
            authorization=_current_human(previous, snapshot.bound_hash, now),
            assessment_id=new_id("mtrust"),
            assessed_at=format_utc_iso(now),
        )
        _append(conn, assessment, previous, actor="system")
        return assessment


def record_human_authorization(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    message_pk: str,
    decision: HumanDecision,
    bound_hash: str,
    actor: str = "human",
    expires_at: str | None = None,
    reason: str | None = None,
) -> TrustAssessment:
    """Bind an explicit decision from the trusted human channel, not parameters from an agent."""
    _message(conn, profile_id, message_pk)
    if actor != "human":
        code = "HUMAN_AUTHORIZATION_BLOCKED"
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_message",
            entity_id=message_pk,
            action=code,
            actor=actor if actor in ("system", "agent") else "system",
            details={"code": code},
        )
        raise PfoError(
            "SECURITY_ERROR", "Somente o canal humano pode autorizar.", details={"code": code}
        )
    if decision not in ("APPROVED_BOUND", "REJECTED"):
        raise PfoError("VALIDATION_ERROR", "Decisão humana inválida.")
    digest = _matching(bound_hash, _HASH)
    if digest is None:
        raise PfoError("VALIDATION_ERROR", "O vínculo deve ser um SHA-256 hexadecimal.")
    expiry = _utc(expires_at)
    if expires_at is not None and expiry is None:
        raise PfoError("VALIDATION_ERROR", "A validade exige um timestamp com fuso horário.")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 500):
        raise PfoError("VALIDATION_ERROR", "Justificativa inválida.")
    with transaction(conn, immediate=True):
        now = now_utc()
        if expiry is not None and expiry <= now:
            raise PfoError("VALIDATION_ERROR", "A validade da decisão humana já expirou.")
        snapshot = _snapshot(conn, profile_id, message_pk, _message(conn, profile_id, message_pk))
        if not hmac.compare_digest(snapshot.bound_hash, digest.lower()):
            raise PfoError(
                "SECURITY_ERROR",
                "A decisão não corresponde ao estado atual da mensagem.",
                details={"code": "BOUND_HASH_MISMATCH"},
            )
        previous = _latest(conn, profile_id, message_pk)
        assessment = _project(
            profile_id=profile_id,
            message_pk=message_pk,
            snapshot=snapshot,
            domain=previous["domain_auth"] if previous is not None else "CLAIM_UNVERIFIED",
            authentication=previous["evidence"].get("authentication")
            if previous is not None
            else None,
            authorization=_Human(decision, _iso(expiry), bool(reason)),
            assessment_id=new_id("mtrust"),
            assessed_at=format_utc_iso(now),
        )
        _append(conn, assessment, previous, actor="human")
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_message",
            entity_id=message_pk,
            action="HUMAN_AUTHORIZATION_RECORDED",
            actor="human",
            details={
                "assessment_id": assessment["assessment_id"],
                "decision": decision,
                "expires_at": _iso(expiry),
                "reason_provided": bool(reason),
            },
        )
        return assessment


def _attachment_summary(row: sqlite3.Row) -> dict[str, object]:
    return {
        "attachment_pk": _matching(row["attachment_pk"], _ID),
        "mime_type": _matching(row["mime_type_detected"], _MIME) or "application/octet-stream",
        "size_bytes": _int(row["size_bytes"]),
        "is_encrypted_pdf": row["is_encrypted_pdf"] == 1,
        "parse_status": _enum(row["parse_status"], _PARSER_STATES),
    }


def _document_summary(row: sqlite3.Row) -> dict[str, object]:
    return {
        "doc_id": _matching(row["doc_id"], _ID),
        "attachment_pk": _matching(row["attachment_pk"], _ID),
        "doc_type": row["doc_type"] if row["doc_type"] in _HOMOLOGATED else "TRIAGE_MANUAL",
        "amount_cents": _int(row["amount_cents"]),
        "due_date": _matching(row["due_date"], _ISO_DATE),
        "recommended_action": _enum(row["recommended_action"], _REVIEW_ACTIONS),
        "reason_code": _triage_reason(row),
    }


def _conflict_summary(row: sqlite3.Row) -> dict[str, object]:
    diff = _read_json(row["diff_summary_json"]) or {}
    return {
        "conflict_id": _matching(row["conflict_id"], _ID),
        "status": "OPEN",
        "existing_doc_id": _matching(row["existing_doc_id"], _ID),
        "incoming_doc_id": _matching(row["incoming_doc_id"], _ID),
        "changed_fields": sorted(_FIELDS.intersection(diff)),
    }


def _audit_trail(
    conn: sqlite3.Connection, profile_id: str, message_pk: str
) -> list[dict[str, object]]:
    related = conn.execute(
        """WITH related(entity_type, entity_id) AS (
           SELECT 'mail_message', ?
           UNION ALL
           SELECT 'mail_attachment', attachment_pk FROM mail_attachments WHERE profile_id=? AND message_pk=?
           UNION ALL
           SELECT 'mail_extracted_doc', doc_id FROM mail_extracted_docs WHERE profile_id=? AND message_pk=?
           UNION ALL
           SELECT 'mail_doc_conflict', c.conflict_id FROM mail_doc_conflicts c
           JOIN mail_extracted_docs e ON e.profile_id=c.profile_id AND e.doc_id=c.existing_doc_id
           JOIN mail_extracted_docs i ON i.profile_id=c.profile_id AND i.doc_id=c.incoming_doc_id
           WHERE c.profile_id=? AND ? IN (e.message_pk, i.message_pk)
        )
        SELECT a.audit_id, a.entity_type, a.entity_id, a.action, a.actor, a.occurred_at, a.details_json
        FROM mail_audit_events a JOIN related r ON a.entity_type=r.entity_type AND a.entity_id=r.entity_id
        WHERE a.profile_id=? ORDER BY a.rowid DESC LIMIT 200""",
        (
            message_pk,
            profile_id,
            message_pk,
            profile_id,
            message_pk,
            profile_id,
            message_pk,
            profile_id,
        ),
    ).fetchall()
    trail: list[dict[str, object]] = []
    for row in reversed(related):
        action = row["action"]
        if action not in _AUDIT_ACTIONS:
            continue
        item: dict[str, object] = {
            "audit_id": _matching(row["audit_id"], _ID),
            "entity_type": row["entity_type"],
            "entity_id": _matching(row["entity_id"], _ID),
            "action": action,
            "actor": _enum(row["actor"], ("system", "human", "agent")),
            "occurred_at": _iso(_utc(row["occurred_at"])),
        }
        if action == "TRUST_AXIS_CHANGED":
            data = _read_json(row["details_json"]) or {}
            axis = data.get("axis")
            if isinstance(axis, str) and (options := _AXIS_VALUES.get(axis)) is not None:
                item["change"] = {
                    "axis": axis,
                    "previous": _enum(data.get("previous"), options),
                    "current": _enum(data.get("current"), options),
                }
        trail.append(item)
    return trail


def inspect_message_report(
    conn: sqlite3.Connection,
    base_dir: str | Path,
    *,
    profile_id: str,
    message_pk: str,
    evaluate: bool = False,
    dns_resolver: DnsTxtResolver | None = None,
    trusted_authserv_ids: Sequence[str] = (),
    now_epoch_seconds: int | None = None,
) -> MessageTrustReport:
    """Read the last assessment and allowlisted metadata. A stale assessment cannot promote."""
    if evaluate:
        assess_message_trust(
            conn,
            base_dir,
            profile_id=profile_id,
            message_pk=message_pk,
            dns_resolver=dns_resolver,
            trusted_authserv_ids=trusted_authserv_ids,
            now_epoch_seconds=now_epoch_seconds,
        )
    with transaction(conn):
        message = _message(conn, profile_id, message_pk)
        snapshot = _snapshot(conn, profile_id, message_pk, message)
        assessment = _latest(conn, profile_id, message_pk)
        stale = False
        if assessment is None:
            assessment = _project(
                profile_id=profile_id,
                message_pk=message_pk,
                snapshot=snapshot,
                domain="CLAIM_UNVERIFIED",
                authentication=None,
                authorization=_Human(),
            )
        else:
            current = _current_human(assessment, snapshot.bound_hash, now_utc())
            stale = not hmac.compare_digest(assessment["bound_hash"], snapshot.bound_hash) or (
                current.status != assessment["human_authorization"]
            )
            if stale:
                assessment["promotion_allowed"] = False
        return {
            **assessment,
            "assessment_stale": stale,
            "current_bound_hash": snapshot.bound_hash,
            "attachments": [_attachment_summary(row) for row in snapshot.attachments],
            "documents": [_document_summary(row) for row in snapshot.docs],
            "open_conflicts": [
                _conflict_summary(row) for row in snapshot.conflicts if row["status"] == "OPEN"
            ],
            "flags": {
                name: bool(message[name])
                for name in ("has_list_unsub", "unsub_dkim_aligned", "suppressed_locally")
            },
            "audit_trail": _audit_trail(conn, profile_id, message_pk),
        }
