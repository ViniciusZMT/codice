"""Local stdio MCP adapter with a fixed, non-privileged tool surface."""

from __future__ import annotations

import argparse
import base64
import binascii
import io
import json
import os
import re
import sqlite3
import sys
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, BinaryIO, Literal, Never

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from pfo import CONTRACT_VERSION, __version__
from pfo.accounting import reports
from pfo.agenda import service as agenda
from pfo.agenda.models import EventSource
from pfo.assistant import build_assistant_briefing
from pfo.assistant.quick_batch import MAX_BATCH_ITEMS, QuickBatchResult, run_quick_batch
from pfo.core.clock import parse_iso_date, parse_local_to_utc_iso
from pfo.core.confirmation import HUMAN_APPROVAL_SECRET_ENV, HUMAN_APPROVER_ANCHOR_FILE_ENV
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.finance import checkpoints, dti, envelopes, forecast, reconcile, what_if
from pfo.finance.parsers import detect_embedded_injection
from pfo.finance.rules import categorize_payload
from pfo.mail_guard.connectors.base import MailConnector
from pfo.mail_guard.phishing_detector import detect_phishing
from pfo.storage.db import bump_db_revision, get_db_revision, maintenance_lock, transaction
from pfo.storage.staging_store import create_staging_draft
from pfo.wealth import (
    fgc,
    fixed_income_lots,
    fundamentals_cache,
    ips,
    ledger,
    lenses,
    performance,
    tax_rules,
)

if TYPE_CHECKING:
    from pfo.cli import _MailDraft

_PROTOCOL = "2025-06-18"
_SUPPORTED_PROTOCOLS = frozenset({_PROTOCOL, "2025-03-26", "2024-11-05"})
_FRAME_LIMIT = 1_048_576
_HEADER_LIMIT = 8192
_MAX_RESPONSE = 4 * _FRAME_LIMIT
_MAX_SAFE_CENTS = 9_007_199_254_740_991
_AUTHORIZED_PROFILES = frozenset({"PF", "PJ"})

_BANNED = frozenset(
    {
        "confirmtoken",
        "token",
        "confirmationtoken",
        "agendaconfirmtoken",
        "humanapprovalproof",
        "humanapprovalsecret",
        "humanapprovalsecretfingerprint",
        "pfohumanapprovalsecret",
        "humanapproveranchorfile",
        "pfohumanapproveranchorfile",
        "pfopassphrase",
        "passphrase",
        "password",
        "secret",
        "apikey",
        "authorization",
        "sql",
        "query",
        "dbpath",
        "outputpath",
        "filepath",
        "path",
    }
)
_HELD_TEXT = frozenset(
    {
        "description",
        "rawdescription",
        "name",
        "label",
        "title",
        "notes",
        "note",
        "source",
        "sourceref",
        "externalref",
        "issuer",
        "barcode",
        "location",
        "normalizedname",
        "fitid",
        "endtoendid",
        "rulepattern",
        "brokername",
        "evidenceref",
        "evidencerefs",
        "payload",
        "payloadjson",
        "sourcename",
        "sourceurl",
    }
)
_SECRET_TEXT = re.compile(
    r"\bcnf_[a-z0-9_-]+\b|\bsk-[a-z0-9_-]{12,}\b|"
    r"\b(?:bearer\s+[a-z0-9_.-]{8,}|(?:confirm[\s_-]*token|password|secret|"
    r"(?:pfo[\s_-]*)?(?:passphrase|human[\s_-]*approval[\s_-]*(?:proof|secret)|"
    r"human[\s_-]*approver[\s_-]*anchor[\s_-]*file)|"
    r"api[\s_-]*key|db[\s_-]*path|file[\s_-]*path|output[\s_-]*path|authorization)"
    r"\s*['\"]?\s*[:=])",
    re.IGNORECASE,
)
_SQL_TEXT = re.compile(
    r"^\s*(?:select\s+|pragma\s+|attach\s+|detach\s+|"
    r"insert\s+into\b|update\s+\S+\s+set\b|delete\s+from\b|drop\s+table\b|with\s+\w+\s+as\s*\()",
    re.IGNORECASE,
)
_PATH_TEXT = re.compile(
    r"(?:\bfile://|^\s*(?:[a-z]:[\\/]|\\\\|/|\.\.?[\\/]|~[\\/]))", re.IGNORECASE
)
_ALLOWED_ERRORS = {
    "SECURITY_ERROR": "Ação ou argumento não permitido no canal MCP.",
    "VALIDATION_ERROR": "Argumentos inválidos para a ferramenta.",
    "CONFLICT_ERROR": "A operação conflita com o estado da saída.",
    "HIGH_RISK_BLOCKED": "Rascunho bloqueado por conteúdo de alto risco.",
    "NOT_FOUND": "Recurso não encontrado neste contexto.",
    "CONTEXT_INACTIVE": "O contexto solicitado não está ativo.",
    "INTEGRITY_ERROR": "Banco indisponível ou em estado incompatível. Verifique pela CLI.",
    "INTERNAL_ERROR": "Não foi possível concluir a ferramenta.",
    "SQLITE_BUSY": "Banco ocupado temporariamente. Tente novamente.",
    "RESPONSE_TOO_LARGE": "Resultado grande demais. Reduza o recorte.",
}

DISABLED_NATIVE_MAIL_TOOLS = frozenset(
    {
        "gmail_read",
        "gmail_send",
        "outlook_read",
        "outlook_send",
        "ms_graph_read",
        "ms_graph_send",
        "imap_read",
        "smtp_send",
        "gmail_search",
        "outlook_search",
        "gmail_list",
        "outlook_list",
    }
)
AGENTIC_ANTI_BYPASS_POLICY = "AGENTIC_NATIVE_MAIL_BYPASS_BLOCKED"
_NATIVE_PREFIX = (
    "gmail",
    "outlook",
    "msgraph",
    "microsoftgraph",
    "microsoftoutlookemail",
    "imap",
    "smtp",
    "mcpgooglemail",
    "mcpgmail",
    "mcpoutlook",
)
_MAIL_SAFE_ERROR_CODES = frozenset(
    {
        AGENTIC_ANTI_BYPASS_POLICY,
        "UNLOCK_PDF_MCP_BLOCKED",
        "DLP_PROFILE_BOUNDARY",
        "DLP_SENSITIVE_DATA",
        "TOKEN_HASH_MISMATCH",
        "INVALID_CONFIRM_TOKEN",
        "MAIL_CONNECTOR_NOT_CONFIGURED",
        "OUTBOX_MANUAL_ONLY",
        "OUTBOX_OUTCOME_UNKNOWN_RECONCILE_REQUIRED",
        "OUTBOX_NOT_DISPATCHABLE",
        "OUTBOX_NOT_RECONCILABLE",
        "OUTBOX_HUMAN_REQUIRED",
        "OUTBOX_APPROVAL_REQUIRED",
        "OUTBOX_SESSION_DRAFT_REQUIRED",
    }
)


def _normalized(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", value).casefold())


def _unsafe_text(value: str) -> bool:
    normalized = unicodedata.normalize("NFKC", value).strip()
    return (
        _normalized(normalized) in _BANNED
        or _SECRET_TEXT.search(normalized) is not None
        or _SQL_TEXT.search(normalized) is not None
        or _PATH_TEXT.search(normalized) is not None
    )


def _guard_arguments(
    value: object,
    depth: int = 0,
    *,
    allowed_context_id: str,
    mail_token: bool = False,
) -> None:
    if depth > 16:
        raise PfoError("VALIDATION_ERROR", "Argumentos aninhados demais.")
    if isinstance(value, dict):
        for key, child in value.items():
            if mail_token and depth == 0 and key == "token":
                continue  # The dedicated schema below validates this exact field.
            if not isinstance(key, str) or _unsafe_text(key):
                raise PfoError("SECURITY_ERROR", "Campo protegido.")
            if (
                _normalized(key) in {"context", "contextid", "profileid"}
                and child != allowed_context_id
            ):
                raise _ProfileDenied(allowed_context_id)
            _guard_arguments(child, depth + 1, allowed_context_id=allowed_context_id)
    elif isinstance(value, list):
        for item in value:
            _guard_arguments(item, depth + 1, allowed_context_id=allowed_context_id)
    elif isinstance(value, str) and _unsafe_text(value):
        raise PfoError("SECURITY_ERROR", "Valor protegido.")


class _ExternalBriefingSource(StrEnum):
    EXTERNAL = "EXTERNAL"


_AGENDA_TIMESTAMP_KEYS = frozenset({"start_at", "end_at", "start_at_local", "end_at_local"})
# Only canonical ASCII wire timestamps: this alphabet and fixed punctuation cannot
# form a protected name, credential, path, SQL, or an injection phrase. Historical
# second-resolution offsets are included. All other text takes the full policy path.
_AGENDA_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2}(?::[0-9]{2})?)"
)


