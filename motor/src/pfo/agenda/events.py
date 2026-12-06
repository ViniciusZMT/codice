"""Agenda Core: Calendar events CRUD, IANA timezone precision, and conflict/attendee locks (FR-028, FR-030, BR-023, BR-024, NFR-014, NFR-015)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import (
    format_utc_iso,
    now_utc_iso,
    parse_local_to_utc_iso,
    parse_utc_iso,
    utc_iso_to_local_iso,
    validate_iana_timezone,
)
from pfo.core.confirmation import issue_confirmation_token, require_confirmation
from pfo.core.contexts import get_active_contexts, get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.storage.db import transaction

VALID_SYNC_STATUSES: frozenset[str] = frozenset({"PENDENTE_SYNC", "SINCRONIZADO", "ERRO_SYNC"})
VALID_SOURCE_TYPES: frozenset[str] = frozenset({"BILL", "INVOICE", "LOAN", "DEFICIT", "EMAIL"})

_EVENT_COLUMNS = """
    id, context_id, title, description, start_at, end_at, timezone,
    recurrence_rule, attendees_json, location, alert_minutes_before,
    external_calendar_id, external_event_id, sync_hash, sync_status,
    last_synced_at, source_type, source_id, deleted_at, created_at, updated_at
"""


def _normalize_attendees(attendees: list[str] | None) -> list[str]:
    """Validate and deterministically normalize attendee list."""
    if attendees is None:
        return []
    if not isinstance(attendees, list):
        raise PfoError(
            "VALIDATION_ERROR",
            "Campo 'attendees' deve ser uma lista de strings.",
            details={"attendees": attendees},
        )
    cleaned: set[str] = set()
    for item in attendees:
        if not isinstance(item, str) or not item.strip():
            raise PfoError(
                "VALIDATION_ERROR",
                "Cada participante em 'attendees' deve ser uma string não vazia.",
                details={"attendee": item},
            )
        cleaned.add(item.strip())
    return sorted(cleaned)


def _validate_alert_minutes(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PfoError(
            "VALIDATION_ERROR",
            "Campo 'alert_minutes_before' deve ser um inteiro >= 0.",
            details={"alert_minutes_before": value},
        )
    return value


def _validate_source_type(source_type: str | None) -> str | None:
    if source_type is None:
        return None
    normalized = source_type.strip().upper()
    if normalized not in VALID_SOURCE_TYPES:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Campo 'source_type' inválido: '{source_type}'.",
            details={"source_type": source_type, "allowed": sorted(VALID_SOURCE_TYPES)},
        )
    return normalized


def _normalize_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def compute_sync_hash(
    title: str,
    start_at: str,
    end_at: str,
    timezone: str,
    location: str = "",
    description: str = "",
    attendees: list[str] | None = None,
) -> str:
    """Compute deterministic SHA-256 sync hash for a calendar event (BR-022)."""
    normalized_attendees = sorted(
        {a.strip() for a in (attendees or []) if isinstance(a, str) and a.strip()}
    )
    payload = {
        "title": title.strip(),
        "start_at": start_at.strip(),
        "end_at": end_at.strip(),
        "timezone": timezone.strip(),
        "location": location.strip(),
        "description": description.strip(),
        "attendees": normalized_attendees,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    """Serialize a calendar_events row with local IANA timestamps (0-min drift, NFR-014)."""
    tz_name = str(row["timezone"])
    start_utc = str(row["start_at"])
    end_utc = str(row["end_at"])
    attendees_raw = json.loads(str(row["attendees_json"]))
    attendees = [str(a) for a in attendees_raw] if isinstance(attendees_raw, list) else []
    return {
        "id": str(row["id"]),
        "context_id": str(row["context_id"]),
        "title": str(row["title"]),
        "description": str(row["description"]),
        "start_at": start_utc,
        "end_at": end_utc,
        "start_at_local": utc_iso_to_local_iso(start_utc, tz_name),
        "end_at_local": utc_iso_to_local_iso(end_utc, tz_name),
        "timezone": tz_name,
        "recurrence_rule": str(row["recurrence_rule"])
        if row["recurrence_rule"] is not None
        else None,
        "attendees": attendees,
        "has_external_attendees": len(attendees) > 0,
        "location": str(row["location"]),
        "alert_minutes_before": int(row["alert_minutes_before"]),
        "external_calendar_id": (
            str(row["external_calendar_id"]) if row["external_calendar_id"] is not None else None
        ),
        "external_event_id": (
            str(row["external_event_id"]) if row["external_event_id"] is not None else None
        ),
        "sync_hash": str(row["sync_hash"]),
        "sync_status": str(row["sync_status"]),
        "last_synced_at": str(row["last_synced_at"]) if row["last_synced_at"] is not None else None,
        "source_type": str(row["source_type"]) if row["source_type"] is not None else None,
        "source_id": str(row["source_id"]) if row["source_id"] is not None else None,
        "deleted_at": str(row["deleted_at"]) if row["deleted_at"] is not None else None,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _row_to_audit_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def detect_conflicts(
    conn: sqlite3.Connection,
    *,
    start_at_utc: str,
    end_at_utc: str,
    exclude_event_id: str | None = None,
    include_reminders: bool = False,
) -> list[dict[str, Any]]:
    """Find active events overlapping [start_at_utc, end_at_utc) (FR-030, BR-024)."""
    start_dt = parse_utc_iso(start_at_utc)
    end_dt = parse_utc_iso(end_at_utc)
    if end_dt <= start_dt:
        raise PfoError(
            "VALIDATION_ERROR",
            "Horário de término deve ser estritamente posterior ao horário de início.",
            details={"start_at": start_at_utc, "end_at": end_at_utc},
        )
    norm_start = format_utc_iso(start_dt)
    norm_end = format_utc_iso(end_dt)

    clauses = [
        "ce.deleted_at IS NULL",
        "c.is_active = 1",
        "ce.start_at < ?",
        "ce.end_at > ?",
    ]
    params: list[Any] = [norm_end, norm_start]

    if not include_reminders:
        clauses.append("(ce.source_type IS NULL OR ce.source_type = 'EMAIL')")
    if exclude_event_id is not None:
        clauses.append("ce.id != ?")
        params.append(exclude_event_id)

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT ce.id, ce.context_id, ce.title, ce.description, ce.start_at, ce.end_at, ce.timezone,
               ce.recurrence_rule, ce.attendees_json, ce.location, ce.alert_minutes_before,
               ce.external_calendar_id, ce.external_event_id, ce.sync_hash, ce.sync_status,
               ce.last_synced_at, ce.source_type, ce.source_id, ce.deleted_at, ce.created_at, ce.updated_at
        FROM calendar_events AS ce
        INNER JOIN contexts AS c ON c.id = ce.context_id
        WHERE {where_sql}
        ORDER BY ce.start_at ASC, ce.id ASC
        """,
        params,
    ).fetchall()
    return [row_to_event(r) for r in rows]


