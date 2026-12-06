"""FR-048/049: auditable PF Pré-DARF calculation from the investment ledger."""

from __future__ import annotations

import calendar
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from fractions import Fraction
from itertools import groupby
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import add_months, now_utc_iso, parse_iso_date
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import parse_decimal_rate
from pfo.storage.db import transaction
from pfo.wealth.ledger import _active_rows, _display, _Event, _Position, _Replay
from pfo.wealth.tax_rules import (
    CONFIRMED,
    DRAFT_PENDING_REGULATION,
    get_irrf_credits,
    get_loss_buckets,
    record_irrf_credit,
    record_loss_bucket,
    resolve_tax_rule,
)

_ASSET_SCOPES = {"ACOES": "ACOES_SWING", "ETF_ACOES": "ETF_ACOES_SWING", "FIIS": "FII_DISPOSAL"}
_BUCKETS = ("SWING_ACTIONS", "DAY_TRADE", "FII")
_BUY_SELL = {"BUY", "SELL"}
_PROOF_EFFECTS = {
    "BUY",
    "TRANSFER_IN",
    "TRANSFER_OUT",
    "SUBSCRIPTION",
    "BONUS",
    "SPLIT",
    "INPLIT",
    "CORPORATE_REORG",
    "FII_AMORTIZATION",
}
_DRAFT_CODE = "PENDING_WEALTH_DRAFT"
_OUT = "OUT_OF_AUTO_TAX_SCOPE"
_PROOF_PREFIX = "TAX_MISSING_EVIDENCE:"
_FIXED_HOLIDAYS = {(1, 1), (4, 21), (5, 1), (9, 7), (10, 12), (11, 2), (11, 15), (12, 25)}


def _month_start(month_ref: str) -> date:
    if not isinstance(month_ref, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}", month_ref) is None:
        raise PfoError("VALIDATION_ERROR", "Competência fiscal inválida; use AAAA-MM.")
    first = parse_iso_date(f"{month_ref}-01", field_name="month_ref")
    if first > date(9999, 11, 1):
        raise PfoError("VALIDATION_ERROR", "Competência sem mês seguinte representável.")
    return first


def _easter(year: int) -> date:
    # Gregorian computus, entirely integer.
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    elapsed = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * elapsed) // 451
    month, day = divmod(h + elapsed - 7 * m + 114, 31)
    return date(year, month, day + 1)


def darf_due_date(month_ref: str) -> str:
    next_month = add_months(_month_start(month_ref), 1)
    current = next_month.replace(day=calendar.monthrange(next_month.year, next_month.month)[1])
    easter = _easter(next_month.year)
    mobile = {easter + timedelta(days=days) for days in (-48, -47, -2, 60)}

    def is_business(day: date) -> bool:
        return (
            day.weekday() < 5
            and (day.month, day.day) not in _FIXED_HOLIDAYS
            and not (day.year >= 2024 and (day.month, day.day) == (11, 20))
            and day not in mobile
        )

    while not is_business(current):
        current -= timedelta(days=1)
    if next_month.month == 12:
        # Banks do not settle collections for the public on their last business
        # day of the year (CMN 4.880/2020). RFB lists 6015 on 30/12/2026.
        current -= timedelta(days=1)
        while not is_business(current):
            current -= timedelta(days=1)
    return current.isoformat()


