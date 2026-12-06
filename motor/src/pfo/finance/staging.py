"""Mandatory quarantine staging_drafts, duplicate detection, and confirmed promotion (FR-012, BR-006, BR-021, BR-026, TC-016)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso, parse_iso_date
from pfo.core.confirmation import (
    compute_params_hash,
    require_confirmation,
    require_human_approval_proof,
)
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.idempotency import get_idempotent_result, save_idempotent_result
from pfo.core.money import validate_cents
from pfo.finance.bills import create_bill
from pfo.finance.parsers import parse_csv_content, parse_ofx_content, parse_pdf_file, parse_pdf_text
from pfo.finance.rules import categorize_payload
from pfo.storage.db import bump_db_revision, get_db_revision, transaction
from pfo.storage.staging_store import create_staging_draft as create_staging_draft
from pfo.wealth.instruments import resolve_instrument_by_ticker
from pfo.wealth.ledger import record_event
from pfo.wealth.performance import _exact_value, upsert_market_price


def create_categorized_staging_draft(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    origin: str,
    target_domain: str,
    payload: dict[str, Any],
    source_ref: str | None = None,
    risk_level: str = "BAIXO",
) -> dict[str, Any]:
    with transaction(conn, immediate=True):
        if target_domain.strip().upper() == "FINANCE":
            payload = categorize_payload(conn, context_id=context_id, payload=payload)
        draft = create_staging_draft(
            conn,
            context_id=context_id,
            origin=origin,
            target_domain=target_domain,
            payload=payload,
            source_ref=source_ref,
            risk_level=risk_level,
        )
        bump_db_revision(conn)
    return draft


def list_staging_drafts(
    conn: sqlite3.Connection,
    *,
    context_id: str | None = None,
    status: str | None = "PENDENTE_CONFIRMACAO",
    target_domain: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if context_id is not None:
        ctx = require_active_context(conn, context_id)
        clauses.append("context_id = ?")
        params.append(ctx)
    if status is not None:
        normalized = status.strip().upper()
        clauses.append("status = ?")
        params.append(normalized)
        if normalized == "PENDENTE_CONFIRMACAO":
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM import_dedup_ledger i "
                "WHERE i.staging_draft_id = staging_drafts.id AND i.status <> 'ACTIVE')"
            )
    if target_domain is not None:
        clauses.append("target_domain = ?")
        params.append(target_domain.strip().upper())

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT id, context_id, origin, target_domain, source_ref, risk_level,
               payload_json, duplicate_warning_id, status, created_at, updated_at
        FROM staging_drafts
        {where}
        ORDER BY created_at DESC
        """,
        params,
    ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "context_id": str(r["context_id"]),
            "origin": str(r["origin"]),
            "target_domain": str(r["target_domain"]),
            "source_ref": str(r["source_ref"]) if r["source_ref"] else None,
            "risk_level": str(r["risk_level"]),
            "payload": json.loads(str(r["payload_json"])),
            "duplicate_warning_id": str(r["duplicate_warning_id"])
            if r["duplicate_warning_id"]
            else None,
            "status": str(r["status"]),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }
        for r in rows
    ]


def reject_staging_draft(
    conn: sqlite3.Connection,
    *,
    draft_id: str,
    reason: str = "",
) -> dict[str, Any]:
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        row = conn.execute("SELECT * FROM staging_drafts WHERE id = ?", (draft_id,)).fetchone()
        if row is None:
            raise PfoError("NOT_FOUND", f"Rascunho '{draft_id}' não encontrado.")
        require_active_context(conn, str(row["context_id"]))
        if str(row["status"]) != "PENDENTE_CONFIRMACAO":
            raise PfoError(
                "VALIDATION_ERROR",
                f"Rascunho '{draft_id}' já está em estado '{row['status']}'.",
            )
        conn.execute(
            "UPDATE staging_drafts SET status = 'REJEITADO', updated_at = ? WHERE id = ?",
            (now, draft_id),
        )
        before = _draft_audit_snapshot(row)
        record_audit(
            conn,
            entity_type="staging_drafts",
            entity_id=draft_id,
            action="UPDATE",
            before=before,
            after={**before, "status": "REJEITADO", "updated_at": now},
        )
        bump_db_revision(conn)
    return {"draft_id": draft_id, "status": "REJEITADO", "reason": reason}