def _enforce_conflict_and_attendee_locks(
    conn: sqlite3.Connection,
    *,
    operation: str,
    target_id: str,
    confirm_params: dict[str, Any],
    conflicts: list[dict[str, Any]],
    external_attendees: list[str],
    confirm_token: str | None,
) -> None:
    """Enforce BR-024: require persisted confirm_token on schedule conflicts or external attendees."""
    has_conflicts = len(conflicts) > 0
    has_attendees = len(external_attendees) > 0
    if not has_conflicts and not has_attendees:
        return

    impact: dict[str, Any] = {}
    if has_conflicts:
        impact["conflicts_count"] = len(conflicts)
        impact["conflict_ids"] = [str(c["id"]) for c in conflicts]
    if has_attendees:
        impact["external_attendees"] = external_attendees
        impact["attendees_count"] = len(external_attendees)

    if has_conflicts and not confirm_token:
        issued = issue_confirmation_token(
            conn,
            operation=operation,
            target_id=target_id,
            params=confirm_params,
        )
        raise PfoError(
            "SCHEDULE_CONFLICT",
            f"Conflito de horário detectado com {len(conflicts)} evento(s). Confirme explicitamente via --confirm-token.",
            details={
                "confirm_token": issued["token"],
                "expires_at": issued["expires_at"],
                "operation": operation,
                "target_id": target_id,
                "conflicts": conflicts,
                "external_attendees": external_attendees,
                "impact": impact,
            },
        )

    require_confirmation(
        conn,
        token=confirm_token,
        operation=operation,
        target_id=target_id,
        params=confirm_params,
        impact=impact,
    )


