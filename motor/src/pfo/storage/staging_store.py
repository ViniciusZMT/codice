"""Quarantine persistence and duplicate detection (FR-012, BR-006, BR-021, BR-026)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.storage.db import transaction

VALID_ORIGINS: frozenset[str] = frozenset(
    {"AUDIO", "FOTO", "OFX", "CSV", "PDF", "EMAIL", "B3_XLSX", "B3_CSV", "SINACOR_PDF", "COTAHIST"}
)
VALID_DOMAINS: frozenset[str] = frozenset({"FINANCE", "AGENDA", "WEALTH"})


def _find_finance_duplicate(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    payload: dict[str, Any],
) -> str | None:
    """Detect probable duplicates in existing bills or pending staging drafts."""
    barcode = payload.get("barcode")
    if isinstance(barcode, str) and barcode.strip():
        row = conn.execute(
            "SELECT id FROM bills WHERE context_id = ? AND barcode = ? AND deleted_at IS NULL LIMIT 1",
            (context_id, barcode.strip()),
        ).fetchone()
        if row is not None:
            return str(row["id"])

    amount = payload.get("amount_cents")
    due_date = payload.get("due_date")
    if isinstance(amount, int) and isinstance(due_date, str):
        row = conn.execute(
            """
            SELECT id FROM bills
            WHERE context_id = ? AND amount_cents = ? AND due_date = ? AND deleted_at IS NULL
            LIMIT 1
            """,
            (context_id, amount, due_date),
        ).fetchone()
        if row is not None:
            return str(row["id"])

    # Also check pending staging drafts with same source_ref or same amount+due_date
    source_ref = payload.get("source_ref")
    if isinstance(source_ref, str) and source_ref.strip():
        srow = conn.execute(
            """
            SELECT id FROM staging_drafts
            WHERE context_id = ? AND source_ref = ? AND status = 'PENDENTE_CONFIRMACAO'
            LIMIT 1
            """,
            (context_id, source_ref.strip()),
        ).fetchone()
        if srow is not None:
            return str(srow["id"])

    if isinstance(amount, int) and isinstance(due_date, str):
        srows = conn.execute(
            """
            SELECT id, payload_json FROM staging_drafts
            WHERE context_id = ? AND target_domain = 'FINANCE' AND status = 'PENDENTE_CONFIRMACAO'
            """,
            (context_id,),
        ).fetchall()
        for sr in srows:
            p = json.loads(str(sr["payload_json"]))
            if p.get("amount_cents") == amount and p.get("due_date") == due_date:
                return str(sr["id"])
    return None


def create_staging_draft(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    origin: str,
    target_domain: str,
    payload: dict[str, Any],
    source_ref: str | None = None,
    risk_level: str = "BAIXO",
    allow_mcp_origin: bool = False,
    quarantine_ofx_correction: bool = False,
) -> dict[str, Any]:
    """Create a quarantined PENDENTE_CONFIRMACAO draft (never writes to final domain tables)."""
    ctx = require_active_context(conn, context_id)
    orig = origin.strip().upper()
    if orig not in VALID_ORIGINS and not (orig == "MCP" and allow_mcp_origin is True):
        raise PfoError("VALIDATION_ERROR", f"Origem inválida para staging: '{origin}'.")
    dom = target_domain.strip().upper()
    if dom not in VALID_DOMAINS:
        raise PfoError("VALIDATION_ERROR", f"Domínio destino inválido: '{target_domain}'.")
    risk = risk_level.strip().upper()
    quarantined = (
        quarantine_ofx_correction is True
        and orig == "OFX"
        and dom == "FINANCE"
        and risk == "ALTO_GOLPE"
        and payload.get("correct_action") in ("REPLACE", "DELETE")
        and isinstance(payload.get("correct_fitid"), str)
        and bool(payload["correct_fitid"])
    )
    if risk == "ALTO_GOLPE" and not quarantined:
        raise PfoError(
            "HIGH_RISK_BLOCKED",
            "Rascunho bloqueado pela política anti-golpe (risk_level=ALTO_GOLPE) (BR-021/BR-026).",
            details={"origin": orig, "target_domain": dom, "source_ref": source_ref},
        )
    if risk not in ("BAIXO", "MEDIO") and not quarantined:
        raise PfoError("VALIDATION_ERROR", f"risk_level inválido: '{risk_level}'.")

    draft_id = new_id("drf")
    now = now_utc_iso()
    eff_source_ref = source_ref or (
        str(payload["source_ref"]) if isinstance(payload.get("source_ref"), str) else None
    )

    with transaction(conn, immediate=True):
        dup_id = (
            _find_finance_duplicate(conn, context_id=ctx, payload=payload)
            if dom == "FINANCE" and not quarantined
            else None
        )
        conn.execute(
            """
            INSERT INTO staging_drafts
                (id, context_id, origin, target_domain, source_ref, risk_level,
                 payload_json, duplicate_warning_id, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDENTE_CONFIRMACAO', ?, ?)
            """,
            (
                draft_id,
                ctx,
                orig,
                dom,
                eff_source_ref,
                risk,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                dup_id,
                now,
                now,
            ),
        )
        record_audit(
            conn,
            entity_type="staging_drafts",
            entity_id=draft_id,
            action="CREATE",
            before=None,
            after={
                "id": draft_id,
                "context_id": ctx,
                "origin": orig,
                "target_domain": dom,
                "duplicate_warning_id": dup_id,
                "status": "PENDENTE_CONFIRMACAO",
            },
        )

    return {
        "id": draft_id,
        "context_id": ctx,
        "origin": orig,
        "target_domain": dom,
        "source_ref": eff_source_ref,
        "risk_level": risk,
        "payload": payload,
        "duplicate_warning_id": dup_id,
        "status": "PENDENTE_CONFIRMACAO",
        "created_at": now,
    }
