"""Read-only v5 assistant briefing, independent of the legacy calendar briefing."""

from __future__ import annotations

import heapq
import json
import re
import sqlite3
import unicodedata
from bisect import bisect_right, insort
from dataclasses import dataclass
from datetime import date, time, timedelta
from hashlib import sha256
from typing import Literal, TypedDict

from pfo.agenda import service as agenda
from pfo.agenda.models import (
    AssistantPreferences,
    EventSource,
    EventStatus,
    LocationType,
    SlotStatus,
    SuggestedSlot,
)
from pfo.core.clock import parse_iso_date, today_in_tz
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.storage.db import get_db_revision, transaction

MAX_BRIEFING_CONFLICTS = 500

_TIMEZONE: Literal["America/Sao_Paulo"] = "America/Sao_Paulo"
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_Source = EventSource | Literal["EXTERNAL"]
_MailKind = Literal["TRUST_ASSESSMENT", "DOC_CONFLICT", "DTE_NOTICE"]


class BriefingAgendaItem(SuggestedSlot):
    id: str
    title: str
    location_type: LocationType
    status: EventStatus
    source: _Source
    untrusted_external: bool


class BriefingConflict(TypedDict):
    conflict_type: SlotStatus
    gap_min: int
    required_buffer_min: int
    event_a: str  # References to agenda_items[].id, without copying narratives per conflict.
    event_b: str


class BriefingDueItem(TypedDict):
    id: str
    kind: Literal["BILL", "CARD_INVOICE"]
    direction: str
    description: str
    category: str | None
    currency: str
    due_date: str
    scheduled_payment_date: str | None
    amount_cents: int
    paid_cents: int
    remaining_cents: int
    status: str
    overdue: bool


class BriefingMailAlert(TypedDict):
    kind: _MailKind
    ref_id: str
    message_pk: str
    severity: Literal["CRITICAL"]
    reason_codes: list[str]
    recommended_action: str
    occurred_at: str
    untrusted_external: Literal[True]


class AssistantBriefing(TypedDict):
    context_id: str
    reference_date: str
    end_date: str
    horizon_days: int
    timezone: Literal["America/Sao_Paulo"]
    db_revision: int
    agenda_items: list[BriefingAgendaItem]
    conflicts_today: list[BriefingConflict]
    bills_due_today: list[BriefingDueItem]
    mail_guard_critical: list[BriefingMailAlert]
    pending_staging_count: int
    untrusted_external: Literal[True]
    warnings: list[str]


@dataclass(frozen=True, slots=True)
class _Scheduled:
    window: agenda._Window
    item: BriefingAgendaItem


_AGENDA_SQL = """
SELECT id, title, start_at, end_at, location_type, buffer_before_min,
       buffer_after_min, status, source, external_ref
FROM agenda_events
WHERE context_id = ? AND status IN ('CONFIRMED', 'TENTATIVE') AND start_at < ? AND end_at > ?
"""


def _title_key(title: str) -> str:
    return unicodedata.normalize("NFKC", agenda._clean_external_title(title)).casefold()


def _item_key(window: agenda._Window, title: str) -> tuple[int, int, str]:
    return window.start, window.end, _title_key(title)


def _scheduled(
    window: agenda._Window, event_id: str, title: str, source: _Source, status: EventStatus
) -> _Scheduled:
    return _Scheduled(
        window,
        {
            **agenda._slot(window.start, window.end),
            "id": event_id,
            "title": title,
            "location_type": window.location,
            "status": status,
            "source": source,
            "untrusted_external": source != EventSource.LOCAL,
        },
    )


