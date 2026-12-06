"""IANA timezone and deterministic date/clock utilities (BR-023, NFR-014)."""

from __future__ import annotations

import calendar
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pfo.core.errors import PfoError


def validate_iana_timezone(tz_name: str) -> ZoneInfo:
    """Validate and return a ZoneInfo for an explicit IANA timezone name."""
    if not tz_name or not isinstance(tz_name, str):
        raise PfoError(
            "VALIDATION_ERROR",
            "Fuso horário IANA obrigatório (ex.: America/Sao_Paulo).",
            details={"timezone": tz_name},
        )
    try:
        return ZoneInfo(tz_name.strip())
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Fuso horário IANA inválido: '{tz_name}'.",
            details={"timezone": tz_name},
        ) from exc


def now_utc() -> datetime:
    """Return current UTC datetime with second precision."""
    return datetime.now(tz=UTC).replace(microsecond=0)


def format_utc_iso(dt: datetime) -> str:
    """Format an aware datetime as ISO-8601 UTC string YYYY-MM-DDTHH:MM:SSZ."""
    if dt.tzinfo is None:
        raise PfoError(
            "VALIDATION_ERROR",
            "Datetime deve conter informação explícita de fuso horário.",
        )
    utc_dt = dt.astimezone(UTC).replace(microsecond=0)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now_utc_iso() -> str:
    return format_utc_iso(now_utc())


def parse_utc_iso(value: str) -> datetime:
    """Parse an ISO-8601 datetime (with Z or offset) into UTC datetime."""
    if not value or not isinstance(value, str):
        raise PfoError(
            "VALIDATION_ERROR",
            "Timestamp ISO-8601 inválido.",
            details={"value": value},
        )
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Timestamp ISO-8601 inválido: '{value}'.",
            details={"value": value},
        ) from exc
    if dt.tzinfo is None:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Timestamp deve incluir fuso horário explícito: '{value}'.",
            details={"value": value},
        )
    return dt.astimezone(UTC)


def parse_local_to_utc_iso(dt_str: str, tz_name: str) -> str:
    """Parse ISO datetime (offset-aware or naive interpreted in Titular's IANA tz) -> UTC ISO."""
    tz = validate_iana_timezone(tz_name)
    normalized = dt_str.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Data/hora inválida: '{dt_str}'.",
            details={"value": dt_str},
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return format_utc_iso(dt)


def utc_iso_to_local_iso(utc_iso: str, tz_name: str) -> str:
    """Convert UTC ISO timestamp to Titular's IANA timezone ISO string (0-min drift)."""
    tz = validate_iana_timezone(tz_name)
    dt_utc = parse_utc_iso(utc_iso)
    return dt_utc.astimezone(tz).isoformat()


def today_in_tz(tz_name: str, *, reference_utc: datetime | None = None) -> date:
    """Return local calendar date in Titular's IANA timezone."""
    tz = validate_iana_timezone(tz_name)
    ref = reference_utc if reference_utc is not None else now_utc()
    return ref.astimezone(tz).date()


def parse_iso_date(value: str, *, field_name: str = "date") -> date:
    """Parse YYYY-MM-DD strictly."""
    if not value or not isinstance(value, str):
        raise PfoError(
            "VALIDATION_ERROR",
            f"Campo '{field_name}' deve ser data YYYY-MM-DD.",
            details={"field": field_name},
        )
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Data inválida em '{field_name}': '{value}' (use YYYY-MM-DD).",
            details={"field": field_name, "value": value},
        ) from exc


def add_months(base_date: date, months: int, *, preferred_day: int | None = None) -> date:
    """Add months clamping safely to the target month's last day."""
    total_months = (base_date.year * 12 + (base_date.month - 1)) + months
    year, month_zero = divmod(total_months, 12)
    month = month_zero + 1
    last_day = calendar.monthrange(year, month)[1]
    target_day = preferred_day if preferred_day is not None else base_date.day
    return date(year, month, min(max(1, target_day), last_day))
