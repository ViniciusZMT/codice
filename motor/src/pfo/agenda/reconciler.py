"""Idempotent external calendar reconciler (FR-029, BR-022, TC-014, NFR-013, NFR-015)."""

from __future__ import annotations

import sqlite3
from typing import Any

from pfo.agenda.events import VALID_SYNC_STATUSES, compute_sync_hash, row_to_event
from pfo.core.audit import record_audit
from pfo.core.clock import (
    now_utc_iso,
    parse_local_to_utc_iso,
    parse_utc_iso,
    validate_iana_timezone,
)
from pfo.core.contexts import get_active_contexts, get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.storage.db import transaction

_EVENT_COLUMNS = """
    id, context_id, title, description, start_at, end_at, timezone,
    recurrence_rule, attendees_json, location, alert_minutes_before,
    external_calendar_id, external_event_id, sync_hash, sync_status,
    last_synced_at, source_type, source_id, deleted_at, created_at, updated_at
"""


def _row_to_audit_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _extract_external_attendees(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise PfoError(
            "VALIDATION_ERROR",
            "Campo 'attendees' em external_events deve ser uma lista de strings.",
        )
    return sorted({str(item).strip() for item in raw if isinstance(item, str) and item.strip()})


def _is_both_sides_modified(local_row: sqlite3.Row, ext: dict[str, Any]) -> bool:
    """Detect dual-side modification (local pending + external modified after last sync)."""
    if str(local_row["sync_status"]) != "PENDENTE_SYNC":
        return False
    last_synced_raw = local_row["last_synced_at"]
    if last_synced_raw is None:
        return False
    if bool(ext.get("externally_modified")):
        return True
    ext_updated_raw = ext.get("updated_at")
    if isinstance(ext_updated_raw, str) and ext_updated_raw.strip():
        return parse_utc_iso(ext_updated_raw.strip()) > parse_utc_iso(str(last_synced_raw))
    return False


def reconcile_calendar(
    conn: sqlite3.Connection,
    *,
    external_events: list[dict[str, Any]],
    external_calendar_id: str = "primary",
) -> dict[str, Any]:
    """Idempotently reconcile local calendar_events against external calendar snapshot (BR-022)."""
    default_cal_id = external_calendar_id.strip() if isinstance(external_calendar_id, str) else ""
    if not default_cal_id:
        raise PfoError(
            "VALIDATION_ERROR",
            "Campo 'external_calendar_id' é obrigatório e não pode ser vazio.",
        )
    if not isinstance(external_events, list):
        raise PfoError(
            "VALIDATION_ERROR",
            "Campo 'external_events' deve ser uma lista.",
        )

    default_tz = get_timezone(conn)
    active_contexts = set(get_active_contexts(conn))
    now = now_utc_iso()

    local_rows = conn.execute(
        f"""
        SELECT {_EVENT_COLUMNS}
        FROM calendar_events
        ORDER BY start_at ASC, id ASC
        """
    ).fetchall()

    local_by_ext: dict[tuple[str, str], sqlite3.Row] = {}
    local_by_id: dict[str, sqlite3.Row] = {}
    for row in local_rows:
        local_id = str(row["id"])
        local_by_id[local_id] = row
        if row["external_calendar_id"] is not None and row["external_event_id"] is not None:
            local_by_ext[(str(row["external_calendar_id"]), str(row["external_event_id"]))] = row

    synchronized_ids: list[str] = []
    to_create_external: list[dict[str, Any]] = []
    to_update_external: list[dict[str, Any]] = []
    to_delete_external: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    orphans: list[dict[str, Any]] = []

    matched_local_ids: set[str] = set()
    seen_ext_keys: set[tuple[str, str]] = set()

    with transaction(conn, immediate=True):
        for ext in external_events:
            if not isinstance(ext, dict):
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Cada item em 'external_events' deve ser um objeto JSON.",
                )
            raw_ext_id = ext.get("external_event_id")
            if not isinstance(raw_ext_id, str) or not raw_ext_id.strip():
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Cada evento externo deve informar 'external_event_id' não vazio.",
                    details={"event": ext},
                )
            ext_id = raw_ext_id.strip()

            raw_cal_id = ext.get("external_calendar_id")
            cal_id = (
                raw_cal_id.strip()
                if isinstance(raw_cal_id, str) and raw_cal_id.strip()
                else default_cal_id
            )
            ext_key = (cal_id, ext_id)
            if ext_key in seen_ext_keys:
                continue
            seen_ext_keys.add(ext_key)

            local_row = local_by_ext.get(ext_key)
            linked_by_local_id = False
            if local_row is None:
                raw_local_id = ext.get("local_event_id")
                if isinstance(raw_local_id, str) and raw_local_id.strip():
                    candidate = local_by_id.get(raw_local_id.strip())
                    if candidate is not None:
                        local_row = candidate
                        linked_by_local_id = True

            raw_tz = ext.get("timezone")
            if isinstance(raw_tz, str) and raw_tz.strip():
                ext_tz = raw_tz.strip()
                validate_iana_timezone(ext_tz)
            elif local_row is not None:
                ext_tz = str(local_row["timezone"])
            else:
                ext_tz = default_tz

            raw_title = ext.get("title")
            ext_title = raw_title.strip() if isinstance(raw_title, str) else ""
            raw_location = ext.get("location")
            ext_location = raw_location.strip() if isinstance(raw_location, str) else ""
            raw_desc = ext.get("description")
            ext_desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
            ext_attendees = _extract_external_attendees(ext.get("attendees"))

            raw_start = ext.get("start_at")
            raw_end = ext.get("end_at")
            ext_start_utc = (
                parse_local_to_utc_iso(raw_start, ext_tz)
                if isinstance(raw_start, str) and raw_start.strip()
                else ""
            )
            ext_end_utc = (
                parse_local_to_utc_iso(raw_end, ext_tz)
                if isinstance(raw_end, str) and raw_end.strip()
                else ""
            )

            raw_hash = ext.get("sync_hash")
            if isinstance(raw_hash, str) and raw_hash.strip():
                ext_hash = raw_hash.strip()
            else:
                ext_hash = compute_sync_hash(
                    title=ext_title,
                    start_at=ext_start_utc,
                    end_at=ext_end_utc,
                    timezone=ext_tz,
                    location=ext_location,
                    description=ext_desc,
                    attendees=ext_attendees,
                )

            if local_row is None:
                orphans.append(
                    {
                        "external_calendar_id": cal_id,
                        "external_event_id": ext_id,
                        "title": ext_title,
                        "start_at": ext_start_utc,
                        "end_at": ext_end_utc,
                        "timezone": ext_tz,
                        "location": ext_location,
                        "description": ext_desc,
                        "attendees": ext_attendees,
                        "sync_hash": ext_hash,
                    }
                )
                continue

            local_id = str(local_row["id"])
            matched_local_ids.add(local_id)

            if local_row["deleted_at"] is not None:
                to_delete_external.append(
                    {
                        "event_id": local_id,
                        "context_id": str(local_row["context_id"]),
                        "external_calendar_id": cal_id,
                        "external_event_id": ext_id,
                        "title": str(local_row["title"]),
                        "deleted_at": str(local_row["deleted_at"]),
                    }
                )
                continue

            if str(local_row["context_id"]) not in active_contexts:
                continue

            local_hash = str(local_row["sync_hash"])
            if local_hash == ext_hash:
                before = _row_to_audit_dict(local_row)
                try:
                    conn.execute(
                        """
                        UPDATE calendar_events
                        SET external_calendar_id = ?, external_event_id = ?,
                            sync_status = 'SINCRONIZADO', last_synced_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (cal_id, ext_id, now, now, local_id),
                    )
                except sqlite3.IntegrityError as exc:
                    raise PfoError(
                        "VALIDATION_ERROR",
                        f"Conflito de chave externa ao vincular evento '{local_id}': {exc}",
                        details={
                            "event_id": local_id,
                            "external_calendar_id": cal_id,
                            "external_event_id": ext_id,
                        },
                    ) from exc
                record_audit(
                    conn,
                    entity_type="calendar_events",
                    entity_id=local_id,
                    action="RECONCILE_SYNCED",
                    before=before,
                    after={
                        **before,
                        "external_calendar_id": cal_id,
                        "external_event_id": ext_id,
                        "sync_status": "SINCRONIZADO",
                        "last_synced_at": now,
                        "updated_at": now,
                    },
                )
                synchronized_ids.append(local_id)
                continue

            # Hash differs: persist link if discovered via local_event_id
            if linked_by_local_id:
                before = _row_to_audit_dict(local_row)
                try:
                    conn.execute(
                        """
                        UPDATE calendar_events
                        SET external_calendar_id = ?, external_event_id = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (cal_id, ext_id, now, local_id),
                    )
                except sqlite3.IntegrityError as exc:
                    raise PfoError(
                        "VALIDATION_ERROR",
                        f"Conflito de chave externa ao vincular evento '{local_id}': {exc}",
                        details={
                            "event_id": local_id,
                            "external_calendar_id": cal_id,
                            "external_event_id": ext_id,
                        },
                    ) from exc
                record_audit(
                    conn,
                    entity_type="calendar_events",
                    entity_id=local_id,
                    action="RECONCILE_LINK",
                    before=before,
                    after={
                        **before,
                        "external_calendar_id": cal_id,
                        "external_event_id": ext_id,
                        "updated_at": now,
                    },
                )

            local_serialized = row_to_event(local_row)
            local_serialized["external_calendar_id"] = cal_id
            local_serialized["external_event_id"] = ext_id

            if _is_both_sides_modified(local_row, ext):
                conflicts.append(
                    {
                        "event_id": local_id,
                        "external_calendar_id": cal_id,
                        "external_event_id": ext_id,
                        "local_sync_hash": local_hash,
                        "external_sync_hash": ext_hash,
                        "reason": "BOTH_MODIFIED",
                        "local_event": local_serialized,
                        "external_event": {
                            "external_calendar_id": cal_id,
                            "external_event_id": ext_id,
                            "title": ext_title,
                            "start_at": ext_start_utc,
                            "end_at": ext_end_utc,
                            "timezone": ext_tz,
                            "location": ext_location,
                            "description": ext_desc,
                            "attendees": ext_attendees,
                            "sync_hash": ext_hash,
                        },
                    }
                )
            else:
                to_update_external.append(
                    {
                        "event_id": local_id,
                        "external_calendar_id": cal_id,
                        "external_event_id": ext_id,
                        "local_sync_hash": local_hash,
                        "external_sync_hash": ext_hash,
                        "event": local_serialized,
                    }
                )

    for row in local_rows:
        local_id = str(row["id"])
        if local_id in matched_local_ids:
            continue
        if row["deleted_at"] is not None:
            continue
        if str(row["context_id"]) not in active_contexts:
            continue
        to_create_external.append(row_to_event(row))

    return {
        "external_calendar_id": default_cal_id,
        "reconciled_at": now,
        "synchronized_count": len(synchronized_ids),
        "synchronized_ids": synchronized_ids,
        "to_create_external": to_create_external,
        "to_update_external": to_update_external,
        "to_delete_external": to_delete_external,
        "conflicts": conflicts,
        "orphans": orphans,
    }