def _draft_audit_snapshot(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "context_id": row["context_id"],
        "origin": row["origin"],
        "target_domain": row["target_domain"],
        "duplicate_warning_id": row["duplicate_warning_id"],
        "status": row["status"],
        "updated_at": row["updated_at"],
    }


def _require_pending_draft(conn: sqlite3.Connection, draft_id: str) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM staging_drafts WHERE id = ?", (draft_id,)
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", f"Rascunho '{draft_id}' não encontrado.")
    require_active_context(conn, str(row["context_id"]))
    if row["risk_level"] == "ALTO_GOLPE":
        raise PfoError(
            "HIGH_RISK_BLOCKED",
            "Promoção bloqueada: rascunho marcado como ALTO_GOLPE.",
            details={"draft_id": draft_id},
        )
    if row["status"] != "PENDENTE_CONFIRMACAO":
        raise PfoError(
            "VALIDATION_ERROR",
            f"Rascunho '{draft_id}' não está pendente (estado atual: '{row['status']}').",
        )
    _guard_import_promotion(conn, draft_id)
    return row


def _guard_import_promotion(conn: sqlite3.Connection, draft_id: str) -> None:
    superseded = conn.execute(
        """
        SELECT 1 FROM import_dedup_ledger WHERE staging_draft_id = ? AND status <> 'ACTIVE'
        """,
        (draft_id,),
    ).fetchone()
    if superseded is not None:
        raise PfoError(
            "VALIDATION_ERROR", "Rascunho substituído ou excluído pela origem do extrato."
        )
    # Do not cancel or duplicate an already approved obligation on bank instructions alone.
    linked = conn.execute(
        """
        WITH RECURSIVE chain(id, context_id, account_id, predecessor, draft_id) AS (
            SELECT id, context_id, account_id, correct_external_id, staging_draft_id
            FROM import_dedup_ledger
            WHERE staging_draft_id = ? AND source_type = 'OFX' AND correct_action = 'REPLACE'
            UNION
            SELECT p.id, p.context_id, p.account_id, p.correct_external_id, p.staging_draft_id
            FROM import_dedup_ledger p JOIN chain
              ON p.context_id = chain.context_id AND p.account_id IS chain.account_id
             AND p.external_id = chain.predecessor
            WHERE p.source_type = 'OFX' AND p.status <> 'ACTIVE'
        )
        SELECT 1 FROM chain
        JOIN audit_logs a ON a.entity_id = chain.draft_id
              AND a.entity_type = 'staging_drafts' AND a.action = 'UPDATE'
        JOIN bills b ON b.id = json_extract(a.after_json, '$.created_entity_id')
                    AND b.context_id = chain.context_id AND b.deleted_at IS NULL
        WHERE chain.draft_id <> ? LIMIT 1
        """,
        (draft_id, draft_id),
    ).fetchone()
    if linked is not None:
        raise PfoError(
            "VALIDATION_ERROR",
            "A correção tem um título original ativo. Resolva o original antes de promover.",
        )


@contextmanager
def _promotion_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Rollback failed promotions without losing a newly issued agenda challenge."""
    challenge: sqlite3.Row | None = None
    try:
        with transaction(conn, immediate=True):
            try:
                yield conn
            except PfoError as exc:
                if (
                    exc.code in {"CONFIRMATION_REQUIRED", "SCHEDULE_CONFLICT"}
                    and exc.details.get("operation") == "agenda.event.create"
                    and isinstance(token := exc.details.get("confirm_token"), str)
                ):
                    challenge = conn.execute(
                        """
                        SELECT token, operation, target_id, params_hash, expires_at, created_at
                        FROM confirmation_tokens
                        WHERE token = ? AND operation = ? AND used_at IS NULL
                        """,
                        (token, "agenda.event.create"),
                    ).fetchone()
                raise
    except PfoError:
        # The draft, staging token, entity and idempotency key were all rolled back.
        # Persist only the server-issued token so the caller can confirm the agenda action.
        if challenge is not None:
            with transaction(conn, immediate=True):
                conn.execute(
                    """
                    INSERT INTO confirmation_tokens
                        (token, operation, target_id, params_hash, expires_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    tuple(challenge),
                )
        raise


def _require_generic_promotion_domain(domain: str) -> None:
    if domain not in ("FINANCE", "AGENDA", "WEALTH"):
        raise PfoError(
            "VALIDATION_ERROR",
            "Este domínio exige um fluxo específico de aprovação. O rascunho permanece em quarentena.",
        )


