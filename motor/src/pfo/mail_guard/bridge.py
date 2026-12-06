"""Safe email to Finance, Agenda and Wealth quarantine, plus authorized send preview.

Implements FR-024, FR-026, FR-027, BR-019, BR-021, BR-026, AC-024, AC-026, AC-027.
All untrusted external email inputs write EXCLUSIVELY to `staging_drafts` (quarantine)
and NEVER directly to `bills`, `transactions`, or `calendar_events`.
High-risk emails (`ALTO_GOLPE`) are unconditionally blocked from creating staging drafts.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import replace
from datetime import date, time, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parseaddr
from typing import Any

from pfo.core.audit import record_audit
from pfo.core.clock import (
    format_utc_iso,
    parse_local_to_utc_iso,
    parse_utc_iso,
    today_in_tz,
)
from pfo.core.confirmation import issue_confirmation_token
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import round_half_up_cents
from pfo.finance.rules import categorize_payload
from pfo.mail_guard.phishing_detector import (
    PARTIAL_EVIDENCE_WARNING,
    detect_phishing,
    load_blocked_domains,
    save_email_analysis,
)
from pfo.mail_guard.plugins.base import ReputationPlugin
from pfo.mail_guard.rules_engine import classify_email
from pfo.storage.db import bump_db_revision, transaction
from pfo.storage.staging_store import create_staging_draft
from pfo.wealth.importers import ImportRow, stage_rows, warn
from pfo.wealth.importers.sinacor_pdf import (
    MAX_TEXT_CHARS,
    fold_document_text,
    looks_like_sinacor,
    parse_sinacor_text,
    reject_document_injection,
)

MAX_TRIAGE_BATCH_SIZE = 50
_MAX_TEXT_ATTACHMENTS = 10

_EMAIL_ADDR_RE = re.compile(r"^[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+$")

_BRL_SYMBOL_RE = re.compile(
    r"R\$\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+[.,]\d{2}|\d{1,3}(?:\.\d{3})+|\d+)(?![\d.,])",
    re.IGNORECASE,
)
_BRL_LABELED_RE = re.compile(
    r"(?:valor(?:\s+(?:do\s+documento|total|a\s+pagar))?|total(?:\s+a\s+pagar)?)"
    r"\s*[:=\-]?\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+[.,]\d{2})(?!\d)",
    re.IGNORECASE,
)
_THOUSANDS_ONLY_RE = re.compile(r"^\d{1,3}(?:\.\d{3})+$")

_DUE_DATE_LABELED_RE = re.compile(
    r"(?:vencimento|vence(?:\s+em)?|data\s+de\s+vencimento|pagar\s+at[eé]|due\s*date)"
    r"\s*[:=\-]?\s*(\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)
_ANY_DATE_RE = re.compile(r"\b(\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2})\b")

_BARCODE_RE = re.compile(
    r"\b\d{5}\.?\d{5}\s+\d{5}\.?\d{6}\s+\d{5}\.?\d{6}\s+\d\s+\d{14}\b|\b\d{44,48}\b"
)

_RANGE_DASH = "-\u2013"

_ISO_DATETIME_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?(Z|[+-]\d{2}:?\d{2})?"
    rf"(?:\s*(?:[{_RANGE_DASH}]|as|[àa]s|at[eé])\s*(\d{{1,2}})(?:[:h](\d{{2}})|h))?",
    re.IGNORECASE,
)
_BR_DATE_TIME_RE = re.compile(
    rf"\b(\d{{2}}/\d{{2}}/\d{{4}})\s*(?:[{_RANGE_DASH},]\s*)?(?:das|[àa]s|as|em)?\s*"
    r"(\d{1,2})(?:[:h](\d{2})|h)"
    rf"(?:\s*(?:[{_RANGE_DASH}]|[àa]s|as|at[eé])\s*(\d{{1,2}})(?:[:h](\d{{2}})|h))?",
    re.IGNORECASE,
)
_STANDALONE_TIME_RE = re.compile(
    r"\b(?:das|[àa]s|as)\s*(\d{1,2})(?:[:h](\d{2})|h)"
    rf"(?:\s*(?:[{_RANGE_DASH}]|[àa]s|as|at[eé])\s*(\d{{1,2}})(?:[:h](\d{{2}})|h))?",
    re.IGNORECASE,
)

_MEETING_LINK_RE = re.compile(
    r"https?://(?:[\w.-]*(?:meet\.google\.com|zoom\.us|teams\.microsoft\.com|whereby\.com|webex\.com))[^\s<>\"'\)\]]*",
    re.IGNORECASE,
)
_LOCATION_LINE_RE = re.compile(
    r"^\s*(?:local|sala|endere[cç]o|location)\s*[:=]\s*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)

_INCOME_KIND = re.compile(
    r"(?im)^(?:informe\s+de\s+(?:proventos|rendimentos)\s*[-:]\s*|"
    r"tipo(?:\s+de\s+(?:provento|rendimento))?\s*:\s*|"
    r"aviso\s+de\s+pagamento\s+de\s+)?"
    r"(dividendos?|jcp|juros\s+(?:sobre\s+(?:o\s+)?)?capital\s+proprio)\s*$"
)
_INCOME_TICKER = re.compile(r"(?im)^(?:ativo|ticker|codigo)\s*:\s*([A-Z]{4}[0-9]{1,2}F?)\s*$")
_INCOME_AMOUNT = re.compile(
    r"(?im)^valor(?:\s+bruto)?\s*:\s*(?:R\$\s*)?"
    r"((?:[0-9]{1,18}[.,]|[0-9]{1,3}(?:\.[0-9]{3}){1,5},)[0-9]{2})\s*$"
)
_INCOME_DATE = re.compile(
    r"(?im)^(?:data\s+(?:de\s+pagamento|do\s+pagamento|de\s+credito)|pagamento|data)\s*:"
    r"\s*([0-9]{2}/[0-9]{2}/[0-9]{4}|[0-9]{4}-[0-9]{2}-[0-9]{2})\s*$"
)


def _income_from_notice(text: str, message_id: str) -> ImportRow | None:
    kinds = {
        "DIVIDEND" if match.casefold().startswith("dividendo") else "JCP"
        for match in _INCOME_KIND.findall(text)
    }
    if len(kinds) != 1:
        return None
    ticker = set(_INCOME_TICKER.findall(text.upper()))
    amount = set(_INCOME_AMOUNT.findall(text))
    dates = set(_INCOME_DATE.findall(text))
    if len(ticker) != 1 or len(amount) != 1 or len(dates) != 1:
        return None
    payment = _parse_date_token(dates.pop())
    cents = _decimal_str_to_cents(amount.pop())
    if payment is None or cents is None or not 0 < cents <= 2**63 - 1:
        return None
    kind = kinds.pop()
    code = ticker.pop()
    day = payment.isoformat()
    # No units, cost, tax rate, extrapolated date, or ledger balance is inferred.
    return ImportRow(
        location="Informe de proventos",
        payload={
            "event_type": kind,
            "ticker": code,
            "trade_date": day,
            "gross_cents": cents,
            "payload": {"payment_date": day},
        },
        identity={
            "kind": kind,
            "message_id": message_id,
            "ticker": code,
            "payment_date": day,
            "gross_cents": cents,
        },
    )


def _wealth_rows(
    *, subject: str, body: str, attachments: list[str], message_id: str, warnings: list[str]
) -> tuple[list[ImportRow], bool]:
    rows: list[ImportRow] = []
    seen: set[tuple[tuple[str, Any], ...]] = set()
    recognized = False
    for content in [body, *attachments]:
        if looks_like_sinacor(content):
            recognized = True
            try:
                candidates = parse_sinacor_text(content).rows
            except PfoError as exc:
                if exc.code != "VALIDATION_ERROR":
                    raise
                warn(warnings, "Nota SINACOR incompleta ou de layout não suportado; não importada.")
                continue
        else:
            # The subject can identify the type of report. Asset, date and amount
            # must all come from the same document, never from separate attachments.
            folded = fold_document_text(content)
            income = _income_from_notice(folded, message_id)
            if income is None and not _INCOME_KIND.search(folded):
                income = _income_from_notice(f"{fold_document_text(subject)}\n{folded}", message_id)
            if income is None:
                if _INCOME_KIND.search(folded):
                    recognized = True
                    warn(warnings, "Informe de provento incompleto ou ambíguo; não importado.")
                continue
            recognized = True
            candidates = [income]
        for row in candidates:
            key = tuple(sorted(row.identity.items()))
            if key not in seen:
                seen.add(key)
                row.payload["payload"]["email_source_ref"] = message_id
                rows.append(row)
    return rows, recognized


def _decimal_str_to_cents(raw: str) -> int | None:
    """Convert a BRL or decimal numeric string to exact integer cents using Decimal (zero float)."""
    cleaned = raw.strip().replace("R$", "").replace(" ", "")
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    elif "." in cleaned and _THOUSANDS_ONLY_RE.fullmatch(cleaned):
        cleaned = cleaned.replace(".", "")

    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    cents = round_half_up_cents(dec * Decimal("100"))
    return cents if cents > 0 else None


def _extract_brl_amount_cents(text: str) -> int | None:
    """Extract first positive BRL amount in integer cents without ever using float."""
    for regex in (_BRL_SYMBOL_RE, _BRL_LABELED_RE):
        for match in regex.finditer(text):
            cents = _decimal_str_to_cents(match.group(1))
            if cents is not None:
                return cents
    return None


def _parse_date_token(token: str) -> date | None:
    cleaned = token.strip()
    try:
        if "/" in cleaned:
            day_s, month_s, year_s = cleaned.split("/")
            return date(int(year_s), int(month_s), int(day_s))
        return date.fromisoformat(cleaned)
    except (ValueError, TypeError):
        return None


def _extract_due_date(text: str) -> str | None:
    """Extract due date (ISO YYYY-MM-DD), prioritizing labeled vencimento dates."""
    for regex in (_DUE_DATE_LABELED_RE, _ANY_DATE_RE):
        for match in regex.finditer(text):
            parsed = _parse_date_token(match.group(1))
            if parsed is not None:
                return parsed.isoformat()
    return None


def _extract_barcode(text: str) -> str | None:
    match = _BARCODE_RE.search(text)
    if match is None:
        return None
    digits = re.sub(r"[^0-9]", "", match.group(0))
    return digits if digits else None


def _safe_time(hour_s: str, minute_s: str | None) -> time | None:
    try:
        hour = int(hour_s)
        minute = int(minute_s) if minute_s is not None else 0
        return time(hour=hour, minute=minute, second=0)
    except ValueError:
        return None


def _extract_agenda_window(
    subject: str,
    body: str,
    *,
    tz_name: str,
) -> tuple[str, str, bool]:
    """Extract (start_at_utc, end_at_utc, suggested_window) from email text in Titular's IANA tz."""
    combined = f"{subject or ''}\n{body or ''}"

    # 1. Explicit ISO datetime (YYYY-MM-DDTHH:MM or YYYY-MM-DD HH:MM)
    for iso_match in _ISO_DATETIME_RE.finditer(combined):
        base_date = _parse_date_token(iso_match.group(1))
        start_t = _safe_time(iso_match.group(2), iso_match.group(3))
        if base_date is None or start_t is None:
            continue
        sec_s = iso_match.group(4) or "00"
        tz_suffix = iso_match.group(5) or ""
        iso_start_str = f"{base_date.isoformat()}T{start_t.strftime('%H:%M')}:{sec_s}{tz_suffix}"
        start_utc = parse_local_to_utc_iso(iso_start_str, tz_name)
        start_dt = parse_utc_iso(start_utc)

        end_utc: str | None = None
        if iso_match.group(6) is not None:
            end_t = _safe_time(iso_match.group(6), iso_match.group(7))
            if end_t is not None:
                iso_end_str = f"{base_date.isoformat()}T{end_t.strftime('%H:%M')}:00{tz_suffix}"
                candidate_end = parse_local_to_utc_iso(iso_end_str, tz_name)
                if parse_utc_iso(candidate_end) > start_dt:
                    end_utc = candidate_end
        if end_utc is None:
            end_utc = format_utc_iso(start_dt + timedelta(hours=1))
        return start_utc, end_utc, False

    # 2. Brazilian date + time (DD/MM/YYYY às HH:MM / HHhMM / HHh)
    for br_match in _BR_DATE_TIME_RE.finditer(combined):
        base_date = _parse_date_token(br_match.group(1))
        start_t = _safe_time(br_match.group(2), br_match.group(3))
        if base_date is None or start_t is None:
            continue
        start_utc = parse_local_to_utc_iso(
            f"{base_date.isoformat()}T{start_t.strftime('%H:%M:%S')}", tz_name
        )
        start_dt = parse_utc_iso(start_utc)

        end_utc = None
        if br_match.group(4) is not None:
            end_t = _safe_time(br_match.group(4), br_match.group(5))
            if end_t is not None:
                candidate_end = parse_local_to_utc_iso(
                    f"{base_date.isoformat()}T{end_t.strftime('%H:%M:%S')}", tz_name
                )
                if parse_utc_iso(candidate_end) > start_dt:
                    end_utc = candidate_end
        if end_utc is None:
            end_utc = format_utc_iso(start_dt + timedelta(hours=1))
        return start_utc, end_utc, False

    # 3. Date present with optional standalone time elsewhere in text
    extracted_date: date | None = None
    for date_match in _ANY_DATE_RE.finditer(combined):
        parsed_d = _parse_date_token(date_match.group(1))
        if parsed_d is not None:
            extracted_date = parsed_d
            break

    if extracted_date is not None:
        time_match = _STANDALONE_TIME_RE.search(combined)
        if time_match is not None:
            start_t = _safe_time(time_match.group(1), time_match.group(2))
            if start_t is not None:
                start_utc = parse_local_to_utc_iso(
                    f"{extracted_date.isoformat()}T{start_t.strftime('%H:%M:%S')}", tz_name
                )
                start_dt = parse_utc_iso(start_utc)
                end_utc = None
                if time_match.group(3) is not None:
                    end_t = _safe_time(time_match.group(3), time_match.group(4))
                    if end_t is not None:
                        candidate_end = parse_local_to_utc_iso(
                            f"{extracted_date.isoformat()}T{end_t.strftime('%H:%M:%S')}", tz_name
                        )
                        if parse_utc_iso(candidate_end) > start_dt:
                            end_utc = candidate_end
                if end_utc is None:
                    end_utc = format_utc_iso(start_dt + timedelta(hours=1))
                return start_utc, end_utc, False

        start_utc = parse_local_to_utc_iso(f"{extracted_date.isoformat()}T09:00:00", tz_name)
        end_utc = parse_local_to_utc_iso(f"{extracted_date.isoformat()}T10:00:00", tz_name)
        return start_utc, end_utc, True

    # 4. Suggested default window: next calendar day 09:00-10:00 in Titular's IANA timezone
    suggested_day = today_in_tz(tz_name) + timedelta(days=1)
    start_utc = parse_local_to_utc_iso(f"{suggested_day.isoformat()}T09:00:00", tz_name)
    end_utc = parse_local_to_utc_iso(f"{suggested_day.isoformat()}T10:00:00", tz_name)
    return start_utc, end_utc, True


