"""Headless Financial Reports & WhatsApp-ready Summaries (FR-014, BR-001, BR-007, NFR-001).

All monetary figures are exact integer cents (*_cents) formatted via format_brl; zero floats.
No numbers are ever invented or estimated in summary text.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any

from pfo.core.contexts import get_active_contexts, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import format_brl
from pfo.finance.accounts import list_accounts
from pfo.finance.bills import list_bills
from pfo.finance.cards import list_cards
from pfo.finance.forecast import (
    _resolve_reference_date,
    _validate_days,
    compute_forecast,
)
from pfo.finance.invoices import list_invoices


def _summarize_bill_group(items: list[dict[str, Any]]) -> dict[str, Any]:
    payable_cents = sum(
        int(b["remaining_cents"]) for b in items if str(b["direction"]) == "PAYABLE"
    )
    receivable_cents = sum(
        int(b["remaining_cents"]) for b in items if str(b["direction"]) == "RECEIVABLE"
    )
    total_remaining = payable_cents + receivable_cents
    unscheduled_count = sum(1 for b in items if str(b["effective_status"]) == "VENCIDO")
    rescheduled_count = sum(1 for b in items if str(b["effective_status"]) == "VENCIDO_PROGRAMADO")
    return {
        "count": len(items),
        "unscheduled_count": unscheduled_count,
        "rescheduled_count": rescheduled_count,
        "total_payable_cents": payable_cents,
        "total_payable_brl": format_brl(payable_cents),
        "total_receivable_cents": receivable_cents,
        "total_receivable_brl": format_brl(receivable_cents),
        "total_remaining_cents": total_remaining,
        "total_remaining_brl": format_brl(total_remaining),
        "items": items,
    }


def _collect_single_context_sections(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    days: int,
    ref_date: date,
) -> dict[str, Any]:
    end_iso = (ref_date + timedelta(days=days)).isoformat()

    acc_data = list_accounts(conn, context_id=context_id)
    accounts_section: dict[str, Any] = {
        "count": len(acc_data["accounts"]),
        "total_balance_cents": int(acc_data["total_balance_cents"]),
        "total_balance_brl": str(acc_data["total_balance_brl"]),
        "items": list(acc_data["accounts"]),
    }

    bills_data = list_bills(conn, context_id=context_id, reference_date=ref_date)
    overdue_items: list[dict[str, Any]] = []
    upcoming_items: list[dict[str, Any]] = []
    for bill in bills_data["bills"]:
        if str(bill["status"]) in ("PAGO", "CANCELADO"):
            continue
        if int(bill["remaining_cents"]) <= 0:
            continue
        eff = str(bill["effective_status"])
        eff_date = str(bill["scheduled_payment_date"] or bill["due_date"])
        if eff in ("VENCIDO", "VENCIDO_PROGRAMADO"):
            overdue_items.append(bill)
        elif eff_date <= end_iso:
            upcoming_items.append(bill)

    overdue_section = _summarize_bill_group(overdue_items)
    upcoming_section = _summarize_bill_group(upcoming_items)

    cards_data = list_cards(conn, context_id=context_id)
    cards_section: dict[str, Any] = {
        "count": len(cards_data["cards"]),
        "total_limit_cents": int(cards_data["total_limit_cents"]),
        "total_limit_brl": str(cards_data["total_limit_brl"]),
        "total_committed_cents": int(cards_data["total_committed_cents"]),
        "total_committed_brl": str(cards_data["total_committed_brl"]),
        "total_available_cents": int(cards_data["total_available_cents"]),
        "total_available_brl": str(cards_data["total_available_brl"]),
        "items": list(cards_data["cards"]),
    }

    inv_data = list_invoices(conn, context_id=context_id, reference_date=ref_date)
    open_inv_items = [inv for inv in inv_data["invoices"] if int(inv["remaining_cents"]) > 0]
    open_inv_total = sum(int(inv["total_cents"]) for inv in open_inv_items)
    open_inv_paid = sum(int(inv["paid_cents"]) for inv in open_inv_items)
    open_inv_rem = sum(int(inv["remaining_cents"]) for inv in open_inv_items)
    open_invoices_section: dict[str, Any] = {
        "count": len(open_inv_items),
        "total_amount_cents": open_inv_total,
        "total_amount_brl": format_brl(open_inv_total),
        "total_paid_cents": open_inv_paid,
        "total_paid_brl": format_brl(open_inv_paid),
        "total_remaining_cents": open_inv_rem,
        "total_remaining_brl": format_brl(open_inv_rem),
        "items": open_inv_items,
    }

    forecast_section = compute_forecast(
        conn,
        context_id=context_id,
        days=days,
        reference_date=ref_date,
    )

    return {
        "context_id": context_id,
        "reference_date": ref_date.isoformat(),
        "days": days,
        "accounts": accounts_section,
        "overdue_bills": overdue_section,
        "upcoming_bills": upcoming_section,
        "cards": cards_section,
        "open_invoices": open_invoices_section,
        "forecast": forecast_section,
    }


def _format_whatsapp_summary(
    *,
    context_label: str,
    reference_date_iso: str,
    days: int,
    accounts: dict[str, Any],
    overdue_bills: dict[str, Any],
    upcoming_bills: dict[str, Any],
    cards: dict[str, Any],
    open_invoices: dict[str, Any],
    forecast: dict[str, Any],
    by_context: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Render a clean, structured WhatsApp-ready summary strictly from deterministic data."""
    lines: list[str] = [
        f"*Resumo Financeiro ({context_label}) — {reference_date_iso} | Horizonte {days}d*",
        "",
        f"*Contas e Saldos* ({accounts['count']}): {accounts['total_balance_brl']}",
    ]

    for acc in accounts["items"]:
        lines.append(f"- [{acc['context_id']}] {acc['name']}: {acc['current_balance_brl']}")
    if not accounts["items"]:
        lines.append("- Nenhuma conta ativa.")

    lines.append("")
    lines.append(
        f"*Contas Vencidas* ({overdue_bills['count']}): "
        f"A pagar {overdue_bills['total_payable_brl']} | "
        f"A receber {overdue_bills['total_receivable_brl']}"
    )
    if overdue_bills["rescheduled_count"] > 0:
        lines.append(f"- Reprogramadas (VENCIDO_PROGRAMADO): {overdue_bills['rescheduled_count']}")
    for b in overdue_bills["items"][:5]:
        sched_note = (
            f" -> prog. {b['scheduled_payment_date']}"
            if b["effective_status"] == "VENCIDO_PROGRAMADO"
            else ""
        )
        lines.append(
            f"- [{b['effective_status']}] {b['description']}: "
            f"{b['remaining_brl']} (venc. {b['due_date']}{sched_note})"
        )

    lines.append("")
    lines.append(
        f"*Contas a Vencer ({days}d)* ({upcoming_bills['count']}): "
        f"A pagar {upcoming_bills['total_payable_brl']} | "
        f"A receber {upcoming_bills['total_receivable_brl']}"
    )
    for b in upcoming_bills["items"][:5]:
        lines.append(
            f"- [{b['direction']}] {b['description']}: {b['remaining_brl']} (venc. {b['due_date']})"
        )

    lines.append("")
    lines.append(
        f"*Cartões de Crédito* ({cards['count']}): "
        f"Disponível {cards['total_available_brl']} / "
        f"Limite {cards['total_limit_brl']} "
        f"(Comprometido {cards['total_committed_brl']})"
    )
    for card in cards["items"]:
        lines.append(
            f"- [{card['context_id']}] {card['name']}: "
            f"disp. {card['limit_available_brl']} / lim. {card['limit_total_brl']}"
        )

    lines.append("")
    lines.append(
        f"*Faturas em Aberto* ({open_invoices['count']}): {open_invoices['total_remaining_brl']}"
    )
    for inv in open_invoices["items"][:5]:
        lines.append(
            f"- {inv['card_name']} ({inv['reference_month']}): "
            f"{inv['remaining_brl']} (venc. {inv['due_date']}, {inv['status']})"
        )

    cov = forecast["liquid_reserve_coverage"]
    deficit_days = forecast["deficit_days"]
    lines.append("")
    lines.append(
        f"*Forecast ({days}d)*: "
        f"Início {forecast['start_balance_brl']} -> Fim {forecast['end_balance_brl']}"
    )
    if deficit_days:
        first_def = deficit_days[0]
        lines.append(
            f"- ALERTA DE FURO: {len(deficit_days)} dia(s) negativo(s); "
            f"1o furo em {first_def['date']} (D+{first_def['day_index']}): {first_def['deficit_brl']}; "
            f"pior déficit: {cov['max_deficit_brl']}"
        )
    else:
        lines.append("- Fluxo positivo em todos os dias da janela.")

    if cov["max_deficit_cents"] > 0:
        status_cov = (
            "COBRE o pior déficit"
            if cov["covers_worst_deficit"]
            else (f"NÃO cobre (faltam {cov['uncovered_gap_brl']})")
        )
        lines.append(f"- Reserva Líquida D+0/D+1: {cov['liquid_d0_d1_net_brl']} ({status_cov})")
    else:
        lines.append(f"- Reserva Líquida D+0/D+1: {cov['liquid_d0_d1_net_brl']}")

    if by_context is not None:
        lines.append("")
        lines.append("*Separação por Contexto*")
        for ctx_id, ctx_summary in by_context.items():
            ctx_fc = ctx_summary["forecast"]
            lines.append(
                f"- {ctx_id}: Saldo {ctx_summary['accounts']['total_balance_brl']} -> "
                f"Fim {days}d {ctx_fc['end_balance_brl']} "
                f"(dias em déficit: {len(ctx_fc['deficit_days'])})"
            )

    return "\n".join(lines)


