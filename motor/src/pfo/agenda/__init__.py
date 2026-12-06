"""Agenda Core & Idempotent External Calendar Reconciler (FR-028, FR-029, FR-030)."""

from pfo.agenda.alerts_bridge import sync_financial_alerts
from pfo.agenda.briefing import generate_briefing
from pfo.agenda.events import (
    compute_sync_hash,
    create_event,
    delete_event,
    detect_conflicts,
    get_event,
    list_events,
    update_event,
)
from pfo.agenda.reconciler import mark_events_synced, reconcile_calendar

__all__ = [
    "compute_sync_hash",
    "create_event",
    "delete_event",
    "detect_conflicts",
    "generate_briefing",
    "get_event",
    "list_events",
    "mark_events_synced",
    "reconcile_calendar",
    "sync_financial_alerts",
    "update_event",
]