def create_event(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    title: str,
    start_at: str,
    end_at: str,
    timezone: str | None = None,
    description: str = "",
    location: str = "",
    attendees: list[str] | None = None,
    recurrence_rule: str | None = None,
    alert_minutes_before: int = 30,
    external_calendar_id: str | None = None,
    external_event_id: str | None = None,
    source_type: str | None = None,
    source_id: str | None = None,
    confirm_token: str | None = None,
    connector_available: bool = True,
) -> dict[str, Any]:
    """Create a calendar event with explicit IANA timezone, conflict check, and attendee lock."""
    ctx = require_active_context(conn, context_id)
    clean_title = title.strip() if isinstance(title, str) else ""
    if not clean_title:
        raise PfoError("VALIDATION_ERROR", "Título do evento é obrigatório.")

    tz_name = timezone.strip() if timezone is not None else get_timezone(conn)
    validate_iana_timezone(tz_name)

    start_utc = parse_local_to_utc_iso(start_at, tz_name)
    end_utc = parse_local_to_utc_iso(end_at, tz_name)
    if parse_utc_iso(end_utc) <= parse_utc_iso(start_utc):
        raise PfoError(
            "VALIDATION_ERROR",
            "Data/hora de término deve ser posterior à data/hora de início.",
            details={"start_at": start_at, "end_at": end_at, "timezone": tz_name},
        )

    clean_description = description.strip() if isinstance(description, str) else ""
    clean_location = location.strip() if isinstance(location, str) else ""
    normalized_attendees = _normalize_attendees(attendees)
    alert_mins = _validate_alert_minutes(alert_minutes_before)
    norm_source_type = _validate_source_type(source_type)
    norm_source_id = _normalize_optional_str(source_id)
    norm_recurrence = _normalize_optional_str(recurrence_rule)
    norm_ext_cal = _normalize_optional_str(external_calendar_id)
    norm_ext_evt = _normalize_optional_str(external_event_id)

    is_financial_reminder = norm_source_type in {"BILL", "INVOICE", "LOAN", "DEFICIT"}
    conflicts = (
        []
        if is_financial_reminder
        else detect_conflicts(conn, start_at_utc=start_utc, end_at_utc=end_utc)
    )

    confirm_target = f"{ctx}:{start_utc}:{end_utc}"
    confirm_params: dict[str, Any] = {
        "context_id": ctx,
        "title": clean_title,
        "start_at": start_utc,
        "end_at": end_utc,
        "timezone": tz_name,
        "attendees": normalized_attendees,
    }
    _enforce_conflict_and_attendee_locks(
        conn,
        operation="agenda.event.create",
        target_id=confirm_target,
        confirm_params=confirm_params,
        conflicts=conflicts,
        external_attendees=normalized_attendees,
        confirm_token=confirm_token,
    )

    sync_hash = compute_sync_hash(
        title=clean_title,
        start_at=start_utc,
        end_at=end_utc,
        timezone=tz_name,
        location=clean_location,
        description=clean_description,
        attendees=normalized_attendees,
    )
    now = now_utc_iso()
    if connector_available and norm_ext_cal is not None and norm_ext_evt is not None:
        sync_status = "SINCRONIZADO"
        last_synced_at: str | None = now
    else:
        sync_status = "PENDENTE_SYNC"
        last_synced_at = None

    event_id = new_id("evt")
    attendees_json = json.dumps(normalized_attendees, ensure_ascii=False)

    try:
        with transaction(conn, immediate=True):
            conn.execute(
                """
                INSERT INTO calendar_events (
                    id, context_id, title, description, start_at, end_at, timezone,
                    recurrence_rule, attendees_json, location, alert_minutes_before,
                    external_calendar_id, external_event_id, sync_hash, sync_status,
                    last_synced_at, source_type, source_id, deleted_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    event_id,
                    ctx,
                    clean_title,
                    clean_description,
                    start_utc,
                    end_utc,
                    tz_name,
                    norm_recurrence,
                    attendees_json,
                    clean_location,
                    alert_mins,
                    norm_ext_cal,
                    norm_ext_evt,
                    sync_hash,
                    sync_status,
                    last_synced_at,
                    norm_source_type,
                    norm_source_id,
                    now,
                    now,
                ),
            )
            record_audit(
                conn,
                entity_type="calendar_events",
                entity_id=event_id,
                action="CREATE",
                before=None,
                after={
                    "id": event_id,
                    "context_id": ctx,
                    "title": clean_title,
                    "start_at": start_utc,
                    "end_at": end_utc,
                    "timezone": tz_name,
                    "attendees": normalized_attendees,
                    "external_calendar_id": norm_ext_cal,
                    "external_event_id": norm_ext_evt,
                    "sync_hash": sync_hash,
                    "sync_status": sync_status,
                    "source_type": norm_source_type,
                    "source_id": norm_source_id,
                },
            )
    except sqlite3.IntegrityError as exc:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Violação de unicidade ao criar evento (verifique vínculo externo): {exc}",
            details={
                "external_calendar_id": norm_ext_cal,
                "external_event_id": norm_ext_evt,
            },
        ) from exc

    return get_event(conn, event_id)


def get_event(
    conn: sqlite3.Connection,
    event_id: str,
    *,
    include_deleted: bool = False,
) -> dict[str, Any]:
    """Fetch a single calendar event by ID respecting context activation and soft delete."""
    where_deleted = "" if include_deleted else "AND deleted_at IS NULL"
    row = conn.execute(
        f"""
        SELECT {_EVENT_COLUMNS}
        FROM calendar_events
        WHERE id = ? {where_deleted}
        """,
        (event_id,),
    ).fetchone()
    if row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Evento '{event_id}' não encontrado.",
            details={"event_id": event_id},
        )
    require_active_context(conn, str(row["context_id"]))
    return row_to_event(row)


def _parse_bound_to_utc(value: str, tz_name: str, *, end_of_day: bool) -> str:
    stripped = value.strip()
    if len(stripped) == 10 and stripped[4] == "-" and stripped[7] == "-":
        suffix = "T23:59:59" if end_of_day else "T00:00:00"
        return parse_local_to_utc_iso(f"{stripped}{suffix}", tz_name)
    return parse_local_to_utc_iso(stripped, tz_name)


def list_events(
    conn: sqlite3.Connection,
    *,
    context_id: str | None = None,
    start_from: str | None = None,
    end_until: str | None = None,
    sync_status: str | None = None,
    include_deleted: bool = False,
) -> dict[str, Any]:
    """List calendar events filtered by active context, time range, and sync status."""
    tz_name = get_timezone(conn)
    clauses: list[str] = []
    params: list[Any] = []

    if context_id is not None and context_id.strip().upper() != "ALL":
        effective_ctx = require_active_context(conn, context_id)
        clauses.append("context_id = ?")
        params.append(effective_ctx)
    else:
        effective_ctx = "ALL"
        active_ctxs = get_active_contexts(conn)
        if not active_ctxs:
            return {
                "context_id": effective_ctx,
                "timezone": tz_name,
                "count": 0,
                "events": [],
            }
        placeholders = ",".join("?" for _ in active_ctxs)
        clauses.append(f"context_id IN ({placeholders})")
        params.extend(active_ctxs)

    if not include_deleted:
        clauses.append("deleted_at IS NULL")

    if start_from is not None:
        start_utc = _parse_bound_to_utc(start_from, tz_name, end_of_day=False)
        clauses.append("end_at >= ?")
        params.append(start_utc)

    if end_until is not None:
        end_utc = _parse_bound_to_utc(end_until, tz_name, end_of_day=True)
        clauses.append("start_at <= ?")
        params.append(end_utc)

    if sync_status is not None:
        norm_status = sync_status.strip().upper()
        if norm_status not in VALID_SYNC_STATUSES:
            raise PfoError(
                "VALIDATION_ERROR",
                f"sync_status inválido: '{sync_status}'.",
                details={"sync_status": sync_status, "allowed": sorted(VALID_SYNC_STATUSES)},
            )
        clauses.append("sync_status = ?")
        params.append(norm_status)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT {_EVENT_COLUMNS}
        FROM calendar_events
        {where_sql}
        ORDER BY start_at ASC, id ASC
        """,
        params,
    ).fetchall()
    events = [row_to_event(r) for r in rows]
    return {
        "context_id": effective_ctx,
        "timezone": tz_name,
        "count": len(events),
        "events": events,
    }