def _public(value: Any) -> Any:
    """Keep structured results, without relaying narratives or credentials."""

    # Cache identical decisions only within this response. A briefing can contain
    # thousands of conflict rows that refer to the same keys and event IDs.
    @lru_cache(maxsize=512)
    def key_policy(key: str) -> tuple[bool, bool]:
        return not (_unsafe_text(key) or detect_embedded_injection(key)), _normalized(
            key
        ) in _HELD_TEXT

    @lru_cache(maxsize=4096)
    def public_text(text: str) -> str:
        return "[redigido]" if _unsafe_text(text) or detect_embedded_injection(text) else text

    def project(node: Any) -> Any:
        if isinstance(node, str):
            return public_text(node)
        if isinstance(node, dict):
            public = {}
            for key, item in node.items():
                if not isinstance(key, str):
                    continue
                allowed, held = key_policy(key)
                if not allowed:
                    continue
                # Closed enum instances are constructed by trusted adapters, never inputs.
                if key == "source" and isinstance(item, EventSource | _ExternalBriefingSource):
                    public[key] = item.value
                elif held and item is not None:
                    public[key] = "[redigido]"
                elif (
                    key in _AGENDA_TIMESTAMP_KEYS
                    and isinstance(item, str)
                    and _AGENDA_TIMESTAMP.fullmatch(item)
                ):
                    public[key] = item
                else:
                    public[key] = project(item)
            return public
        if isinstance(node, list | tuple):
            return [project(item) for item in node]
        return node

    try:
        return project(value)
    finally:
        key_policy.cache_clear()
        public_text.cache_clear()


Id = Annotated[str, Field(min_length=1, max_length=200)]
Day = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Month = Annotated[str, Field(pattern=r"^\d{4}-\d{2}$")]
PositiveCents = Annotated[int, Field(gt=0, le=_MAX_SAFE_CENTS)]
ExtraCents = Annotated[int, Field(ge=0, le=_MAX_SAFE_CENTS)]
Narrative = Annotated[str, Field(min_length=1, max_length=2000)]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    context_id: Literal["PF", "PJ"] | None = None


_AgendaAccess = Literal["read", "create", "cancel"]
_AssistantAccess = Literal["briefing", "quick_batch"]
_ASSISTANT_READS: dict[_AssistantAccess, frozenset[str]] = {
    "quick_batch": frozenset(
        {
            "contexts",
            "system_config",
            "idempotency_keys",
            "staging_drafts",
            "accounts",
            "bills",
            "transactions",
            "credit_cards",
            "card_purchases",
            "card_installments",
            "card_invoices",
            "card_refunds",
            "budget_envelopes",
        }
    ),
    "briefing": frozenset(
        {
            "contexts",
            "system_config",
            "assistant_preferences",
            "agenda_events",
            "bills",
            "credit_cards",
            "card_invoices",
            "card_installments",
            "card_purchases",
            "mail_messages",
            "mail_trust_assessments",
            "mail_doc_conflicts",
            "mail_extracted_docs",
            "staging_drafts",
            "import_dedup_ledger",
        }
    ),
}
_AgendaLocation = Literal["ONLINE", "PRESENCIAL", "INDETERMINADO"]
_AgendaStatus = Literal["CONFIRMED", "TENTATIVE", "CANCELLED"]
_AgendaMinutes = Annotated[int, Field(ge=0, le=(1 << 63) - 1)]


class _ExternalAgendaEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: Narrative
    start_at: str
    end_at: str
    location_type: _AgendaLocation = "INDETERMINADO"
    buffer_before_min: _AgendaMinutes = 0
    buffer_after_min: _AgendaMinutes = 0


class _AgendaCheck(_Args):
    start_at: str
    end_at: str
    location_type: _AgendaLocation = "INDETERMINADO"
    external_events: (
        Annotated[list[_ExternalAgendaEvent], Field(max_length=agenda.MAX_EXTERNAL_EVENTS)] | None
    ) = None
    buffer_before_min: _AgendaMinutes | None = None
    buffer_after_min: _AgendaMinutes | None = None


class _BriefingExternalEvent(_ExternalAgendaEvent):
    external_ref: Annotated[str, Field(min_length=1, max_length=2000)] | None = None


class _AssistantBriefing(_Args):
    reference_date: Day | None = None
    horizon_days: Annotated[int, Field(ge=1, le=31)] | None = None
    external_events: (
        Annotated[list[_BriefingExternalEvent], Field(max_length=agenda.MAX_EXTERNAL_EVENTS)] | None
    ) = None


class _QuickBatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    amount_cents: PositiveCents
    date: Day
    category: Annotated[str, Field(min_length=1, max_length=120)]
    payment_method: str
    description: Id
    account_id: Id | None = None
    card_id: Id | None = None
    currency: str = "BRL"


class _FinanceQuickBatch(_Args):
    items: Annotated[list[_QuickBatchItem], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]
    idempotency_key: Annotated[str, Field(min_length=1, max_length=128)]


class _AgendaCreate(_Args):
    title: Id
    start_at: str
    end_at: str
    location_type: _AgendaLocation = "INDETERMINADO"
    buffer_before_min: _AgendaMinutes = 0
    buffer_after_min: _AgendaMinutes = 0
    status: _AgendaStatus = "CONFIRMED"
    source: Literal["LOCAL", "EXTERNAL_SHADOW"] = "LOCAL"
    external_ref: str | None = None


class _AgendaList(_Args):
    start_from: str | None = None
    end_until: str | None = None
    status: _AgendaStatus | None = None
    include_cancelled: bool = False


class _AgendaCancel(_Args):
    event_id: Id


class _Forecast(_Args):
    reference_date: Day | None = None
    days: Literal[30, 60, 90] = 30


class _DTI(_Args):
    reference_month: Month | None = None
    extra_monthly_debt_cents: ExtraCents = 0
    fx_override: dict[str, str | int] | None = None


class _Envelope(_Args):
    reference_month: Month
    envelope_id: Id | None = None


