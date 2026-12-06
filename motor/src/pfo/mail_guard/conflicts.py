"""FR-065: preserve source documents and record profile-local, reviewable conflicts."""

from __future__ import annotations

import json
import sqlite3
from typing import Literal, NoReturn, TypedDict

from pfo.core.audit import new_id
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import record_mail_audit
from pfo.mail_guard.cnpj import normalize_cnpj, validate_cnpj
from pfo.storage.db import transaction

ConflictResolution = Literal["RESOLVED_KEEP_EXISTING", "RESOLVED_KEEP_INCOMING", "DISMISSED"]
ConflictStatus = Literal["OPEN", "RESOLVED_KEEP_EXISTING", "RESOLVED_KEEP_INCOMING", "DISMISSED"]
_Semantic = str | int | None
_RESOLUTIONS = ("RESOLVED_KEEP_EXISTING", "RESOLVED_KEEP_INCOMING", "DISMISSED")
_FIELDS = ("doc_type", "amount_cents", "due_date", "beneficiary_cnpj", "issuer_cnpj")


class ConflictDifference(TypedDict):
    existing: _Semantic
    incoming: _Semantic


class DocConflict(TypedDict):
    conflict_id: str
    profile_id: str
    business_key: str
    existing_doc_id: str
    incoming_doc_id: str
    diff_summary: dict[str, ConflictDifference]
    status: ConflictStatus
    resolved_by: str | None
    created_at: str
    resolved_at: str | None


def _profile(conn: sqlite3.Connection, profile_id: str) -> None:
    if profile_id not in ("PF", "PJ"):
        raise PfoError("VALIDATION_ERROR", "profile_id deve ser PF ou PJ.")
    require_active_context(conn, profile_id)


def _label(value: object, field: str, *, max_chars: int = 200) -> str:
    if (
        isinstance(value, str)
        and 1 <= len(value) <= max_chars
        and value.strip()
        and value.isprintable()
    ):
        return value
    raise PfoError("VALIDATION_ERROR", "Identificador inválido.", details={"field": field})


def _number_not_allowed(_: str) -> NoReturn:
    raise ValueError


def _json(raw: str) -> dict[str, object]:
    try:
        decoded = json.loads(
            raw, parse_float=_number_not_allowed, parse_constant=_number_not_allowed
        )
        if isinstance(decoded, dict):
            return decoded
    except (ValueError, TypeError, RecursionError):
        pass
    raise PfoError("INTEGRITY_ERROR", "Dados estruturados do documento inválidos.")


def _semantic(value: object) -> _Semantic:
    if value is None or type(value) is int:
        return value
    if isinstance(value, str) and 1 <= len(value) <= 512 and value.isprintable():
        return value
    raise PfoError("INTEGRITY_ERROR", "Campo de comparação do documento inválido.")


def _fields(row: sqlite3.Row) -> dict[str, _Semantic]:
    fields = {name: _semantic(row[name]) for name in _FIELDS}
    if fields["amount_cents"] is not None and type(fields["amount_cents"]) is not int:
        raise PfoError("INTEGRITY_ERROR", "Valor em centavos do documento inválido.")
    for name in ("beneficiary_cnpj", "issuer_cnpj"):
        value = fields[name]
        if isinstance(value, str) and validate_cnpj(value):
            fields[name] = normalize_cnpj(value)
    payload = _json(row["payload_json"])
    for name in ("pix_key", "barcode_44", "recipient_cpf"):
        payload_value = payload.get(name)
        if payload_value is not None and not isinstance(payload_value, str):
            raise PfoError("INTEGRITY_ERROR", "Campo de pagamento estruturado inválido.")
        fields[f"payload.{name}"] = _semantic(payload_value)
    return fields


def detect_and_record_conflicts(
    conn: sqlite3.Connection, *, profile_id: str, incoming_doc_id: str
) -> tuple[str, ...]:
    """Open one conflict per divergent older pair, including when replayed concurrently."""
    incoming_id = _label(incoming_doc_id, "incoming_doc_id")
    opened: list[str] = []
    with transaction(conn, immediate=True):
        _profile(conn, profile_id)
        incoming = conn.execute(
            """SELECT rowid AS position, business_key, doc_type, amount_cents, due_date,
                beneficiary_cnpj, issuer_cnpj, payload_json
            FROM mail_extracted_docs WHERE profile_id=? AND doc_id=?""",
            (profile_id, incoming_id),
        ).fetchone()
        if incoming is None:
            raise PfoError(
                "SECURITY_ERROR",
                "Documento indisponível no perfil autorizado.",
                details={"code": "DLP_PROFILE_BOUNDARY"},
            )
        key = incoming["business_key"]
        if key is None or not key.strip():
            return ()
        already_compared = {
            row[0]
            for row in conn.execute(
                """SELECT existing_doc_id FROM mail_doc_conflicts
                WHERE profile_id=? AND incoming_doc_id=?""",
                (profile_id, incoming_id),
            )
        }
        new_fields = _fields(incoming)
        previous = conn.execute(
            """SELECT doc_id, doc_type, amount_cents, due_date, beneficiary_cnpj, issuer_cnpj,
                payload_json FROM mail_extracted_docs
            WHERE profile_id=? AND business_key=? AND rowid<? ORDER BY rowid""",
            (profile_id, key, incoming["position"]),
        )
        for row in previous:
            older_id = str(row["doc_id"])
            if older_id in already_compared:
                continue
            original = _fields(row)
            diff: dict[str, ConflictDifference] = {
                name: {"existing": original[name], "incoming": value}
                for name, value in new_fields.items()
                if original[name] != value
            }
            if not diff:
                continue
            conflict_id = new_id("mconf")
            conn.execute(
                """INSERT INTO mail_doc_conflicts(
                    conflict_id, profile_id, business_key, existing_doc_id, incoming_doc_id,
                    diff_summary_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?)""",
                (
                    conflict_id,
                    profile_id,
                    key,
                    older_id,
                    incoming_id,
                    json.dumps(diff),
                    now_utc_iso(),
                ),
            )
            record_mail_audit(
                conn,
                profile_id=profile_id,
                entity_type="mail_doc_conflict",
                entity_id=conflict_id,
                action="DOC_CONFLICT_OPENED",
                actor="system",
                details={
                    "existing_doc_id": older_id,
                    "incoming_doc_id": incoming_id,
                    "changed_fields": sorted(diff),
                },
            )
            opened.append(conflict_id)
    return tuple(opened)


