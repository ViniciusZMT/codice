"""Read-only daily and weekly briefing in the Titular's timezone (FR-033)."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Any

from pfo.agenda.alerts_bridge import _FINANCIAL_SOURCES, _pending_obligations, _reference_day
from pfo.agenda.events import list_events
from pfo.core.clock import format_utc_iso, parse_utc_iso, validate_iana_timezone
from pfo.core.contexts import get_active_contexts, get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import format_brl
from pfo.finance.forecast import compute_forecast
from pfo.storage.db import transaction


def _single_line(value: str) -> str:
    return " ".join(value.split())


def generate_briefing(
    conn: sqlite3.Connection,
    *,
    period: str = "daily",
    context_id: str | None = None,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    """Summarize local commitments, unpaid obligations and forecast deficits."""
    if period not in ("daily", "weekly"):
        raise PfoError("VALIDATION_ERROR", "'period' deve ser 'daily' ou 'weekly'.")

    with transaction(conn):
        timezone = get_timezone(conn)
        tz = validate_iana_timezone(timezone)
        start = _reference_day(timezone, reference_date)
        end = start + timedelta(days=0 if period == "daily" else 6)
        start_iso = start.isoformat()
        end_iso = end.isoformat()
        start_utc = format_utc_iso(datetime.combine(start, time.min, tzinfo=tz))
        contexts = (
            get_active_contexts(conn)
            if context_id is None or context_id.strip().upper() == "ALL"
            else [require_active_context(conn, context_id)]
        )

        calendar = list_events(conn, context_id=context_id, start_from=start_iso, end_until=end_iso)
        events: list[dict[str, Any]] = [
            {
                "id": item["id"],
                "context_id": item["context_id"],
                "title": item["title"],
                "start_at_local": parse_utc_iso(item["start_at"]).astimezone(tz).isoformat(),
                "end_at_local": parse_utc_iso(item["end_at"]).astimezone(tz).isoformat(),
            }
            for item in calendar["events"]
            if item["source_type"] not in _FINANCIAL_SOURCES and item["end_at"] > start_utc
        ]
        bills: list[dict[str, Any]] = []
        deficits: list[dict[str, Any]] = []
        for ctx in contexts:
            for item in _pending_obligations(conn, ctx, end, include_original_due=True):
                bills.append(
                    {
                        "context_id": ctx,
                        "source_type": item.source_type,
                        "source_id": item.source_id,
                        "description": item.title,
                        "due_date": item.original_due.isoformat(),
                        "scheduled_for": item.due.isoformat()
                        if item.due != item.original_due
                        else None,
                        "overdue": item.original_due < start,
                        "remaining_cents": item.remaining_cents,
                        "remaining_brl": format_brl(item.remaining_cents),
                    }
                )
            forecast = compute_forecast(conn, context_id=ctx, days=30, reference_date=start)
            deficits.extend(
                {"context_id": ctx, **item}
                for item in forecast["deficit_days"]
                if item["date"] <= end_iso
            )

    bills.sort(key=lambda item: (item["due_date"], item["context_id"], item["source_id"]))
    deficits.sort(key=lambda item: (item["date"], item["context_id"]))
    title = f"Briefing diário — {start:%d/%m/%Y}"
    if period == "weekly":
        title = f"Briefing semanal — {start:%d/%m/%Y} a {end:%d/%m/%Y}"
    lines = [f"*{title}*", "", "*Compromissos*"]
    lines.extend(
        f"• {datetime.fromisoformat(event['start_at_local']):%d/%m %H:%M} "
        f"[{event['context_id']}] {_single_line(event['title'])}"
        for event in events
    )
    if not events:
        lines.append("Nenhum compromisso na janela.")
    lines.extend(["", "*Contas, faturas e parcelas pendentes*"])
    for bill in bills:
        label = "vencida" if bill["overdue"] else "a vencer"
        due = date.fromisoformat(bill["due_date"])
        if bill["scheduled_for"]:
            scheduled = date.fromisoformat(bill["scheduled_for"])
            label += f", pagamento programado para {scheduled:%d/%m}"
        lines.append(
            f"• {due:%d/%m} [{bill['context_id']}] {_single_line(bill['description'])}"
            f" — {bill['remaining_brl']} ({label})"
        )
    if not bills:
        lines.append("Nenhum vencimento pendente na janela.")
    lines.extend(["", "*Furo de caixa previsto*"])
    lines.extend(
        f"• {date.fromisoformat(item['date']):%d/%m} [{item['context_id']}] {item['deficit_brl']}"
        for item in deficits
    )
    if not deficits:
        lines.append("Nenhum furo de caixa previsto na janela.")

    return {
        "period": period,
        "reference_date": start_iso,
        "end_date": end_iso,
        "timezone": timezone,
        "contexts": contexts,
        "events": events,
        "bills": bills,
        "deficit_alerts": deficits,
        "briefing_text": "\n".join(lines),
    }
