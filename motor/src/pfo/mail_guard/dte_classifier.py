"""FR-067: a fiscal-notice hint is never proof of delivery or a legal deadline."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from typing import Literal, TypedDict

from pfo.core.audit import new_id
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import record_mail_audit
from pfo.storage.db import transaction

DteAuthority = Literal["DET", "ECAC_RFB", "PREFEITURA", "DTE_SEFAZ", "DTE"]

_TOPIC: dict[DteAuthority, re.Pattern[str]] = {
    "DET": re.compile(r"\b(?:det|domicilio eletronico trabalhista|inspecao do trabalho)\b"),
    "ECAC_RFB": re.compile(r"\b(?:e[ -]?cac|receita federal|rfb)\b"),
    "PREFEITURA": re.compile(
        r"\b(?:prefeitura|secretaria municipal|iss(?:qn)?|domicilio eletronico do contribuinte)\b"
    ),
    "DTE_SEFAZ": re.compile(r"\b(?:sefaz|secretaria(?: de estado)? da fazenda|receita estadual)\b"),
}
_DTE = re.compile(r"\b(?:dt-?e|domicilio tributario eletronico)\b")
_NOTICE = re.compile(
    r"\b(?:nov[ao]s? mensage(?:m|ns)|mensage(?:m|ns) (?:disponive[li]s?|recebid[ao]s?)|"
    r"notificac(?:ao|oes)|intimac(?:ao|oes)|comunicacao oficial|ciencia tacita|"
    r"aviso de (?:mensagem|comunicacao)|caixa postal fiscal)\b"
)
_GOV_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*gov\.br")
_AUTHORITIES = frozenset((*_TOPIC, "DTE"))
_SIGNALS = frozenset(
    {
        "government_sender_domain_claim",
        "notice_terms",
        "authority_domain_hint",
        "authority_terms",
        "tax_domicile_terms",
    }
)


class DteNotice(TypedDict):
    doc_type: Literal["DTE_NOTICE"]
    recommended_action: Literal["verify-official-portal"]
    due_date: None
    authority: DteAuthority
    portal_accessed: Literal[False]
    legal_deadline_recorded: Literal[False]
    manual_portal_verification_required: Literal[True]
    matched_signals: tuple[str, ...]


class PersistedDteNotice(DteNotice):
    doc_id: str
    profile_id: str
    message_pk: str
    business_key: str
    created: bool


def _fold(value: str | None, limit: int) -> str:
    text = unicodedata.normalize("NFKD", (value or "")[:limit].casefold())
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).split())


def _sender_authority(domain: str) -> DteAuthority | None:
    if domain in ("domicilio.trabalho.gov.br", "det.sit.trabalho.gov.br", "det.trabalho.gov.br"):
        return "DET"
    federal = ("rfb.gov.br", "receita.fazenda.gov.br", "receitafederal.gov.br")
    if any(domain == root or domain.endswith("." + root) for root in federal):
        return "ECAC_RFB"
    labels = set(domain.split("."))
    if labels.intersection({"prefeitura", "iss", "dec"}):
        return "PREFEITURA"
    # The federal Ministry of Finance is not a state tax department.
    if (
        labels.intersection({"sefaz", "fazenda"})
        and domain != "fazenda.gov.br"
        and not domain.endswith(".fazenda.gov.br")
    ):
        return "DTE_SEFAZ"
    return None


def _notice(authority: DteAuthority, signals: tuple[str, ...]) -> DteNotice:
    return {
        "doc_type": "DTE_NOTICE",
        "recommended_action": "verify-official-portal",
        "due_date": None,
        "authority": authority,
        "portal_accessed": False,
        "legal_deadline_recorded": False,
        "manual_portal_verification_required": True,
        "matched_signals": signals,
    }


def classify_dte_notice(
    sender_address: str, subject_sanitized: str | None, sanitized_text: str | None = None
) -> DteNotice | None:
    """Match a notice hint using only bounded local text. From is a claim, not authentication."""
    if len(sender_address) > 254 or sender_address.count("@") != 1:
        return None
    mailbox, _, domain = sender_address.lower().partition("@")
    if not mailbox or not mailbox.isprintable() or any(c.isspace() for c in mailbox):
        return None
    if not _GOV_DOMAIN.fullmatch(domain):
        return None
    subject, body = _fold(subject_sanitized, 1024), _fold(sanitized_text, 32_768)
    if not (_NOTICE.search(subject) or _NOTICE.search(body)):
        return None

    domain_authority = _sender_authority(domain)
    subject_authorities = [name for name, pattern in _TOPIC.items() if pattern.search(subject)]
    body_authorities = [name for name, pattern in _TOPIC.items() if pattern.search(body)]
    tax_domicile = bool(_DTE.search(subject) or _DTE.search(body))
    authority = domain_authority
    if authority is None:
        topics = subject_authorities or body_authorities
        if len(topics) == 1:
            authority = topics[0]
        elif tax_domicile:
            authority = "DTE"
    if authority is None:
        return None
    signals = ["government_sender_domain_claim", "notice_terms"]
    if domain_authority is not None:
        signals.append("authority_domain_hint")
    if authority in subject_authorities or authority in body_authorities:
        signals.append("authority_terms")
    if tax_domicile:
        signals.append("tax_domicile_terms")
    return _notice(authority, tuple(signals))


def _persisted_notice(raw: str) -> DteNotice:
    try:
        payload = json.loads(raw, parse_float=str, parse_constant=str)
        if isinstance(payload, dict):
            authority, signals = payload.get("authority"), payload.get("matched_signals")
            if (
                isinstance(authority, str)
                and authority in _AUTHORITIES
                and isinstance(signals, list)
                and all(isinstance(signal, str) and signal in _SIGNALS for signal in signals)
            ):
                return _notice(authority, tuple(signals))
    except (ValueError, TypeError, RecursionError):
        pass
    raise PfoError("INTEGRITY_ERROR", "Sinalização fiscal persistida inválida.")


def classify_and_persist_dte_message(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    message_pk: str,
    sanitized_text: str | None = None,
) -> PersistedDteNotice | None:
    """Record one manual check per profile/message, never legal notice or an agenda item."""
    if profile_id not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    if (
        not isinstance(message_pk, str)
        or not 1 <= len(message_pk) <= 128
        or not message_pk.isprintable()
    ):
        raise PfoError("VALIDATION_ERROR", "Identificador da mensagem inválido.")
    with transaction(conn, immediate=True):
        require_active_context(conn, profile_id)
        source = conn.execute(
            """SELECT sender_address, subject_sanitized FROM mail_messages
            WHERE profile_id=? AND message_pk=?""",
            (profile_id, message_pk),
        ).fetchone()
        if source is None:
            raise PfoError(
                "SECURITY_ERROR",
                "Mensagem indisponível no perfil autorizado.",
                details={"code": "DLP_PROFILE_BOUNDARY"},
            )
        existing = conn.execute(
            """SELECT doc_id, business_key, payload_json FROM mail_extracted_docs
            WHERE profile_id=? AND message_pk=? AND doc_type='DTE_NOTICE' ORDER BY rowid LIMIT 1""",
            (profile_id, message_pk),
        ).fetchone()
        if existing is not None:
            return {
                **_persisted_notice(existing["payload_json"]),
                "profile_id": profile_id,
                "message_pk": message_pk,
                "doc_id": existing["doc_id"],
                "business_key": existing["business_key"],
                "created": False,
            }
        notice = classify_dte_notice(
            source["sender_address"], source["subject_sanitized"], sanitized_text
        )
        if notice is None:
            return None
        doc_id = new_id("mdoc")
        key = f"dte:{notice['authority']}:{message_pk}"
        payload = {
            "authority": notice["authority"],
            "portal_accessed": False,
            "legal_deadline_recorded": False,
            "manual_portal_verification_required": True,
            "matched_signals": notice["matched_signals"],
        }
        conn.execute(
            """INSERT INTO mail_extracted_docs (
                doc_id, profile_id, message_pk, doc_type, business_key, due_date,
                recommended_action, payload_json, created_at
            ) VALUES (?, ?, ?, 'DTE_NOTICE', ?, NULL, 'verify-official-portal', ?, ?)""",
            (doc_id, profile_id, message_pk, key, json.dumps(payload), now_utc_iso()),
        )
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_extracted_doc",
            entity_id=doc_id,
            action="DTE_NOTICE_CLASSIFIED",
            actor="system",
            details=payload,
        )
        return {
            **notice,
            "profile_id": profile_id,
            "message_pk": message_pk,
            "doc_id": doc_id,
            "business_key": key,
            "created": True,
        }