_WEALTH_EVENT_FIELDS = frozenset(
    {
        "instrument_id",
        "ticker",
        "custody_id",
        "event_type",
        "trade_date",
        "settle_date",
        "qty_decimal",
        "unit_price_decimal",
        "gross_cents",
        "fees_cents",
        "irrf_cents",
        "cost_status",
        "evidence_ref",
        "payload",
    }
)


def _wealth_event_fields(ctx: str, payload: dict[str, Any]) -> dict[str, Any]:
    fields = {key: value for key, value in payload.items() if key != "context_id"}
    if (
        payload.get("context_id", ctx) != ctx
        or fields.keys() - _WEALTH_EVENT_FIELDS
        or not all(
            isinstance(fields.get(key), str) and fields[key].strip()
            for key in ("event_type", "trade_date")
        )
        or not any(
            isinstance(fields.get(key), str) and fields[key].strip()
            for key in ("instrument_id", "ticker")
        )
    ):
        raise PfoError(
            "VALIDATION_ERROR",
            "O rascunho WEALTH permanece em quarentena. Informe um evento de investimento no mesmo contexto.",
        )
    return fields


def _cotahist_price_fields(
    conn: sqlite3.Connection, payload: dict[str, Any], overrides: dict[str, Any] | None
) -> dict[str, Any]:
    price_date = payload.get("price_date")
    if (
        overrides
        or payload.get("record_kind") != "MARKET_PRICE"
        or payload.get("source") != "COTAHIST_LOCAL"
        or not isinstance(payload.get("ticker"), str)
        or not payload["ticker"].strip()
        or not isinstance(price_date, str)
    ):
        raise PfoError(
            "VALIDATION_ERROR", "Cotação COTAHIST deve ser aprovada sem alterar o original."
        )
    day = parse_iso_date(price_date, field_name="price_date").isoformat()
    instrument = resolve_instrument_by_ticker(conn, payload["ticker"], on_date=day)
    if instrument is None:
        raise PfoError(
            "VALIDATION_ERROR",
            "Cotação permanece em quarentena até haver alias e instrumento cadastrados na data.",
        )
    if instrument["currency"] != "BRL":
        raise PfoError("VALIDATION_ERROR", "Cotação COTAHIST exige instrumento em BRL.")
    return {
        "instrument_id": instrument["id"],
        "price_date": day,
        "close_decimal": _exact_value(payload.get("close_decimal"), "close_decimal"),
        "source": "COTAHIST_LOCAL",
    }