def _agenda_items(
    conn: sqlite3.Connection,
    ctx: str,
    start: int,
    stop: int,
    external: list[agenda._Busy],
) -> list[_Scheduled]:
    scheduled: list[_Scheduled] = []
    shadow_refs: set[str] = set()
    shadow_keys: set[tuple[int, int, str]] = set()
    unreferenced_shadow_keys: set[tuple[int, int, str]] = set()
    for row in conn.execute(_AGENDA_SQL, (ctx, agenda._utc_iso(stop), agenda._utc_iso(start))):
        window = agenda._Window(
            agenda._stored_second(row["start_at"]),
            agenda._stored_second(row["end_at"]),
            LocationType(row["location_type"]),
            row["buffer_before_min"],
            row["buffer_after_min"],
        )
        source = EventSource(row["source"])
        if source == EventSource.EXTERNAL_SHADOW:
            shadow_key = _item_key(window, row["title"])
            shadow_keys.add(shadow_key)
            ref = (row["external_ref"] or "").strip()
            if ref:
                shadow_refs.add(ref)
            else:
                unreferenced_shadow_keys.add(shadow_key)
        scheduled.append(
            _scheduled(
                window, agenda._stored_id(row), row["title"], source, EventStatus(row["status"])
            )
        )

    # A stable opaque external ID avoids leaking arbitrary provider references.
    # Keep distinct provider identities even when two different events have the same title and time.
    seen_external: set[str] = set()
    for event in sorted(
        external,
        key=lambda e: (
            e.window.start,
            e.window.end,
            e.external_ref or "",
            e.title,
            e.window.location,
            e.window.before,
            e.window.after,
        ),
    ):
        window = event.window
        if not (window.start < stop and window.end > start):
            continue
        match = _item_key(window, event.title)
        if event.external_ref is None:
            if match in shadow_keys:
                continue
        elif event.external_ref in shadow_refs or match in unreferenced_shadow_keys:
            continue
        identity = (
            ("ref", event.external_ref) if event.external_ref is not None else ("slot", match)
        )
        encoded = json.dumps(identity, ensure_ascii=True, separators=(",", ":")).encode()
        eid = f"ext_{sha256(encoded).hexdigest()}"
        if eid in seen_external:
            continue
        seen_external.add(eid)
        scheduled.append(_scheduled(window, eid, event.title, "EXTERNAL", EventStatus.CONFIRMED))
    return sorted(
        scheduled, key=lambda e: (e.window.start, e.window.end, e.item["source"], e.item["id"])
    )


def _conflicts(
    events: list[_Scheduled], prefs: AssistantPreferences, warnings: list[str]
) -> list[BriefingConflict]:
    """Report the first conflicts in event B then event A order, within the budget."""
    results: list[BriefingConflict] = []
    expirations: list[tuple[int, int]] = []
    active_after: set[int] = set()
    seen_ends: list[tuple[int, int]] = []
    baselines = [agenda._standard_buffer(event.window.location, prefs) for event in events]
    for index, event in enumerate(events):
        window = event.window
        baseline = baselines[index]
        # A pair can conflict because the earlier event's after-buffer still reaches
        # this start, or because the later event's before-buffer reaches a prior end.
        while expirations and expirations[0][0] <= window.start:
            _, expired = heapq.heappop(expirations)
            active_after.remove(expired)
        floor = window.start - max(baseline, window.before) * 60
        first_reachable = bisect_right(seen_ends, (floor, index))
        candidates = active_after.union(i for _, i in seen_ends[first_reachable:])
        for earlier_index in sorted(candidates):
            earlier = events[earlier_index]
            pair = agenda._pair_conflict(
                earlier.window, window, prefs, baseline=max(baselines[earlier_index], baseline)
            )
            if pair is None:  # Keep the shared classifier as the authority.
                continue
            if len(results) == MAX_BRIEFING_CONFLICTS:
                warnings.append(
                    f"Lista de conflitos truncada em {MAX_BRIEFING_CONFLICTS} pares. "
                    "Use um intervalo menor para inspecionar os demais."
                )
                return results
            status, gap, required = pair
            results.append(
                {
                    "conflict_type": status,
                    "gap_min": gap,
                    "required_buffer_min": required,
                    "event_a": earlier.item["id"],
                    "event_b": event.item["id"],
                }
            )
        expires = window.end + max(baseline, window.after) * 60
        heapq.heappush(expirations, (expires, index))
        active_after.add(index)
        insort(seen_ends, (window.end, index))
    return results


_BILLS_SQL = """
SELECT id, direction, description, category, currency, due_date,
       scheduled_payment_date, amount_cents, paid_cents, status
FROM bills
WHERE context_id = ? AND deleted_at IS NULL
  AND status IN ('PENDENTE', 'PARCIAL', 'VENCIDO')
  AND COALESCE(scheduled_payment_date, due_date) <= ?
"""

_INVOICES_SQL = """
SELECT f.id, c.name, f.due_date, f.paid_cents, f.status,
       (SELECT COALESCE(SUM(i.amount_cents), 0)
        FROM card_installments i JOIN card_purchases p ON p.id = i.purchase_id
        WHERE i.invoice_id = f.id AND i.deleted_at IS NULL AND p.deleted_at IS NULL) AS amount_cents
FROM card_invoices f
JOIN credit_cards c ON c.id = f.card_id
WHERE c.context_id = ? AND c.deleted_at IS NULL
  AND f.status IN ('ABERTA', 'FECHADA', 'VENCIDA') AND f.due_date <= ?
"""