def _json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _sha(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


class _Pending:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def add(self, code: str, **data: Any) -> None:
        item = {"code": code, **data}
        self.items[_json(item)] = item

    def list(self) -> list[dict[str, Any]]:
        return [self.items[key] for key in sorted(self.items)]


def _has_proof(event: _Event) -> bool:
    return bool((event.row["evidence_ref"] or "").strip())


def _event_reason(pending: _Pending, code: str, event: _Event) -> None:
    pending.add(code, event_id=event.row["id"], instrument_id=event.row["instrument_id"])


def _scope(asset_class: str, day_trade: bool) -> str:
    return "DAY_TRADE" if day_trade and asset_class != "FIIS" else _ASSET_SCOPES[asset_class]


def _bucket(scope: str) -> str:
    return {"DAY_TRADE": "DAY_TRADE", "FII_DISPOSAL": "FII"}.get(scope, "SWING_ACTIONS")


def _in_scope(instrument: sqlite3.Row) -> bool:
    return instrument["asset_class"] in _ASSET_SCOPES and instrument["currency"] == "BRL"


@dataclass
class _Trade:
    event: _Event
    day_qty: Fraction = Fraction(0)
    day_gross: int = 0
    day_fees: int = 0
    swing_buy_cost: int = 0
    buy_proofs: set[str] = field(default_factory=set)
    buy_status: str = "KNOWN"

    @property
    def swing_qty(self) -> Fraction:
        return self.event.qty - self.day_qty


@dataclass
class _Projection:
    trades: list[dict[str, Any]] = field(default_factory=list)
    out: list[dict[str, Any]] = field(default_factory=list)
    income: list[_Event] = field(default_factory=list)
    credit_caps: dict[str, tuple[str, dict[str, int]]] = field(default_factory=dict)


def _allocate(total: int, amounts: list[Fraction]) -> list[int]:
    """Give every residual cent a deterministic owner without changing the total."""
    denominator = sum(amounts, Fraction(0))
    if not denominator:
        return [0] * len(amounts)
    exact = [total * amount / denominator for amount in amounts]
    quotas = [int(value) for value in exact]
    order = sorted(range(len(exact)), key=lambda i: (quotas[i] - exact[i], i))
    for i in order[: total - sum(quotas)]:
        quotas[i] += 1
    return quotas


def _copy_event_proof(event: _Event, pending: _Pending) -> None:
    if not _has_proof(event):
        _event_reason(pending, "MISSING_EVIDENCE", event)


def _shown_trade(
    event: _Event,
    *,
    scope: str,
    qty: Fraction,
    gross: int,
    fees: int,
    basis: int | None,
    day_trade: bool,
) -> dict[str, Any]:
    return {
        **{key: value for key, value in event.trace().items() if key != "irrf_cents"},
        "evidence_ref": event.row["evidence_ref"],
        "mode": "DAY_TRADE" if day_trade else "SWING",
        "asset_scope": scope,
        "bucket_type": _bucket(scope),
        "qty_decimal": _display(qty),
        "gross_cents": gross,
        "fees_cents": fees,
        "cost_basis_cents": basis,
        "gain_loss_cents": None if basis is None else gross - fees - basis,
    }


def _group_day_trades(
    trades: list[_Trade],
    asset_class: str,
    emit: bool,
    pending: _Pending,
    projection: _Projection,
) -> None:
    purchases = [trade for trade in trades if trade.event.row["event_type"] == "BUY"]
    sales = [trade for trade in trades if trade.event.row["event_type"] == "SELL"]
    bought = sum((t.event.qty for t in purchases), Fraction(0))
    sold = sum((t.event.qty for t in sales), Fraction(0))
    matched = min(bought, sold)
    if not matched:
        return
    # If the intermediary was not identified, a shared NULL is not a shared broker.
    if trades[0].event.row["custody_id"] is None:
        return
    total_basis = sum(t.event.row["gross_cents"] + t.event.row["fees_cents"] for t in purchases)
    day_basis = round(total_basis * matched / bought)
    uncovered = next((t.buy_status for t in purchases if t.buy_status != "KNOWN"), "KNOWN")
    missing = {t.event.row["id"] for t in purchases if not _has_proof(t.event)}
    for side in (purchases, sales):
        remainder = matched
        for trade in side:
            trade.day_qty = min(trade.event.qty, remainder)
            remainder -= trade.day_qty
    for trade, cost in zip(
        purchases, _allocate(total_basis - day_basis, [t.swing_qty for t in purchases]), strict=True
    ):
        trade.swing_buy_cost = cost
        trade.buy_status = uncovered
        trade.buy_proofs = missing
    basis_allocated = _allocate(day_basis, [t.day_qty for t in sales])
    for trade, basis in zip(sales, basis_allocated, strict=True):
        if not trade.day_qty:
            continue
        event = trade.event
        trade.day_gross = round(event.row["gross_cents"] * trade.day_qty / event.qty)
        trade.day_fees = round(event.row["fees_cents"] * trade.day_qty / event.qty)
        if not emit:
            continue
        cost_status = event.status if event.status != "KNOWN" else uncovered
        if cost_status != "KNOWN":
            _event_reason(pending, cost_status, event)
        for identifier in sorted(missing):
            pending.add(
                "MISSING_EVIDENCE",
                event_id=identifier,
                instrument_id=event.row["instrument_id"],
            )
        shown = _shown_trade(
            event,
            scope=_scope(asset_class, True),
            qty=trade.day_qty,
            gross=trade.day_gross,
            fees=trade.day_fees,
            basis=basis if cost_status == "KNOWN" else None,
            day_trade=True,
        )
        shown["day_buy_event_ids"] = [t.event.row["id"] for t in purchases]
        projection.trades.append(shown)


def _withholding_caps(
    trade: _Trade, asset_class: str, *, emit: bool, pending: _Pending, projection: _Projection
) -> None:
    event = trade.event
    amount = event.row["irrf_cents"]
    if not amount:
        return
    scope_day = _bucket(_scope(asset_class, True))
    scope_swing = _bucket(_scope(asset_class, False))
    choices = ({scope_day} if trade.day_qty else set()) | (
        {scope_swing} if trade.swing_qty else set()
    )
    caps: dict[str, int] = {}
    if len(choices) == 1:
        caps[choices.pop()] = amount
    elif choices == {"DAY_TRADE", "SWING_ACTIONS"}:
        mode = event.payload.get("irrf_modality")
        day = event.payload.get("irrf_day_trade_cents")
        swing = event.payload.get("irrf_swing_cents")
        if (
            type(day) is int
            and type(swing) is int
            and 0 <= day <= amount
            and 0 <= swing <= amount
            and day + swing == amount
        ):
            caps = {"DAY_TRADE": day, "SWING_ACTIONS": swing}
        elif day is None and swing is None:
            if mode in ("DAY_TRADE", "SWING_ACTIONS"):
                caps[str(mode)] = amount
            elif mode is None and event.payload.get("day_trade") is True:
                caps["DAY_TRADE"] = amount
    if caps:
        projection.credit_caps[event.row["id"]] = (event.row["trade_date"][:7], caps)
    elif emit:
        _event_reason(pending, "AMBIGUOUS_IRRF_MODALITY", event)


def _swing_trade(
    replay: _Replay,
    trade: _Trade,
    asset_class: str,
    *,
    emit: bool,
    pending: _Pending,
    projection: _Projection,
) -> None:
    e = trade.event
    kind = e.row["event_type"]
    if trade.swing_qty <= 0:
        if emit and not e.qty:
            _event_reason(pending, "INSUFFICIENT_QUANTITY", e)
        return
    position = replay.positions.setdefault(
        (e.row["instrument_id"], e.row["custody_id"]), _Position()
    )
    if kind == "BUY":
        if trade.buy_status != "KNOWN":
            position.mark(trade.buy_status, trade.buy_status)
        position.add(trade.swing_qty, e.basis(trade.swing_buy_cost))
        position.reasons.update(f"{_PROOF_PREFIX}{source}" for source in trade.buy_proofs)
        return
    insufficient = trade.swing_qty > position.qty and not position.quantity_unknown
    basis = position.consume(trade.swing_qty)
    if not emit:
        return
    if insufficient:
        _event_reason(pending, "INSUFFICIENT_QUANTITY", e)
    status = e.status if e.status != "KNOWN" else basis.status
    if status != "KNOWN" or basis.cents is None:
        _event_reason(pending, status if status != "KNOWN" else "COST_UNKNOWN", e)
    for reason in sorted(basis.reasons):
        if reason.startswith(_PROOF_PREFIX):
            pending.add(
                "MISSING_EVIDENCE",
                event_id=reason.removeprefix(_PROOF_PREFIX),
                instrument_id=e.row["instrument_id"],
            )
    projection.trades.append(
        _shown_trade(
            e,
            scope=_scope(asset_class, False),
            qty=trade.swing_qty,
            gross=e.row["gross_cents"] - trade.day_gross,
            fees=e.row["fees_cents"] - trade.day_fees,
            basis=basis.cents if status == "KNOWN" else None,
            day_trade=False,
        )
    )


def _company_event(replay: _Replay, e: _Event, month: str, pending: _Pending) -> None:
    before_disposals = len(replay.disposals)
    before_amortizations = len(replay.amortizations)
    instrument, custody = e.row["instrument_id"], e.row["custody_id"]
    kind = e.row["event_type"]
    missing = kind in _PROOF_EFFECTS and not _has_proof(e)
    if missing and kind in ("TRANSFER_OUT", "CORPORATE_REORG", "INPLIT"):
        replay.positions.setdefault((instrument, custody), _Position()).reasons.add(
            f"{_PROOF_PREFIX}{e.row['id']}"
        )
    replay.apply(e)
    if missing and kind != "TRANSFER_OUT":
        key = (e.payload.get("target_instrument_id") or instrument, custody)
        if key in replay.positions:
            replay.positions[key].reasons.add(f"{_PROOF_PREFIX}{e.row['id']}")
    if not e.row["trade_date"].startswith(month):
        return
    if kind in ("BONUS", "FII_AMORTIZATION", "CORPORATE_REORG") and missing:
        _event_reason(pending, "MISSING_EVIDENCE", e)
    if len(replay.disposals) > before_disposals or (
        len(replay.amortizations) > before_amortizations
        and replay.amortizations[-1]["amortization_excess_cents"]
    ):
        _event_reason(pending, "UNSUPPORTED_MATERIAL_DISPOSAL", e)


def _project(
    events: list[_Event],
    instruments: dict[str, sqlite3.Row],
    month: str,
    pending: _Pending,
) -> _Projection:
    replay, result = _Replay(), _Projection()
    for day, daily in groupby(events, key=lambda event: event.row["trade_date"]):
        emit = day.startswith(month)
        daily_events = list(daily)
        groups: dict[tuple[str, str | None], list[_Trade]] = defaultdict(list)
        custodyless: set[str] = set()
        traded: dict[str, set[str]] = defaultdict(set)
        by_id: dict[str, _Trade] = {}
        for event in daily_events:
            row = event.row
            instrument, custody = row["instrument_id"], row["custody_id"]
            if not _in_scope(instruments[instrument]):
                continue
            kind = row["event_type"]
            if kind in _BUY_SELL:
                trade = _Trade(
                    event,
                    swing_buy_cost=row["gross_cents"] + row["fees_cents"],
                    buy_proofs=set() if _has_proof(event) else {row["id"]},
                    buy_status=(
                        "COST_UNKNOWN" if kind == "BUY" and not row["gross_cents"] else event.status
                    ),
                )
                by_id[row["id"]] = trade
                groups[(instrument, custody)].append(trade)
                traded[instrument].add(kind)
                if custody is None:
                    custodyless.add(instrument)
        for (instrument, _), trades in groups.items():
            if instrument in custodyless and traded[instrument] == _BUY_SELL:
                if emit:
                    pending.add("MISSING_INTERMEDIARY", instrument_id=instrument, trade_date=day)
                # An ambiguous previous session taints cost, even if a later month is audited.
                for trade in trades:
                    trade.buy_status = "PENDING_PROOF"
            else:
                _group_day_trades(
                    trades,
                    instruments[instrument]["asset_class"],
                    emit,
                    pending,
                    result,
                )
        for event in daily_events:
            row = event.row
            kind = row["event_type"]
            instrument = row["instrument_id"]
            asset_class = instruments[instrument]["asset_class"]
            if not _in_scope(instruments[instrument]):
                if emit:
                    result.out.append(
                        {
                            **event.trace(),
                            "asset_class": asset_class,
                            "currency": instruments[instrument]["currency"],
                            "status": _OUT,
                        }
                    )
            elif kind in ("JCP", "DIVIDEND"):
                result.income.append(event)
            elif settlement := by_id.get(row["id"]):
                if emit and kind == "SELL":
                    _copy_event_proof(event, pending)
                    if not row["gross_cents"]:
                        _event_reason(pending, "MISSING_SALE_PROCEEDS", event)
                _swing_trade(
                    replay,
                    settlement,
                    asset_class,
                    emit=emit,
                    pending=pending,
                    projection=result,
                )
                _withholding_caps(
                    settlement, asset_class, emit=emit, pending=pending, projection=result
                )
            else:
                _company_event(replay, event, month, pending)
    return result


class _Rules:
    def __init__(self, conn: sqlite3.Connection, pending: _Pending) -> None:
        self.conn = conn
        self.pending = pending
        self.selected: dict[tuple[str, str, str], dict[str, Any] | None] = {}

    def get(self, scope: str, event: str, day: str) -> dict[str, Any] | None:
        key = (scope, event, day)
        if key not in self.selected:
            self.selected[key] = resolve_tax_rule(
                self.conn, asset_scope=scope, trigger_event=event, fact_date=day
            )
        return self.selected[key]

    def trace(self) -> list[dict[str, Any]]:
        return [
            {
                "asset_scope": scope,
                "trigger_event": event,
                "fact_date": day,
                "rule_id": rule["id"],
                "version": rule["version"],
                "regulation_status": rule["regulation_status"],
                "legal_ref": rule["legal_ref"],
                "params": rule["params"],
            }
            for (scope, event, day), rule in sorted(self.selected.items())
            if rule is not None
        ]


def _rate(rule: dict[str, Any]) -> Fraction:
    raw = rule["params"].get("rate_decimal")
    if not isinstance(raw, str) or len(raw) > 64:
        raise PfoError("VALIDATION_ERROR", "Alíquota fiscal não representada por string decimal.")
    parsed = parse_decimal_rate(raw)
    if not 0 <= parsed <= 1:
        raise PfoError("VALIDATION_ERROR", "Alíquota fiscal fora do intervalo permitido.")
    return Fraction(parsed)


def _proventos(
    events: Iterable[_Event], instruments: dict[str, sqlite3.Row], rules: _Rules, month: str
) -> dict[str, Any]:
    jcp = []
    payers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    warnings = []
    for event in events:
        row, detail = event.row, event.payload
        day = (
            detail.get("credit_date")
            or detail.get("payment_date")
            or row["settle_date"]
            or row["trade_date"]
        )
        try:
            fact_date = parse_iso_date(day, field_name="fact_date").isoformat()
        except PfoError:
            if row["trade_date"].startswith(month):
                warnings.append({"event_id": row["id"], "code": "INVALID_INCOME_FACT_DATE"})
            continue
        if not fact_date.startswith(month):
            continue
        if row["event_type"] == "JCP":
            rule = rules.get("JCP", "JCP", fact_date)
            expected = None
            if rule and rule["regulation_status"] == CONFIRMED:
                try:
                    expected = round(row["gross_cents"] * _rate(rule))
                except PfoError:
                    warnings.append({"event_id": row["id"], "code": "INVALID_JCP_RATE"})
            jcp.append(
                {
                    "event_id": row["id"],
                    "fact_date": fact_date,
                    "gross_cents": row["gross_cents"],
                    "observed_irrf_cents": row["irrf_cents"],
                    "expected_irrf_cents": expected,
                    "rate_decimal": rule["params"].get("rate_decimal")
                    if expected is not None and rule is not None
                    else None,
                    "rule_version": rule["version"] if rule else None,
                }
            )
        else:
            rule = rules.get("DIVIDEND_HIGH_INCOME_2026", "DIVIDEND", fact_date)
            if not rule:
                continue
            threshold = rule["params"].get("monthly_payer_threshold_cents")
            if type(threshold) is not int or threshold < 0:
                warnings.append({"event_id": row["id"], "code": "INVALID_DIVIDEND_THRESHOLD"})
                continue
            issuer = instruments[row["instrument_id"]]["issuer"]
            payer_code = detail.get("payer_cnpj") or detail.get("payer_id")
            if isinstance(payer_code, str) and payer_code.strip():
                normalized = re.sub(r"[\s./-]+", "", payer_code).upper()
                payer_key = f"id:{_sha(normalized)[:24]}"
            elif issuer and issuer.strip():
                payer_key = f"issuer:{' '.join(issuer.casefold().split())}"
            else:
                warnings.append({"event_id": row["id"], "code": "DIVIDEND_PAYER_UNKNOWN"})
                continue
            payers[payer_key].append(
                {
                    "event_id": row["id"],
                    "gross_cents": row["gross_cents"],
                    "issuer": issuer,
                    "threshold_cents": threshold,
                    "regulation_status": rule["regulation_status"],
                }
            )
    alerts = []
    for key, payments in sorted(payers.items()):
        gross = sum(p["gross_cents"] for p in payments)
        threshold = payments[-1]["threshold_cents"]
        if gross > threshold:
            alerts.append(
                {
                    "payer_key": key,
                    "gross_cents": gross,
                    "threshold_cents": threshold,
                    "event_ids": [p["event_id"] for p in payments],
                    "regulation_status": (
                        DRAFT_PENDING_REGULATION
                        if any(p["regulation_status"] == DRAFT_PENDING_REGULATION for p in payments)
                        else CONFIRMED
                    ),
                    "included_in_darf": False,
                }
            )
    return {"jcp": jcp, "dividend_alerts": alerts, "warnings": warnings}


def _bucket_report(
    conn: sqlite3.Connection, projection: _Projection, rules: _Rules, month: str, day: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    by_scope: dict[str, dict[str, Any]] = {}
    for item in projection.trades:
        scope = item["asset_scope"]
        summary = by_scope.setdefault(scope, {"gross_cents": 0, "net_gain_cents": 0})
        summary["gross_cents"] += item["gross_cents"]
        gain = item["gain_loss_cents"]
        if summary["net_gain_cents"] is None or gain is None:
            summary["net_gain_cents"] = None
        else:
            summary["net_gain_cents"] += gain
    eligible: dict[str, list[tuple[str, int, Fraction]]] = defaultdict(list)
    swing = by_scope.get("ACOES_SWING", {})
    exemption: dict[str, Any] = {
        "gross_sales_cents": swing.get("gross_cents", 0),
        "threshold_cents": None,
        "within_limit": None,
        "exempt_gain_cents": 0,
    }
    swing_rule = rules.get("ACOES_SWING", "SELL", day)
    if swing_rule and swing_rule["regulation_status"] == CONFIRMED:
        threshold = swing_rule["params"].get("exemption_sales_cents")
        if type(threshold) is int and threshold >= 0:
            exemption["threshold_cents"] = threshold
            exemption["within_limit"] = exemption["gross_sales_cents"] <= threshold
    for scope, summary in sorted(by_scope.items()):
        rule = rules.get(scope, "SELL", day)
        try:
            if rule is None or rule["regulation_status"] != CONFIRMED:
                raise PfoError("VALIDATION_ERROR", "Regra fiscal sem confirmação.")
            rate = _rate(rule)
            code = rule["params"].get("darf_code")
            if code != "6015" or (scope == "ACOES_SWING" and exemption["threshold_cents"] is None):
                raise PfoError("VALIDATION_ERROR", "Parâmetros do escopo automático incompletos.")
        except PfoError:
            rules.pending.add("TAX_RULE_UNAVAILABLE", asset_scope=scope, fact_date=day)
            continue
        summary["rate_decimal"] = rule["params"]["rate_decimal"]
        gain = summary["net_gain_cents"]
        if gain is None:
            continue
        if scope == "ACOES_SWING" and exemption["within_limit"] and gain > 0:
            exemption["exempt_gain_cents"] = gain
            gain = 0
        eligible[_bucket(scope)].append((scope, gain, rate))
    previous = get_loss_buckets(conn, context_id="PF", up_to_month=month)
    opening: dict[str, int] = {}
    for row in previous:
        opening[row["bucket_type"]] = (
            row["opening_cents"] if row["month_ref"] == month else row["closing_cents"]
        )
    buckets = {}
    for bucket in _BUCKETS:
        opening_cents = opening.get(bucket, 0)
        taxable_entries = eligible.get(bucket, [])
        net = sum(entry[1] for entry in taxable_entries)
        compensated = min(opening_cents, max(0, net))
        accrued = max(0, -net)
        base = max(0, net) - compensated
        rates = {entry[2] for entry in taxable_entries if entry[1] > 0}
        tax = 0
        if base and len(rates) > 1:
            if compensated or any(entry[1] < 0 for entry in taxable_entries):
                rules.pending.add("MIXED_RATES_REQUIRE_REVIEW", bucket_type=bucket)
            else:
                tax = round(sum((gain * rate for _, gain, rate in taxable_entries), Fraction(0)))
        elif base and rates:
            tax = round(base * next(iter(rates)))
        buckets[bucket] = {
            "opening_cents": opening_cents,
            "closing_cents": opening_cents - compensated + accrued,
            "delta_cents": accrued - compensated,
            "loss_compensated_cents": compensated,
            "new_loss_cents": accrued,
            "net_gain_cents": net,
            "taxable_gain_cents": base,
            "tax_before_irrf_cents": tax,
            "irrf_consumed_cents": 0,
            "tax_due_cents": tax,
            "scopes": sorted(scope for scope in by_scope if _bucket(scope) == bucket),
        }
    return buckets, {"by_scope": by_scope, "stock_exemption": exemption}


def _check_loss_state(
    conn: sqlite3.Connection, month: str, buckets: dict[str, Any], pending: _Pending
) -> None:
    for row in conn.execute(
        """
        SELECT * FROM loss_carryforward_buckets
        WHERE context_id = 'PF' AND month_ref >= ? ORDER BY month_ref, bucket_type
        """,
        (month,),
    ):
        bucket = row["bucket_type"]
        change = buckets[bucket]
        if not change["scopes"]:
            continue
        if row["month_ref"] > month:
            pending.add(
                "LATER_LOSS_PERIOD_ALREADY_RECORDED", bucket_type=bucket, month_ref=row["month_ref"]
            )
        elif row["delta_cents"] not in (0, change["delta_cents"]):
            pending.add("LOSS_MONTH_ALREADY_RECORDED", bucket_type=bucket, month_ref=month)


def _store_losses(conn: sqlite3.Connection, month: str, buckets: dict[str, Any]) -> None:
    for bucket, value in buckets.items():
        if not value["scopes"]:
            continue
        existing = conn.execute(
            """
            SELECT * FROM loss_carryforward_buckets
            WHERE context_id = 'PF' AND bucket_type = ? AND month_ref = ?
            """,
            (bucket, month),
        ).fetchone()
        if existing is not None and existing["delta_cents"] == 0 and value["delta_cents"]:
            # A same-month opening seeded before any close can be used once.
            # The caller has already ruled out both a completed close and later usage.
            after = {
                **dict(existing),
                "delta_cents": value["delta_cents"],
                "closing_cents": value["closing_cents"],
            }
            conn.execute(
                """
                UPDATE loss_carryforward_buckets SET delta_cents = ?, closing_cents = ?
                WHERE context_id = 'PF' AND id = ? AND delta_cents = 0
                """,
                (after["delta_cents"], after["closing_cents"], existing["id"]),
            )
            record_audit(
                conn,
                entity_type="loss_carryforward_buckets",
                entity_id=existing["id"],
                action="APPLY_CLOSE",
                before=dict(existing),
                after=after,
            )
        else:
            record_loss_bucket(
                conn,
                context_id="PF",
                bucket_type=bucket,
                month_ref=month,
                opening_cents=value["opening_cents"],
                delta_cents=value["delta_cents"],
                closing_cents=value["closing_cents"],
            )


def _check_credit_state(
    conn: sqlite3.Connection,
    month: str,
    caps: dict[str, tuple[str, dict[str, int]]],
    pending: _Pending,
) -> None:
    for row in get_irrf_credits(conn, context_id="PF"):
        ev = row["source_event_id"]
        if (
            (entry := caps.get(ev))
            and entry[0] == month
            and (row["month_ref"] != month or row["amount_cents"] != sum(entry[1].values()))
        ):
            pending.add("IRRF_SOURCE_CONFLICT", event_id=ev, credit_id=row["id"])


def _consume_by_mode(
    conn: sqlite3.Connection,
    month: str,
    buckets: dict[str, Any],
    caps: dict[str, tuple[str, dict[str, int]]],
) -> list[dict[str, Any]]:
    for event_id, (period, amounts) in sorted(caps.items()):
        if period == month:
            record_irrf_credit(
                conn,
                context_id="PF",
                month_ref=month,
                amount_cents=sum(amounts.values()),
                source_event_id=event_id,
            )
    previously_used: dict[tuple[str, str], int] = defaultdict(int)
    prior_modes: dict[str, dict[str, int]] = {}
    for row in conn.execute(
        """
        SELECT memory_json FROM tax_monthly_closings WHERE context_id = 'PF'
          AND status <> 'PENDENTE' AND month_ref < ?
          AND rowid IN (
              SELECT MIN(rowid) FROM tax_monthly_closings
              WHERE context_id = 'PF' AND status <> 'PENDENTE' AND month_ref < ?
              GROUP BY month_ref
          )
        """,
        (month, month),
    ):
        past = json.loads(row[0])
        prior_modes.update(past.get("irrf_source_modes", {}))
        for item in past.get("irrf_allocations", []):
            previously_used[(item["credit_id"], item["bucket_type"])] += item["amount_cents"]
    allocations = []
    for credit in get_irrf_credits(conn, context_id="PF", only_available=True):
        event_id = credit["source_event_id"]
        if event_id not in caps:
            continue  # A manual/unknown credit does not prove its modality.
        period, by_mode = caps[event_id]
        if credit["month_ref"] != period or period > month:
            continue
        if event_id in prior_modes and prior_modes[event_id] != by_mode:
            continue  # Never reinterpret withholding already classified by a completed period.
        if credit["amount_cents"] != sum(by_mode.values()):
            continue
        credit_id = credit["id"]
        if len(by_mode) == 1:
            key = (credit_id, next(iter(by_mode)))
            previously_used[key] = credit["consumed_cents"]
        elif credit["consumed_cents"] != sum(
            previously_used[(credit_id, mode)] for mode in by_mode
        ):
            continue  # An unclassified earlier debit must not cross modalities.
        after = credit.copy()
        for mode, cap in sorted(by_mode.items()):
            if mode == "DAY_TRADE" and period[:4] != month[:4]:
                continue
            remaining = buckets[mode]["tax_due_cents"]
            available = max(0, cap - previously_used[(credit_id, mode)])
            applied = min(remaining, available, after["amount_cents"] - after["consumed_cents"])
            if not applied:
                continue
            after["consumed_cents"] += applied
            after["available_cents"] -= applied
            buckets[mode]["tax_due_cents"] -= applied
            buckets[mode]["irrf_consumed_cents"] += applied
            allocations.append(
                {
                    "credit_id": credit_id,
                    "source_event_id": event_id,
                    "bucket_type": mode,
                    "amount_cents": applied,
                }
            )
        if after["consumed_cents"] != credit["consumed_cents"]:
            conn.execute(
                "UPDATE irrf_credits_ledger SET consumed_cents = ? WHERE id = ? AND context_id = 'PF'",
                (after["consumed_cents"], credit_id),
            )
            record_audit(
                conn,
                entity_type="irrf_credits_ledger",
                entity_id=credit_id,
                action="CONSUME",
                before=credit,
                after=after,
            )
    return allocations


def _pending_drafts(
    conn: sqlite3.Connection, month: str, pending: _Pending
) -> list[dict[str, Any]]:
    drafts = []
    for row in conn.execute(
        """
        SELECT id, json_extract(payload_json, '$.trade_date') AS trade_date
        FROM staging_drafts
        WHERE context_id = 'PF' AND target_domain = 'WEALTH'
          AND status = 'PENDENTE_CONFIRMACAO'
          AND substr(json_extract(payload_json, '$.trade_date'), 1, 7) = ?
        ORDER BY id
        """,
        (month,),
    ):
        draft = {"draft_id": row["id"], "trade_date": row["trade_date"]}
        drafts.append(draft)
        pending.add(_DRAFT_CODE, **draft)
    return drafts


def _closing_view(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    memory = json.loads(result["memory_json"])
    result["memory_json"] = memory
    result["pending_reasons"] = json.loads(result.pop("pending_reasons_json"))
    result["out_of_scope_items"] = memory["out_of_scope_items"]
    return result


def _store_closing(
    conn: sqlite3.Connection,
    month: str,
    version: str,
    memory: dict[str, Any],
    reasons: list[dict[str, Any]],
    tax: int | None,
) -> dict[str, Any]:
    final = not reasons
    if final != (tax is not None):
        raise PfoError("INTEGRITY_ERROR", "Fechamento fiscal incompatível com suas pendências.")
    pays = tax is not None and tax > 0
    closing_id = new_id("tax_close")
    row = {
        "id": closing_id,
        "context_id": "PF",
        "month_ref": month,
        "rules_version": version,
        "status": "FECHADO" if pays else ("ISENTO" if final else "PENDENTE"),
        "tax_due_cents": tax,
        "darf_code": "6015" if pays else None,
        "due_date": darf_due_date(month) if pays else None,
        "memory_json": _json(memory),
        "pending_reasons_json": _json(reasons),
        "created_at": now_utc_iso(),
    }
    conn.execute(
        """
        INSERT INTO tax_monthly_closings (
            id, context_id, month_ref, rules_version, status, tax_due_cents, darf_code,
            due_date, memory_json, pending_reasons_json, created_at
        ) VALUES (
            :id, :context_id, :month_ref, :rules_version, :status, :tax_due_cents, :darf_code,
            :due_date, :memory_json, :pending_reasons_json, :created_at
        )
        """,
        row,
    )
    record_audit(
        conn,
        entity_type="tax_monthly_closings",
        entity_id=closing_id,
        action="CREATE",
        before=None,
        after={
            "context_id": "PF",
            "month_ref": month,
            "rules_version": version,
            "status": row["status"],
            "tax_due_cents": tax,
            "inputs_sha256": memory["inputs_sha256"],
            "pending_count": len(reasons),
        },
    )
    return _closing_view(row)


def close_tax_month(conn: sqlite3.Connection, *, context_id: str, month_ref: str) -> dict[str, Any]:
    """Compute and record a PF Pré-DARF only with mandatory documentary evidence."""
    if isinstance(context_id, str) and context_id.strip().upper() == "PJ":
        raise PfoError(
            "VALIDATION_ERROR",
            "Apuração automática disponível somente para PF.",
            details={"code": _OUT, "context_id": "PJ"},
        )
    first = _month_start(month_ref)
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1]).isoformat()
    month = first.isoformat()[:7]
    with transaction(conn, immediate=True):
        require_active_context(conn, context_id)
        instruments = {
            row["id"]: row
            for row in conn.execute("SELECT id, asset_class, currency, issuer FROM instruments")
        }
        events = [_Event.from_row(row) for row in _active_rows(conn, "PF", last)]
        pending = _Pending()
        drafts = _pending_drafts(conn, month, pending)
        projection = _project(events, instruments, month, pending)
        rules = _Rules(conn, pending)
        income = _proventos(projection.income, instruments, rules, month)
        buckets, calculations = _bucket_report(conn, projection, rules, month, last)
        applied_rules = rules.trace()
        version = (
            "+".join(sorted({rule["version"] for rule in applied_rules})) or "NO_APPLICABLE_RULES"
        )
        signature = _sha(
            {
                "algorithm": "pre-darf-v1",
                "month_ref": month,
                "events": [dict(event.row) for event in events],
                "instruments": {
                    key: dict(instruments[key])
                    for key in {event.row["instrument_id"] for event in events}
                },
                "drafts": drafts,
                "rules": applied_rules,
            }
        )
        past = conn.execute(
            """
            SELECT * FROM tax_monthly_closings
            WHERE context_id = 'PF' AND month_ref = ?
            ORDER BY created_at DESC, rowid DESC
            """,
            (month,),
        ).fetchall()
        latest = _closing_view(past[0]) if past else None
        completed = next((_closing_view(row) for row in past if row["status"] != "PENDENTE"), None)
        if not pending.items and completed is not None:
            old_memory = completed["memory_json"]
            if old_memory.get("inputs_sha256") == signature:
                if latest is not None and latest["id"] == completed["id"]:
                    return completed
                # Facts may have returned to the prior validated state after a pending
                # review. Restore the current status with no new ledger movements.
                return _store_closing(
                    conn,
                    month,
                    completed["rules_version"],
                    old_memory,
                    [],
                    completed["tax_due_cents"],
                )
            pending.add("CLOSING_REVIEW_REQUIRED", previous_closing_id=completed["id"])
        if completed is None:
            _check_loss_state(conn, month, buckets, pending)
            _check_credit_state(conn, month, projection.credit_caps, pending)
        reasons = pending.list()
        if (
            reasons
            and latest is not None
            and latest["status"] == "PENDENTE"
            and latest["memory_json"].get("inputs_sha256") == signature
            and latest["pending_reasons"] == reasons
        ):
            return latest
        sold_instruments = {trade["instrument_id"] for trade in projection.trades}
        evidence = [
            {
                "event_id": event.row["id"],
                "trade_date": event.row["trade_date"],
                "event_type": event.row["event_type"],
                "reference": event.row["evidence_ref"],
            }
            for event in events
            if _has_proof(event)
            and (
                event.row["instrument_id"] in sold_instruments
                or event.payload.get("target_instrument_id") in sold_instruments
            )
            and event.row["event_type"] in _PROOF_EFFECTS | {"SELL"}
        ]
        memory = {
            "inputs_sha256": signature,
            "calculation_scope": "PRE_DARF_GERENCIAL_PF",
            "rules_as_of": last,
            "rule_versions": applied_rules,
            "require_evidence": True,
            "day_trade_method": "PESO_MEDIO_DAS_COMPRAS_NO_PREGAO_POR_INTERMEDIARIO",
            "day_trade_reconciliation_note": (
                "O Pré-DARF usa média ponderada gerencial; para a apuração oficial, "
                "confira a ordenação dos negócios indicada pela Receita Federal."
            ),
            "trades": sorted(
                projection.trades, key=lambda row: (row["trade_date"], row["event_id"], row["mode"])
            ),
            **calculations,
            "jcp": income["jcp"],
            "dividend_alerts": income["dividend_alerts"],
            "income_warnings": income["warnings"],
            "out_of_scope_items": projection.out,
            "evidence": evidence,
        }
        if reasons:
            memory["buckets"] = {
                key: {
                    "opening_cents": value["opening_cents"],
                    "closing_cents": None,
                    "tax_due_cents": None,
                }
                for key, value in buckets.items()
            }
            memory["irrf_allocations"] = []
            return _store_closing(conn, month, version, memory, reasons, None)
        _store_losses(conn, month, buckets)
        memory["irrf_allocations"] = _consume_by_mode(conn, month, buckets, projection.credit_caps)
        memory["irrf_source_modes"] = {
            event_id: modes
            for event_id, (period, modes) in projection.credit_caps.items()
            if period == month
        }
        memory["buckets"] = buckets
        tax = sum(bucket["tax_due_cents"] for bucket in buckets.values())
        if not 0 <= tax <= (1 << 63) - 1:
            raise PfoError("VALIDATION_ERROR", "Imposto calculado fora do limite de centavos.")
        return _store_closing(conn, month, version, memory, [], tax)
