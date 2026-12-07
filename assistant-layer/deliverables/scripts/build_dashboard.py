#!/usr/bin/env python3
"""Render one offline PFO report with Python's standard library."""

from __future__ import annotations

import argparse
import html
import json
import shutil
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile

from dashboard_data import collect_demo, collect_live, snapshot_engine

MODES = ("leigo", "empresarial", "profissional", "dre-indicadores", "analise-geral", "investimentos")
ALIASES = {"pf": "leigo", "pj": "empresarial"}
PROFILES = {"PF": "Pessoal", "PJ": "Empresa"}
COMPLIANCE = (
    "Leitura matemática determinística sobre os dados e metas cadastradas pelo Titular. "
    "Não constitui recomendação de ativos, consultoria de investimentos (CVM 19/20) nem substitui contador."
)
MONTHS = ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez")
FULL_MONTHS = ("janeiro", "fevereiro", "março", "abril", "maio", "junho",
               "julho", "agosto", "setembro", "outubro", "novembro", "dezembro")
CSS = """
:root {
  color-scheme:light; --bg:#f6f5f2; --paper:#fff; --line:#e5e5e0; --ink:#172420;
  --quiet:#3c4943; --pf:#0f766e; --pj:#1d4ed8; --exec:#6d28d9;
  --good:#086449; --good-bar:#10b981; --warn:#844300; --warn-bar:#d97706;
  --risk:#a72121; --risk-bar:#dc2626; --pf-tint:#e7f3ef; --pj-tint:#edf2ff;
  --exec-tint:#f2ebfc; --warn-tint:#fff3df; --risk-tint:#fdeded; --track:#ebefec;
}
*, *::before, *::after { box-sizing:border-box }
body { margin:0; background:var(--bg); color:var(--ink); font:15px/22px Inter,system-ui,sans-serif }
figure,p,h1,h2,h3,dl,dd,ul,ol { margin:0 }
h1 { font-size:48px; line-height:54px; font-weight:600; letter-spacing:-.025em; overflow-wrap:break-word }
h2 { font-size:22px; line-height:29px; font-weight:600 }
h3 { font-size:17px; line-height:24px; font-weight:600 }
.wrap { max-width:1440px; margin:auto; padding:40px 56px; display:grid; gap:20px }
.report-header,.stack { display:grid; gap:8px; min-width:0 }
.report-header { padding-block:4px }
.headline,.legend,.axis { display:flex; align-items:center; flex-wrap:wrap; gap:8px }
.headline { justify-content:space-between }
.eyebrow,.pill { font-size:12px; line-height:17px; font-weight:600 }
.pill { display:inline-block; padding:4px 12px; border-radius:8px; background:var(--tint,var(--track)); color:var(--tone,var(--quiet)) }
.caption,figcaption,footer { color:var(--quiet); font-size:13px; line-height:19px }
.subtitle { color:var(--quiet) }
.grid { display:grid; gap:16px; align-items:start; min-width:0 }
.grid.two { grid-template-columns:repeat(2,minmax(0,1fr)) }
.grid.three { grid-template-columns:repeat(3,minmax(0,1fr)) }
.grid.four { grid-template-columns:repeat(4,minmax(0,1fr)) }
.card,.kpi,.banner { background:var(--paper); border:1px solid var(--line); border-radius:16px; min-width:0 }
.card { display:grid; gap:16px; padding:24px }
.card.context { border-color:var(--tone); }
.card-header { display:grid; gap:4px }
.kpi { padding:20px; display:grid; gap:8px; align-self:stretch }
.kpi::before { content:""; width:24px; border-top:3px solid var(--tone,var(--exec)); display:block }
.value,.num { font-variant-numeric:tabular-nums; font-family:"IBM Plex Mono",ui-monospace,monospace; font-weight:500 }
.value { color:var(--tone,var(--ink)); font-size:28px; line-height:35px; overflow-wrap:anywhere }
.num { font-size:13px; line-height:20px; text-align:right; color:var(--tone,var(--ink)); overflow-wrap:anywhere }
.line { display:flex; align-items:baseline; justify-content:space-between; gap:8px; min-width:0; font-size:14px; line-height:20px }
.line > :first-child { min-width:0; overflow-wrap:anywhere }
.line .num { flex:0 1 auto; max-width:67% }
.line small { display:block; font-size:13px; line-height:19px }
.group { display:grid; gap:8px }
.banner { display:grid; gap:4px; padding:16px 20px; border-radius:12px; background:var(--tint,var(--paper)) }
.note { padding:8px 12px; border-radius:8px; background:var(--tint,var(--track)); color:var(--tone,var(--quiet)); font-size:14px; line-height:20px }
.tone { color:var(--tone,var(--quiet)) }
.pf { --tone:var(--pf); --tint:var(--pf-tint); --bar:var(--pf) }
.pj { --tone:var(--pj); --tint:var(--pj-tint); --bar:var(--pj) }
.exec { --tone:var(--exec); --tint:var(--exec-tint); --bar:var(--exec) }
.good { --tone:var(--good); --tint:var(--pf-tint); --bar:var(--good-bar) }
.warn { --tone:var(--warn); --tint:var(--warn-tint); --bar:var(--warn-bar) }
.risk { --tone:var(--risk); --tint:var(--risk-tint); --bar:var(--risk-bar) }
.neutral { --tone:var(--quiet); --tint:var(--track) }
.bar,.spark { display:block; width:100%; overflow:visible }
.bar { height:8px; border-radius:4px; overflow:hidden; background:var(--track) }
.spark { height:92px; color:var(--tone); }
.axis { justify-content:space-between; gap:4px; font-size:12px; line-height:17px }
.track { fill:var(--track) }
.fill { fill:var(--bar,var(--pf)) }
.band { fill:var(--exec-tint); stroke:var(--exec); stroke-width:.25; stroke-dasharray:1 1 }
.target { stroke:var(--ink); vector-effect:non-scaling-stroke }
.zero { stroke:#a9b4ae; stroke-width:1; stroke-dasharray:4 4; vector-effect:non-scaling-stroke }
.curve { stroke:currentColor; stroke-width:2.5; fill:none; stroke-linejoin:round; stroke-linecap:round; vector-effect:non-scaling-stroke }
.dot { fill:var(--risk-bar) }
hr { width:100%; border:0; border-top:1px solid var(--line); margin:0 }
.plain { padding:0; list-style:none; display:grid; gap:12px }
.plain > li + li { border-top:1px solid var(--line); padding-top:12px }
footer { border-top:1px solid var(--line); padding-top:12px }
@media (max-width:850px) {
  .wrap { padding:24px 20px; gap:16px }
  h1 { font-size:34px; line-height:39px }
  .grid.two,.grid.three,.grid.four { grid-template-columns:minmax(0,1fr) }
  .value { font-size:22px; line-height:28px }
  .headline { justify-content:flex-start }
  [data-mode="leigo"] .headline,[data-mode="empresarial"] .headline { justify-content:space-between }
}
@page { size:A4 portrait; margin:12mm }
@media print {
  :root { --bg:#fff }
  body { background:#fff; print-color-adjust:exact; -webkit-print-color-adjust:exact }
  .wrap { max-width:none; padding:0; display:block }
  .wrap > * { margin-bottom:12px }
  .grid.two,.grid.three,.grid.four { display:block }
  .grid > * + * { margin-top:12px }
  .card,.kpi,.banner,figure,footer { break-inside:avoid }
  h1,h2,h3 { break-after:avoid }
  .card,.kpi { padding:16px }
  h1 { font-size:28px; line-height:34px }
  .value { font-size:21px; line-height:27px }
  .bar { box-shadow:inset 0 0 0 1px #a9b4ae }
  .curve { stroke:#34443d }
  .dot { stroke:#5a2525; stroke-width:1 }
}
"""