def _extract_meeting_location(body: str, links: list[str] | None) -> str:
    for url in links or []:
        if _MEETING_LINK_RE.search(url):
            return url.strip()
    link_match = _MEETING_LINK_RE.search(body or "")
    if link_match is not None:
        return link_match.group(0).strip().rstrip(".,;)")
    loc_match = _LOCATION_LINE_RE.search(body or "")
    if loc_match is not None:
        return loc_match.group(1).strip()[:200]
    return ""


def _extract_email_address(raw: str) -> str:
    _, addr = parseaddr(raw or "")
    return addr.strip().lower()


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _replayed_analysis(
    conn: sqlite3.Connection, *, clean_msg_id: str, ctx: str
) -> tuple[dict[str, Any], list[str]] | None:
    # Idempotency check by external_msg_id (never re-analyzes or duplicates staging drafts)
    existing = conn.execute(
        """
        SELECT id, external_msg_id, sender_domain, category, risk_level,
               evidence_level, reasons_json, analyzed_at
        FROM email_analysis
        WHERE external_msg_id = ?
        """,
        (clean_msg_id,),
    ).fetchone()
    if existing is None:
        return None

    risk_saved = str(existing["risk_level"])
    evidence_saved = str(existing["evidence_level"])
    reasons_raw = json.loads(str(existing["reasons_json"]))
    reasons_list = [str(r) for r in reasons_raw] if isinstance(reasons_raw, list) else []

    draft_rows = conn.execute(
        """
        SELECT id, target_domain, duplicate_warning_id
        FROM staging_drafts
        WHERE context_id = ? AND origin = 'EMAIL' AND (
            (target_domain != 'WEALTH' AND source_ref = ?) OR (
                target_domain = 'WEALTH'
                AND source_ref LIKE 'wealth-import:%'
                AND json_extract(payload_json, '$.payload.email_source_ref') = ?
            )
        )
        ORDER BY created_at ASC, rowid ASC
        """,
        (ctx, clean_msg_id, clean_msg_id),
    ).fetchall()
    draft_row = draft_rows[0] if draft_rows else None

    warnings_saved: list[str] = []
    if evidence_saved == "PARCIAL_SEM_CABECALHOS":
        warnings_saved.append(PARTIAL_EVIDENCE_WARNING)

    if risk_saved == "ALTO_GOLPE":
        staging_draft_id: str | None = None
        duplicate_warning_id: str | None = None
        bridge_status = "HIGH_RISK_BLOCKED"
        bridge_error_code: str | None = "HIGH_RISK_BLOCKED"
    elif draft_row is not None:
        staging_draft_id = str(draft_row["id"])
        duplicate_warning_id = (
            str(draft_row["duplicate_warning_id"])
            if draft_row["duplicate_warning_id"] is not None
            else None
        )
        target_dom = str(draft_row["target_domain"])
        bridge_status = f"STAGED_{target_dom}"
        bridge_error_code = None
    else:
        staging_draft_id = None
        duplicate_warning_id = None
        bridge_status = "NO_BRIDGE_ACTION"
        bridge_error_code = None

    wealth_drafts = (
        {"staging_draft_ids": [str(row["id"]) for row in draft_rows]}
        if bridge_status == "STAGED_WEALTH"
        else {}
    )
    return (
        {
            "analysis_id": str(existing["id"]),
            "external_msg_id": str(existing["external_msg_id"]),
            "sender_domain": str(existing["sender_domain"]),
            "category": str(existing["category"]),
            "risk_level": risk_saved,
            "evidence_level": evidence_saved,
            "reasons": reasons_list,
            "staging_draft_id": staging_draft_id,
            **wealth_drafts,
            "duplicate_warning_id": duplicate_warning_id,
            "bridge_status": bridge_status,
            "bridge_error_code": bridge_error_code,
            "already_analyzed": True,
            "analyzed_at": str(existing["analyzed_at"]),
        },
        warnings_saved,
    )