def update_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    title: str | None = None,
    description: str | None = None,
    start_at: str | None = None,
    end_at: str | None = None,
    timezone: str | None = None,
    location: str | None = None,
    attendees: list[str] | None = None,
    recurrence_rule: str | None = None,
    alert_minutes_before: int | None = None,
    external_calendar_id: str | None = None,
    external_event_id: str | None = None,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Update a calendar event with conflict detection and external attendee lock (BR-024)."""
    row = conn.execute(
        f"""
        SELECT {_EVENT_COLUMNS}
        FROM calendar_events
        WHERE id = ? AND deleted_at IS NULL
        """,
        (event_id,),
    ).fetchone()
    if row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Evento '{event_id}' não encontrado.",
            details={"event_id": event_id},
        )
    require_active_context(conn, str(row["context_id"]))

    existing_attendees_raw = json.loads(str(row["attendees_json"]))
    existing_attendees = (
        [str(a) for a in existing_attendees_raw] if isinstance(existing_attendees_raw, list) else []
    )

    new_title = title.strip() if title is not None else str(row["title"])
    if not new_title:
        raise PfoError("VALIDATION_ERROR", "Título do evento não pode ser vazio.")

    new_tz = timezone.strip() if timezone is not None else str(row["timezone"])
    validate_iana_timezone(new_tz)

    new_start_utc = (
        parse_local_to_utc_iso(start_at, new_tz) if start_at is not None else str(row["start_at"])
    )
    new_end_utc = (
        parse_local_to_utc_iso(end_at, new_tz) if end_at is not None else str(row["end_at"])
    )
    if parse_utc_iso(new_end_utc) <= parse_utc_iso(new_start_utc):
        raise PfoError(
            "VALIDATION_ERROR",
            "Data/hora de término deve ser posterior à data/hora de início.",
            details={"start_at": new_start_utc, "end_at": new_end_utc, "timezone": new_tz},
        )

    new_description = description.strip() if description is not None else str(row["description"])
    new_location = location.strip() if location is not None else str(row["location"])
    new_attendees = (
        _normalize_attendees(attendees) if attendees is not None else sorted(existing_attendees)
    )
    new_recurrence = (
        _normalize_optional_str(recurrence_rule)
        if recurrence_rule is not None
        else (str(row["recurrence_rule"]) if row["recurrence_rule"] is not None else None)
    )
    new_alert = (
        _validate_alert_minutes(alert_minutes_before)
        if alert_minutes_before is not None
        else int(row["alert_minutes_before"])
    )
    new_ext_cal = (
        _normalize_optional_str(external_calendar_id)
        if external_calendar_id is not None
        else (str(row["external_calendar_id"]) if row["external_calendar_id"] is not None else None)
    )
    new_ext_evt = (
        _normalize_optional_str(external_event_id)
        if external_event_id is not None
        else (str(row["external_event_id"]) if row["external_event_id"] is not None else None)
    )

    time_changed = new_start_utc != str(row["start_at"]) or new_end_utc != str(row["end_at"])
    is_financial_reminder = row["source_type"] in {"BILL", "INVOICE", "LOAN", "DEFICIT"}
    conflicts = (
        detect_conflicts(
            conn,
            start_at_utc=new_start_utc,
            end_at_utc=new_end_utc,
            exclude_event_id=event_id,
        )
        if (time_changed and not is_financial_reminder)
        else []
    )

    affected_attendees = sorted(set(existing_attendees) | set(new_attendees))
    confirm_params: dict[str, Any] = {
        "event_id": event_id,
        "title": new_title,
        "start_at": new_start_utc,
        "end_at": new_end_utc,
        "timezone": new_tz,
        "attendees": new_attendees,
    }
    _enforce_conflict_and_attendee_locks(
        conn,
        operation="agenda.event.update",
        target_id=event_id,
        confirm_params=confirm_params,
        conflicts=conflicts,
        external_attendees=affected_attendees,
        confirm_token=confirm_token,
    )

    new_sync_hash = compute_sync_hash(
        title=new_title,
        start_at=new_start_utc,
        end_at=new_end_utc,
        timezone=new_tz,
        location=new_location,
        description=new_description,
        attendees=new_attendees,
    )
    new_sync_status = (
        "PENDENTE_SYNC" if new_sync_hash != str(row["sync_hash"]) else str(row["sync_status"])
    )
    now = now_utc_iso()
    attendees_json = json.dumps(new_attendees, ensure_ascii=False)

    try:
        with transaction(conn, immediate=True):
            before = _row_to_audit_dict(row)
            conn.execute(
                """
                UPDATE calendar_events
                SET title = ?, description = ?, start_at = ?, end_at = ?, timezone = ?,
                    recurrence_rule = ?, attendees_json = ?, location = ?, alert_minutes_before = ?,
                    external_calendar_id = ?, external_event_id = ?, sync_hash = ?,
                    sync_status = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_description,
                    new_start_utc,
                    new_end_utc,
                    new_tz,
                    new_recurrence,
                    attendees_json,
                    new_location,
                    new_alert,
                    new_ext_cal,
                    new_ext_evt,
                    new_sync_hash,
                    new_sync_status,
                    now,
                    event_id,
                ),
            )
            after = {
                **before,
                "title": new_title,
                "description": new_description,
                "start_at": new_start_utc,
                "end_at": new_end_utc,
                "timezone": new_tz,
                "recurrence_rule": new_recurrence,
                "attendees_json": attendees_json,
                "location": new_location,
                "alert_minutes_before": new_alert,
                "external_calendar_id": new_ext_cal,
                "external_event_id": new_ext_evt,
                "sync_hash": new_sync_hash,
                "sync_status": new_sync_status,
                "updated_at": now,
            }
            record_audit(
                conn,
                entity_type="calendar_events",
                entity_id=event_id,
                action="UPDATE",
                before=before,
                after=after,
            )
    except sqlite3.IntegrityError as exc:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Violação de unicidade ao atualizar evento: {exc}",
            details={
                "event_id": event_id,
                "external_calendar_id": new_ext_cal,
                "external_event_id": new_ext_evt,
            },
        ) from exc

    return get_event(conn, event_id)