class _ScenarioBill(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    description: Annotated[str, Field(min_length=1, max_length=200)]
    category: Id = "OUTROS"
    due_date: Day
    amount_cents: PositiveCents


class _Reschedule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    bill_id: Id
    scheduled_payment_date: Day


class _WhatIf(_Forecast):
    reference_month: Month | None = None
    extra_monthly_debt_cents: ExtraCents = 0
    fx_overrides: dict[str, str | int] | None = None
    extra_expenses: list[_ScenarioBill] | None = Field(default=None, max_length=100)
    extra_incomes: list[_ScenarioBill] | None = Field(default=None, max_length=100)
    cancel_bill_ids: list[Id] | None = Field(default=None, max_length=100)
    reschedule_bills: list[_Reschedule] | None = Field(default=None, max_length=100)
    max_duration_ms: int = Field(default=5000, ge=1, le=5000)


class _ListDrafts(_Args):
    limit: int = Field(default=50, ge=1, le=100)


class _Accounting(_Args):
    report_type: Literal["dre", "cash-view", "balance-sheet"]
    start_month: Month | None = None
    end_month: Month | None = None
    start_date: Day | None = None
    end_date: Day | None = None
    as_of_date: Day | None = None


class _Checkpoints(_Args):
    account_id: Id | None = None


class _Reconcile(_Checkpoints):
    movement_ids: list[Id] | None = Field(default=None, min_length=1, max_length=500)


class _WealthPositions(_Args):
    as_of_date: Day | None = None
    instrument_id: Id | None = None


class _WealthTax(_Args):
    as_of_date: Day | None = None
    month_ref: Month | None = None


class _WealthPerformance(_Args):
    mode: Literal["metrics", "benchmark-compare"] | None = None
    start_date: Day
    end_date: Day
    currency: Literal["BRL", "USD", "EUR", "GBP"] = "BRL"
    benchmarks: list[Literal["CDI", "IPCA", "IPCA_PLUS", "IMA_B", "IBOV", "IFIX"]] | None = Field(
        default=None, min_length=1, max_length=6
    )


class _WealthFGC(_Args):
    as_of_date: Day | None = None
    projection_months: Annotated[int, Field(ge=0, le=120)] = 24


class _WealthIPS(_Args):
    mode: Literal["status", "simulate-contribution"] | None = None
    as_of_date: Day | None = None
    policy_id: Id | None = None
    contribution_cents: ExtraCents | None = None
    current_values_by_class_cents: dict[str, ExtraCents] | None = Field(
        default=None, max_length=100
    )


class _WealthLenses(_Args):
    mode: Literal["evaluate", "get-fundamentals", "research-queries"] = "evaluate"
    lens: Literal["bazin", "arca", "graham", "bogle", "dalio", "custom"] | None = None
    instrument_id: Id | None = None
    as_of: Annotated[str, Field(min_length=10, max_length=48)] | None = None
    params: dict[str, Any] | None = Field(default=None, max_length=5)
    preset_id: Id | None = None
    current_values_by_class_cents: dict[str, ExtraCents] | None = Field(
        default=None, max_length=100
    )


class _FinancePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    entity_type: Literal["bill"] = "bill"
    direction: Literal["PAYABLE", "RECEIVABLE"] = "PAYABLE"
    description: Narrative
    amount_cents: PositiveCents
    due_date: Day
    category: Id = "OUTROS"


class _AgendaPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: Id
    start_at: Annotated[str, Field(min_length=16, max_length=40)]
    end_at: Annotated[str, Field(min_length=16, max_length=40)]
    description: Annotated[str, Field(max_length=2000)] = ""
    location: Annotated[str, Field(max_length=200)] = ""


class _Prepare(_Args):
    target_domain: Literal["FINANCE", "AGENDA"] = "FINANCE"
    payload: _FinancePayload | _AgendaPayload


def _health(conn: sqlite3.Connection, *, context_id: str) -> dict[str, Any]:
    return {
        "authorized_context_id": context_id,
        "context_active": True,
        "contract_version": CONTRACT_VERSION,
        "version": __version__,
        "db_revision": get_db_revision(conn),
        "sqlite_version": sqlite3.sqlite_version,
    }


def _summary(domain: str, payload: dict[str, Any]) -> dict[str, Any]:
    if domain == "FINANCE":
        summary: dict[str, Any] = {"target_domain": "FINANCE", "description": "[redigido]"}
        # Return numeric/date fields only after validating type, never full or raw payload.
        amount = payload.get("amount_cents")
        day = payload.get("due_date")
        if type(amount) is int:
            summary["amount_cents"] = amount
        if isinstance(day, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            summary["due_date"] = day
        if payload.get("direction") in ("PAYABLE", "RECEIVABLE"):
            summary["direction"] = payload["direction"]
        return summary
    return {"target_domain": "AGENDA", "title": "[redigido]"}


def _list_drafts(conn: sqlite3.Connection, *, context_id: str, limit: int = 50) -> dict[str, Any]:
    drafts = [
        {
            "draft_id": row["id"],
            "context_id": context_id,
            "origin": row["origin"],
            "risk_level": row["risk_level"],
            "status": "PENDENTE_CONFIRMACAO",
            "masked_summary": _summary(row["target_domain"], json.loads(row["payload_json"])),
            "confirmation_channel": "HUMAN_CLI_REQUIRED",
        }
        for row in conn.execute(
            """
            SELECT d.id, d.origin, d.target_domain, d.risk_level, d.payload_json FROM staging_drafts d
            WHERE d.context_id = ? AND d.status = 'PENDENTE_CONFIRMACAO'
              AND NOT EXISTS (SELECT 1 FROM import_dedup_ledger i WHERE i.staging_draft_id = d.id
                              AND i.status <> 'ACTIVE')
            ORDER BY d.created_at DESC, d.id LIMIT ?
            """,
            (context_id, limit),
        )
    ]
    return {"context_id": context_id, "db_revision": get_db_revision(conn), "drafts": drafts}


def _draft_risk(payload: dict[str, Any], target_domain: str) -> str:
    if ("amount_cents" in payload) != (target_domain == "FINANCE"):
        raise PfoError("VALIDATION_ERROR", "Rascunho incompatível com o domínio informado.")
    combined = "\n".join(value for value in payload.values() if isinstance(value, str))
    verdict = detect_phishing(sender="mcp@local.invalid", subject="", body=combined)
    if (
        verdict.prompt_injection_detected
        or detect_embedded_injection(combined)
        or verdict.risk_level == "ALTO_GOLPE"
    ):
        raise PfoError("HIGH_RISK_BLOCKED", "Rascunho de alto risco.")
    return verdict.risk_level


def _prepare(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    payload: dict[str, Any],
    target_domain: str,
    risk_level: str,
) -> dict[str, Any]:
    if target_domain == "FINANCE":
        payload["due_date"] = parse_iso_date(payload["due_date"], field_name="due_date").isoformat()
        payload["description"] = payload["description"].strip()
        if not payload["description"]:
            raise PfoError("VALIDATION_ERROR", "Descrição vazia.")
        payload = categorize_payload(conn, context_id=context_id, payload=payload)
    else:
        tz = get_timezone(conn)
        start = parse_local_to_utc_iso(payload["start_at"], tz)
        end = parse_local_to_utc_iso(payload["end_at"], tz)
        if end <= start or not payload["title"].strip():
            raise PfoError("VALIDATION_ERROR", "Compromisso inválido.")
        payload["start_at"], payload["end_at"] = start, end

    draft = create_staging_draft(
        conn,
        context_id=context_id,
        origin="MCP",
        target_domain=target_domain,
        payload=payload,
        risk_level=risk_level,
        allow_mcp_origin=True,
    )
    return {
        "draft_id": draft["id"],
        "context_id": context_id,
        "masked_summary": _summary(target_domain, draft["payload"]),
        "risk_level": draft["risk_level"],
        "db_revision": bump_db_revision(conn),
        "status": "PENDENTE_CONFIRMACAO",
        "confirmation_channel": "HUMAN_CLI_REQUIRED",
    }


def _assistant_briefing(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    reference_date: str | None = None,
    external_events: object = None,
    horizon_days: int | None = None,
) -> dict[str, object]:
    result = build_assistant_briefing(
        conn,
        context_id=context_id,
        reference_date=reference_date,
        external_events=external_events,
        horizon_days=horizon_days,
    )
    return {
        **result,
        "agenda_items": [
            {**item, "source": _ExternalBriefingSource.EXTERNAL}
            if item["source"] == "EXTERNAL"
            else item
            for item in result["agenda_items"]
        ],
    }


def _finance_quick_batch(
    conn: sqlite3.Connection, *, context_id: str, items: object, idempotency_key: str
) -> QuickBatchResult:
    return run_quick_batch(
        conn,
        context_id=context_id,
        items=items,
        idempotency_key=idempotency_key,
        channel="MCP",
    )


def _accounting(
    conn: sqlite3.Connection, *, context_id: str, report_type: str, **fields: Any
) -> Any:
    handlers: dict[str, tuple[Callable[..., Any], set[str]]] = {
        "dre": (reports.generate_dre, {"start_month", "end_month"}),
        "cash-view": (reports.generate_cash_view, {"start_date", "end_date"}),
        "balance-sheet": (reports.generate_balance_sheet, {"as_of_date"}),
    }
    report, expected = handlers[report_type]
    if set(fields) != expected or any(value is None for value in fields.values()):
        raise PfoError("VALIDATION_ERROR", "Informe apenas as datas exigidas pelo relatório.")
    return report(conn, context_id=context_id, **fields)


def _wealth_scope(conn: sqlite3.Connection, context_id: str, instrument_id: str) -> None:
    # The catalog and public cache are global, but explicit IDs in this adapter
    # must be linked to the session profile. Never confirm existence elsewhere.
    if (
        conn.execute(
            "SELECT 1 FROM investment_events WHERE context_id = ? AND instrument_id = ? LIMIT 1",
            (context_id, instrument_id),
        ).fetchone()
        is None
    ):
        raise PfoError("SECURITY_ERROR", "Instrumento fora do escopo desta sessão.")


def _wealth_positions(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    as_of_date: str | None = None,
    instrument_id: str | None = None,
) -> dict[str, Any]:
    if instrument_id is not None:
        _wealth_scope(conn, context_id, instrument_id)
    return ledger.get_positions(
        conn, context_id=context_id, as_of_date=as_of_date, instrument_id=instrument_id
    )


def _wealth_tax_summary(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    as_of_date: str | None = None,
    month_ref: str | None = None,
) -> dict[str, Any]:
    if month_ref is not None:
        parse_iso_date(f"{month_ref}-01", field_name="month_ref")
    scope = fixed_income_lots.summarize_wealth_tax_scope(
        conn, context_id=context_id, as_of_date=as_of_date
    )
    closings: list[dict[str, Any]] = []
    buckets: list[dict[str, Any]] = []
    credits: list[dict[str, Any]] = []
    if context_id == "PF":
        closings = [
            dict(row)
            for row in conn.execute(
                """
            WITH ranked AS (
                SELECT id, month_ref, rules_version, status, tax_due_cents, darf_code, due_date, created_at,
                       ROW_NUMBER() OVER (PARTITION BY month_ref ORDER BY created_at DESC, rowid DESC) AS latest
                FROM tax_monthly_closings
                WHERE context_id = :context AND (:month IS NULL OR month_ref = :month)
                  AND (:cutoff IS NULL OR substr(created_at, 1, 10) <= :cutoff)
            )
            SELECT id, month_ref, rules_version, status, tax_due_cents, darf_code, due_date, created_at
            FROM ranked WHERE latest = 1 ORDER BY month_ref DESC
            """,
                {"context": context_id, "month": month_ref, "cutoff": as_of_date},
            )
        ]
        buckets = tax_rules.get_loss_buckets(conn, context_id=context_id, up_to_month=month_ref)
        credits = tax_rules.get_irrf_credits(conn, context_id=context_id, month_ref=month_ref)
    return {
        "context_id": context_id,
        "month_ref": month_ref,
        "closings": closings,
        "loss_buckets": buckets,
        "irrf_credits": credits,
        "tax_scope": scope,
        "ledger_note": "Cestas e créditos exibem o estado registrado; o recorte as_of_date não recompõe consumo histórico de IRRF.",
    }


def _wealth_performance(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    start_date: str,
    end_date: str,
    currency: str = "BRL",
    mode: str | None = None,
    benchmarks: list[str] | None = None,
) -> dict[str, Any]:
    if mode == "metrics" and benchmarks is not None:
        raise PfoError("VALIDATION_ERROR", "benchmarks exige a comparação de índices.")
    if mode == "benchmark-compare" or benchmarks is not None:
        return performance.compare_benchmarks(
            conn,
            context_id=context_id,
            start_date=start_date,
            end_date=end_date,
            currency=currency,
            benchmarks=benchmarks,
        )
    return performance.calculate_performance(
        conn, context_id=context_id, start_date=start_date, end_date=end_date, currency=currency
    )


def _wealth_ips(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    mode: str | None = None,
    contribution_cents: int | None = None,
    **params: Any,
) -> dict[str, Any]:
    if mode == "status" and contribution_cents is not None:
        raise PfoError("VALIDATION_ERROR", "contribution_cents só se aplica à simulação.")
    if mode == "simulate-contribution" and contribution_cents is None:
        raise PfoError("VALIDATION_ERROR", "Informe o aporte em centavos.")
    if contribution_cents is not None:
        return ips.simulate_contribution(
            conn, context_id=context_id, contribution_cents=contribution_cents, **params
        )
    return ips.get_ips_status(conn, context_id=context_id, **params)


def _wealth_lenses(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    mode: str = "evaluate",
    lens: str | None = None,
    instrument_id: str | None = None,
    as_of: str | None = None,
    **params: Any,
) -> dict[str, Any]:
    if instrument_id is not None:
        _wealth_scope(conn, context_id, instrument_id)
    if mode == "evaluate":
        if lens is None:
            raise PfoError("VALIDATION_ERROR", "Selecione explicitamente uma lente.")
        # The service resolves private presets against this host-authorized context,
        # never against an owner supplied by the client or preset parameters.
        return lenses.evaluate_lens(
            conn,
            context_id=context_id,
            lens=lens,
            instrument_id=instrument_id,
            as_of=as_of,
            **params,
        )
    if lens is not None or any(value is not None for value in params.values()):
        raise PfoError("VALIDATION_ERROR", "Parâmetros da lente não se aplicam ao modo escolhido.")
    if mode == "get-fundamentals" and instrument_id is not None:
        return fundamentals_cache.get_fundamentals(conn, instrument_id=instrument_id, as_of=as_of)
    if mode == "research-queries" and instrument_id is None and as_of is None:
        return fundamentals_cache.build_fundamentals_research_queries(conn, context_id=context_id)
    raise PfoError("VALIDATION_ERROR", "Recorte inválido para o modo de pesquisa.")


class _MailArgs(_Args):
    profile_id: Literal["PF", "PJ"] | None = None


_MailID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
_OutboxToken = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$")]
_InboxName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]


class _MailIngest(_MailArgs):
    account_id: _MailID
    source: Literal["eml", "mbox", "sync"]
    raw_mime_b64: Annotated[str, Field(min_length=1, max_length=990_000)] | None = None
    filename: _InboxName | None = None


class _MailInspect(_MailArgs):
    message_pk: _MailID


class _MailReconcile(_MailArgs):
    doc_id: _MailID
    bank_ref: Annotated[str, Field(min_length=1, max_length=256)]
    bank_beneficiary_cnpj: Annotated[str, Field(max_length=32)] | None = None
    bank_beneficiary_name: Annotated[str, Field(max_length=256)] | None = None
    bank_amount_cents: ExtraCents | None = None


class _MailSuppress(_MailArgs):
    match: Annotated[str, Field(min_length=1, max_length=254)] | None = None
    match_type: (
        Literal["SENDER_EXACT", "DOMAIN", "LIST_ID", "domain", "sender", "list-id"] | None
    ) = None
    match_value: Annotated[str, Field(min_length=1, max_length=254)] | None = None
    reason: Annotated[str, Field(max_length=500)] | None = None


class _MailDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    account_id: _MailID
    to: list[str] = Field(default_factory=list, max_length=100)
    cc: list[str] = Field(default_factory=list, max_length=100)
    bcc: list[str] = Field(default_factory=list, max_length=100)
    subject: str = Field(max_length=998)
    body: str = Field(max_length=1_048_576, repr=False)
    attachments: list[_MailID] = Field(default_factory=list, max_length=32)


class _MailPrepare(_MailArgs):
    draft: _MailDraftInput


class _MailCommit(_MailArgs):
    outbox_id: _MailID
    token: _OutboxToken | None = Field(default=None, repr=False)


_MailAccess = Literal["ingest", "inspect", "reconcile", "suppress", "prepare", "commit"]
_MAIL_INSERTS: dict[_MailAccess, frozenset[str]] = {
    "ingest": frozenset(
        {
            "mail_messages",
            "mail_attachments",
            "mail_extracted_docs",
            "mail_doc_conflicts",
            "mail_trust_assessments",
            "mail_audit_events",
        }
    ),
    "inspect": frozenset(),
    "reconcile": frozenset(
        {"mail_external_bank_refs", "mail_trust_assessments", "mail_audit_events"}
    ),
    "suppress": frozenset({"mail_suppression_rules", "mail_audit_events"}),
    "prepare": frozenset({"mail_outbox", "mail_audit_events"}),
    "commit": frozenset({"mail_audit_events"}),
}
_MAIL_UPDATES: dict[_MailAccess, dict[str, frozenset[str]]] = {
    "ingest": {
        "mail_messages": frozenset({"has_list_unsub", "unsub_dkim_aligned", "suppressed_locally"}),
        "mail_attachments": frozenset({"parse_status"}),
        "mail_accounts": frozenset({"sync_cursor", "supports_sent_check"}),
    },
    "inspect": {},
    "reconcile": {"mail_messages": frozenset({"unsub_dkim_aligned"})},
    "suppress": {"mail_messages": frozenset({"suppressed_locally"})},
    "prepare": {"mail_outbox": frozenset({"confirm_token_hash"})},
    "commit": {
        "mail_outbox": frozenset(
            {
                "state",
                "provider_send_id",
                "confirm_token_hash",
                "dlp_status",
                "updated_at",
            }
        )
    },
}


@dataclass(slots=True)
class _MailSession:
    connectors: Mapping[str, MailConnector] | None = None
    drafts: dict[str, _MailDraft] = field(default_factory=dict, repr=False)


def _native_mail_name(name: str) -> bool:
    folded = _normalized(name)
    return (
        name.casefold() in DISABLED_NATIVE_MAIL_TOOLS
        or folded.startswith(_NATIVE_PREFIX)
        or (
            folded.startswith(("mcp", "codexapps"))
            and any(
                marker in folded
                for marker in (
                    "gmail",
                    "outlook",
                    "msgraph",
                    "microsoftgraph",
                    "imap",
                    "smtp",
                )
            )
        )
    )


def _mail_tool(
    conn: sqlite3.Connection,
    base: Path,
    profile: str,
    operation: _MailAccess,
    spec: _Args,
    session: _MailSession,
) -> object:
    from pfo.cli import (
        _mail_approval_challenge,
        _mail_commit,
        _mail_connector,
        _mail_draft,
        _mail_ingest,
        _mail_reconcile,
        _mail_suppression_type,
        _MailDraft,
    )
    from pfo.mail_guard.outbound_guard import (
        _local_stream,
        prepare_outbound_draft,
        verify_bound_confirm_token,
    )
    from pfo.mail_guard.outbox import get_outbox_entry
    from pfo.mail_guard.suppression import create_suppression_rule
    from pfo.mail_guard.trust_axes import inspect_message_report

    if operation == "ingest" and isinstance(spec, _MailIngest):
        if spec.source == "sync":
            if spec.raw_mime_b64 is not None or spec.filename is not None:
                raise PfoError("VALIDATION_ERROR", "Sync não recebe conteúdo local.")
            with _mail_connector(
                profile, spec.account_id, session.connectors, use_local_environment=False
            ) as connector:
                return _mail_ingest(
                    conn,
                    base,
                    profile=profile,
                    account_id=spec.account_id,
                    source="sync",
                    connector=connector,
                )
        if (spec.raw_mime_b64 is None) == (spec.filename is None):
            raise PfoError("VALIDATION_ERROR", "Informe uma origem de ingestão.")
        if spec.raw_mime_b64 is not None:
            try:
                raw = base64.b64decode(spec.raw_mime_b64, validate=True)
            except (ValueError, binascii.Error):
                raise PfoError("VALIDATION_ERROR", "MIME Base64 inválido.") from None
            return _mail_ingest(
                conn,
                base,
                profile=profile,
                account_id=spec.account_id,
                source=spec.source,
                stream=io.BytesIO(raw),
            )
        assert spec.filename is not None
        if ".." in spec.filename or not spec.filename.lower().endswith("." + spec.source):
            raise PfoError("SECURITY_ERROR", "Nome de entrada não permitido.")
        try:
            with _local_stream(base / "inbox" / profile / spec.filename) as stream:
                if os.fstat(stream.fileno()).st_size > 512 * 1024 * 1024:
                    raise PfoError("VALIDATION_ERROR", "Entrada acima de 512 MiB.")
                return _mail_ingest(
                    conn,
                    base,
                    profile=profile,
                    account_id=spec.account_id,
                    source=spec.source,
                    stream=stream,
                )
        except OSError:
            raise PfoError("NOT_FOUND", "Entrada indisponível no perfil autorizado.") from None
    if operation == "inspect" and isinstance(spec, _MailInspect):
        return inspect_message_report(conn, base, profile_id=profile, message_pk=spec.message_pk)
    if operation == "reconcile" and isinstance(spec, _MailReconcile):
        reconciliation = _mail_reconcile(
            conn,
            base,
            profile=profile,
            doc_id=spec.doc_id,
            bank_ref=spec.bank_ref,
            bank_beneficiary_cnpj=spec.bank_beneficiary_cnpj,
            bank_beneficiary_name=spec.bank_beneficiary_name,
            bank_amount_cents=spec.bank_amount_cents,
            actor="agent",
            origin="mcp",
        )
        return {**reconciliation, "confirmation_channel": "HUMAN_CLI_REQUIRED"}
    if operation == "suppress" and isinstance(spec, _MailSuppress):
        if (spec.match is None) == (spec.match_type is None):
            raise PfoError("VALIDATION_ERROR", "Informe match ou match_type.")
        match_type, value = _mail_suppression_type(
            spec.match or spec.match_type or "",
            spec.match_value,
        )
        return create_suppression_rule(
            conn,
            profile_id=profile,
            match_type=match_type,
            match_value=value,
            reason=spec.reason,
            actor="agent",
            origin="mcp",
            base_dir=base,
        )
    if operation == "prepare" and isinstance(spec, _MailPrepare):
        if len(session.drafts) >= 16:
            raise PfoError("VALIDATION_ERROR", "Limite de rascunhos ativos nesta sessão.")
        draft = _MailDraft.model_validate(spec.draft.model_dump())
        content = _mail_draft(conn, profile, draft, owned_refs=True)
        with transaction(conn, immediate=True):
            result = prepare_outbound_draft(
                conn,
                base,
                profile_id=profile,
                account_id=draft.account_id,
                actor="agent",
                **content.fields(),
            )
            if result["state"] == "draft":
                conn.execute(
                    "UPDATE mail_outbox SET confirm_token_hash=NULL WHERE outbox_id=? AND profile_id=?",
                    (result["outbox_id"], profile),
                )
        if result["state"] == "draft":
            session.drafts[result["outbox_id"]] = draft
        public = {key: value for key, value in result.items() if key != "confirm_token"}
        if result["state"] == "draft":
            public["approval_challenge"] = _mail_approval_challenge(
                conn,
                profile,
                result["outbox_id"],
                result["canonical_hash"],
            )
        return {
            **public,
            "approval_channel": "HUMAN_CLI_REQUIRED",
            "human_approval_required": result["state"] == "draft",
        }
    if operation == "commit" and isinstance(spec, _MailCommit):
        entry = get_outbox_entry(conn, profile_id=profile, outbox_id=spec.outbox_id)
        cached = session.drafts.get(spec.outbox_id)
        if entry["state"] == "draft":
            token_hash = conn.execute(
                "SELECT confirm_token_hash FROM mail_outbox WHERE profile_id=? AND outbox_id=?",
                (profile, spec.outbox_id),
            ).fetchone()[0]
            if spec.token is None or token_hash is None:
                raise PfoError(
                    "SECURITY_ERROR",
                    "A aprovação humana é necessária.",
                    details={"code": "OUTBOX_APPROVAL_REQUIRED"},
                )
            if cached is None:
                raise PfoError(
                    "SECURITY_ERROR",
                    "Rascunho não está nesta sessão.",
                    details={"code": "OUTBOX_SESSION_DRAFT_REQUIRED"},
                )
            verify_bound_confirm_token(
                outbox_id=spec.outbox_id,
                profile_id=profile,
                stored_canonical_hash=entry["canonical_hash"],
                current_canonical_hash=entry["canonical_hash"],
                stored_token_hash=token_hash,
                confirm_token=spec.token,
            )
        try:
            return _mail_commit(
                conn,
                base,
                profile=profile,
                outbox_id=spec.outbox_id,
                connector_factory=session.connectors,
                content=_mail_draft(conn, profile, cached, owned_refs=True) if cached else None,
                token=spec.token,
                use_local_environment=False,
            )
        finally:
            if (
                get_outbox_entry(conn, profile_id=profile, outbox_id=spec.outbox_id)["state"]
                != "draft"
            ):
                session.drafts.pop(spec.outbox_id, None)
    raise PfoError("INTERNAL_ERROR", "Operação de e-mail não implementada.")


@dataclass(frozen=True)
class _Tool:
    spec: type[_Args]
    help: str
    handler: Callable[..., Any] | None
    writes_draft: bool = False
    mail_access: _MailAccess | None = None
    agenda_access: _AgendaAccess | None = None
    assistant_access: _AssistantAccess | None = None

    @property
    def read_only(self) -> bool:
        return (
            not self.writes_draft
            and self.mail_access in (None, "inspect")
            and self.agenda_access in (None, "read")
            and self.assistant_access in (None, "briefing")
        )


_TOOLS = {
    "pfo_health": _Tool(_Args, "Estado do perfil solicitado e versão SQLite.", _health),
    "pfo_forecast": _Tool(_Forecast, "Projeção de caixa do perfil.", forecast.compute_forecast),
    "pfo_dti": _Tool(_DTI, "Indicadores de comprometimento no perfil.", dti.calculate_dti),
    "pfo_envelope_status": _Tool(
        _Envelope, "Posição mensal dos envelopes do perfil.", envelopes.get_envelope_status
    ),
    "pfo_what_if": _Tool(_WhatIf, "Cenário em cópia descartável em memória.", None),
    "pfo_list_drafts": _Tool(
        _ListDrafts, "Resumos mascarados de rascunhos pendentes.", _list_drafts
    ),
    "pfo_accounting_report": _Tool(_Accounting, "DRE, caixa ou balanço em leitura.", _accounting),
    "pfo_reconcile_scan": _Tool(
        _Reconcile, "Candidatos para conciliação, sem aplicar.", reconcile.scan_reconciliation
    ),
    "pfo_list_checkpoints": _Tool(
        _Checkpoints, "Pontos de controle para o perfil.", checkpoints.list_checkpoints
    ),
    "pfo_wealth_positions": _Tool(
        _WealthPositions, "Posições do ledger do perfil.", _wealth_positions
    ),
    "pfo_wealth_tax_summary": _Tool(
        _WealthTax,
        "Fechamentos registrados, cestas, créditos e escopo fiscal do perfil.",
        _wealth_tax_summary,
    ),
    "pfo_wealth_performance": _Tool(
        _WealthPerformance,
        "Performance histórica e comparação de índices do perfil.",
        _wealth_performance,
    ),
    "pfo_wealth_fgc_status": _Tool(
        _WealthFGC, "Exposição conhecida ao FGC por conglomerado.", fgc.get_fgc_status
    ),
    "pfo_wealth_ips_simulate": _Tool(
        _WealthIPS,
        "Consulta IPS e simula aporte com metas do Titular, sem alterações.",
        _wealth_ips,
    ),
    "pfo_wealth_lenses_evaluate": _Tool(
        _WealthLenses,
        "Lentes descritivas, cache local ou consultas públicas sanitizadas.",
        _wealth_lenses,
    ),
    "pfo_agenda_check_slot": _Tool(
        _AgendaCheck,
        "Verifica conflito e intervalo sem alterações. Eventos externos são dados efêmeros não confiáveis.",
        agenda.check_slot,
        agenda_access="read",
    ),
    "pfo_agenda_list": _Tool(
        _AgendaList,
        "Lista compromissos locais do perfil.",
        agenda.list_agenda_events,
        agenda_access="read",
    ),
    "pfo_agenda_create": _Tool(
        _AgendaCreate,
        "Cria compromisso local no perfil, sem integração externa.",
        agenda.create_agenda_event,
        agenda_access="create",
    ),
    "pfo_agenda_cancel": _Tool(
        _AgendaCancel,
        "Cancela compromisso local no perfil, sem apagá-lo.",
        agenda.cancel_agenda_event,
        agenda_access="cancel",
    ),
    "pfo_finance_quick_batch": _Tool(
        _FinanceQuickBatch,
        "Captura despesas como rascunhos para aprovação humana.",
        _finance_quick_batch,
        assistant_access="quick_batch",
    ),
    "pfo_assistant_briefing": _Tool(
        _AssistantBriefing,
        "Resumo local de agenda, contas, alertas e pendências, sem alterações.",
        _assistant_briefing,
        assistant_access="briefing",
    ),
    "pfo_prepare_draft": _Tool(
        _Prepare, "Prepara um rascunho. Confirmação somente na CLI humana.", _prepare, True
    ),
    "mail_guard_ingest": _Tool(
        _MailIngest, "Ingestão confinada de e-mail no perfil.", None, mail_access="ingest"
    ),
    "mail_guard_inspect": _Tool(
        _MailInspect, "Quatro eixos e evidências sanitizadas.", None, mail_access="inspect"
    ),
    "mail_guard_reconcile": _Tool(
        _MailReconcile, "Registra referência bancária declarada.", None, mail_access="reconcile"
    ),
    "mail_guard_suppress": _Tool(
        _MailSuppress, "Supressão local, sem HTTP.", None, mail_access="suppress"
    ),
    "mail_guard_send_prepare": _Tool(
        _MailPrepare, "Prepara saída para aprovação humana externa.", None, mail_access="prepare"
    ),
    "mail_guard_send_commit": _Tool(
        _MailCommit,
        "Executa saída com token emitido pelo canal humano.",
        None,
        mail_access="commit",
    ),
}


def _authorizer(
    writes_draft: bool,
    mail_access: _MailAccess | None = None,
    *,
    agenda_access: _AgendaAccess | None = None,
    assistant_access: _AssistantAccess | None = None,
) -> Callable[[int, str | None, str | None, str | None, str | None], int]:
    def authorize(
        action: int, table: str | None, column: str | None, database: str | None, caller: str | None
    ) -> int:
        if action in {
            sqlite3.SQLITE_SELECT,
            sqlite3.SQLITE_TRANSACTION,
            sqlite3.SQLITE_SAVEPOINT,
            sqlite3.SQLITE_RECURSIVE,
        }:
            return sqlite3.SQLITE_OK
        if (
            action == sqlite3.SQLITE_PRAGMA
            and assistant_access is None
            and agenda_access is None
            and mail_access == "ingest"
            and table == "database_list"
            and column is None
            and caller is None
        ):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if assistant_access is not None:
                return (
                    sqlite3.SQLITE_OK
                    if database == "main" and table in _ASSISTANT_READS[assistant_access]
                    else sqlite3.SQLITE_DENY
                )
            if agenda_access is not None:
                return (
                    sqlite3.SQLITE_OK
                    if database == "main"
                    and table
                    in {"agenda_events", "assistant_preferences", "contexts", "system_config"}
                    else sqlite3.SQLITE_DENY
                )
            if (
                table == "mail_outbox"
                and column == "confirm_token_hash"
                and mail_access != "commit"
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_DENY if table == "confirmation_tokens" else sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and (column or "").lower() not in {
            "load_extension",
            "readfile",
            "writefile",
        }:
            return sqlite3.SQLITE_OK
        if assistant_access is not None:
            if assistant_access != "quick_batch" or database != "main" or caller is not None:
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_INSERT and table in {
                "staging_drafts",
                "audit_logs",
                "idempotency_keys",
            }:
                return sqlite3.SQLITE_OK
            if (
                action == sqlite3.SQLITE_UPDATE
                and table == "system_config"
                and column in {"value", "updated_at"}
            ):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        if agenda_access is not None:
            if agenda_access == "read" or database != "main" or caller is not None:
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_INSERT and (
                table == "audit_logs" or (table == "agenda_events" and agenda_access == "create")
            ):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_UPDATE and (
                (table == "system_config" and column in {"value", "updated_at"})
                or (
                    agenda_access == "cancel"
                    and table == "agenda_events"
                    and column in {"status", "updated_at"}
                )
            ):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        if writes_draft and database == "main" and caller is None:
            if action == sqlite3.SQLITE_INSERT and table in {"staging_drafts", "audit_logs"}:
                return sqlite3.SQLITE_OK
            if (
                action == sqlite3.SQLITE_UPDATE
                and table == "system_config"
                and column in {"value", "updated_at"}
            ):
                return sqlite3.SQLITE_OK
        if mail_access is not None and database == "main" and caller is None:
            if action == sqlite3.SQLITE_INSERT and table in _MAIL_INSERTS[mail_access]:
                return sqlite3.SQLITE_OK
            if (
                action == sqlite3.SQLITE_UPDATE
                and table is not None
                and column in _MAIL_UPDATES[mail_access].get(table, ())
            ):
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


@contextmanager
def _connection(
    path: Path,
    *,
    writes_draft: bool,
    busy_ms: int,
    mail_access: _MailAccess | None = None,
    agenda_access: _AgendaAccess | None = None,
    assistant_access: _AssistantAccess | None = None,
) -> Iterator[sqlite3.Connection]:
    if not path.is_file():
        raise PfoError("NOT_FOUND", "Banco local não encontrado.")
    if assistant_access is not None:
        writes = assistant_access == "quick_batch"
    else:
        writes = (
            writes_draft
            or bool(mail_access and mail_access != "inspect")
            or agenda_access in ("create", "cancel")
        )
    mode = "rw" if writes else "ro"
    with (
        maintenance_lock(path, exclusive=False),
        closing(
            sqlite3.connect(
                f"{path.as_uri()}?mode={mode}",
                uri=True,
                isolation_level=None,
                timeout=busy_ms / 1000,
            )
        ) as conn,
    ):
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema = OFF")
        conn.execute("PRAGMA foreign_keys = ON")
        if writes and str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            raise PfoError("INTEGRITY_ERROR", "Banco em modo incompatível.")
        if not writes:
            conn.execute("PRAGMA query_only = ON")
        conn.set_authorizer(
            _authorizer(
                writes_draft,
                mail_access,
                agenda_access=agenda_access,
                assistant_access=assistant_access,
            )
        )
        yield conn


def _busy(exc: BaseException) -> bool:
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, sqlite3.OperationalError):
            number = getattr(cause, "sqlite_errorcode", 0)
            if number & 255 in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                return True
        if (
            isinstance(cause, PfoError)
            and cause.code == "INTEGRITY_ERROR"
            and cause.message.startswith("Banco em manutenção")
        ):
            return True
        cause = cause.__cause__ or cause.__context__
    return False


class _ProfileDenied(PfoError):
    def __init__(self, allowed: str) -> None:
        super().__init__(
            "SECURITY_ERROR",
            f"Acesso negado: sessão MCP restrita ao perfil autorizado '{allowed}'.",
        )


def _data(
    path: Path,
    busy_ms: int,
    allowed_context_id: str,
    params: object,
    session: _MailSession,
) -> Any:
    if not isinstance(params, dict):
        raise PfoError("VALIDATION_ERROR", "Parâmetros inválidos.")
    name = params.get("name")
    if isinstance(name, str):
        normalized = _normalized(name)
        if normalized in ("unlockpdf", "mailguardunlockpdf", "pfomailguardunlockpdf"):
            raise PfoError(
                "SECURITY_ERROR",
                "Desbloqueio indisponível no MCP.",
                details={"code": "UNLOCK_PDF_MCP_BLOCKED"},
            )
        if _native_mail_name(name):
            raise PfoError(
                "SECURITY_ERROR",
                "Ferramenta nativa bloqueada na fronteira Mail Guard.",
                details={"code": AGENTIC_ANTI_BYPASS_POLICY},
            )
    if name == "mail_guard_send_commit":
        _guard_arguments(
            {key: value for key, value in params.items() if key != "arguments"},
            allowed_context_id=allowed_context_id,
        )
        _guard_arguments(
            params.get("arguments", {}),
            allowed_context_id=allowed_context_id,
            mail_token=True,
        )
    else:
        _guard_arguments(params, allowed_context_id=allowed_context_id)
    if set(params) - {"name", "arguments", "_meta"}:
        raise PfoError("VALIDATION_ERROR", "Parâmetros de chamada inválidos.")
    tool = _TOOLS.get(name) if isinstance(name, str) else None
    if tool is None:
        raise PfoError("SECURITY_ERROR", "Ferramenta não autorizada.")
    args = params.get("arguments", {})
    if not isinstance(args, dict):
        raise PfoError("VALIDATION_ERROR", "Argumentos inválidos.")
    if "context_id" in args and args["context_id"] != allowed_context_id:
        raise _ProfileDenied(allowed_context_id)
    if tool.mail_access is not None:
        if "profile_id" in args and args["profile_id"] != allowed_context_id:
            raise _ProfileDenied(allowed_context_id)
        spec = tool.spec.model_validate(args)
        with _connection(
            path,
            writes_draft=False,
            busy_ms=busy_ms,
            mail_access=tool.mail_access,
        ) as conn:
            require_active_context(conn, allowed_context_id)
            return _mail_tool(
                conn, path.parent, allowed_context_id, tool.mail_access, spec, session
            )
    values = tool.spec.model_validate(args).model_dump(exclude_unset=not tool.writes_draft)
    values.pop("context_id", None)
    if tool.handler is None:
        # What-If validates the active context in the restored snapshot, not through a writable connection.
        return what_if.run_what_if(db_path=path, context_id=allowed_context_id, **values)
    if tool.writes_draft:
        # Assess bounded text locally before reserving the SQLite writer.
        values["risk_level"] = _draft_risk(values["payload"], values["target_domain"])
    with (
        _connection(
            path,
            writes_draft=tool.writes_draft,
            busy_ms=busy_ms,
            agenda_access=tool.agenda_access,
            assistant_access=tool.assistant_access,
        ) as conn,
        transaction(conn, immediate=not tool.read_only),
    ):
        require_active_context(conn, allowed_context_id)
        return tool.handler(conn, context_id=allowed_context_id, **values)


def _encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode(
        "utf-8"
    )


class _ToolResult(dict[str, Any]):
    """An application envelope and its identical, already-encoded wire representation."""

    __slots__ = ("encoded_envelope",)

    def __init__(self, envelope: dict[str, Any], encoded: bytes) -> None:
        super().__init__(
            content=[{"type": "text", "text": encoded.decode("ascii")}],
            structuredContent=envelope,
            isError=not envelope["ok"],
        )
        self.encoded_envelope = encoded


def _application(
    path: Path,
    busy_ms: int,
    allowed_context_id: str,
    params: object,
    session: _MailSession,
) -> dict[str, Any]:
    try:
        envelope: dict[str, Any] = {
            "contract_version": CONTRACT_VERSION,
            "ok": True,
            "data": _public(_data(path, busy_ms, allowed_context_id, params, session)),
        }
        encoded = _encode(envelope)
        if len(encoded) > _MAX_RESPONSE:
            raise PfoError("RESPONSE_TOO_LARGE", "Limite de saída.")
    except Exception as exc:
        if _busy(exc):
            code = "SQLITE_BUSY"
        elif isinstance(exc, PfoError) and exc.code in _ALLOWED_ERRORS:
            code = exc.code
        elif isinstance(exc, (ValidationError, ValueError)):
            code = "VALIDATION_ERROR"
        elif isinstance(exc, sqlite3.Error):
            code = "INTEGRITY_ERROR"
        else:
            code = "INTERNAL_ERROR"
            print("pfo-mcp: falha interna de ferramenta.", file=sys.stderr)
        envelope = {
            "contract_version": CONTRACT_VERSION,
            "ok": False,
            "error": {
                "code": code,
                "message": exc.message
                if isinstance(exc, _ProfileDenied)
                else _ALLOWED_ERRORS[code],
                "retryable": code == "SQLITE_BUSY",
            },
        }
        if isinstance(exc, PfoError) and exc.details.get("code") in _MAIL_SAFE_ERROR_CODES:
            envelope["error"]["details"] = {"code": exc.details["code"]}
            if exc.details.get("reconcile_required") is True:
                envelope["error"]["details"].update(
                    state="outcome-unknown",
                    reconcile_required=True,
                )
        encoded = _encode(envelope)
    return _ToolResult(envelope, encoded)


class _FrameError(Exception):
    def __init__(self, *, framed: bool, fatal: bool = False) -> None:
        self.framed = framed
        self.fatal = fatal


def _read_frame(stream: BinaryIO) -> tuple[bytes, bool] | None:
    first = stream.readline(_FRAME_LIMIT + 1)
    while first in {b"\n", b"\r\n"}:
        first = stream.readline(_FRAME_LIMIT + 1)
    if not first:
        return None
    framed = first.lower().startswith((b"content-length:", b"content-type:"))
    if not framed:
        if len(first) > _FRAME_LIMIT:
            while first and not first.endswith(b"\n"):
                first = stream.readline(_FRAME_LIMIT + 1)
            raise _FrameError(framed=False)
        return first, False
    line, used, size = first, 0, None
    while line not in {b"\r\n", b"\n"}:
        used += len(line)
        if not line or used > _HEADER_LIMIT:
            raise _FrameError(framed=True, fatal=True)
        name, separator, raw = line.strip().partition(b":")
        value = raw.strip()
        if not separator or name.lower() not in {b"content-length", b"content-type"}:
            raise _FrameError(framed=True, fatal=True)
        if name.lower() == b"content-length":
            if size is not None or not value.isdigit() or len(value) > 8:
                raise _FrameError(framed=True, fatal=True)
            size = int(value)
        line = stream.readline(_HEADER_LIMIT + 1)
    if size is None or not 1 <= size <= _FRAME_LIMIT:
        raise _FrameError(framed=True, fatal=True)
    body = stream.read(size)
    if len(body) != size:
        raise _FrameError(framed=True, fatal=True)
    return body, True


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Chave JSON duplicada.")
        obj[key] = value
    return obj


def _invalid_constant(_: str) -> None:
    raise ValueError("Constante JSON inválida.")


def _rpc_error(code: int, message: str, *, request_id: int | str | None = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


@dataclass
class _Server:
    db_path: Path
    busy_ms: int
    allowed_context_id: str
    initialized: bool = False
    mail: _MailSession = field(default_factory=_MailSession, repr=False)

    def handle(self, request: object) -> dict[str, Any] | None:
        if (
            not isinstance(request, dict)
            or request.get("jsonrpc") != "2.0"
            or not isinstance(method := request.get("method"), str)
        ):
            return _rpc_error(-32600, "Requisição inválida.")
        if "id" not in request:
            return None  # Includes notifications/initialized. Never run tools from notifications.
        request_id = request["id"]
        if type(request_id) is not int and (
            not isinstance(request_id, str)
            or not 1 <= len(request_id) <= 128
            or _unsafe_text(request_id)
        ):
            return _rpc_error(-32600, "Identificador inválido.")
        params = request.get("params", {})
        if method == "initialize":
            if self.initialized or not isinstance(params, dict):
                return _rpc_error(-32602, "Inicialização inválida.", request_id=request_id)
            version = params.get("protocolVersion", _PROTOCOL)
            if not isinstance(version, str):
                return _rpc_error(-32602, "Versão inválida.", request_id=request_id)
            result: dict[str, Any] = {
                "protocolVersion": version if version in _SUPPORTED_PROTOCOLS else _PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "pfo-mcp", "version": __version__},
            }
            self.initialized = True
        elif method == "ping":
            result = {}
        elif not self.initialized:
            return _rpc_error(-32002, "Servidor ainda não inicializado.", request_id=request_id)
        elif method == "tools/list":
            if params != {}:
                return _rpc_error(-32602, "Parâmetros inválidos.", request_id=request_id)
            result = {
                "tools": [
                    {
                        "name": name,
                        "description": tool.help,
                        "inputSchema": tool.spec.model_json_schema(),
                        "annotations": {
                            "readOnlyHint": tool.read_only,
                            "destructiveHint": tool.mail_access == "commit",
                            "idempotentHint": tool.read_only
                            or tool.agenda_access == "cancel"
                            or tool.assistant_access == "quick_batch",
                            "openWorldHint": tool.mail_access in ("ingest", "commit"),
                        },
                    }
                    for name, tool in _TOOLS.items()
                ]
            }
        elif method == "tools/call":
            result = _application(
                self.db_path, self.busy_ms, self.allowed_context_id, params, self.mail
            )
        else:
            return _rpc_error(-32601, "Método não disponível.", request_id=request_id)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _response_body(response: dict[str, Any]) -> bytes:
    result = response.get("result")
    if not isinstance(result, _ToolResult) or tuple(response) != ("jsonrpc", "id", "result"):
        return _encode(response)
    # Only the application-generated envelope is reused verbatim. IDs and text
    # still go through the JSON encoder. Preserve the exact wire field order.
    prefix = _encode({"jsonrpc": response["jsonrpc"], "id": response["id"]})
    return b"".join(
        (
            prefix[:-1],
            b',"result":{"content":',
            _encode(result["content"]),
            b',"structuredContent":',
            result.encoded_envelope,
            b',"isError":',
            _encode(result["isError"]),
            b"}}",
        )
    )


def _send(stream: BinaryIO, response: dict[str, Any], *, framed: bool) -> None:
    body = _response_body(response)
    if framed:
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"))
        stream.write(body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def _has_human_approval_environment() -> bool:
    return any(
        name in os.environ
        for name in (
            HUMAN_APPROVAL_SECRET_ENV,
            HUMAN_APPROVER_ANCHOR_FILE_ENV,
            "PFO_PASSPHRASE",
        )
    )


def serve(
    path: Path,
    source: BinaryIO,
    sink: BinaryIO,
    *,
    allowed_context_id: str,
    busy_ms: int,
    mail_connectors: Mapping[str, MailConnector] | None = None,
) -> None:
    if _has_human_approval_environment():
        raise ValueError("O processo MCP não pode receber credenciais da CLI humana.")
    if allowed_context_id not in _AUTHORIZED_PROFILES:
        raise ValueError("A sessão MCP exige perfil autorizado PF ou PJ.")
    server = _Server(path, busy_ms, allowed_context_id, mail=_MailSession(mail_connectors))
    while True:
        try:
            message = _read_frame(source)
        except _FrameError as exc:
            _send(sink, _rpc_error(-32700, "Quadro inválido."), framed=exc.framed)
            if exc.fatal:
                return
            continue
        if message is None:
            return
        raw, framed = message
        try:
            payload = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_object_pairs,
                parse_constant=_invalid_constant,
            )
        except (ValueError, RecursionError):
            _send(sink, _rpc_error(-32700, "JSON inválido."), framed=framed)
            continue
        response = server.handle(payload)
        if response is not None:
            _send(sink, response, framed=framed)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "pfo-mcp: configuração inválida. Use --help.\n")

    def print_help(self, file: Any = None) -> None:
        super().print_help(file=sys.stderr if file is None else file)