def generate_finance_summary(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    days: int = 30,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    """Generate consolidated headless financial summary + WhatsApp text (FR-014).

    Supports 'PF', 'PJ', and consolidated 'ALL' (only active contexts, always with
    separated 'by_context' breakdown).
    """
    validated_days = _validate_days(days)
    ctx_raw = context_id.strip().upper() if isinstance(context_id, str) else ""
    if not ctx_raw:
        raise PfoError(
            "VALIDATION_ERROR",
            "Contexto inválido. Use 'PF', 'PJ' ou 'ALL'.",
            details={"context_id": context_id},
        )
    ref_date = _resolve_reference_date(conn, reference_date)

    if ctx_raw != "ALL":
        ctx = require_active_context(conn, ctx_raw)
        summary = _collect_single_context_sections(
            conn,
            context_id=ctx,
            days=validated_days,
            ref_date=ref_date,
        )
        summary["whatsapp_summary_text"] = _format_whatsapp_summary(
            context_label=ctx,
            reference_date_iso=ref_date.isoformat(),
            days=validated_days,
            accounts=summary["accounts"],
            overdue_bills=summary["overdue_bills"],
            upcoming_bills=summary["upcoming_bills"],
            cards=summary["cards"],
            open_invoices=summary["open_invoices"],
            forecast=summary["forecast"],
        )
        return summary

    active_contexts = get_active_contexts(conn)
    if not active_contexts:
        raise PfoError(
            "CONTEXT_INACTIVE",
            "Nenhum contexto ativo (PF/PJ) encontrado para gerar resumo consolidado.",
            details={"context_id": "ALL"},
        )

    by_context: dict[str, dict[str, Any]] = {}
    for ctx in active_contexts:
        sec = _collect_single_context_sections(
            conn,
            context_id=ctx,
            days=validated_days,
            ref_date=ref_date,
        )
        sec["whatsapp_summary_text"] = _format_whatsapp_summary(
            context_label=ctx,
            reference_date_iso=ref_date.isoformat(),
            days=validated_days,
            accounts=sec["accounts"],
            overdue_bills=sec["overdue_bills"],
            upcoming_bills=sec["upcoming_bills"],
            cards=sec["cards"],
            open_invoices=sec["open_invoices"],
            forecast=sec["forecast"],
        )
        by_context[ctx] = sec

    all_accounts_items: list[dict[str, Any]] = []
    all_overdue_items: list[dict[str, Any]] = []
    all_upcoming_items: list[dict[str, Any]] = []
    all_cards_items: list[dict[str, Any]] = []
    all_open_inv_items: list[dict[str, Any]] = []

    for sec in by_context.values():
        all_accounts_items.extend(sec["accounts"]["items"])
        all_overdue_items.extend(sec["overdue_bills"]["items"])
        all_upcoming_items.extend(sec["upcoming_bills"]["items"])
        all_cards_items.extend(sec["cards"]["items"])
        all_open_inv_items.extend(sec["open_invoices"]["items"])

    total_acc_bal = sum(int(a["current_balance_cents"]) for a in all_accounts_items)
    accounts_section: dict[str, Any] = {
        "count": len(all_accounts_items),
        "total_balance_cents": total_acc_bal,
        "total_balance_brl": format_brl(total_acc_bal),
        "items": all_accounts_items,
    }

    overdue_section = _summarize_bill_group(all_overdue_items)
    upcoming_section = _summarize_bill_group(all_upcoming_items)

    total_limit = sum(int(c["limit_total_cents"]) for c in all_cards_items)
    total_committed = sum(int(c["committed_cents"]) for c in all_cards_items)
    total_available = sum(int(c["limit_available_cents"]) for c in all_cards_items)
    cards_section: dict[str, Any] = {
        "count": len(all_cards_items),
        "total_limit_cents": total_limit,
        "total_limit_brl": format_brl(total_limit),
        "total_committed_cents": total_committed,
        "total_committed_brl": format_brl(total_committed),
        "total_available_cents": total_available,
        "total_available_brl": format_brl(total_available),
        "items": all_cards_items,
    }

    total_inv_amt = sum(int(inv["total_cents"]) for inv in all_open_inv_items)
    total_inv_paid = sum(int(inv["paid_cents"]) for inv in all_open_inv_items)
    total_inv_rem = sum(int(inv["remaining_cents"]) for inv in all_open_inv_items)
    open_invoices_section: dict[str, Any] = {
        "count": len(all_open_inv_items),
        "total_amount_cents": total_inv_amt,
        "total_amount_brl": format_brl(total_inv_amt),
        "total_paid_cents": total_inv_paid,
        "total_paid_brl": format_brl(total_inv_paid),
        "total_remaining_cents": total_inv_rem,
        "total_remaining_brl": format_brl(total_inv_rem),
        "items": all_open_inv_items,
    }

    forecast_all = compute_forecast(
        conn,
        context_id="ALL",
        days=validated_days,
        reference_date=ref_date,
    )

    whatsapp_text = _format_whatsapp_summary(
        context_label=f"ALL: {'+'.join(active_contexts)}",
        reference_date_iso=ref_date.isoformat(),
        days=validated_days,
        accounts=accounts_section,
        overdue_bills=overdue_section,
        upcoming_bills=upcoming_section,
        cards=cards_section,
        open_invoices=open_invoices_section,
        forecast=forecast_all,
        by_context=by_context,
    )

    return {
        "context_id": "ALL",
        "active_contexts": active_contexts,
        "reference_date": ref_date.isoformat(),
        "days": validated_days,
        "accounts": accounts_section,
        "overdue_bills": overdue_section,
        "upcoming_bills": upcoming_section,
        "cards": cards_section,
        "open_invoices": open_invoices_section,
        "forecast": forecast_all,
        "by_context": by_context,
        "whatsapp_summary_text": whatsapp_text,
    }
