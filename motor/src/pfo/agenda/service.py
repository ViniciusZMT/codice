"""T-059: deterministic local agenda and transient external conflict checking."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import TypeVar
from zoneinfo import ZoneInfo

from pfo.agenda.models import (
    AgendaCreateResult,
    AgendaEvent,
    AgendaListResult,
    AgendaMutationResult,
    AssistantPreferences,
    CheckSlotResult,
    EventSource,
    EventStatus,
    ExternalEventInput,
    LocationType,
    SlotConflict,
    SlotStatus,
    SuggestedSlot,
)
from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.storage.db import bump_db_revision, get_db_revision, transaction

MAX_EXTERNAL_EVENTS = 200
_MAX_SQLITE_INT = (1 << 63) - 1
_TZ = ZoneInfo("America/Sao_Paulo")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.,][0-9]{1,9})?)?(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)?"
)
_WORK_HOUR = re.compile(r"[0-9]{2}:[0-9]{2}")
_Enum = TypeVar("_Enum", bound=StrEnum)


def _invalid(field: str, reason: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", reason, details={"field": field})


def _choice(kind: type[_Enum], value: object, field: str) -> _Enum:
    if isinstance(value, str):
        try:
            return kind(value)
        except ValueError:
            pass
    raise _invalid(field, "Valor de agenda inválido.")


def _integer(value: object, field: str, *, minimum: int = 0) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= _MAX_SQLITE_INT
    ):
        raise _invalid(field, f"Informe um inteiro maior ou igual a {minimum}.")
    return value


def _context(conn: sqlite3.Connection, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid("context_id", "Contexto obrigatório.")
    return require_active_context(conn, value)


def _text(value: object, field: str, *, limit: int | None = None) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or (limit is not None and len(value) > limit)
    ):
        raise _invalid(field, "Texto obrigatório ou acima do limite permitido.")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise _invalid(field, "Texto UTF-8 inválido.") from exc
    return value.strip()


def _second(value: datetime) -> int:
    delta = value - _EPOCH
    return delta.days * 86_400 + delta.seconds


_MIN_SECOND = _second(datetime.min.replace(tzinfo=UTC))
_MAX_SECOND = _second(datetime.max.replace(tzinfo=UTC))


def _datetime(second: int) -> datetime:
    return _EPOCH + timedelta(seconds=second)


def _utc_iso(second: int) -> str:
    return _datetime(second).isoformat(timespec="seconds").replace("+00:00", "Z")


def _timestamp(value: object, field: str, warnings: list[str]) -> int:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value.strip()):
        raise _invalid(field, "Informe data e hora em ISO-8601.")
    try:
        parsed = datetime.fromisoformat(value.strip())
        if parsed.tzinfo is None:
            aware = parsed.replace(tzinfo=_TZ)
            local_roundtrip = aware.astimezone(UTC).astimezone(_TZ)
            if local_roundtrip.replace(tzinfo=None) != parsed:
                raise ValueError("nonexistent local time")
            warnings.append(f"{field}: horário sem offset interpretado em America/Sao_Paulo.")
            parsed = aware
        utc = parsed.astimezone(UTC)
        # Both UTC and the local representation must be serializable.
        utc.astimezone(_TZ)
        return _second(utc)
    except (ValueError, OverflowError) as exc:
        raise _invalid(
            field, "Data/hora ISO-8601 inválida ou inexistente no fuso informado."
        ) from exc


def _span(
    start_at: object,
    end_at: object,
    warnings: list[str],
    prefix: str = "",
) -> tuple[int, int]:
    start = _timestamp(start_at, f"{prefix}start_at", warnings)
    end = _timestamp(end_at, f"{prefix}end_at", warnings)
    if end <= start:
        raise _invalid(f"{prefix}end_at", "O término deve ser posterior ao início, em segundos.")
    return start, end


def _slot(start: int, end: int) -> SuggestedSlot:
    start_utc, end_utc = _datetime(start), _datetime(end)
    return {
        "start_at": start_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "end_at": end_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "start_at_local": start_utc.astimezone(_TZ).isoformat(timespec="seconds"),
        "end_at_local": end_utc.astimezone(_TZ).isoformat(timespec="seconds"),
    }


def _worktime(value: object, field: str) -> time:
    if isinstance(value, str) and _WORK_HOUR.fullmatch(value):
        try:
            return time.fromisoformat(value)
        except ValueError:
            pass
    raise _invalid(field, "Informe horário de trabalho em HH:MM (00:00 a 23:59).")


def _preferences(conn: sqlite3.Connection, ctx: str) -> AssistantPreferences:
    row = conn.execute(
        "SELECT * FROM assistant_preferences WHERE context_id = ?", (ctx,)
    ).fetchone()
    if row is None:
        return {
            "context_id": ctx,
            "default_duration_min": 60,
            "buffer_online_min": 15,
            "buffer_presencial_min": 45,
            "workday_start": "08:00",
            "workday_end": "19:00",
            "briefing_horizon_days": 1,
            "updated_at": None,
        }
    return {
        "context_id": ctx,
        "default_duration_min": row["default_duration_min"],
        "buffer_online_min": row["buffer_online_min"],
        "buffer_presencial_min": row["buffer_presencial_min"],
        "workday_start": row["workday_start"],
        "workday_end": row["workday_end"],
        "briefing_horizon_days": row["briefing_horizon_days"],
        "updated_at": row["updated_at"],
    }


def get_assistant_preferences(conn: sqlite3.Connection, *, context_id: str) -> AssistantPreferences:
    """Read the context's preferences without persisting defaults."""
    with transaction(conn):
        return _preferences(conn, _context(conn, context_id))