def _due_items(
    conn: sqlite3.Connection, ctx: str, reference: str, end: str
) -> list[BriefingDueItem]:
    items: list[BriefingDueItem] = []
    for row in conn.execute(_BILLS_SQL, (ctx, end)):
        effective_due = row["scheduled_payment_date"] or row["due_date"]
        items.append(
            {
                "id": row["id"],
                "kind": "BILL",
                "direction": row["direction"],
                "description": row["description"],
                "category": row["category"],
                "currency": row["currency"],
                "due_date": row["due_date"],
                "scheduled_payment_date": row["scheduled_payment_date"],
                "amount_cents": row["amount_cents"],
                "paid_cents": row["paid_cents"],
                "remaining_cents": max(0, row["amount_cents"] - row["paid_cents"]),
                "status": row["status"],
                "overdue": effective_due < reference,
            }
        )
    for row in conn.execute(_INVOICES_SQL, (ctx, end)):
        remaining = int(row["amount_cents"]) - int(row["paid_cents"])
        if remaining > 0:
            items.append(
                {
                    "id": row["id"],
                    "kind": "CARD_INVOICE",
                    "direction": "PAYABLE",
                    "description": row["name"],
                    "category": None,
                    "currency": "BRL",
                    "due_date": row["due_date"],
                    "scheduled_payment_date": None,
                    "amount_cents": row["amount_cents"],
                    "paid_cents": row["paid_cents"],
                    "remaining_cents": remaining,
                    "status": row["status"],
                    "overdue": row["due_date"] < reference,
                }
            )
    return sorted(
        items,
        key=lambda item: (
            item["scheduled_payment_date"] or item["due_date"],
            item["id"],
            item["kind"],
        ),
    )


# Use the same append order as Mail Guard's latest-assessment view. Do not filter
# critical findings until after choosing the latest assessment for the message.
_TRUST_SQL = """
WITH latest AS (
    SELECT MAX(a.rowid) AS assessment_rowid
    FROM mail_messages m
    JOIN mail_trust_assessments a ON a.message_pk = m.message_pk
    WHERE m.profile_id = ? AND m.suppressed_locally = 0
    GROUP BY a.message_pk
)
SELECT a.assessment_id, a.message_pk, a.domain_auth, a.doc_integrity,
       a.external_confirmation, a.assessed_at
FROM latest JOIN mail_trust_assessments a ON a.rowid = latest.assessment_rowid
WHERE a.domain_auth IN ('HARD_FAIL', 'IDN_CONFUSABLE')
   OR a.doc_integrity IN ('CONFLICT_DETECTED', 'MALFORMED', 'ENCRYPTED_LOCKED')
   OR a.external_confirmation = 'BENEFICIARY_MISMATCH'
"""

_DOC_CONFLICTS_SQL = """
SELECT c.conflict_id, d.message_pk, c.created_at
FROM mail_doc_conflicts c
JOIN mail_extracted_docs d ON d.doc_id = c.incoming_doc_id AND d.profile_id = c.profile_id
WHERE c.profile_id = ? AND c.status = 'OPEN'
"""

_DTE_SQL = """
SELECT d.doc_id, d.message_pk, d.created_at
FROM mail_extracted_docs d
JOIN mail_messages m ON m.message_pk = d.message_pk AND m.profile_id = d.profile_id
WHERE d.profile_id = ? AND d.doc_type = 'DTE_NOTICE' AND m.suppressed_locally = 0
"""

_CRITICAL_REASONS = frozenset(
    {
        "HARD_FAIL",
        "IDN_CONFUSABLE",
        "CONFLICT_DETECTED",
        "MALFORMED",
        "ENCRYPTED_LOCKED",
        "BENEFICIARY_MISMATCH",
    }
)


def _alert(
    kind: _MailKind,
    ref: str,
    message: str,
    occurred_at: str,
    reasons: list[str],
    action: str,
) -> BriefingMailAlert:
    return {
        "kind": kind,
        "ref_id": ref,
        "message_pk": message,
        "occurred_at": occurred_at,
        "severity": "CRITICAL",
        "reason_codes": reasons,
        "recommended_action": action,
        "untrusted_external": True,
    }