def approve_staging_draft(
    conn: sqlite3.Connection,
    *,
    draft_id: str,
    overrides: dict[str, Any] | None = None,
    confirm_token: str | None = None,
    idempotency_key: str | None = None,
    agenda_confirm_token: str | None = None,
    human_approval_proof: str | None = None,
) -> dict[str, Any]:
    """Promote a quarantined finance, agenda, or wealth draft with human confirmation."""
    if not idempotency_key or not idempotency_key.strip():
        raise PfoError(
            "VALIDATION_ERROR",
            "Aprovação de staging exige --idempotency-key obrigatório.",
        )
    params = {"draft_id": draft_id, "overrides": overrides or {}}
    if not confirm_token:
        row = _require_pending_draft(conn, draft_id)
        domain = str(row["target_domain"])
        _require_generic_promotion_domain(domain)
        preview = {**json.loads(row["payload_json"]), **(overrides or {})}
        if domain == "WEALTH" and row["origin"] == "COTAHIST":
            quote = _cotahist_price_fields(conn, preview, overrides)
            preview["instrument_id"] = quote["instrument_id"]
        elif domain == "WEALTH":
            _wealth_event_fields(str(row["context_id"]), preview)
        mcp = row["origin"] == "MCP"
        revision_bound = mcp or domain == "WEALTH"
        require_confirmation(
            conn,
            token=None,
            operation="staging.approve",
            target_id=draft_id,
            params=params,
            context_id=str(row["context_id"]) if revision_bound else None,
            db_revision=get_db_revision(conn) if revision_bound else None,
            channel="CLI",
            impact={
                "target_domain": str(row["target_domain"]),
                "origin": str(row["origin"]),
                "duplicate_warning_id": row["duplicate_warning_id"],
                "payload_preview": preview,
            },
        )

    with _promotion_transaction(conn):
        scope = conn.execute(
            "SELECT origin, context_id, target_domain FROM staging_drafts WHERE id = ?", (draft_id,)
        ).fetchone()
        if scope is not None:
            _require_generic_promotion_domain(str(scope["target_domain"]))
        mcp = scope is not None and scope["origin"] == "MCP"
        revision_bound = mcp or (scope is not None and scope["target_domain"] == "WEALTH")
        revision = get_db_revision(conn) if revision_bound else None
        if mcp:
            assert scope is not None and revision is not None and confirm_token is not None
            require_human_approval_proof(
                conn,
                proof=human_approval_proof,
                token=confirm_token,
                context_id=str(scope["context_id"]),
                db_revision=revision,
                target_id=draft_id,
                params_hash=compute_params_hash(params),
            )
        cached = get_idempotent_result(conn, key=idempotency_key, command="staging.approve")
        if cached is not None:
            if cached.get("draft_id") != draft_id:
                raise PfoError(
                    "VALIDATION_ERROR", "Chave de idempotência pertence a outro rascunho."
                )
            return cached

        row = _require_pending_draft(conn, draft_id)
        ctx = str(row["context_id"])
        domain = str(row["target_domain"])
        merged_payload: dict[str, Any] = {**json.loads(row["payload_json"]), **(overrides or {})}
        quote_fields = {}
        wealth_fields = {}
        if domain == "WEALTH" and row["origin"] == "COTAHIST":
            quote_fields = _cotahist_price_fields(conn, merged_payload, overrides)
        elif domain == "WEALTH":
            wealth_fields = _wealth_event_fields(ctx, merged_payload)
        require_confirmation(
            conn,
            token=confirm_token,
            operation="staging.approve",
            target_id=draft_id,
            params=params,
            context_id=ctx if revision_bound else None,
            db_revision=revision,
            channel="CLI",
        )

        now = now_utc_iso()
        cur = conn.execute(
            """
            UPDATE staging_drafts SET status = 'APROVADO', updated_at = ?
            WHERE id = ? AND status = 'PENDENTE_CONFIRMACAO'
            """,
            (now, draft_id),
        )
        if cur.rowcount != 1:
            raise PfoError("VALIDATION_ERROR", "Rascunho já processado.")

        if domain == "FINANCE":
            amount_cents = validate_cents(
                merged_payload.get("amount_cents"), field_name="amount_cents", allow_zero=False
            )
            created = create_bill(
                conn,
                context_id=ctx,
                direction=str(merged_payload.get("direction", "PAYABLE")),
                description=str(merged_payload.get("description", "Lançamento aprovado")),
                amount_cents=amount_cents,
                due_date=str(merged_payload["due_date"]),
                category=str(merged_payload.get("category", "OUTROS")),
                barcode=merged_payload.get("barcode"),
                recurrence_rule=merged_payload.get("recurrence_rule"),
                currency=_draft_currency(conn, row),
            )
            created_entity_id = str(created["id"])
            cascade_impact: dict[str, Any] = {
                "domain": "FINANCE",
                "entity_type": "bill",
                "amount_cents": created["amount_cents"],
                "due_date": created["due_date"],
            }
        elif domain == "AGENDA":
            from pfo.agenda.events import create_event

            created = create_event(
                conn,
                context_id=ctx,
                title=str(merged_payload.get("title", "Compromisso de e-mail")),
                start_at=str(merged_payload["start_at"]),
                end_at=str(merged_payload["end_at"]),
                description=str(merged_payload.get("description", "")),
                location=str(merged_payload.get("location", "")),
                attendees=list(merged_payload.get("attendees", [])),
                source_type="EMAIL",
                source_id=str(row["source_ref"] or draft_id),
                confirm_token=agenda_confirm_token,
            )
            created_entity_id = str(created["id"])
            cascade_impact = {
                "domain": "AGENDA",
                "entity_type": "calendar_event",
                "start_at": created["start_at"],
                "end_at": created["end_at"],
            }
        elif domain == "WEALTH" and quote_fields:
            created = upsert_market_price(conn, **quote_fields, replace_existing=False)
            created_entity_id = f"{created['instrument_id']}:{created['price_date']}"
            cascade_impact = {
                "domain": "WEALTH",
                "entity_type": "market_price",
                "instrument_id": created["instrument_id"],
                "price_date": created["price_date"],
            }
        elif domain == "WEALTH":
            created = record_event(conn, context_id=ctx, **wealth_fields)
            created_entity_id = str(created["event_id"])
            cascade_impact = {
                "domain": "WEALTH",
                "entity_type": "investment_event",
                "event_type": created["event_type"],
                "instrument_id": created["instrument_id"],
                "cost_status": created["cost_status"],
            }
        else:
            raise PfoError("VALIDATION_ERROR", "Domínio inválido para aprovação genérica.")

        before = _draft_audit_snapshot(row)
        record_audit(
            conn,
            entity_type="staging_drafts",
            entity_id=draft_id,
            action="UPDATE",
            before=before,
            after={
                **before,
                "status": "APROVADO",
                "created_entity_id": created_entity_id,
                "updated_at": now,
            },
        )

        result: dict[str, Any] = {
            "draft_id": draft_id,
            "status": "APROVADO",
            "created_entity_id": created_entity_id,
            "created_entity": created,
            "cascade_impact": cascade_impact,
        }
        save_idempotent_result(
            conn,
            key=idempotency_key,
            command="staging.approve",
            result=result,
        )
        if mcp and domain != "FINANCE":
            # Finance create_bill already advances the same revision inside this transaction.
            bump_db_revision(conn)
    return result