def upsert_assistant_preferences(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    default_duration_min: int | None = None,
    buffer_online_min: int | None = None,
    buffer_presencial_min: int | None = None,
    workday_start: str | None = None,
    workday_end: str | None = None,
    briefing_horizon_days: int | None = None,
) -> AssistantPreferences:
    """Update supplied preferences only. Validate the resulting local workday."""
    with transaction(conn, immediate=True):
        ctx = _context(conn, context_id)
        prefs = _preferences(conn, ctx)
        if default_duration_min is not None:
            prefs["default_duration_min"] = _integer(
                default_duration_min, "default_duration_min", minimum=1
            )
        if buffer_online_min is not None:
            prefs["buffer_online_min"] = _integer(buffer_online_min, "buffer_online_min")
        if buffer_presencial_min is not None:
            prefs["buffer_presencial_min"] = _integer(
                buffer_presencial_min, "buffer_presencial_min"
            )
        if briefing_horizon_days is not None:
            prefs["briefing_horizon_days"] = _integer(
                briefing_horizon_days, "briefing_horizon_days", minimum=1
            )
        if workday_start is not None:
            prefs["workday_start"] = workday_start
        if workday_end is not None:
            prefs["workday_end"] = workday_end
        if _worktime(prefs["workday_end"], "workday_end") <= _worktime(
            prefs["workday_start"], "workday_start"
        ):
            raise _invalid(
                "workday_end", "O expediente deve terminar após seu início no mesmo dia."
            )
        prefs["updated_at"] = now_utc_iso()
        conn.execute(
            """
            INSERT INTO assistant_preferences (
                context_id, default_duration_min, buffer_online_min, buffer_presencial_min,
                workday_start, workday_end, briefing_horizon_days, updated_at
            ) VALUES (
                :context_id, :default_duration_min, :buffer_online_min, :buffer_presencial_min,
                :workday_start, :workday_end, :briefing_horizon_days, :updated_at
            )
            ON CONFLICT(context_id) DO UPDATE SET
                default_duration_min = excluded.default_duration_min,
                buffer_online_min = excluded.buffer_online_min,
                buffer_presencial_min = excluded.buffer_presencial_min,
                workday_start = excluded.workday_start,
                workday_end = excluded.workday_end,
                briefing_horizon_days = excluded.briefing_horizon_days,
                updated_at = excluded.updated_at
            """,
            dict(prefs),
        )
        bump_db_revision(conn)
        return prefs


def _stored_second(value: str) -> int:
    return _second(datetime.fromisoformat(value).astimezone(UTC))


def _stored_id(row: sqlite3.Row) -> str:
    value: object = row["id"]
    if not isinstance(value, str) or not value.strip():
        raise PfoError("INTEGRITY_ERROR", "Compromisso armazenado sem identificador válido.")
    return value