def esc(value):
    return html.escape(str(value), quote=True)


def money(cents):
    if not isinstance(cents, int) or isinstance(cents, bool):
        return "Indisponível"
    whole, fraction = divmod(abs(cents), 100)
    formatted = f"{whole:,}".replace(",", ".")
    return f'{"−" if cents < 0 else ""}R$ {formatted},{fraction:02d}'


def number(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def ratio(numerator, denominator, scale=100):
    n, d = number(numerator), number(denominator)
    return n * scale / d if n is not None and d is not None and d > 0 else None


def pct(value):
    value = number(value)
    if value is None:
        return "Indisponível"
    return f"{value:.1f}".removesuffix(".0").replace(".", ",") + "%"


def short_date(value, *, full=False):
    try:
        day = date.fromisoformat(str(value)[:10])
        return f"{day.day} de {FULL_MONTHS[day.month-1]}" if full else f"{day.day:02d} {MONTHS[day.month-1]}"
    except ValueError:
        return "data indisponível"


def human(value):
    return str(value).replace("_", " ").lower().capitalize()


def unavailable(text="Dados indisponíveis para este período."):
    return f'<p class="caption">{esc(text)}</p>'


def pill(label, tone="neutral"):
    return f'<span class="pill {tone}">{esc(label)}</span>'


def note(label, tone="neutral"):
    return f'<p class="note {tone}">{esc(label)}</p>'


def line(label, value, hint="", tone=""):
    detail = f'<small class="caption">{esc(hint)}</small>' if hint else ""
    return f'<div class="line"><span>{esc(label)}{detail}</span><span class="num {tone}">{esc(value)}</span></div>'


def group(parts):
    return f'<div class="group">{"".join(parts)}</div>'


def listing(parts):
    return '<ul class="plain">' + ''.join(f'<li>{p}</li>' for p in parts) + '</ul>'


def card(title, content, subtitle="", context=""):
    detail = f'<p class="caption">{esc(subtitle)}</p>' if subtitle else ""
    return (f'<section class="card{" context " + context if context else ""}">'
            f'<div class="card-header"><h2>{esc(title)}</h2>{detail}</div>{content}</section>')


def kpi(label, value, detail, tone):
    return (f'<div class="kpi {tone}"><p class="caption">{esc(label)}</p>'
            f'<strong class="value">{esc(value)}</strong><p class="caption">{esc(detail)}</p></div>')


def grid(parts, columns):
    return f'<div class="grid {columns}">{"".join(parts)}</div>'


def bar(value, tone, label, band=None, target=None):
    def bounded(item):
        return max(Decimal(0), min(Decimal(100), number(item) or Decimal(0)))

    extent = bounded(value)
    shapes = '<rect class="track" width="100" height="8"/>'
    if band:
        low, high = map(bounded, band)
        shapes += f'<rect class="band" x="{low:.2f}" width="{max(0, high-low):.2f}" height="8"/>'
    shapes += f'<rect class="fill" width="{extent:.2f}" height="{4 if band else 8}" y="{2 if band else 0}"/>'
    if target is not None:
        goal = bounded(target)
        shapes += f'<path class="target" d="M{goal:.2f} 0v8"/>'
    return (f'<svg class="bar {tone}" viewBox="0 0 100 8" preserveAspectRatio="none"'
            f' role="img" aria-label="{esc(label)}">{shapes}</svg>')


def forecast_values(data):
    forecast = data.get("forecast") or {}
    deficit_days = forecast.get("deficit_days") or []
    first = deficit_days[0] if deficit_days else None
    return forecast.get("end_balance_cents"), first if isinstance(first, dict) else None


def projection(data):
    forecast = data.get("forecast") or {}
    amount, first = forecast_values(data)
    if amount is None:
        return "Projeção indisponível.", "neutral"
    if first:
        return f'Furo de caixa previsto em {short_date(first.get("date"))}.', "risk"
    if amount < 0:
        return "Furo de caixa previsto no fim do período.", "risk"
    return "Caixa projetado sem saldo negativo no período.", "good"


def spark(data, tone):
    forecast = data.get("forecast") or {}
    values = [row.get("end_balance_cents") for row in forecast.get("daily_series", [])]
    values.insert(0, forecast.get("start_balance_cents"))
    if len(values) < 2 or any(not isinstance(item, int) for item in values):
        return unavailable("Curva de caixa indisponível.")
    low, high = min(0, *values), max(0, *values)
    def y(value):
        return 46 if high == low else 8 + 76 * (high - value) / (high - low)
    x = [6 + 588 * i / (len(values) - 1) for i in range(len(values))]
    points = " ".join(f"{xi:.3f},{y(value):.3f}" for xi, value in zip(x, values))
    negative = next((i for i, item in enumerate(values) if item < 0), None)
    dots = "" if negative is None else (
        f'<circle class="dot" cx="{x[negative]:.3f}" cy="{y(values[negative]):.3f}" r="3.5"/>'
    )
    return (f'<figure><svg class="spark {tone}" viewBox="0 0 600 92" preserveAspectRatio="none"'
            f' role="img" aria-label="Projeção de caixa em 60 dias, de {esc(money(values[0]))}'
            f' a {esc(money(values[-1]))}"><path class="zero" d="M6 {y(0):.3f}H594"/>'
            f'<polyline class="curve" points="{points}"/>{dots}</svg>'
            '<figcaption class="axis"><span>Hoje</span><span>Linha tracejada: R$ 0,00</span>'
            '<span>Dia 60</span></figcaption></figure>')

def envelope_rows(data):
    return data.get("envelopes")


def envelope_share(item):
    value = number(item.get("utilization_percent"))
    return value if value is not None else ratio(item.get("spent_cents"), item.get("effective_limit_cents"))


def envelope_alerts(data):
    entries = envelope_rows(data)
    if entries is None:
        return None
    return sum(share >= 80 for e in entries if (share := envelope_share(e)) is not None)


def card_share(item):
    return ratio(item.get("committed_cents"), item.get("limit_total_cents")) if item else None


def card_item(data):
    return next(iter(data.get("cards") or []), {})


def card_usage(share):
    if share is None:
        return "Indisponível", "neutral"
    if share >= 100:
        return "Limite atingido", "risk"
    if share >= 80:
        return "Atenção ao limite", "warn"
    return "Dentro do limite", "good"


def card_credit(data):
    item = card_item(data)
    if not item:
        message = "Nenhum cartão cadastrado." if data.get("cards") == [] else "Limite indisponível."
        return card("Cartão de crédito principal", unavailable(message), "Limite e próxima fatura")
    share = card_share(item)
    status, tone = card_usage(share)
    chart = group([bar(share, "pf" if tone == "good" else tone, pct(share) + " utilizado"),
                   f'<p class="caption tone {tone}">{esc(pct(share))} utilizado</p>']) if share is not None else unavailable()
    bills = [i for i in data.get("invoices") or [] if i.get("card_id") == item.get("id") and i.get("due_date")]
    invoice = min(bills, key=lambda i: i["due_date"], default=None)
    next_invoice = line("Próxima fatura · vence em " + short_date(invoice["due_date"]), money(invoice.get("remaining_cents"))) if invoice else unavailable(
        "Sem fatura em aberto." if data.get("invoices") is not None else "Próxima fatura indisponível.")
    return card("Cartão de crédito principal", "".join((
        line("Limite total", money(item.get("limit_total_cents"))),
        line("Comprometido", money(item.get("committed_cents"))), chart,
        line("Disponível", money(item.get("limit_available_cents")), tone="pf"),
        pill(status, tone) if tone in {"warn", "risk"} else "", "<hr>", next_invoice,
    )), "Limite e próxima fatura")


def due_rows(data, today, horizon=7):
    end = (today + timedelta(days=horizon - 1)).isoformat()
    start = today.isoformat()
    items = []
    for bill in data.get("bills") or []:
        due = bill.get("scheduled_payment_date") or bill.get("due_date")
        if bill.get("direction") == "PAYABLE" and due and start <= due <= end:
            amount = money(bill.get("remaining_cents")) if bill.get("currency", "BRL") == "BRL" else str(bill["currency"])
            items.append((due, bill.get("description") or "Conta a pagar", amount, "Conta a pagar"))
    for invoice in data.get("invoices") or []:
        due = invoice.get("due_date")
        if due and start <= due <= end:
            items.append((due, "Fatura do cartão", money(invoice.get("remaining_cents")), "Conta a pagar"))
    return sorted(items)


def commitments(data, today):
    agenda = data.get("agenda")
    entries = due_rows(data, today)
    for event in agenda or []:
        when = str(event.get("start_at", ""))
        if len(when) >= 16:
            try:
                local = datetime.fromisoformat(when).astimezone(timezone(timedelta(hours=-3)))
            except ValueError:
                continue
            entries.append((local.isoformat(), event.get("title") or "Compromisso", local.strftime("%Hh%M"), "Compromisso"))
    content = listing(line(f"{short_date(when)} · {label}", value, hint) for when, label, value, hint in sorted(entries)[:7]) if entries else ""
    if agenda is None or data.get("bills") is None:
        content += unavailable("Parte dos compromissos e vencimentos está indisponível.")
    return card("Próximos 7 dias", content or unavailable("Sem compromissos ou contas nessa janela."), "Compromissos e contas a pagar")


def render_personal(data, today):
    amount, first = forecast_values(data)
    message, tone = projection(data)
    if first and isinstance(first.get("deficit_cents"), int):
        message = (f'Projeção indica saldo de {money(first["deficit_cents"])} em {short_date(first.get("date"), full=True)}. '
                   'Vale revisar os vencimentos antes dessa data.')
    alerts = envelope_alerts(data)
    context = "Contagem indisponível" if alerts is None or amount is None else f'{int(tone == "risk")} de caixa · {alerts} de envelopes'
    count = "Indisponível" if context == "Contagem indisponível" else str(alerts + int(tone == "risk"))
    entries = []
    for e in envelope_rows(data) or []:
        share = envelope_share(e)
        label, color = card_usage(share)
        if color == "risk":
            label = "Acima do limite" if share > 100 else "Limite atingido"
        elif color == "warn":
            label = "Atenção"
        entries.append(group([line(human(e.get("category") or "Categoria"),
                                    f'{money(e.get("spent_cents"))} / {money(e.get("effective_limit_cents", e.get("monthly_limit_cents")))}'),
                              bar(share, color, pct(share)) if share is not None else "",
                              f'<p class="caption tone {color}">{esc(pct(share))} · {esc(label)}</p>']))
    env = card("Envelopes do mês", "".join(entries) or unavailable(
        "Nenhum envelope cadastrado para o mês." if envelope_rows(data) == [] else "Envelopes indisponíveis."),
        "Quanto você já usou de cada limite")
    radar = data.get("radar")
    found = []
    for key in ("uncatalogued_recurrences", "micro_leaks", "silent_price_hikes"):
        for item in (radar or {}).get(key, []):
            label = item.get("description") or item.get("merchant") or "Cobrança recorrente"
            found.append(line(label, money(item.get("amount_cents", item.get("average_cents"))), "Você ainda usa?"))
    for item in (radar or {}).get("category_spikes", []):
        label = item.get("description") or human(item.get("category") or "Categoria")
        found.append(line(label, money(item.get("amount_cents", item.get("current_cents"))), "Categoria acima da média"))
    radar_content = listing(found[:6]) if found else unavailable("Nenhuma cobrança para revisar." if radar is not None else "Radar indisponível.")
    if data.get("insufficient_history"):
        radar_content += note("Sem histórico suficiente (< 2 meses) para comparar a média de gastos.")
    banner_title = {"risk": "Atenção ao caixa", "good": "Projeção de caixa", "neutral": "Projeção de caixa"}[tone]
    return [
        f'<section class="banner {tone}"><h2 class="eyebrow tone">{banner_title}</h2><h3>{esc(message)}</h3></section>',
        grid([kpi("Saldo atual PF", money(data.get("balance_now")), "Disponível em conta", "pf"),
              kpi("Projeção em 60 dias", money(amount), projection(data)[0], tone),
              kpi("Alertas ativos", count, context, "exec")], "three"),
        grid([env, card_credit(data)], "two"),
        grid([card("Radar de micro-vazamentos", radar_content, "Cobranças que aparecem todo mês"),
              commitments(data, today)], "two"),
    ]


def cash_rows(data):
    cash = data.get("cash") or {}
    return [cash.get("inflows_cents"), cash.get("outflows_cents"), cash.get("net_cash_flow_cents")]


def accounting_values(data, context):
    if context == "PF":
        return cash_rows(data)
    dre = data.get("dre") or {}
    return [dre.get("income"), dre.get("expense"), dre.get("net")]


def compare_dre(data):
    income, expense, net = accounting_values(data, "PJ")
    cash = cash_rows(data)
    def column(title, labels, values):
        return group([pill(title, "pj"), *(line(label, money(amount)) for label, amount in zip(labels, values))])
    return card("DRE gerencial × visão de caixa", grid([
        column("DRE gerencial", ("Receitas", "Despesas", "Resultado"), (income, expense, net)),
        column("Visão de caixa", ("Entradas", "Saídas", "Resultado"), cash),
    ], "two") + (note("Sem movimento contábil no período.") if data.get("accrual_facts") == 0 else ""),
        "Resultado do mês e dinheiro que entrou ou saiu")


def mail_card(data):
    count = data.get("mail")
    warning = data.get("beneficiary_alert")
    text = line("Boletos em revisão", str(count) if count is not None else "Indisponível")
    if warning:
        text += note(f"Atenção · {warning} boleto com beneficiário divergente.", "warn")
    elif count:
        text += note("Existem boletos com divergências em revisão.", "warn")
    return card("Proteção de boletos e e-mails", text, "Sinais disponíveis na proteção local")


def scenario(data):
    case = data.get("what_if") or {}
    if case.get("read_only_isolated") is not True:
        return card("Simulação “E se”", unavailable("Nenhum cenário de despesa foi informado."))
    root = [case.get(k, {}).get("forecast", {}).get("end_balance_cents") for k in ("baseline", "simulated")]
    delta = root[1] - root[0] if all(isinstance(x, int) for x in root) else None
    return card("Simulação “E se”", "".join([
        line("Cenário base", money(root[0])), line("Cenário simulado", money(root[1]), tone="exec"),
        "<hr>", line("Diferença no caixa projetado", money(delta)),
        note("Simulação isolada — seus dados reais não foram alterados", "pj"),
    ]), "Comparativo da projeção de caixa em 60 dias")


def render_business(data):
    income, expense, net = accounting_values(data, "PJ")
    projected, _ = forecast_values(data)
    equity = (data.get("balance_sheet") or {}).get("equity_cents")
    transfers = data.get("transfers")
    labels = [("PRO_LABORE", "Pró-labore"), ("DISTRIBUICAO_LUCROS", "Distribuição de lucros"),
              ("APORTE", "Aporte"), ("REEMBOLSO", "Reembolso")]
    rows = unavailable() if transfers is None else listing(line(label, money(transfers.get(key, 0))) for key, label in labels)
    movement = card("Retiradas e movimentações PF ↔ PJ", rows + unavailable("Informativo — não substitui contador."),
                    "Valores classificados por natureza")
    return [
        grid([kpi("Caixa atual PJ", money(data.get("balance_now")), "Saldo em contas da empresa", "pj"),
              kpi("Projeção em 60 dias", money(projected), projection(data)[0], "pj"),
              kpi("Resultado DRE gerencial", money(net), "Receitas menos despesas", "pj"),
              kpi("Patrimônio líquido PJ", money(equity), "Ativos menos obrigações", "exec")], "four"),
        grid([compare_dre(data), movement], "two"), grid([mail_card(data), scenario(data)], "two"),
    ]


def context_name(ctx):
    return f"{ctx} · {PROFILES[ctx]}"


def context_columns(parts):
    return grid(parts, "two" if len(parts) == 2 else "one")


def context_value(data, today):
    if "commitments" in data:
        return data["commitments"]
    forecast = data.get("forecast") or {}
    rows = forecast.get("daily_series")
    if not rows:
        return None
    month = today.isoformat()[:7]
    observed = [row.get("outflows_cents") for row in rows if str(row.get("date", "")).startswith(month)]
    return sum(observed) if observed and all(isinstance(value, int) for value in observed) else None


def forecast_card(ctx, data, today, general=False):
    key = ctx.lower()
    amount, _ = forecast_values(data)
    label, tone = projection(data)
    end = [
        line("Envelopes em alerta", str(envelope_alerts(data)) if envelope_alerts(data) is not None else "Indisponível"),
    ] if general and ctx == "PF" else [
        line("Resultado DRE", money(accounting_values(data, "PJ")[2])),
        line("Boletos em revisão", str(data["mail"]) if data.get("mail") is not None else "Indisponível"),
    ] if general else [line("Compromissos do mês", money(context_value(data, today)))]
    return card(context_name(ctx), "".join([
        line("Saldo atual" if ctx == "PF" else "Caixa atual", money(data.get("balance_now")), tone=key),
        line("Projeção em 60 dias", money(amount), tone=tone if tone == "risk" else key),
        spark(data, key), note(label, tone), *end,
    ]), context=key)


def debt_and_dti(data):
    dti = data.get("dti") or {}
    value = number(dti.get("dti_base_percent"))
    content = pill("Indicador gerencial local não-oficial", "exec")
    if value is None:
        content += note("Indisponível (renda-base insuficiente)." if dti.get("insufficient_income") is True else "DTI indisponível no período.")
    else:
        tone = "good" if value < 30 else "warn" if value <= 40 else "risk"
        marker = min(100, max(0, value))
        content += line("DTI atual", pct(value), tone=tone)
        content += (f'<svg class="bar" viewBox="0 0 100 8" preserveAspectRatio="none" role="img" aria-label="DTI {esc(pct(value))}">'
                    '<rect width="30" height="8" fill="#10b981"/><rect x="30" width="10" height="8" fill="#d97706"/>'
                    f'<rect x="40" width="60" height="8" fill="#dc2626"/><path class="target" d="M{marker:.2f} 0v8"/></svg>')
        content += group([f'<p class="caption tone {color}">{esc(label)}</p>' for color, label in [
            ("good", "Saudável < 30%"), ("warn", "Atenção 30–40%"), ("risk", "Crítico > 40%")]])
    return card("DTI gerencial PF" if "loans" in data else "DTI gerencial e endividamento", content,
                "Parcela da renda comprometida com dívidas")


def amortization(data):
    sim = data.get("amortization") or {}
    if sim.get("non_destructive") is not True:
        all_loans = data.get("loans")
        msg = ("Nenhum financiamento ativo." if all_loans is not None and not any(
            loan.get("outstanding_principal_cents", 0) > 0 for loan in all_loans.get("loans", []))
            else "Comparativo indisponível. Informe um valor para a simulação com um financiamento ativo.")
        return card("Simulador de amortização", unavailable(msg))
    cols = []
    for key, title in (("reduce_term", "Reduzir prazo"), ("reduce_installment", "Reduzir parcela")):
        option = sim.get(key, {})
        cols.append(group([pill(title, "exec"), line("Juros poupados", money(option.get("interest_saved_cents"))),
                           line("Nova parcela", money(option.get("first_installment_cents")))]))
    projected, _ = forecast_values(data)
    extra = sim.get("extra_payment_cents")
    warning = note("Atenção · o saldo projetado fica abaixo do valor simulado.", "warn") if (
        isinstance(projected, int) and isinstance(extra, int) and projected < extra) else ""
    return card("Simulador de amortização", grid(cols, "two") + warning,
                f'Financiamento {sim.get("system", "")} · Antecipação de {money(extra)}')


def fgc_rows(data):
    output = []
    for item in (data.get("fgc") or {}).get("by_conglomerate", []):
        share = ratio(item.get("exposure_cents"), item.get("fgc_limit_cents"))
        if share is not None:
            output.append((item, share))
    return output


def fgc_card(data):
    body = []
    for item, share in fgc_rows(data):
        tone = "risk" if share > 100 else "warn" if share >= 80 else "exec"
        label = pct(share) + " do teto"
        if tone in {"warn", "risk"}:
            label += " · " + ("Acima do teto" if tone == "risk" else "Atenção")
        if item.get("exposure_complete") is False:
            label += " · Exposição parcial"
        body.append(group([line(item.get("name", "Conglomerado"), money(item.get("exposure_cents")),
                                "Teto aplicável: " + money(item.get("fgc_limit_cents"))),
                           bar(share, tone, label), f'<p class="caption tone {tone}">{esc(label)}</p>']))
    fgc = data.get("fgc")
    if fgc and (fgc.get("unmapped_eligible_items") or fgc.get("unvalued_items")):
        body.append(note("Há posições sem valor ou sem conglomerado confirmado.", "warn"))
    return card("Monitor FGC por conglomerado", "".join(body) or unavailable(
        "Nenhuma exposição conhecida por conglomerado." if fgc is not None else "Exposição indisponível."),
        "Exposição conhecida frente ao teto por conglomerado")


def ips_card(data):
    ips = data.get("ips") or {}
    entries = []
    for item in ips.get("bands", []):
        name = {"RENDA_FIXA": "Renda fixa", "ACOES": "Ações", "FIIS": "FIIs", "CAIXA": "Caixa/Liquidez"}.get(
            item.get("asset_class"), human(item.get("asset_class") or "Classe"))
        value = number(item.get("current_weight_pct"))
        target = item.get("target_weight_pct")
        band = item.get("band_pct") or {}
        low, high = band.get("min_pct"), band.get("max_pct")
        stated_low, stated_high = number(low), number(high)
        status_text = "Pendente"
        tone = "neutral"
        if value is not None and stated_low is not None and stated_high is not None:
            if value < stated_low:
                status_text, tone = "Abaixo da banda", "warn"
            elif value > stated_high:
                status_text, tone = "Acima da banda", "warn"
            else:
                status_text, tone = "Dentro da banda", "good"
        entries.append(group([
            line(name, pct(value) + (" atual" if value is not None else "")),
            bar(value, "exec", name + ": " + pct(value), (low, high) if low is not None and high is not None else None, target)
            if value is not None else "",
            f'<p class="caption">Meta {esc(pct(target))} · Banda {esc(pct(low))}–{esc(pct(high))}</p>'
            if target is not None and low is not None and high is not None else unavailable("Meta ou banda não cadastrada."),
            f'<p class="caption tone {tone}">{esc(status_text)}</p>',
        ]))
    if data.get("ips_cost_basis") and entries:
        entries.append(note("Base parcial (valor aplicado): posições sem cotação ou curva consideradas pelo principal cadastrado."))
    return card("Política de investimentos (IPS)", "".join(entries) or unavailable("Política de investimentos indisponível."),
                "Alocação atual, meta e banda cadastradas pelo Titular")


def single_context_sections(snapshot, make_details):
    parts = []
    for ctx, data in snapshot.items():
        detail = make_details(ctx, data)
        parts.append(f'<section class="stack {ctx.lower()}" aria-label="{esc(context_name(ctx))}">'
                     + (f'<h2 class="tone">{esc(context_name(ctx))}</h2>' if len(snapshot) > 1 else "")
                     + "".join(detail) + "</section>")
    return parts


def render_professional(snapshot, today):
    top = context_columns([forecast_card(ctx, data, today) for ctx, data in snapshot.items()])
    def details(ctx, data):
        first = [debt_and_dti(data)] if ctx == "PF" else []
        return [context_columns([*first, amortization(data)]),
                context_columns([fgc_card(data), *([ips_card(data)] if ctx == "PF" or data.get("ips") else [])])]
    return [top, *single_context_sections(snapshot, details)]

def balance_card(data):
    balance = data.get("balance_sheet") or {}
    assets, liabilities = balance.get("total_assets_cents"), balance.get("total_liabilities_cents")
    ceiling = max(assets, liabilities) if isinstance(assets, int) and isinstance(liabilities, int) else None
    share = ratio(liabilities, assets)
    return card("Balanço patrimonial simplificado", "".join([
        line("Ativos", money(assets)), bar(ratio(assets, ceiling), "exec", "Ativos na escala comum") if ceiling else "",
        line("Passivos / Obrigações", money(liabilities)),
        bar(ratio(liabilities, ceiling), "warn", "Obrigações na escala comum") if ceiling else "",
        unavailable(f"Passivos equivalem a {pct(share)} dos ativos. Barras na mesma escala.") if share is not None else "",
        "<hr>", line("Patrimônio líquido", money(balance.get("equity_cents")), tone="exec"),
    ]))


def accounting_kpis(ctx, data, dual):
    key = ctx.lower()
    revenue, expense, net = accounting_values(data, ctx)
    equity = (data.get("balance_sheet") or {}).get("equity_cents")
    margin = ratio(net, revenue)
    parts = [kpi("Receita total" if ctx == "PJ" else "Receitas pessoais", money(revenue), "No período", key),
             kpi("Despesa total" if ctx == "PJ" else "Despesas pessoais", money(expense), "No período", key),
             kpi("Resultado líquido" if ctx == "PJ" else "Sobra pessoal", money(net),
                 "Margem líquida de " + pct(margin) if margin is not None else "Margem indisponível", key),
             kpi("Patrimônio líquido", money(equity), "Ativos menos obrigações", key)]
    return grid(parts, "two" if dual else "four")


def accounting_details(ctx, data):
    revenue, expense, net = accounting_values(data, ctx)
    title = "DRE gerencial detalhada" if ctx == "PJ" else "Receitas e despesas pessoais"
    source = data.get("dre") if ctx == "PJ" else data.get("cash")
    if source is None:
        body = unavailable()
    else:
        items = source.get("lines", [])
        divider = source.get("income_lines", 2)
        primary = [line(label, money(n)) for label, n in items[:divider]]
        secondary = [line(label, money(n)) for label, n in items[divider:]]
        if ctx == "PF":
            primary, secondary = [], []
        previous = data.get("previous_dre")
        history = ""
        if ctx == "PJ":
            if (data.get("history_count") or 0) < 2 or previous is None:
                history = pill("Sem histórico anterior (< 2 meses)")
            else:
                history = group([pill("Variação vs. mês anterior", "pj"),
                                 line("Receitas", money(revenue - previous["income"])),
                                 line("Despesas", money(expense - previous["expense"])),
                                 line("Resultado", money(net - previous["net"]))])
        body = "".join([history,
                        pill("Receitas", ctx.lower()), *primary, line("Subtotal de receitas", money(revenue)),
                        "<hr>", pill("Despesas", ctx.lower()), *secondary, line("Subtotal de despesas", money(expense)),
                        "<hr>", line("Resultado líquido", money(net), tone=ctx.lower()),
                        note("Sem movimento contábil no período.") if data.get("accrual_facts") == 0 else ""])
    return card(title, body, "Categorias e subtotais do período" if ctx == "PJ" else "Visão do dinheiro que entrou e saiu")


def efficiency(data, ctx):
    incomes, expenses, surplus = cash_rows(data)
    share = card_share(card_item(data))
    reserve = ratio(data.get("balance_now"), data.get("average_spend"), 1)
    key = ctx.lower()
    return card("Fôlego de caixa & eficiência", "".join([
        line("Sobra de caixa no mês", pct(ratio(surplus, incomes)), tone=key),
        unavailable(f'{money(surplus)} de sobra sobre {money(incomes)} em entradas.') if ratio(surplus, incomes) is not None else "",
        "<hr>", line("Reserva estimada", (f"{reserve:.1f}".replace(".", ",") + " meses") if reserve is not None else "Indisponível"),
        unavailable("Gasto médio mensal de " + money(data["average_spend"]) + ".") if reserve is not None else "",
        "<hr>", line("Limite de cartão utilizado", pct(share)),
        bar(share, key, pct(share) + " utilizado") if share is not None else "",
    ]), "Medidas do contexto selecionado")


def company_debt(data):
    indicators = data.get("dti") or {}
    obligations = (data.get("balance_sheet") or {}).get("total_liabilities_cents")
    return card("Endividamento da empresa", "".join([
        line("Passivos e obrigações", money(obligations)),
        line("Serviço mensal da dívida", money(indicators.get("contractual_debt_cents"))),
        line("Comprometimento de caixa", pct(indicators.get("cash_commitment_percent"))),
    ]), "Obrigações e compromissos do contexto empresarial")


def render_accounting(snapshot):
    dual = len(snapshot) == 2
    top = context_columns([card(context_name(ctx), accounting_kpis(ctx, data, True), context=ctx.lower())
                           for ctx, data in snapshot.items()]) if dual else accounting_kpis(*next(iter(snapshot.items())), False)
    def details(ctx, data):
        finance = debt_and_dti(data) if ctx == "PF" else company_debt(data)
        return [grid([accounting_details(ctx, data), balance_card(data)], "two"),
                grid([finance, efficiency(data, ctx)], "two")]
    badge = ("Contextos ativos: PF e PJ" if dual else f"Contexto ativo: {next(iter(snapshot))}")
    return [f'<div class="legend">{pill(badge, "exec" if dual else next(iter(snapshot)).lower())}</div>',
            top, *single_context_sections(snapshot, details)]


def ranked_expenses(data, ctx):
    items = data.get("expenses")
    if items is None:
        return unavailable("Gastos por categoria indisponíveis.")
    total = sum(value for _, value in items)
    if total <= 0:
        return unavailable("Sem total positivo de gastos no período.")
    content = []
    for label, amount in sorted(items, key=lambda row: (-row[1], row[0]))[:5]:
        if amount <= 0:
            continue
        share = ratio(amount, total)
        content.append(group([line(human(label), f"{money(amount)} · {pct(share)}", tone=ctx.lower()),
                              bar(share, ctx.lower(), f"{human(label)}: {pct(share)} do total")]))
    return group([unavailable("Participação nos gastos em reais: " + money(total)), *content])


def health(data, ctx):
    amount, first = forecast_values(data)
    status = [("Caixa em 60 dias", "Indisponível" if amount is None else "Risco de furo" if first or amount < 0 else "Sem furo previsto",
               "neutral" if amount is None else "risk" if first or amount < 0 else "good")]
    env = envelope_alerts(data)
    status.append(("Envelopes", "Indisponível" if env is None else f"{env} em alerta", "neutral" if env is None else "warn" if env else "good"))
    share = card_share(card_item(data))
    label, tone = card_usage(share)
    status.append(("Cartão", label + (" · " + pct(share) if share is not None else ""), tone))
    if ctx == "PF":
        dti = number((data.get("dti") or {}).get("dti_base_percent"))
        status.append(("DTI", pct(dti), "neutral" if dti is None else "good" if dti < 30 else "warn" if dti <= 40 else "risk"))
    recurrences = (data.get("radar") or {}).get("total_alerts")
    status.append(("Radar de assinaturas", f"{recurrences} para revisar" if recurrences is not None else "Indisponível",
                   "neutral" if recurrences is None else "warn" if recurrences else "good"))
    if ctx == "PJ":
        mail = data.get("mail")
        status.append(("Boletos", f"{mail} em revisão" if mail is not None else "Indisponível",
                       "neutral" if mail is None else "warn" if mail else "good"))
    return listing(f'<div class="line"><span>{esc(k)}</span>{pill(label, tone)}</div>' for k, label, tone in status)


def general_debts(data, today):
    due = [line(f"{label} · {short_date(date_value)}", value) for date_value, label, value, _ in due_rows(data, today, 14)[:4]]
    debt = (data.get("loans") or {}).get("total_outstanding_cents")
    card = card_item(data).get("committed_cents")
    return group([*due, line("Saldo de financiamentos", money(debt)), line("Saldo comprometido no cartão", money(card))])


def observations(data, ctx):
    points = []
    _, first = forecast_values(data)
    if first:
        when = short_date(first.get("date"))
        points.append((f"Projeção de caixa negativa em {when} por {money(first.get('deficit_cents'))}.",
                       f"Revise os vencimentos anteriores a {when}.", "risk"))
    overs = [e for e in envelope_rows(data) or [] if (share := envelope_share(e)) is not None and share >= 80]
    if overs:
        highest = max(overs, key=envelope_share)
        label = human(highest.get("category") or "Categoria")
        points.append((f"{label} usou {pct(envelope_share(highest))} do limite mensal.",
                       f"Confira os lançamentos de {label}.", "warn"))
    if ctx == "PJ" and data.get("mail"):
        points.append((f'{data["mail"]} boleto(s) em revisão.', "Confira as divergências dos boletos em revisão.", "warn"))
    return points


def render_general(snapshot, today):
    dual = len(snapshot) == 2
    signals = [(ctx, *signal) for ctx, data in snapshot.items() for signal in observations(data, ctx)]
    signals = sorted(signals, key=lambda item: item[-1] != "risk")[:3]
    def prefixed(ctx, text):
        return f"{ctx} · {text}" if dual else text
    summary_lines = "".join(f'<p class="tone {tone}">{esc(prefixed(ctx, summary))}</p>' for ctx, summary, _, tone in signals)
    banner = ('<section class="banner"><h2>Resumo do período</h2>'
              + (summary_lines or unavailable("Nenhum ponto prioritário identificado nos dados disponíveis.")) + "</section>")
    def paired(make_body):
        return "".join(group(([pill(context_name(ctx), ctx.lower())] if dual else []) + [make_body(data, ctx)])
                       for ctx, data in snapshot.items())
    steps = listing(esc(prefixed(ctx, step)) for ctx, _, step, _ in signals) if signals else unavailable("Sem próximos passos nos dados disponíveis.")
    return [banner, context_columns([forecast_card(ctx, data, today, general=True) for ctx, data in snapshot.items()]),
            grid([card("Top 5 maiores gastos do período", paired(ranked_expenses)),
                  card("Saúde geral em semáforo", paired(health))], "two"),
            grid([card("Compromissos & dívidas ativas", paired(lambda data, _: general_debts(data, today))),
                  card("Próximos passos sugeridos", steps)], "two")]


def positions_total(data):
    positions = data.get("positions") or {}
    total = positions.get("total_value_cents")
    if isinstance(total, int):
        return total
    if data.get("uses_ledger"):
        ips = data.get("ips") or {}
        by_class = ips.get("current_values_by_class_cents")
        if ips.get("valuation_complete") is True and by_class:
            # The IPS valuation can include bank cash; only asset classes enter this measure.
            non_cash = sum(value for name, value in by_class.items() if name != "CAIXA")
            if non_cash > 0 or not isinstance(data.get("ledger_total_cents"), int):
                return non_cash
        if isinstance(data.get("ledger_total_cents"), int):
            return data["ledger_total_cents"]
        return None
    return positions.get("total_gross_cents")


def investments_kpis(ctx, data, dual):
    tone = ctx.lower()
    maximum = max(fgc_rows(data), key=lambda item: item[1], default=None)
    bands = [row for row in (data.get("ips") or {}).get("bands", [])
             if number(row.get("current_weight_pct")) is not None and row.get("band_pct")]
    within = sum(1 for row in bands if (
        (low := number(row["band_pct"].get("min_pct"))) is not None and
        (high := number(row["band_pct"].get("max_pct"))) is not None and low <= number(row["current_weight_pct"]) <= high))
    return grid([kpi("Patrimônio investido", money(positions_total(data)), "Valor das posições cadastradas", tone),
                 kpi("Maior exposição FGC", pct(maximum[1]) if maximum else "Indisponível",
                     maximum[0].get("name", "Conglomerado") if maximum else "Exposição conhecida", tone),
                 kpi("Classes dentro da banda IPS", f"{within} de {len(bands)}" if bands else "Indisponível",
                     "Metas cadastradas pelo Titular", tone),
                 kpi("Saldo de financiamentos", money((data.get("loans") or {}).get("total_outstanding_cents")),
                     "Saldo dos contratos ativos", tone)], "two" if dual else "four")


def investment_lenses(data):
    ips = data.get("ips") or {}
    concentration = data.get("concentration")
    if concentration is None and not data.get("uses_ledger"):
        values = [row.get("gross_value_cents") for row in (data.get("positions") or {}).get("positions", [])]
        if values and all(isinstance(value, int) for value in values):
            concentration = ratio(max(values), sum(values))
    return card("Lentes patrimoniais descritivas", "".join([
        line("Maior posição individual", pct(concentration)),
        line("Liquidez apurada", pct(ips.get("liquidity_pct"))),
        note(f'Custo desconhecido · {data["cost_unknown"]} posição(ões)', "warn") if data.get("cost_unknown") else "",
        note(f'Pendente · {data["pending"]} registro(s)', "warn") if data.get("pending") else "",
    ]), "Concentração, liquidez e qualidade dos dados")


def render_investments(snapshot):
    dual = len(snapshot) == 2
    top = context_columns([card(context_name(ctx), investments_kpis(ctx, data, True), context=ctx.lower())
                           for ctx, data in snapshot.items()]) if dual else investments_kpis(*next(iter(snapshot.items())), False)
    def details(ctx, data):
        return [context_columns([*([ips_card(data)] if data.get("ips") or ctx == "PF" else []), fgc_card(data)]),
                grid([investment_lenses(data), amortization(data)], "two")]
    return [top, *single_context_sections(snapshot, details)]


def render_html(mode, snapshot, today, month, demo):
    dual = len(snapshot) == 2
    ctx, initial = next(iter(snapshot.items()))
    suffix = "PF × PJ" if dual else ctx
    accent = "exec" if dual else ctx.lower()
    match mode:
        case "leigo":
            eyebrow, title, sub = "VISÃO PESSOAL", "Painel Pessoal (PF)", "Seu dinheiro, suas contas e o que vem pela frente."
            badge, footer, cards = "100% local · offline", "Relatório local · Perfil pessoal", render_personal(initial, today)
        case "empresarial":
            eyebrow, title, sub = "VISÃO DA EMPRESA", "Painel Empresarial (PJ)", "Caixa, resultado e movimentações da empresa."
            badge, footer, cards = "Caixa isolado do pessoal", "Relatório local · Perfil empresarial", render_business(initial)
        case "profissional":
            eyebrow, title = "VISÃO GERENCIAL E PATRIMONIAL", f"Painel Profissional — {'KPIs & ' if dual else ''}{suffix}"
            sub = "Dois caixas separados, com leitura lado a lado no desktop." if dual else (
                "Saldo, projeção e compromissos da vida pessoal." if ctx == "PF" else "Caixa, projeção e compromissos da empresa.")
            badge, footer, cards = "Gerencial" if dual else context_name(ctx), COMPLIANCE, render_professional(snapshot, today)
        case "dre-indicadores":
            eyebrow, title, sub = "INDICADORES GERENCIAIS", "Painel Contábil & Indicadores", "DRE, balanço e saúde financeira do contexto ativo." if dual or ctx == "PJ" else "Receitas, despesas e saúde financeira pessoal."
            if not dual:
                title += f" — {ctx}"
            badge, footer, cards = "Não substitui contador", "Relatório local · Indicadores gerenciais informativos — não substitui contador.", render_accounting(snapshot)
        case "analise-geral":
            eyebrow, title = "VISÃO EXECUTIVA 360°", "Análise Geral — Raio-X do Período"
            if not dual:
                title += f" ({ctx})"
            sub = "Resumo consolidado com PF e PJ sempre separados." if dual else (
                "Resumo do período para suas finanças pessoais." if ctx == "PF" else "Resumo do período para as finanças da empresa.")
            badge, footer, cards = "100% local · offline", COMPLIANCE, render_general(snapshot, today)
        case "investimentos":
            eyebrow, title = "PATRIMÔNIO & METAS", "Painel de Investimentos — FGC & IPS"
            if not dual:
                title += f" ({ctx})"
            sub = "Acompanhamento descritivo sobre metas e posições cadastradas."
            badge, footer, cards = "Leitura matemática · CVM 19/20", COMPLIANCE, render_investments(snapshot)
        case _:
            raise ValueError("Modo de relatório desconhecido.")
    origin = "Dados ilustrativos" if demo else "Dados do Códice local"
    stamp = f"Referência: {MONTHS[int(month[5:7])-1]} {month[:4]} · {origin}"
    if mode == "leigo":
        stamp = f"Gerado em {short_date(today.isoformat())} {today.year}, {datetime.now():%Hh%M} · {origin}"
    legend = f'<div class="legend">{"".join(pill(context_name(c), c.lower()) for c in snapshot)}</div>' if (
        dual and mode in {"profissional", "analise-geral", "investimentos"}) else ""
    return f"""<!doctype html>
<html lang="pt-BR"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{esc(title)}</title><style>{CSS}</style></head>
<body><main class="wrap" data-mode="{esc(mode)}" data-scope="{esc('_'.join(c.lower() for c in snapshot))}">
<header class="report-header">
<div class="headline"><p class="eyebrow tone {accent}">{esc(eyebrow)}</p>{pill(badge, accent)}</div>
<h1>{esc(title)}</h1><p class="subtitle">{esc(sub)}</p><p class="caption">{esc(stamp)}</p>
</header>
{legend}
{"".join(cards)}
<footer>{esc(footer)}</footer>
</main></body></html>
"""


def scopes(mode, scope, context, active):
    fixed = {"leigo": "PF", "empresarial": "PJ"}.get(mode)
    override = {"auto": None, "pf": ("PF",), "pj": ("PJ",), "pf_pj": ("PF", "PJ")}[scope]
    if fixed:
        if (override is not None and override != (fixed,)) or (context and context != fixed):
            raise ValueError(f"O modo {mode} usa exclusivamente {fixed}.")
        selected = (fixed,)
    elif override:
        if context and context not in override:
            raise ValueError("--context não corresponde ao --scope selecionado.")
        selected = override
    else:
        selected = (context,) if context else active
    if not selected or any(ctx not in active for ctx in selected):
        raise ValueError("O contexto solicitado não está ativo no banco.")
    return selected


def binary_path(explicit):
    if explicit:
        path = Path(explicit).expanduser()
        return str(path.resolve()) if path.is_file() else shutil.which(explicit)
    candidates = (Path.home() / "workspace" / ".venv-pfo", Path.home() / ".pfo" / "venv")
    return shutil.which("pfo") or next((str(root / tail) for root in candidates
                                       for tail in ("bin/pfo", "Scripts/pfo.exe") if (root / tail).is_file()), None)


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8", newline="\n") as out:
            pending = Path(out.name)
            out.write(content)
        pending.replace(path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="Gera um dashboard HTML offline do Códice.")
    parser.add_argument("--mode", choices=(*MODES, *ALIASES), default="leigo")
    parser.add_argument("--scope", choices=("auto", "pf", "pj", "pf_pj"), default="auto")
    parser.add_argument("--context", type=str.upper, choices=("PF", "PJ"))
    parser.add_argument("--db", type=Path)
    parser.add_argument("--pfo-bin")
    parser.add_argument("--ref-month", metavar="AAAA-MM")
    parser.add_argument("--ref-date", type=date.fromisoformat)
    parser.add_argument("--amortization-cents", type=int, help="Valor informado para simular amortização.")
    parser.add_argument("--extra-expense-cents", type=int, help="Despesa adicional para o cenário empresarial.")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--fixture", type=Path, help="Fixture sintética para declarar os contextos de demonstração.")
    parser.add_argument("--output", "--out", type=Path)
    args = parser.parse_args()
    if any(value is not None and value <= 0 for value in (args.amortization_cents, args.extra_expense_cents)):
        parser.error("Os valores de simulação devem ser positivos.")
    mode = ALIASES.get(args.mode, args.mode)
    today = args.ref_date or (date(2026, 12, 5) if args.demo else date.today())
    month = args.ref_month or today.isoformat()[:7]
    try:
        if len(month) != 7 or date.fromisoformat(month + "-01") > today:
            raise ValueError("Informe um mês válido que não seja posterior à data de referência.")
        output = (args.output or Path(f"dashboard_{args.mode}.html")).expanduser()
        if args.db and output.resolve() == args.db.expanduser().resolve():
            raise ValueError("O arquivo de saída deve ser diferente do banco.")
        if args.demo:
            active = ("PF", "PJ")
            if args.fixture:
                fixture = json.loads(args.fixture.expanduser().read_text(encoding="utf-8"))
                if not isinstance(fixture, dict) or fixture.get("synthetic_only") is not True:
                    raise ValueError("A demonstração aceita apenas fixtures marcadas como sintéticas.")
                configured = fixture.get("init", {}).get("contexts", [])
                active = tuple(ctx for ctx in active if ctx in configured)
            contexts = scopes(mode, args.scope, args.context, active)
            snapshot = collect_demo(contexts, today)
        else:
            if args.fixture:
                raise ValueError("--fixture é uma opção exclusiva da demonstração.")
            binary = binary_path(args.pfo_bin)
            if not binary or args.db is None:
                raise ValueError("Informe --db e um executável PFO disponível ou use --demo.")
            with snapshot_engine(binary, args.db.expanduser()) as engine:
                contexts = scopes(mode, args.scope, args.context, engine.active())
                snapshot = collect_live(engine, mode, contexts, month, today, args.amortization_cents, args.extra_expense_cents)
        rendered = render_html(mode, snapshot, today, month, args.demo)
        atomic_write(output, rendered)
    except (ValueError, OSError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "Não foi possível abrir o banco ou escrever a saída."
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, "mode": args.mode, "canonical_mode": mode,
                      "scope": "_".join(c.lower() for c in contexts),
                      "context": contexts[0] if len(contexts) == 1 else args.context,
                      "source": "demo_fixture_synthetic" if args.demo else "live_pfo_v5",
                      "output": str(output), "output_html": str(output.resolve()), "bytes": len(rendered.encode("utf-8"))},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