def analyze_email(
    conn: sqlite3.Connection,
    *,
    external_msg_id: str,
    sender: str,
    subject: str,
    body: str,
    context_id: str = "PF",
    headers: dict[str, str] | None = None,
    links: list[str] | None = None,
    attachment_texts: list[str] | None = None,
    plugins: list[ReputationPlugin] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Analyze, classify, persist verdict, and safely bridge eligible emails to staging_drafts.

    Text attachments must already be extracted locally by the caller. No fetching occurs.
    Idempotent by `external_msg_id`. High-risk (`ALTO_GOLPE`) emails are strictly blocked
    from generating any staging draft or domain write (BR-019, BR-021, BR-026).
    """
    clean_msg_id = external_msg_id.strip() if isinstance(external_msg_id, str) else ""
    if not clean_msg_id:
        raise PfoError("VALIDATION_ERROR", "Campo 'external_msg_id' obrigatório.")
    clean_sender = sender.strip() if isinstance(sender, str) else ""
    if not clean_sender:
        raise PfoError("VALIDATION_ERROR", "Campo 'sender' obrigatório.")
    clean_subject = subject.strip() if isinstance(subject, str) else ""
    clean_body = body if isinstance(body, str) else ""

    ctx = require_active_context(conn, context_id)

    attachments = attachment_texts if attachment_texts is not None else []
    if (
        not isinstance(attachments, list)
        or len(attachments) > _MAX_TEXT_ATTACHMENTS
        or not all(isinstance(item, str) for item in attachments)
        or sum(map(len, attachments)) > MAX_TEXT_CHARS
    ):
        raise PfoError("VALIDATION_ERROR", "Anexos textuais inválidos ou acima do limite.")
    if (existing := _replayed_analysis(conn, clean_msg_id=clean_msg_id, ctx=ctx)) is not None:
        return existing

    blocked_domains = load_blocked_domains(conn)
    verdict = detect_phishing(
        sender=clean_sender,
        subject=clean_subject,
        body="\n".join([clean_body, *attachments]),
        headers=headers,
        links=links,
        blocked_domains=blocked_domains,
        plugins=plugins,
    )
    wealth_rows: list[ImportRow] = []
    wealth_recognized = False
    wealth_warnings: list[str] = []
    if verdict.risk_level != "ALTO_GOLPE":
        try:
            wealth_rows, wealth_recognized = _wealth_rows(
                subject=clean_subject,
                body=clean_body,
                attachments=attachments,
                message_id=clean_msg_id,
                warnings=wealth_warnings,
            )
            if wealth_recognized:
                reject_document_injection(
                    fold_document_text("\n".join([clean_subject, clean_body, *attachments]))
                )
        except PfoError as exc:
            if exc.code != "HIGH_RISK_BLOCKED":
                raise
            verdict = replace(
                verdict,
                risk_level="ALTO_GOLPE",
                prompt_injection_detected=True,
                reasons=[*verdict.reasons, "PROMPT_INJECTION_DETECTED"],
            )
    category = classify_email(
        conn,
        sender=clean_sender,
        subject=clean_subject,
        body=clean_body,
        risk_level=verdict.risk_level,
    )
    # Keep the cached verdict and all drafts atomic; recheck after acquiring the lock
    # because external reputation checks and parsing run before this transaction.
    with transaction(conn, immediate=True):
        if (existing := _replayed_analysis(conn, clean_msg_id=clean_msg_id, ctx=ctx)) is not None:
            return existing
        saved = save_email_analysis(
            conn,
            external_msg_id=clean_msg_id,
            category=category,
            verdict=verdict,
        )

        warnings = [*verdict.warnings, *wealth_warnings]
        wealth_drafts: dict[str, list[str]] = {}
        staging_draft_id = None
        duplicate_warning_id = None
        bridge_status = "NO_BRIDGE_ACTION"
        bridge_error_code = None

        if verdict.risk_level == "ALTO_GOLPE":
            # Mandatory security block (BR-019, BR-021, BR-026): zero staging_drafts / bills / events
            bridge_status = "HIGH_RISK_BLOCKED"
            bridge_error_code = "HIGH_RISK_BLOCKED"
            warnings.append(
                "HIGH_RISK_BLOCKED: e-mail classificado como ALTO_GOLPE; criação de rascunho na ponte bloqueada."
            )
        elif wealth_recognized:
            if wealth_rows:
                staged = stage_rows(
                    conn,
                    context_id=ctx,
                    origin="EMAIL",
                    rows=wealth_rows,
                    warnings=warnings,
                    risk_level=verdict.risk_level,
                )
                if staged["duplicates"]:
                    warn(warnings, "Linhas WEALTH já importadas não foram duplicadas.")
                if staged["draft_ids"]:
                    staging_draft_id = staged["draft_ids"][0]
                    wealth_drafts["staging_draft_ids"] = staged["draft_ids"]
                    bridge_status = "STAGED_WEALTH"
        elif category == "FINANCEIRO_COBRANCA":
            combined_text = f"{clean_subject}\n{clean_body}"
            amount_cents = _extract_brl_amount_cents(combined_text)
            due_date = _extract_due_date(combined_text)
            barcode = _extract_barcode(combined_text)

            description = (
                f"Cobrança e-mail: {clean_subject}"
                if clean_subject
                else f"Cobrança recebida de {verdict.sender_domain or clean_sender}"
            )[:200]

            finance_payload: dict[str, Any] = {
                "entity_type": "bill",
                "direction": "PAYABLE",
                "description": description,
                "raw_description": clean_subject or description,
                "amount_cents": amount_cents,
                "due_date": due_date,
                "category": "COBRANCA_EMAIL",
                "barcode": barcode,
                "sender": clean_sender,
                "sender_domain": verdict.sender_domain,
                "subject": clean_subject,
                "external_msg_id": clean_msg_id,
                "source_ref": clean_msg_id,
            }
            with transaction(conn, immediate=True):
                draft = create_staging_draft(
                    conn,
                    context_id=ctx,
                    origin="EMAIL",
                    target_domain="FINANCE",
                    payload=categorize_payload(conn, context_id=ctx, payload=finance_payload),
                    source_ref=clean_msg_id,
                    risk_level=verdict.risk_level,
                )
                bump_db_revision(conn)
            staging_draft_id = str(draft["id"])
            duplicate_warning_id = (
                str(draft["duplicate_warning_id"])
                if draft["duplicate_warning_id"] is not None
                else None
            )
            bridge_status = "STAGED_FINANCE"
            if duplicate_warning_id is not None:
                warnings.append(
                    f"Possível duplicidade detectada no rascunho {staging_draft_id} "
                    f"(similar a {duplicate_warning_id})."
                )
        elif category == "AGENDA_REUNIAO":
            tz_name = get_timezone(conn)
            start_at_utc, end_at_utc, suggested_window = _extract_agenda_window(
                clean_subject,
                clean_body,
                tz_name=tz_name,
            )
            location = _extract_meeting_location(clean_body, links)
            sender_addr = _extract_email_address(clean_sender)
            attendees = [sender_addr] if _EMAIL_ADDR_RE.match(sender_addr) else []
            title = (clean_subject or f"Reunião com {verdict.sender_domain or clean_sender}")[:200]

            agenda_payload: dict[str, Any] = {
                "entity_type": "calendar_event",
                "title": title,
                "start_at": start_at_utc,
                "end_at": end_at_utc,
                "timezone": tz_name,
                "suggested_window": suggested_window,
                "description": clean_body[:500].strip(),
                "location": location,
                "attendees": attendees,
                "sender": clean_sender,
                "sender_domain": verdict.sender_domain,
                "subject": clean_subject,
                "external_msg_id": clean_msg_id,
                "source_ref": clean_msg_id,
            }
            draft = create_staging_draft(
                conn,
                context_id=ctx,
                origin="EMAIL",
                target_domain="AGENDA",
                payload=agenda_payload,
                source_ref=clean_msg_id,
                risk_level=verdict.risk_level,
            )
            staging_draft_id = str(draft["id"])
            duplicate_warning_id = None
            bridge_status = "STAGED_AGENDA"
            if suggested_window:
                warnings.append(
                    f"Horário exato não identificado no convite; janela sugerida ({tz_name}) no rascunho {staging_draft_id}."
                )

        return (
            {
                "analysis_id": str(saved["id"]),
                "external_msg_id": clean_msg_id,
                "sender_domain": verdict.sender_domain,
                "category": category,
                "risk_level": verdict.risk_level,
                "evidence_level": verdict.evidence_level,
                "reasons": list(verdict.reasons),
                "staging_draft_id": staging_draft_id,
                **wealth_drafts,
                "duplicate_warning_id": duplicate_warning_id,
                "bridge_status": bridge_status,
                "bridge_error_code": bridge_error_code,
                "already_analyzed": False,
                "analyzed_at": str(saved["analyzed_at"]),
            },
            _dedupe_preserve_order(warnings),
        )


def triage_batch(
    conn: sqlite3.Connection,
    *,
    emails: list[dict[str, Any]],
    context_id: str = "PF",
    plugins: list[ReputationPlugin] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Triage a batch of up to 50 emails deterministically (FR-024, NFR-012)."""
    ctx = require_active_context(conn, context_id)
    if not isinstance(emails, list):
        raise PfoError("VALIDATION_ERROR", "Campo 'emails' deve ser uma lista.")
    if len(emails) > MAX_TRIAGE_BATCH_SIZE:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Lote excede o limite máximo de {MAX_TRIAGE_BATCH_SIZE} e-mails (recebido: {len(emails)}).",
            details={"max_batch_size": MAX_TRIAGE_BATCH_SIZE, "received": len(emails)},
        )

    if not emails:
        return (
            {
                "context_id": ctx,
                "count": 0,
                "staged_count": 0,
                "blocked_count": 0,
                "already_analyzed_count": 0,
                "summary_by_category": {},
                "summary_by_risk": {},
                "results": [],
            },
            [],
        )

    results: list[dict[str, Any]] = []
    all_warnings: list[str] = []
    summary_by_category: dict[str, int] = {}
    summary_by_risk: dict[str, int] = {}
    staged_count = 0
    blocked_count = 0
    already_analyzed_count = 0

    for idx, item in enumerate(emails):
        if not isinstance(item, dict):
            raise PfoError(
                "VALIDATION_ERROR",
                f"Item #{idx} do lote de e-mails deve ser um objeto JSON.",
                details={"index": idx},
            )
        ext_id = item.get("external_msg_id")
        sender = item.get("sender")
        if not isinstance(ext_id, str) or not ext_id.strip():
            raise PfoError(
                "VALIDATION_ERROR",
                f"Item #{idx} exige campo 'external_msg_id' string não vazia.",
                details={"index": idx},
            )
        if not isinstance(sender, str) or not sender.strip():
            raise PfoError(
                "VALIDATION_ERROR",
                f"Item #{idx} exige campo 'sender' string não vazia.",
                details={"index": idx},
            )
        subject_val = item.get("subject", "")
        body_val = item.get("body", "")
        headers_val = item.get("headers")
        links_val = item.get("links")
        attachments_val = item.get("attachment_texts")

        if headers_val is not None and not isinstance(headers_val, dict):
            raise PfoError(
                "VALIDATION_ERROR",
                f"Item #{idx}: campo 'headers' deve ser um dicionário.",
                details={"index": idx},
            )
        if links_val is not None and (
            not isinstance(links_val, list) or not all(isinstance(u, str) for u in links_val)
        ):
            raise PfoError(
                "VALIDATION_ERROR",
                f"Item #{idx}: campo 'links' deve ser uma lista de strings.",
                details={"index": idx},
            )

        res, item_warnings = analyze_email(
            conn,
            external_msg_id=ext_id,
            sender=sender,
            subject=str(subject_val) if subject_val is not None else "",
            body=str(body_val) if body_val is not None else "",
            context_id=ctx,
            headers=headers_val,
            links=links_val,
            attachment_texts=attachments_val,
            plugins=plugins,
        )
        results.append(res)
        all_warnings.extend(item_warnings)

        cat = str(res["category"])
        risk = str(res["risk_level"])
        summary_by_category[cat] = summary_by_category.get(cat, 0) + 1
        summary_by_risk[risk] = summary_by_risk.get(risk, 0) + 1

        if res["bridge_status"] == "HIGH_RISK_BLOCKED":
            blocked_count += 1
        if res["staging_draft_id"] is not None:
            staged_count += 1
        if res["already_analyzed"]:
            already_analyzed_count += 1

    return (
        {
            "context_id": ctx,
            "count": len(results),
            "staged_count": staged_count,
            "blocked_count": blocked_count,
            "already_analyzed_count": already_analyzed_count,
            "summary_by_category": summary_by_category,
            "summary_by_risk": summary_by_risk,
            "results": results,
        },
        _dedupe_preserve_order(all_warnings),
    )


