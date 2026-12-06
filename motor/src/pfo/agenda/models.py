"""Typed payloads for the v5 local agenda. The v1 calendar contracts are separate."""

from enum import StrEnum
from typing import Literal, NotRequired, TypedDict


class LocationType(StrEnum):
    ONLINE = "ONLINE"
    PRESENCIAL = "PRESENCIAL"
    INDETERMINADO = "INDETERMINADO"


class EventStatus(StrEnum):
    CONFIRMED = "CONFIRMED"
    TENTATIVE = "TENTATIVE"
    CANCELLED = "CANCELLED"


class EventSource(StrEnum):
    LOCAL = "LOCAL"
    EXTERNAL_SHADOW = "EXTERNAL_SHADOW"


class SlotStatus(StrEnum):
    OK = "OK"
    TIGHT_BUFFER = "TIGHT_BUFFER"
    OVERLAP = "OVERLAP"


class ExternalEventInput(TypedDict):
    title: str
    start_at: str
    end_at: str
    location_type: NotRequired[LocationType | str]
    buffer_before_min: NotRequired[int]
    buffer_after_min: NotRequired[int]


class SuggestedSlot(TypedDict):
    start_at: str
    end_at: str
    start_at_local: str
    end_at_local: str


class AgendaEvent(SuggestedSlot):
    id: str
    context_id: str
    title: str
    location_type: LocationType
    buffer_before_min: int
    buffer_after_min: int
    status: EventStatus
    source: EventSource
    external_ref: str | None
    created_at: str
    updated_at: str


class AssistantPreferences(TypedDict):
    context_id: str
    default_duration_min: int
    buffer_online_min: int
    buffer_presencial_min: int
    workday_start: str
    workday_end: str
    briefing_horizon_days: int
    updated_at: str | None


class SlotConflict(SuggestedSlot):
    event_id: str | None
    external_index: int | None
    title: str
    location_type: LocationType
    status: SlotStatus
    gap_min: int
    required_buffer_min: int


class CheckSlotResult(TypedDict):
    status: SlotStatus
    conflicts: list[SlotConflict]
    gap_min: int | None
    required_buffer_min: int | None
    suggested_slots: list[SuggestedSlot]
    untrusted_external: Literal[True]
    warnings: list[str]
    db_revision: int


class AgendaMutationResult(TypedDict):
    event: AgendaEvent
    db_revision: int


class AgendaCreateResult(AgendaMutationResult):
    warnings: list[str]


class AgendaListResult(TypedDict):
    events: list[AgendaEvent]
    count: int
    db_revision: int
    warnings: list[str]