def mark_events_synced(
    conn: sqlite3.Connection,
    mappings: list[dict[str, str]],
) -> dict[str, Any]:
    """Persist external_calendar_id, external_event_id, sync_status and last_synced_at atomically."""
    if not isinstance(mappings, list):
        raise PfoError(
            "VALIDATION_ERROR",
            "Campo 'mappings' deve ser uma lista de vínculos de sincronização.",
        )

    now = now_utc_iso()
    updated_events: list[dict[str, Any]] = []

    with transaction(conn, immediate=True):
        for item in mappings:
            if not isinstance(item, dict):
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Cada item de 'mappings' deve ser um objeto.",
                )
            event_id = str(item.get("event_id") or item.get("local_event_id") or "").strip()
            ext_cal_id = str(item.get("external_calendar_id") or "primary").strip()
            ext_evt_id = str(item.get("external_event_id") or "").strip()
            status = str(item.get("sync_status") or "SINCRONIZADO").strip().upper()

            if not event_id:
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Campo 'event_id' é obrigatório em mappings.",
                    details={"mapping": item},
                )
            if not ext_cal_id or not ext_evt_id:
                raise PfoError(
                    "VALIDATION_ERROR",
                    "Campos 'external_calendar_id' e 'external_event_id' são obrigatórios.",
                    details={"mapping": item},
                )
            if status not in VALID_SYNC_STATUSES:
                raise PfoError(
                    "VALIDATION_ERROR",
                    f"sync_status inválido: '{status}'.",
                    details={"sync_status": status, "allowed": sorted(VALID_SYNC_STATUSES)},
                )

            row = conn.execute(
                f"""
                SELECT {_EVENT_COLUMNS}
                FROM calendar_events
                WHERE id = ?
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

            last_synced = (
                now
                if status == "SINCRONIZADO"
                else (str(row["last_synced_at"]) if row["last_synced_at"] is not None else None)
            )
            before = _row_to_audit_dict(row)
            try:
                conn.execute(
                    """
                    UPDATE calendar_events
                    SET external_calendar_id = ?, external_event_id = ?,
                        sync_status = ?, last_synced_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (ext_cal_id, ext_evt_id, status, last_synced, now, event_id),
                )
            except sqlite3.IntegrityError as exc:
                raise PfoError(
                    "VALIDATION_ERROR",
                    f"Chave externa duplicada ({ext_cal_id}, {ext_evt_id}): {exc}",
                    details={
                        "event_id": event_id,
                        "external_calendar_id": ext_cal_id,
                        "external_event_id": ext_evt_id,
                    },
                ) from exc

            record_audit(
                conn,
                entity_type="calendar_events",
                entity_id=event_id,
                action="MARK_SYNCED",
                before=before,
                after={
                    **before,
                    "external_calendar_id": ext_cal_id,
                    "external_event_id": ext_evt_id,
                    "sync_status": status,
                    "last_synced_at": last_synced,
                    "updated_at": now,
                },
            )
            refreshed = conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM calendar_events WHERE id = ?",
                (event_id,),
            ).fetchone()
            assert refreshed is not None
            updated_events.append(row_to_event(refreshed))

    return {
        "updated_count": len(updated_events),
        "synced_at": now,
        "events": updated_events,
    }