def _mail_alerts(conn: sqlite3.Connection, ctx: str) -> list[BriefingMailAlert]:
    # Project only identifiers, timestamps and closed codes. Never select subject,
    # sender, blob location, arbitrary actions, evidence or document payloads.
    alerts: list[BriefingMailAlert] = []
    for row in conn.execute(_TRUST_SQL, (ctx,)):
        reasons = [
            row[field]
            for field in ("domain_auth", "doc_integrity", "external_confirmation")
            if row[field] in _CRITICAL_REASONS
        ]
        action = (
            "verify-payment-instrument" if "BENEFICIARY_MISMATCH" in reasons else "manual-triage"
        )
        alerts.append(
            _alert(
                "TRUST_ASSESSMENT",
                row["assessment_id"],
                row["message_pk"],
                row["assessed_at"],
                reasons,
                action,
            )
        )
    for row in conn.execute(_DOC_CONFLICTS_SQL, (ctx,)):
        alerts.append(
            _alert(
                "DOC_CONFLICT",
                row["conflict_id"],
                row["message_pk"],
                row["created_at"],
                ["CONFLICT_DETECTED"],
                "manual-triage",
            )
        )
    for row in conn.execute(_DTE_SQL, (ctx,)):
        alerts.append(
            _alert(
                "DTE_NOTICE",
                row["doc_id"],
                row["message_pk"],
                row["created_at"],
                ["DTE_NOTICE"],
                "verify-official-portal",
            )
        )
    alerts.sort(key=lambda a: (a["kind"], a["ref_id"], a["message_pk"]))
    alerts.sort(key=lambda a: a["occurred_at"], reverse=True)
    return alerts


def _pending_staging(conn: sqlite3.Connection, ctx: str) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*) FROM staging_drafts
        WHERE context_id = ? AND status = 'PENDENTE_CONFIRMACAO'
          AND NOT EXISTS (
              SELECT 1 FROM import_dedup_ledger i
              WHERE i.staging_draft_id = staging_drafts.id AND i.status <> 'ACTIVE'
          )
        """,
        (ctx,),
    ).fetchone()
    return int(row[0])


def _date(value: str | None) -> date:
    if value is None:
        return today_in_tz(_TIMEZONE)
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise PfoError("VALIDATION_ERROR", "Informe reference_date no formato YYYY-MM-DD.")
    return parse_iso_date(value, field_name="reference_date")


def _horizon(days: int) -> int:
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 31:
        raise PfoError("VALIDATION_ERROR", "O horizonte deve ser um inteiro de 1 a 31 dias.")
    return days


def build_assistant_briefing(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    reference_date: str | None = None,
    external_events: object = None,
    horizon_days: int | None = None,
) -> AssistantBriefing:
    """Read one local snapshot. External events are never stored or acted on."""
    reference = _date(reference_date)
    warnings: list[str] = []
    external = agenda._external_events(external_events, warnings, allow_external_ref=True)
    with transaction(conn):
        ctx = require_active_context(conn, context_id)
        prefs = agenda._preferences(conn, ctx)
        days = _horizon(prefs["briefing_horizon_days"] if horizon_days is None else horizon_days)
        try:
            # The next local midnight is exclusive. This includes 23:59:59 and
            # uses the offset at each boundary rather than assuming a 24h UTC day.
            exclusive_day = reference + timedelta(days=days)
            end_date = (exclusive_day - timedelta(days=1)).isoformat()
            start = agenda._work_boundary(reference, time.min)
            stop = agenda._work_boundary(exclusive_day, time.min)
        except (ValueError, OverflowError) as exc:
            raise PfoError(
                "VALIDATION_ERROR", "A janela ultrapassa as datas representáveis."
            ) from exc

        events = _agenda_items(conn, ctx, start, stop, external)
        return {
            "context_id": ctx,
            "reference_date": reference.isoformat(),
            "end_date": end_date,
            "horizon_days": days,
            "timezone": _TIMEZONE,
            "db_revision": get_db_revision(conn),
            "agenda_items": [e.item for e in events],
            "conflicts_today": _conflicts(events, prefs, warnings),
            "bills_due_today": _due_items(conn, ctx, reference.isoformat(), end_date),
            "mail_guard_critical": _mail_alerts(conn, ctx),
            "pending_staging_count": _pending_staging(conn, ctx),
            "untrusted_external": True,
            "warnings": warnings,
        }