def delete_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Soft-delete a calendar event; requires confirm_token when external attendees exist (BR-024)."""
    row = conn.execute(
        f"""
        SELECT {_EVENT_COLUMNS}
        FROM calendar_events
        WHERE id = ? AND deleted_at IS NULL
        """,
        (event_id,),
    ).fetchone()
    if row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Evento '{event_id}' não encontrado.",
            details={"event_id": event_id},
        )
    require_active_context(conn, str(row["context_id"]))

    attendees_raw = json.loads(str(row["attendees_json"]))
    attendees = [str(a) for a in attendees_raw] if isinstance(attendees_raw, list) else []
    if attendees:
        require_confirmation(
            conn,
            token=confirm_token,
            operation="agenda.event.delete",
            target_id=event_id,
            params={"event_id": event_id, "attendees": sorted(attendees)},
            impact={
                "external_attendees": sorted(attendees),
                "attendees_count": len(attendees),
                "title": str(row["title"]),
            },
        )

    now = now_utc_iso()
    with transaction(conn, immediate=True):
        before = _row_to_audit_dict(row)
        conn.execute(
            """
            UPDATE calendar_events
            SET deleted_at = ?, sync_status = 'PENDENTE_SYNC', updated_at = ?
            WHERE id = ?
            """,
            (now, now, event_id),
        )
        audit_id = record_audit(
            conn,
            entity_type="calendar_events",
            entity_id=event_id,
            action="SOFT_DELETE",
            before=before,
            after={
                **before,
                "deleted_at": now,
                "sync_status": "PENDENTE_SYNC",
                "updated_at": now,
            },
        )
    return {"deleted": True, "event_id": event_id, "audit_id": audit_id}