def draft_send_preview(
    conn: sqlite3.Connection,
    *,
    to: str,
    subject: str,
    body: str,
    reply_to_msg_id: str | None = None,
) -> dict[str, Any]:
    """Build a final email send preview and persist a single-use confirm_token (FR-027, AC-027).

    Never dispatches any external email automatically; explicit confirmation is mandatory.
    """
    clean_to = to.strip() if isinstance(to, str) else ""
    recipient_addr = _extract_email_address(clean_to)
    if not clean_to or not _EMAIL_ADDR_RE.match(recipient_addr):
        raise PfoError(
            "VALIDATION_ERROR",
            f"Destinatário de e-mail inválido: '{to}'.",
            details={"to": to},
        )
    clean_subject = subject.strip() if isinstance(subject, str) else ""
    if not clean_subject:
        raise PfoError("VALIDATION_ERROR", "Assunto ('subject') do e-mail é obrigatório.")
    clean_body = body.strip() if isinstance(body, str) else ""
    if not clean_body:
        raise PfoError("VALIDATION_ERROR", "Corpo ('body') do e-mail é obrigatório.")

    clean_reply_to: str | None = None
    if reply_to_msg_id is not None:
        stripped_reply = reply_to_msg_id.strip() if isinstance(reply_to_msg_id, str) else ""
        clean_reply_to = stripped_reply or None

    target_id = clean_reply_to or clean_to
    confirm_params: dict[str, Any] = {
        "to": clean_to,
        "recipient_address": recipient_addr,
        "subject": clean_subject,
        "body": clean_body,
        "reply_to_msg_id": clean_reply_to,
    }
    issued = issue_confirmation_token(
        conn,
        operation="mail.send",
        target_id=target_id,
        params=confirm_params,
    )

    with transaction(conn, immediate=True):
        record_audit(
            conn,
            entity_type="mail_send_preview",
            entity_id=str(issued["token"]),
            action="PREVIEW",
            before=None,
            after={
                "operation": "mail.send",
                "target_id": target_id,
                "recipient_address": recipient_addr,
                "subject": clean_subject,
                "reply_to_msg_id": clean_reply_to,
                "expires_at": issued["expires_at"],
                "sent": False,
            },
        )

    return {
        "status": "PREVIEW_READY",
        "sent": False,
        "requires_explicit_confirmation": True,
        "operation": "mail.send",
        "target_id": target_id,
        "confirm_token": str(issued["token"]),
        "expires_at": str(issued["expires_at"]),
        "preview": {
            "to": clean_to,
            "recipient_address": recipient_addr,
            "subject": clean_subject,
            "body": clean_body,
            "reply_to_msg_id": clean_reply_to,
        },
    }


__all__ = [
    "MAX_TRIAGE_BATCH_SIZE",
    "analyze_email",
    "draft_send_preview",
    "triage_batch",
]