def _event(row: sqlite3.Row) -> AgendaEvent:
    return {
        **_slot(_stored_second(row["start_at"]), _stored_second(row["end_at"])),
        "id": _stored_id(row),
        "context_id": row["context_id"],
        "title": row["title"],
        "location_type": LocationType(row["location_type"]),
        "buffer_before_min": row["buffer_before_min"],
        "buffer_after_min": row["buffer_after_min"],
        "status": EventStatus(row["status"]),
        "source": EventSource(row["source"]),
        "external_ref": row["external_ref"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _find_event(conn: sqlite3.Connection, ctx: str, event_id: str) -> AgendaEvent:
    row = conn.execute(
        "SELECT * FROM agenda_events WHERE context_id = ? AND id = ?", (ctx, event_id)
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Compromisso não encontrado no contexto.")
    return _event(row)


def create_agenda_event(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    title: str,
    start_at: str,
    end_at: str,
    location_type: str = LocationType.INDETERMINADO,
    status: str = EventStatus.CONFIRMED,
    source: str = EventSource.LOCAL,
    buffer_before_min: int = 0,
    buffer_after_min: int = 0,
    external_ref: str | None = None,
) -> AgendaCreateResult:
    """Create an agenda event. The caller may check a slot separately before choosing it."""
    warnings: list[str] = []
    start, end = _span(start_at, end_at, warnings)
    clean_title = _text(title, "title", limit=200)
    location = _choice(LocationType, location_type, "location_type")
    event_status = _choice(EventStatus, status, "status")
    event_source = _choice(EventSource, source, "source")
    before = _integer(buffer_before_min, "buffer_before_min")
    after = _integer(buffer_after_min, "buffer_after_min")
    ref = None if external_ref is None else _text(external_ref, "external_ref")
    event_id = new_id("agd")
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        ctx = _context(conn, context_id)
        conn.execute(
            """
            INSERT INTO agenda_events (
                id, context_id, title, start_at, end_at, location_type, buffer_before_min,
                buffer_after_min, status, source, external_ref, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                ctx,
                clean_title,
                _utc_iso(start),
                _utc_iso(end),
                location,
                before,
                after,
                event_status,
                event_source,
                ref,
                now,
                now,
            ),
        )
        record_audit(
            conn,
            entity_type="agenda_events",
            entity_id=event_id,
            action="CREATE",
            before=None,
            after={"context_id": ctx, "status": event_status, "source": event_source},
        )
        revision = bump_db_revision(conn)
        return {
            "event": _find_event(conn, ctx, event_id),
            "db_revision": revision,
            "warnings": warnings,
        }


def list_agenda_events(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    start_from: str | None = None,
    end_until: str | None = None,
    status: str | None = None,
    include_cancelled: bool = False,
) -> AgendaListResult:
    """List by inclusive time bounds. Explicit status overrides the cancellation default."""
    if not isinstance(include_cancelled, bool):
        raise _invalid("include_cancelled", "Informe um booleano.")
    warnings: list[str] = []
    start = None if start_from is None else _timestamp(start_from, "start_from", warnings)
    end = None if end_until is None else _timestamp(end_until, "end_until", warnings)
    if start is not None and end is not None and end <= start:
        raise _invalid("end_until", "O limite final deve ser posterior ao inicial.")
    with transaction(conn):
        ctx = _context(conn, context_id)
        clauses = ["context_id = ?"]
        params = [ctx]
        if status is not None:
            clauses.append("status = ?")
            params.append(_choice(EventStatus, status, "status"))
        elif not include_cancelled:
            clauses.append("status IN ('CONFIRMED', 'TENTATIVE')")
        if start is not None:
            clauses.append("start_at >= ?")
            params.append(_utc_iso(start))
        if end is not None:
            clauses.append("end_at <= ?")
            params.append(_utc_iso(end))
        where = " AND ".join(clauses)
        rows = conn.execute(
            f"SELECT * FROM agenda_events WHERE {where} ORDER BY start_at ASC, id ASC", params
        )
        events = [_event(row) for row in rows]
        return {
            "events": events,
            "count": len(events),
            "db_revision": get_db_revision(conn),
            "warnings": warnings,
        }


def cancel_agenda_event(
    conn: sqlite3.Connection, *, context_id: str, event_id: str
) -> AgendaMutationResult:
    """Cancel atomically in the active context, without reapplying a cancellation."""
    event_id = _text(event_id, "event_id")
    with transaction(conn, immediate=True):
        ctx = _context(conn, context_id)
        prior = _find_event(conn, ctx, event_id)
        if prior["status"] == EventStatus.CANCELLED:
            return {"event": prior, "db_revision": get_db_revision(conn)}
        conn.execute(
            "UPDATE agenda_events SET status = ?, updated_at = ? WHERE context_id = ? AND id = ?",
            (EventStatus.CANCELLED, now_utc_iso(), ctx, event_id),
        )
        record_audit(
            conn,
            entity_type="agenda_events",
            entity_id=event_id,
            action="CANCEL",
            before={"context_id": ctx, "status": prior["status"]},
            after={"context_id": ctx, "status": EventStatus.CANCELLED},
        )
        revision = bump_db_revision(conn)
        return {"event": _find_event(conn, ctx, event_id), "db_revision": revision}


@dataclass(frozen=True, slots=True)
class _Window:
    start: int
    end: int
    location: LocationType
    before: int
    after: int


@dataclass(frozen=True, slots=True)
class _Busy:
    window: _Window
    title: str
    event_id: str | None = None
    external_index: int | None = None
    external_ref: str | None = None


_EXTERNAL_FIELDS = ExternalEventInput.__required_keys__ | ExternalEventInput.__optional_keys__


def _clean_external_title(raw: str) -> str:
    return " ".join(
        "".join(
            " " if ch.isspace() else ch
            for ch in raw
            if ch.isspace() or unicodedata.category(ch) not in {"Cc", "Cf", "Cs"}
        ).split()
    )


def _external_events(
    value: object, warnings: list[str], *, allow_external_ref: bool = False
) -> list[_Busy]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_EXTERNAL_EVENTS:
        raise _invalid(
            "external_events", f"Informe uma lista com no máximo {MAX_EXTERNAL_EVENTS} eventos."
        )
    allowed = _EXTERNAL_FIELDS | {"external_ref"} if allow_external_ref else _EXTERNAL_FIELDS
    events: list[_Busy] = []
    for index, item in enumerate(value):
        prefix = f"external_events[{index}]."
        if (
            not isinstance(item, dict)
            or not allowed.issuperset(item)
            or not ExternalEventInput.__required_keys__.issubset(item)
        ):
            raise _invalid(prefix[:-1], "Objeto de evento externo inválido.")
        raw_title: object = item.get("title")
        if not isinstance(raw_title, str) or len(raw_title) > 2000:
            raise _invalid(
                f"{prefix}title", "Título externo inválido ou acima de 2.000 caracteres."
            )
        title = _clean_external_title(raw_title)
        if not title:
            raise _invalid(f"{prefix}title", "Título externo obrigatório.")
        if len(title) > 200:
            title = title[:200].rstrip()
            warnings.append(f"{prefix}title: título externo truncado para até 200 caracteres.")
        start, end = _span(item.get("start_at"), item.get("end_at"), warnings, prefix)
        location = _choice(
            LocationType,
            item.get("location_type", LocationType.INDETERMINADO),
            f"{prefix}location_type",
        )
        before = _integer(item.get("buffer_before_min", 0), f"{prefix}buffer_before_min")
        after = _integer(item.get("buffer_after_min", 0), f"{prefix}buffer_after_min")
        raw_ref: object = item.get("external_ref")
        ref = None if raw_ref is None else _text(raw_ref, f"{prefix}external_ref", limit=2000)
        events.append(
            _Busy(
                _Window(start, end, location, before, after),
                title,
                external_index=index,
                external_ref=ref,
            )
        )
    return events


# Both branches use context/status/start_at in idx_agenda_ctx_window. The second branch
# and the buffer_after predicate account for overrides larger than the normal window.
# Compare gaps by division to keep even SQLite's largest integer buffers overflow-safe.
_LOCAL_WINDOW_SQL = """
SELECT id, title, start_at, end_at, location_type, buffer_before_min, buffer_after_min
FROM agenda_events
WHERE context_id = :ctx AND status IN ('CONFIRMED', 'TENTATIVE') AND start_at <= :upper
  AND (
      end_at >= :lower OR (
          buffer_after_min > :margin
          AND (:start - CAST(strftime('%s', end_at) AS INTEGER)) / 60 < buffer_after_min
      )
  )
UNION ALL
SELECT id, title, start_at, end_at, location_type, buffer_before_min, buffer_after_min
FROM agenda_events
WHERE context_id = :ctx AND status IN ('CONFIRMED', 'TENTATIVE') AND start_at > :upper
  AND buffer_before_min > :margin
  AND (CAST(strftime('%s', start_at) AS INTEGER) - :end) / 60 < buffer_before_min
"""


def _local_events(
    conn: sqlite3.Connection, ctx: str, start: int, end: int, margin: int
) -> list[_Busy]:
    rows = conn.execute(
        _LOCAL_WINDOW_SQL,
        {
            "ctx": ctx,
            "start": start,
            "end": end,
            "margin": margin,
            "lower": _utc_iso(max(_MIN_SECOND, start - margin * 60)),
            "upper": _utc_iso(min(_MAX_SECOND, end + margin * 60)),
        },
    )
    return [
        _Busy(
            _Window(
                _stored_second(row["start_at"]),
                _stored_second(row["end_at"]),
                LocationType(row["location_type"]),
                row["buffer_before_min"],
                row["buffer_after_min"],
            ),
            row["title"],
            event_id=_stored_id(row),
        )
        for row in rows
    ]


def _standard_buffer(location: LocationType, prefs: AssistantPreferences) -> int:
    return (
        prefs["buffer_presencial_min"]
        if location == LocationType.PRESENCIAL
        else prefs["buffer_online_min"]
    )


def _buffers(candidate: _Window, other: _Window, prefs: AssistantPreferences) -> tuple[int, int]:
    baseline = max(
        _standard_buffer(candidate.location, prefs), _standard_buffer(other.location, prefs)
    )
    return max(baseline, candidate.after, other.before), max(
        baseline, candidate.before, other.after
    )


def _pair_conflict(
    candidate: _Window,
    other: _Window,
    prefs: AssistantPreferences,
    *,
    baseline: int | None = None,
) -> tuple[SlotStatus, int, int] | None:
    """Classify a pair with the same rules for slot checks and briefings."""
    if baseline is None:
        baseline = max(
            _standard_buffer(candidate.location, prefs), _standard_buffer(other.location, prefs)
        )
    if candidate.start == other.start:
        return (
            SlotStatus.OVERLAP,
            0,
            max(baseline, candidate.before, candidate.after, other.before, other.after),
        )
    if candidate.start < other.start:
        gap_seconds = other.start - candidate.end
        required = max(baseline, candidate.after, other.before)
    else:
        gap_seconds = candidate.start - other.end
        required = max(baseline, candidate.before, other.after)
    if gap_seconds < 0:
        return SlotStatus.OVERLAP, 0, required
    gap = gap_seconds // 60
    return (SlotStatus.TIGHT_BUFFER, gap, required) if gap < required else None


def _conflicts(
    candidate: _Window, events: list[_Busy], prefs: AssistantPreferences
) -> list[SlotConflict]:
    results: list[SlotConflict] = []
    for event in events:
        other = event.window
        conflict = _pair_conflict(candidate, other, prefs)
        if conflict is None:
            continue
        status, gap, required = conflict
        results.append(
            {
                **_slot(other.start, other.end),
                "event_id": event.event_id,
                "external_index": event.external_index,
                "title": event.title,
                "location_type": other.location,
                "status": status,
                "gap_min": gap,
                "required_buffer_min": required,
            }
        )
    return sorted(
        results,
        key=lambda conflict: (
            conflict["status"] != SlotStatus.OVERLAP,
            conflict["gap_min"],
            -conflict["required_buffer_min"],
            conflict["start_at"],
            conflict["end_at"],
            conflict["event_id"] or "",
            -1 if conflict["external_index"] is None else conflict["external_index"],
        ),
    )


def _work_boundary(day: date, hour: time) -> int:
    return _second(datetime.combine(day, hour, _TZ))


def _first_free(start: int, forbidden: list[tuple[int, int]], index: int) -> tuple[int, int]:
    # Forbidden ranges are open: the exact required gap is allowed on either side.
    # Both start and index only move forward within an indexed query window.
    while index < len(forbidden):
        lower, upper = forbidden[index]
        if start <= lower:
            break
        start = max(start, upper)
        index += 1
    return start, index


def _suggestions(
    conn: sqlite3.Connection,
    ctx: str,
    candidate: _Window,
    external: list[_Busy],
    prefs: AssistantPreferences,
    margin: int,
    warnings: list[str],
) -> list[SuggestedSlot]:
    duration = candidate.end - candidate.start
    opens = _worktime(prefs["workday_start"], "workday_start")
    closes = _worktime(prefs["workday_end"], "workday_end")
    workday_minutes = (closes.hour - opens.hour) * 60 + closes.minute - opens.minute
    if duration > workday_minutes * 60:
        warnings.append("A duração solicitada não cabe no expediente configurado.")
        return []

    earliest = candidate.start
    slots: list[SuggestedSlot] = []
    through: date | None = None
    probe_days = 1
    forbidden: list[tuple[int, int]] = []
    next_range = 0
    while earliest <= _MAX_SECOND and len(slots) < 2:
        day = _datetime(earliest).astimezone(_TZ).date()
        earliest = max(earliest, _work_boundary(day, opens))
        close = min(_work_boundary(day, closes), _MAX_SECOND)
        if earliest + duration <= close:
            if through is None or day > through:
                # A single multi-day event returns its true end even in a one-day
                # query. Widen subsequent probes to also batch consecutive blockers
                # stored as separate events, rather than issuing one query per day.
                through = date.fromordinal(
                    min(day.toordinal() + probe_days - 1, date.max.toordinal())
                )
                query_end = min(_work_boundary(through, closes), _MAX_SECOND)
                probe_days = min(probe_days * 2, 64)
                events = _local_events(conn, ctx, earliest, query_end, margin) + external
                forbidden = []
                for event in events:
                    before_other, after_other = _buffers(candidate, event.window, prefs)
                    forbidden.append(
                        (
                            event.window.start - duration - before_other * 60,
                            event.window.end + after_other * 60,
                        )
                    )
                forbidden.sort()
                next_range = 0
            earliest, next_range = _first_free(earliest, forbidden, next_range)
            if earliest + duration <= close:
                slots.append(_slot(earliest, earliest + duration))
                earliest += duration
                continue
        if day == date.max:
            break
        # Preserve a jump past the next opening when a blocker extends across days.
        earliest = max(earliest, _work_boundary(day + timedelta(days=1), opens))
    if len(slots) < 2:
        warnings.append("Não há mais horários livres no intervalo de datas representável.")
    return slots


def check_slot(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    start_at: str,
    end_at: str,
    location_type: str = LocationType.INDETERMINADO,
    external_events: object = None,
    buffer_before_min: int | None = None,
    buffer_after_min: int | None = None,
) -> CheckSlotResult:
    """Check an exact slot and suggest two non-overlapping options from its start onward."""
    warnings: list[str] = []
    start, end = _span(start_at, end_at, warnings)
    candidate = _Window(
        start,
        end,
        _choice(LocationType, location_type, "location_type"),
        0 if buffer_before_min is None else _integer(buffer_before_min, "buffer_before_min"),
        0 if buffer_after_min is None else _integer(buffer_after_min, "buffer_after_min"),
    )
    external = _external_events(external_events, warnings)
    with transaction(conn):
        ctx = _context(conn, context_id)
        prefs = _preferences(conn, ctx)
        margin = max(
            candidate.before,
            candidate.after,
            prefs["buffer_online_min"],
            prefs["buffer_presencial_min"],
        )
        conflicts = _conflicts(
            candidate, _local_events(conn, ctx, start, end, margin) + external, prefs
        )
        top = conflicts[0] if conflicts else None
        return {
            "status": SlotStatus.OK if top is None else top["status"],
            "conflicts": conflicts,
            "gap_min": None if top is None else top["gap_min"],
            "required_buffer_min": None if top is None else top["required_buffer_min"],
            "suggested_slots": _suggestions(
                conn, ctx, candidate, external, prefs, margin, warnings
            ),
            "untrusted_external": True,
            "warnings": warnings,
            "db_revision": get_db_revision(conn),
        }