def import_financial_file(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    file_format: str,
    file_path: Path | None = None,
    raw_content: str | None = None,
    account_id: str | None = None,
    batch_id: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Deduplicate by source identity before quarantining, without posting any cash movement."""
    fmt = file_format.strip().upper()
    if fmt in {"OFX", "CSV"}:
        source = raw_content if raw_content is not None else _read_text_file(file_path)
        parsed = parse_ofx_content(source) if fmt == "OFX" else parse_csv_content(source)
    elif fmt == "PDF":
        if raw_content is not None:
            parsed = parse_pdf_text(raw_content, source_name="inline.pdf")
        elif file_path is not None:
            parsed = parse_pdf_file(file_path)
        else:
            raise PfoError(
                "VALIDATION_ERROR", "Informe 'file_path' ou 'raw_content' para importação PDF."
            )
    else:
        raise PfoError("VALIDATION_ERROR", "Formato inválido: use OFX, CSV ou PDF.")
    if fmt == "PDF" and (account_id is not None or batch_id is not None):
        raise PfoError("VALIDATION_ERROR", "Conta e lote de extrato só se aplicam a OFX ou CSV.")
    if batch_id is not None and (
        not isinstance(batch_id, str) or not batch_id.strip() or len(batch_id) > 200
    ):
        raise PfoError("VALIDATION_ERROR", "Identificador de lote inválido.")
    batch = batch_id or compute_params_hash({"format": fmt, "rows": parsed})
    warnings: list[str] = []
    drafts: list[dict[str, Any]] = []
    counts = {
        "deduplicated": 0,
        "replaced": 0,
        "deleted": 0,
        "correction_conflicts": 0,
        "quarantined_corrections": 0,
    }
    duplicates = injection = 0
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        currency = _import_currency(conn, ctx, account_id)
        for occurrence, item in enumerate(parsed):
            suspect = bool(item.get("prompt_injection_warning"))
            if suspect:
                injection += 1
                warnings.append(
                    "ALERTA DE SEGURANCA (BR-006): padrão de prompt injection detectado no arquivo "
                    "importado; conteúdo isolado em staging_drafts e nenhum comando foi executado."
                )
            action = item.get("correct_action")
            if fmt == "OFX" and suspect and action in {"REPLACE", "DELETE"}:
                # Untrusted correction instructions must not create tombstones, reject an
                # existing draft, or otherwise write to the trusted deduplication ledger.
                drafts.append(
                    create_staging_draft(
                        conn,
                        context_id=ctx,
                        origin=fmt,
                        target_domain="FINANCE",
                        payload={
                            **item,
                            "account_id": account_id,
                            "currency": currency,
                            "batch_id": batch,
                        },
                        source_ref=item.get("source_ref") or None,
                        risk_level="ALTO_GOLPE",
                        quarantine_ofx_correction=True,
                    )
                )
                counts["quarantined_corrections"] += 1
                continue
            fingerprint = str(
                item.get("fingerprint")
                or compute_params_hash(
                    {key: value for key, value in item.items() if key != "prompt_injection_warning"}
                )
            )
            index = int(item.get("occurrence_index", occurrence))
            if fmt in {"OFX", "CSV"} and _is_import_replay(
                conn, ctx, account_id, fmt, batch, item, index, fingerprint
            ):
                counts["deduplicated"] += 1
                continue
            if action is not None:
                outcome = _apply_ofx_correction(conn, ctx, account_id, item, warnings)
                counts[outcome] += 1
                if outcome == "correction_conflicts":
                    continue
            draft = None
            if action != "DELETE":
                payload = (
                    item
                    if fmt == "PDF"
                    else {**item, "account_id": account_id, "currency": currency, "batch_id": batch}
                )
                draft = create_categorized_staging_draft(
                    conn,
                    context_id=ctx,
                    origin=fmt,
                    target_domain="FINANCE",
                    payload=payload,
                    source_ref=item.get("source_ref") or None,
                    risk_level="MEDIO" if suspect else "BAIXO",
                )
                drafts.append(draft)
                if draft["duplicate_warning_id"] is not None:
                    duplicates += 1
                    warnings.append(
                        f"Possível duplicidade detectada no rascunho {draft['id']} "
                        f"(similar a {draft['duplicate_warning_id']})."
                    )
            if fmt in {"OFX", "CSV"}:
                _record_import(conn, ctx, account_id, fmt, batch, item, index, fingerprint, draft)
    if counts["deduplicated"]:
        warnings.append(
            f"{counts['deduplicated']} registro(s) duplicado(s) de importação ignorado(s)."
        )
    return {
        "context_id": ctx,
        "format": fmt,
        "batch_id": batch,
        **counts,
        "drafts_created": len(drafts),
        "duplicates_flagged": duplicates,
        "prompt_injection_warnings": injection,
        "direct_ledger_writes": 0,
        "drafts": drafts,
    }, warnings


def _import_currency(conn: sqlite3.Connection, context_id: str, account_id: str | None) -> str:
    if account_id is None:
        return "BRL"
    row = conn.execute(
        "SELECT currency FROM accounts WHERE id = ? AND context_id = ? AND deleted_at IS NULL",
        (account_id, context_id),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Conta ativa não encontrada neste contexto.")
    return str(row["currency"])


def _draft_currency(conn: sqlite3.Connection, draft: sqlite3.Row) -> str:
    ledger = conn.execute(
        """
        SELECT account_id FROM import_dedup_ledger
        WHERE context_id = ? AND staging_draft_id = ? AND status = 'ACTIVE'
        """,
        (draft["context_id"], draft["id"]),
    ).fetchone()
    return _import_currency(
        conn, str(draft["context_id"]), ledger["account_id"] if ledger else None
    )


def _ledger_external_id(item: dict[str, Any]) -> str | None:
    fitid = item.get("fitid")
    if fitid is None and item.get("correct_action") == "REPLACE":
        fitid = item.get("correct_fitid")
    return str(fitid) if fitid is not None else None


def _is_import_replay(
    conn: sqlite3.Connection,
    ctx: str,
    account: str | None,
    fmt: str,
    batch: str,
    item: dict[str, Any],
    index: int,
    fingerprint: str,
) -> bool:
    if fmt == "CSV" or (not item.get("fitid") and not item.get("correct_action")):
        return (
            conn.execute(
                """
            SELECT 1 FROM import_dedup_ledger
            WHERE context_id = ? AND account_id IS ? AND source_type = ? AND batch_id = ?
                AND occurrence_index = ? AND fingerprint = ?
            """,
                (ctx, account, fmt, batch, index, fingerprint),
            ).fetchone()
            is not None
        )
    if item.get("correct_action"):
        return (
            conn.execute(
                """
            SELECT 1 FROM import_dedup_ledger
            WHERE context_id = ? AND account_id IS ? AND source_type = 'OFX'
                AND external_id IS ? AND correct_external_id = ? AND correct_action = ?
                AND fingerprint = ?
            """,
                (
                    ctx,
                    account,
                    _ledger_external_id(item),
                    item["correct_fitid"],
                    item["correct_action"],
                    fingerprint,
                ),
            ).fetchone()
            is not None
        )
    return (
        conn.execute(
            """
        SELECT 1 FROM import_dedup_ledger
        WHERE context_id = ? AND account_id IS ? AND source_type = 'OFX'
          AND (external_id = ? OR correct_external_id = ?)
        """,
            (ctx, account, item["fitid"], item["fitid"]),
        ).fetchone()
        is not None
    )


def _apply_ofx_correction(
    conn: sqlite3.Connection,
    ctx: str,
    account: str | None,
    item: dict[str, Any],
    warnings: list[str],
) -> str:
    external = item["correct_fitid"]
    replacement_id = _ledger_external_id(item)
    prior = conn.execute(
        """
        SELECT id, status, staging_draft_id FROM import_dedup_ledger
        WHERE context_id = ? AND account_id IS ? AND source_type = 'OFX' AND external_id = ?
        ORDER BY CASE status WHEN 'ACTIVE' THEN 0 ELSE 1 END, created_at DESC, id LIMIT 1
        """,
        (ctx, account, external),
    ).fetchone()
    reused = (
        replacement_id is not None
        and replacement_id != external
        and conn.execute(
            """
        SELECT 1 FROM import_dedup_ledger
        WHERE context_id = ? AND account_id IS ? AND source_type = 'OFX'
            AND (external_id = ? OR correct_external_id = ?)
        """,
            (ctx, account, replacement_id, replacement_id),
        ).fetchone()
        is not None
    )
    prior_correction = (
        prior is None
        and conn.execute(
            """
        SELECT 1 FROM import_dedup_ledger
        WHERE context_id = ? AND account_id IS ? AND source_type = 'OFX' AND correct_external_id = ?
        """,
            (ctx, account, external),
        ).fetchone()
        is not None
    )
    if reused or prior_correction or (prior is not None and prior["status"] != "ACTIVE"):
        warnings.append("Correção OFX conflitante ignorada. Revise a cadeia de correções.")
        return "correction_conflicts"
    deleted = item["correct_action"] == "DELETE"
    if prior is not None:
        status = "DELETED" if deleted else "REPLACED"
        conn.execute(
            "UPDATE import_dedup_ledger SET status = ? WHERE id = ?", (status, prior["id"])
        )
        record_audit(
            conn,
            entity_type="import_dedup_ledger",
            entity_id=prior["id"],
            action=status,
            before={"status": "ACTIVE"},
            after={"status": status},
        )
        draft = conn.execute(
            "SELECT status FROM staging_drafts WHERE id = ?", (prior["staging_draft_id"],)
        ).fetchone()
        if draft is not None and draft["status"] == "PENDENTE_CONFIRMACAO":
            reject_staging_draft(conn, draft_id=prior["staging_draft_id"], reason="Correção OFX")
        elif draft is not None and draft["status"] == "APROVADO":
            warnings.append(
                "Correção OFX aponta para título já aprovado; revise o original manualmente."
            )
    return "deleted" if deleted else "replaced"


def _record_import(
    conn: sqlite3.Connection,
    ctx: str,
    account: str | None,
    fmt: str,
    batch: str,
    item: dict[str, Any],
    index: int,
    fingerprint: str,
    draft: dict[str, Any] | None,
) -> None:
    entity, now = new_id("imp"), now_utc_iso()
    draft_id = draft["id"] if draft is not None else None
    status = "ACTIVE" if draft is not None else "DELETED"
    conn.execute(
        """
        INSERT INTO import_dedup_ledger (id, context_id, account_id, source_type, batch_id,
            external_id, correct_external_id, correct_action, occurrence_index, fingerprint,
            staging_draft_id, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entity,
            ctx,
            account,
            fmt,
            batch,
            _ledger_external_id(item),
            item.get("correct_fitid"),
            item.get("correct_action"),
            index,
            fingerprint,
            draft_id,
            status,
            now,
        ),
    )
    record_audit(
        conn,
        entity_type="import_dedup_ledger",
        entity_id=entity,
        action="IMPORT",
        before=None,
        after={
            "context_id": ctx,
            "source_type": fmt,
            "status": status,
            "staging_draft_id": draft_id,
            "occurrence_index": index,
        },
    )


def _read_text_file(file_path: Path | None) -> str:
    if file_path is None:
        raise PfoError("VALIDATION_ERROR", "Informe 'file_path' ou 'raw_content'.")
    src = file_path.expanduser().resolve()
    if not src.exists() or not src.is_file():
        raise PfoError("NOT_FOUND", f"Arquivo não encontrado: '{src}'.")
    return src.read_text(encoding="utf-8", errors="replace")