def main(argv: list[str] | None = None) -> int:
    if _has_human_approval_environment():
        print("pfo-mcp: processo não pode receber credenciais da CLI humana.", file=sys.stderr)
        return 2
    parser = _Parser(prog="pfo-mcp", description="Ferramentas PFO locais via stdio.")
    parser.add_argument("--db", default=os.environ.get("PFO_DB_PATH"))
    parser.add_argument("--context", default=os.environ.get("PFO_MCP_CONTEXT"), metavar="PF|PJ")
    parser.add_argument("--busy-timeout-ms", type=int, default=350)
    options = parser.parse_args(argv)
    if options.context not in _AUTHORIZED_PROFILES:
        print("pfo-mcp: configure um único perfil autorizado (PF ou PJ).", file=sys.stderr)
        return 2
    if not options.db or not 0 <= options.busy_timeout_ms <= 5000:
        parser.error("invalid storage configuration")
    try:
        path = Path(options.db).expanduser().resolve()
        serve(
            path,
            sys.stdin.buffer,
            sys.stdout.buffer,
            allowed_context_id=options.context,
            busy_ms=options.busy_timeout_ms,
        )
    except BrokenPipeError:
        return 0
    except (OSError, RuntimeError, ValueError):
        print("pfo-mcp: falha de configuração ou transporte.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