def _view(row: sqlite3.Row) -> DocConflict:
    diff: dict[str, ConflictDifference] = {}
    for field, comparison in _json(row["diff_summary_json"]).items():
        if not isinstance(comparison, dict) or set(comparison) != {"existing", "incoming"}:
            raise PfoError("INTEGRITY_ERROR", "Resumo estruturado do conflito inválido.")
        diff[field] = {
            "existing": _semantic(comparison["existing"]),
            "incoming": _semantic(comparison["incoming"]),
        }
    return {
        "conflict_id": row["conflict_id"],
        "profile_id": row["profile_id"],
        "business_key": row["business_key"],
        "existing_doc_id": row["existing_doc_id"],
        "incoming_doc_id": row["incoming_doc_id"],
        "diff_summary": diff,
        "status": row["status"],
        "resolved_by": row["resolved_by"],
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"],
    }


def list_doc_conflicts(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    status: ConflictStatus | None = None,
    business_key: str | None = None,
    message_pk: str | None = None,
) -> list[DocConflict]:
    """List conflict evidence only for the active profile, with either message as a filter."""
    _profile(conn, profile_id)
    if status is not None and status not in ("OPEN", *_RESOLUTIONS):
        raise PfoError("VALIDATION_ERROR", "Status do conflito inválido.")
    if business_key is not None:
        _label(business_key, "business_key", max_chars=512)
    if message_pk is not None:
        _label(message_pk, "message_pk")
    return [
        _view(row)
        for row in conn.execute(
            """SELECT c.* FROM mail_doc_conflicts c
            JOIN mail_extracted_docs e ON e.doc_id=c.existing_doc_id AND e.profile_id=c.profile_id
            JOIN mail_extracted_docs i ON i.doc_id=c.incoming_doc_id AND i.profile_id=c.profile_id
            WHERE c.profile_id=? AND (? IS NULL OR c.status=?)
                AND (? IS NULL OR c.business_key=?)
                AND (? IS NULL OR ? IN (e.message_pk, i.message_pk))
            ORDER BY c.rowid""",
            (profile_id, status, status, business_key, business_key, message_pk, message_pk),
        )
    ]


def resolve_doc_conflict(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    conflict_id: str,
    resolution: ConflictResolution,
    actor: str = "human",
    resolved_by: str = "owner",
) -> DocConflict:
    """Record the human decision; never modify or erase either source document."""
    _profile(conn, profile_id)
    if actor != "human":
        code = "DOC_CONFLICT_RESOLUTION_BLOCKED"
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_doc_conflict",
            entity_id="resolution",
            action=code,
            actor=actor if actor in ("agent", "system") else "system",
            details={"code": code},
        )
        raise PfoError(
            "SECURITY_ERROR", "Só o titular pode resolver conflitos.", details={"code": code}
        )
    conflict_id = _label(conflict_id, "conflict_id")
    resolved_by = _label(resolved_by, "resolved_by")
    if resolution not in _RESOLUTIONS:
        raise PfoError("VALIDATION_ERROR", "Resolução do conflito inválida.")
    with transaction(conn, immediate=True):
        _profile(conn, profile_id)
        row: sqlite3.Row | None = conn.execute(
            "SELECT * FROM mail_doc_conflicts WHERE conflict_id=? AND profile_id=?",
            (conflict_id, profile_id),
        ).fetchone()
        if row is None:
            raise PfoError(
                "SECURITY_ERROR",
                "Conflito indisponível no perfil autorizado.",
                details={"code": "DLP_PROFILE_BOUNDARY"},
            )
        updated = conn.execute(
            """UPDATE mail_doc_conflicts SET status=?, resolved_by=?, resolved_at=?
            WHERE profile_id=? AND conflict_id=? AND status='OPEN'""",
            (resolution, resolved_by, (resolved_at := now_utc_iso()), profile_id, conflict_id),
        )
        if updated.rowcount != 1:
            raise PfoError("VALIDATION_ERROR", "Somente conflitos abertos podem ser resolvidos.")
        record_mail_audit(
            conn,
            profile_id=profile_id,
            entity_type="mail_doc_conflict",
            entity_id=conflict_id,
            action="DOC_CONFLICT_RESOLVED",
            actor="human",
            details={"resolution": resolution},
        )
        result = _view(row)
        result["status"] = resolution
        result["resolved_by"] = resolved_by
        result["resolved_at"] = resolved_at
        return result
