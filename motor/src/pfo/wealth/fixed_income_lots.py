"""Read-only fixed-income lot valuation and review rows (FR-050, DEC-016)."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, localcontext
from fractions import Fraction
from typing import Any

from pfo.core.clock import parse_iso_date, today_in_tz
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import parse_decimal_rate
from pfo.storage.db import transaction
from pfo.wealth.ledger import _active_rows, _display, _Event, _transfer_key, rebuild_positions
from pfo.wealth.taxes_br import iof_rate_percent, regressive_ir_rate_percent

_RF = {"RENDA_FIXA_CDB", "RENDA_FIXA_LCI_LCA", "TESOURO_DIRETO"}
_AUTO = {"ACOES", "ETF_ACOES", "FIIS"}
_OUT = "OUT_OF_AUTO_TAX_SCOPE"
_MAX_CENTS = (1 << 63) - 1
_ACQUISITIONS = {"BUY", "TRANSFER_IN"}
_REALIZATIONS = {"SELL", "REDEMPTION", "INTEREST"}
_VALUATION_NOTE = (
    "Estimativas informativas por lote. O líquido principal usa a curva; a comparação com o "
    "mercado só usa marcação explícita. CDI em cache é projeção, não série histórica."
)


def _as_of(conn: sqlite3.Connection, value: str | None) -> date:
    return (
        parse_iso_date(value, field_name="as_of_date")
        if value is not None
        else today_in_tz(get_timezone(conn))
    )


def _sum_known(entries: list[int | None]) -> int | None:
    if any(item is None for item in entries):
        return None
    return sum(item for item in entries if item is not None)


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _cents(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= _MAX_CENTS else None


def _date(value: Any) -> date | None:
    if isinstance(value, str):
        try:
            return parse_iso_date(value)
        except PfoError:
            return None
    return None


def _rate(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, str | int) or len(str(value)) > 64:
        return None
    try:
        rate = parse_decimal_rate(value)
        exponent = rate.as_tuple().exponent
        return (
            rate if isinstance(exponent, int) and exponent >= -30 and -1 < rate <= 1_000 else None
        )
    except PfoError:
        return None


def _round(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_HALF_EVEN))


def _split(cents: int, weights: list[Fraction]) -> list[int]:
    """Round cumulative ratios half-even, keeping every cent of the original event."""
    total = sum(weights, Fraction(0))
    progress = Fraction(0)
    allocated = 0
    parts = []
    for weight in weights:
        progress += weight
        upto = round(cents * progress / total)
        parts.append(upto - allocated)
        allocated = upto
    return parts


def _label(context: str, instrument: sqlite3.Row) -> str:
    if context != "PF" or instrument["currency"] != "BRL":
        return _OUT
    if instrument["asset_class"] in _AUTO:
        return "IN_AUTO_TAX_SCOPE"
    if instrument["asset_class"] in _RF:
        return "LOT_ESTIMATE_ONLY"
    return _OUT


def _tax_amounts(
    *,
    gross: int | None,
    principal: int | None,
    days: int,
    regime: str,
    allowed: bool,
    coupon: bool = False,
) -> tuple[int | None, int | None, int | None]:
    if not allowed or principal is None or gross is None or days < 0:
        return None, None, None
    if regime == "ISENTO":
        return 0, 0, gross
    if regime != "REGRESSIVO_RF":
        return None, None, None
    gain = max(0, gross - principal)
    iof = 0 if coupon else _round(Decimal(gain) * iof_rate_percent(days) / 100)
    irrf = _round(Decimal(gain - iof) * regressive_ir_rate_percent(days) / 100)
    return iof, irrf, gross - iof - irrf


@dataclass(frozen=True)
class _Mark:
    value: int
    quantity: Fraction | None
    day: date
    event_id: str

    def remaining(self, quantity: Fraction | None) -> int | None:
        if self.quantity is None:
            return self.value if quantity is None else None
        if quantity is None or self.quantity == 0:
            return None
        return round(self.value * quantity / self.quantity)


@dataclass(frozen=True)
class _CacheCDI:
    value: Decimal
    fetched_at: str
    source: str


@dataclass
class _Lot:
    lot_id: str
    opening_event_id: str
    instrument: sqlite3.Row
    custody_id: str | None
    acquired: date
    quantity: Fraction | None
    principal: int | None
    contract: dict[str, Any]
    in_transit: bool = False
    evidence: set[str] = field(default_factory=set)
    marks: dict[str, _Mark] = field(default_factory=dict)
    realized: list[dict[str, Any]] = field(default_factory=list)
    coupons: list[tuple[date, int, Fraction]] = field(default_factory=list)
    reasons: set[str] = field(default_factory=set)

    @property
    def active(self) -> bool:
        return self.quantity is None or self.quantity > 0

    def add_evidence(self, event: _Event) -> None:
        if ref := _text(event.row["evidence_ref"]):
            self.evidence.add(ref)

    def record_marks(self, event: _Event, cutoff: date) -> None:
        for name, key in (("curve", "curve_value_cents"), ("market", "market_value_cents")):
            if key not in event.payload:
                continue
            raw = event.payload[key]
            observed = event.payload.get(f"{name}_value_date", event.row["trade_date"])
            value, dated = _cents(raw), _date(observed)
            if value is None or dated is None or dated < self.acquired:
                self.reasons.add(f"INVALID_{name.upper()}_MARK")
                continue
            if dated > cutoff or self.quantity == 0:
                continue
            previous = self.marks.get(name)
            if previous is None or previous.day <= dated:
                self.marks[name] = _Mark(value, self.quantity, dated, event.row["id"])


@dataclass(frozen=True)
class _Slice:
    lot: _Lot
    qty: Fraction
    principal: int | None


def _effective_day(event: _Event) -> date:
    payment = event.payload.get("payment_date") if event.row["event_type"] == "INTEREST" else None
    return (
        _date(payment) or _date(event.row["settle_date"]) or parse_iso_date(event.row["trade_date"])
    )


def _eligible(
    candidates: list[_Lot], event: _Event, *, coupon_date: date | None = None
) -> list[_Lot]:
    lot_ref = event.payload.get("lot_id")
    if lot_ref is not None and _text(lot_ref) is None:
        return []
    return sorted(
        (
            lot
            for lot in candidates
            if lot.active
            and (lot_ref is None or lot_ref in (lot.lot_id, lot.opening_event_id))
            and (coupon_date is None or lot.acquired <= coupon_date)
        ),
        key=lambda lot: lot.acquired,
    )


def _slices(candidates: list[_Lot], qty: Fraction, *, coupon: bool) -> list[_Slice]:
    if (not qty and not coupon) or not candidates:
        return []
    if coupon and len(candidates) == 1 and (not qty or candidates[0].quantity is None):
        return [_Slice(candidates[0], Fraction(1), 0)]
    if coupon and not qty:
        if any(lot.quantity is None for lot in candidates):
            return []
        qty = sum((lot.quantity or Fraction(0) for lot in candidates), Fraction(0))
    parts: list[_Slice] = []
    remaining = qty
    for lot in candidates:
        if not remaining:
            return parts
        if lot.quantity is None:
            return []
        quantity = min(remaining, lot.quantity)
        principal = (
            None if lot.principal is None else round(lot.principal * quantity / lot.quantity)
        )
        parts.append(_Slice(lot, quantity, principal))
        remaining -= quantity
    return [] if remaining else parts


def _withdraw(part: _Slice) -> None:
    lot = part.lot
    if lot.quantity is not None:
        lot.quantity -= part.qty
    if lot.principal is not None and part.principal is not None:
        lot.principal -= part.principal


class _LotReplay:
    def __init__(self, context: str, cutoff: date, instruments: dict[str, sqlite3.Row]) -> None:
        self.context = context
        self.cutoff = cutoff
        self.instruments = instruments
        self.groups: dict[tuple[str, str | None], list[_Lot]] = defaultdict(list)
        self.transit: dict[tuple[str, str], list[_Slice]] = {}
        self.unallocated: list[dict[str, Any]] = []

    def _open(self, event: _Event, carried: list[_Slice] | None) -> None:
        row, payload = event.row, event.payload
        group = self.groups[(row["instrument_id"], row["custody_id"])]
        key = _text(payload.get("lot_id")) or row["id"]
        duplicate = any(lot.active and lot.lot_id == key for lot in group)
        observed_cost = _cents(payload.get("principal_cents", row["gross_cents"]))
        contribution = row["event_type"] == "BUY"
        acquired = _date(payload.get("acquired_on")) or _effective_day(event)
        qty_known = event.qty > 0 and payload.get("quantity_unknown") is not True
        cost_known = (
            qty_known
            and event.status == "KNOWN"
            and observed_cost is not None
            and (
                observed_cost > 0
                or (
                    not contribution
                    and "principal_cents" in payload
                    and _text(row["evidence_ref"]) is not None
                )
            )
        )
        value = observed_cost if cost_known else None
        if value is not None:
            value += row["fees_cents"]
        if carried:
            for index, part in enumerate(carried, 1):
                origin = part.lot
                new = _Lot(
                    key if len(carried) == 1 else f"{key}:{index}",
                    row["id"],
                    origin.instrument,
                    row["custody_id"],
                    origin.acquired,
                    part.qty,
                    part.principal if event.status == "KNOWN" and not duplicate else None,
                    origin.contract | payload,
                    evidence=origin.evidence.copy(),
                    marks=origin.marks.copy(),
                    coupons=origin.coupons.copy(),
                    reasons=origin.reasons.copy(),
                )
                new.add_evidence(event)
                new.record_marks(event, self.cutoff)
                group.append(new)
            return
        lot = _Lot(
            key if not duplicate else row["id"],
            row["id"],
            self.instruments[row["instrument_id"]],
            row["custody_id"],
            acquired,
            event.qty if qty_known else None,
            value if not duplicate else None,
            payload,
        )
        if duplicate:
            lot.reasons.add("DUPLICATE_LOT_REFERENCE")
        if value is None:
            lot.reasons.add(event.status if event.status != "KNOWN" else "OPENING_COST_UNPROVEN")
        if not contribution and _transfer_key(payload) is not None:
            lot.principal = None
            lot.quantity = None
            lot.reasons.add("TRANSFER_BASIS_UNRESOLVED")
        lot.add_evidence(event)
        lot.record_marks(event, self.cutoff)
        group.append(lot)

    def apply(self, event: _Event) -> None:
        row = event.row
        instrument, custody, kind = row["instrument_id"], row["custody_id"], row["event_type"]
        if self.instruments[instrument]["asset_class"] not in _RF:
            return
        when = _effective_day(event)
        if when > self.cutoff and kind in _REALIZATIONS | {"TRANSFER_OUT", "TRANSFER_IN"}:
            return
        key = _transfer_key(event.payload) if kind in ("TRANSFER_IN", "TRANSFER_OUT") else None
        transfer = (instrument, key) if key is not None else None
        if kind in _ACQUISITIONS:
            carried = self.transit.get(transfer) if transfer is not None else None
            if carried and sum((part.qty for part in carried), Fraction(0)) != event.qty:
                carried = None
            if carried and transfer is not None:
                del self.transit[transfer]
            self._open(event, carried)
            return
        if kind not in _REALIZATIONS | {"TRANSFER_OUT"}:
            return
        coupon = kind == "INTEREST"
        candidates = _eligible(
            self.groups[(instrument, custody)],
            event,
            coupon_date=(_date(event.payload.get("ex_date")) or when) if coupon else None,
        )
        parts = _slices(candidates, event.qty, coupon=coupon)
        if not parts:
            self.unallocated.append(
                {
                    **event.trace(),
                    "actual_irrf_cents": row["irrf_cents"],
                    "evidence_ref": row["evidence_ref"],
                    "reason": "LOT_ALLOCATION_UNPROVEN",
                }
            )
            if not coupon:
                for lot in candidates:
                    lot.quantity = None
                    lot.principal = None
                    lot.marks.clear()
                    lot.reasons.add("LOT_ALLOCATION_UNPROVEN")
            return
        if kind == "TRANSFER_OUT":
            for part in parts:
                part.lot.add_evidence(event)
                _withdraw(part)
            if transfer is not None:
                self.transit.setdefault(transfer, []).extend(parts)
            return
        weights = [part.qty for part in parts]
        money = zip(
            _split(row["gross_cents"], weights),
            _split(row["fees_cents"], weights),
            _split(row["irrf_cents"], weights),
            strict=True,
        )
        for part, (gross, fees, actual) in zip(parts, money, strict=True):
            lot = part.lot
            taxable_cost = (0 if lot.principal is not None else None) if coupon else part.principal
            iof, estimated, _ = _tax_amounts(
                gross=max(0, gross - fees),
                principal=taxable_cost if event.status == "KNOWN" else None,
                days=(when - lot.acquired).days,
                regime=lot.instrument["tax_regime"],
                allowed=_label(self.context, lot.instrument) == "LOT_ESTIMATE_ONLY",
                coupon=coupon,
            )
            lot.realized.append(
                {
                    "event_id": row["id"],
                    "kind": kind,
                    "date": when.isoformat(),
                    "gross_cents": gross,
                    "fees_cents": fees,
                    "principal_redeemed_cents": (None if coupon else part.principal),
                    "estimated_iof_cents": iof,
                    "estimated_irrf_cents": estimated,
                    "actual_irrf_cents": actual,
                    "evidence_ref": row["evidence_ref"],
                    "diff_cents": None if estimated is None else actual - estimated,
                }
            )
            lot.add_evidence(event)
            if coupon and lot.quantity is not None and lot.quantity > 0:
                lot.coupons.append((when, gross, lot.quantity))
            elif not coupon:
                _withdraw(part)
            if len(parts) == 1:
                lot.record_marks(event, self.cutoff)

    def lots(self) -> list[_Lot]:
        lots = [lot for group in self.groups.values() for lot in group]
        for (_, key), pieces in sorted(self.transit.items()):
            for index, part in enumerate(pieces, 1):
                origin = part.lot
                lots.append(
                    _Lot(
                        f"in_transit:{key}:{index}",
                        origin.opening_event_id,
                        origin.instrument,
                        None,
                        origin.acquired,
                        part.qty,
                        part.principal,
                        origin.contract,
                        in_transit=True,
                        evidence=origin.evidence.copy(),
                        marks=origin.marks.copy(),
                        coupons=origin.coupons.copy(),
                        reasons=origin.reasons.copy(),
                    )
                )
        return lots


def _local_cdi(conn: sqlite3.Connection, cutoff: date) -> _CacheCDI | None:
    row = conn.execute(
        "SELECT value_decimal, source, fetched_at FROM market_cache WHERE indicator = ?", ("CDI",)
    ).fetchone()
    if row is None:
        return None
    fetched = _date(row["fetched_at"][:10])
    rate = _rate(row["value_decimal"])
    if fetched is None or fetched > cutoff or rate is None:
        return None
    return _CacheCDI(rate, row["fetched_at"], row["source"])


def _weekdays_since(start: date, end: date) -> int:
    """Approximate CDI days without inventing historical rates or holiday observations."""
    weeks, remainder = divmod(max(0, (end - start).days), 7)
    return weeks * 5 + sum((start.weekday() + day) % 7 < 5 for day in range(1, remainder + 1))


def _decimal_quantity(qty: Fraction) -> Decimal:
    return Decimal(qty.numerator) / qty.denominator


def _curve(
    lot: _Lot, cutoff: date, cdi: _CacheCDI | None
) -> tuple[int | None, str, dict[str, Any]]:
    if (mark := lot.marks.get("curve")) and (value := mark.remaining(lot.quantity)) is not None:
        return value, "EXPLICIT", {"date": mark.day.isoformat(), "event_id": mark.event_id}
    principal = lot.principal
    if principal is None:
        return None, "UNAVAILABLE", {}
    ends = _date(lot.contract.get("maturity_date"))
    through = min(cutoff, ends) if ends and ends >= lot.acquired else cutoff
    days = max(0, (through - lot.acquired).days)
    annual = _rate(lot.contract.get("rate_annual_decimal"))
    pct_cdi = _rate(lot.contract.get("rate_pct_cdi"))
    details: dict[str, Any] = {}
    try:
        with localcontext() as precise:
            precise.prec = 60
            precise.rounding = ROUND_HALF_EVEN
            if annual is not None:
                factor_base = Decimal(1) + annual
                result = principal * precise.power(factor_base, Decimal(days) / 365)
                source = "CONTRACTED_ANNUAL_RATE"
                details = {"day_count": "ACT/365", "rate_annual_decimal": str(annual), "days": days}
            elif pct_cdi is not None and pct_cdi >= 0 and cdi is not None:
                business_days = _weekdays_since(lot.acquired, through)
                # SGS series 12 is consumed by market_cache in percent per day.
                factor_base = Decimal(1) + cdi.value * pct_cdi / 10_000
                result = principal * precise.power(factor_base, business_days)
                source = "CDI_CACHE_PROJECTION"
                details = {
                    "rate_pct_cdi": str(pct_cdi),
                    "cdi_percent_per_day": str(cdi.value),
                    "cache_source": cdi.source,
                    "cache_fetched_at": cdi.fetched_at,
                    "day_count": "WEEKDAYS_PROXY",
                    "business_days": business_days,
                    "historical_series_used": False,
                }
            else:
                return principal, "PRINCIPAL_ONLY", {}
            if lot.quantity and lot.coupons:
                paid = Decimal(0)
                for paid_on, amount, units in lot.coupons:
                    span = (
                        Decimal(max(0, (through - paid_on).days)) / 365
                        if annual is not None
                        else Decimal(_weekdays_since(paid_on, through))
                    )
                    share = _decimal_quantity(lot.quantity / units)
                    paid += amount * share * precise.power(factor_base, span)
                if paid:
                    result = max(Decimal(0), result - paid)
                    details["paid_coupon_adjustment_cents"] = _round(paid)
            if 0 <= result <= _MAX_CENTS:
                return _round(result), source, {**details, "through": through.isoformat()}
    except DecimalException:
        pass
    return principal, "PRINCIPAL_ONLY", {"reason": "CURVE_ESTIMATE_OUT_OF_RANGE"}


def _lot_view(lot: _Lot, context: str, cutoff: date, cdi: _CacheCDI | None) -> dict[str, Any]:
    curve, source, calculation = _curve(lot, cutoff, cdi)
    market_mark = lot.marks.get("market")
    market = market_mark.remaining(lot.quantity) if market_mark is not None else None
    days = (cutoff - lot.acquired).days
    label = _label(context, lot.instrument)
    regime = lot.instrument["tax_regime"]
    iof, irrf, net = _tax_amounts(
        gross=curve,
        principal=lot.principal,
        days=days,
        regime=regime,
        allowed=label == "LOT_ESTIMATE_ONLY",
    )
    _, _, net_market = _tax_amounts(
        gross=market,
        principal=lot.principal,
        days=days,
        regime=regime,
        allowed=label == "LOT_ESTIMATE_ONLY",
    )
    observed = sum(event["actual_irrf_cents"] for event in lot.realized)
    estimated = _sum_known([event["estimated_irrf_cents"] for event in lot.realized])
    status = "KNOWN" if lot.principal is not None else "COST_UNKNOWN"
    return {
        "lot_id": lot.lot_id,
        "opening_event_id": lot.opening_event_id,
        "context_id": context,
        "instrument_id": lot.instrument["id"],
        "custody_id": lot.custody_id,
        "asset_class": lot.instrument["asset_class"],
        "name": lot.instrument["name"],
        "issuer": lot.instrument["issuer"],
        "currency": lot.instrument["currency"],
        "tax_regime": regime,
        "tax_scope_label": label,
        "auto_tax_closed": False,
        "acquired_on": lot.acquired.isoformat(),
        "holding_days": max(0, days),
        "qty_decimal": None if lot.quantity is None else _display(lot.quantity),
        "in_transit": lot.in_transit,
        "status": "OPEN" if lot.active else "CLOSED",
        "cost_status": status,
        "principal_cents": lot.principal,
        "curve_balance_cents": curve,
        "curve_source": source,
        "curve_calculation": calculation,
        "market_value_cents": market,
        "market_value_date": market_mark.day.isoformat()
        if market is not None and market_mark
        else None,
        "market_value_event_id": market_mark.event_id
        if market is not None and market_mark
        else None,
        "estimated_net_cents": net,
        "estimated_net_basis": "CURVE" if net is not None else None,
        "estimated_net_at_market_cents": net_market,
        "estimated_iof_cents": iof,
        "estimated_irrf_cents": irrf,
        "irrf_reconciliation": {
            "basis": "REALIZED_EVENTS_ONLY",
            "status": "NO_REALIZATIONS"
            if not lot.realized
            else ("UNAVAILABLE" if estimated is None else "COMPARED"),
            "estimated_irrf_cents": estimated,
            "actual_irrf_cents": observed,
            "diff_cents": None if estimated is None else observed - estimated,
            "events": lot.realized,
        },
        "evidence_refs": sorted(lot.evidence),
        "pending_reasons": sorted(lot.reasons),
    }


def _catalog(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {row["id"]: row for row in conn.execute("SELECT * FROM instruments ORDER BY id")}


def _reports(
    conn: sqlite3.Connection,
    context: str,
    cutoff: date,
    catalog: dict[str, sqlite3.Row],
    events: list[_Event],
) -> dict[str, Any]:
    replay = _LotReplay(context, cutoff, catalog)
    for event in events:
        replay.apply(event)
    cdi = _local_cdi(conn, cutoff)
    lots: list[dict[str, Any]] = []
    closed: list[dict[str, Any]] = []
    for lot in replay.lots():
        view = _lot_view(lot, context, cutoff, cdi)
        (lots if lot.active else closed).append(view)
    return {
        "context_id": context,
        "as_of_date": cutoff.isoformat(),
        "lots": lots,
        "closed_lots": closed,
        "unallocated_events": replay.unallocated,
        "auto_tax_closed": False,
        "allocation_complete": not replay.unallocated,
        "valuation_note": _VALUATION_NOTE,
    }


def evaluate_fixed_income_lots(
    conn: sqlite3.Connection, *, context_id: str, as_of_date: str | None = None
) -> dict[str, Any]:
    """Reconstruct the portfolio's fixed-income lots at one consistent read snapshot."""
    with transaction(conn):
        context = require_active_context(conn, context_id)
        cutoff = _as_of(conn, as_of_date)
        catalog = _catalog(conn)
        events = [
            _Event.from_row(row)
            for row in _active_rows(conn, context, cutoff.isoformat())
            if catalog[row["instrument_id"]]["asset_class"] in _RF
        ]
        return _reports(conn, context, cutoff, catalog, events)


def _info_rule(
    conn: sqlite3.Connection, scope: str, cutoff: date, *, show_future: bool = False
) -> dict[str, Any] | None:
    # The registry carries public legal metadata, not PF portfolio data.
    dates = "AND effective_from <= ? AND (effective_to IS NULL OR effective_to >= ?)"
    sql = (
        "SELECT asset_scope, version, legal_ref, effective_from, effective_to, params_json "
        "FROM tax_rules_effective_from WHERE context_id = 'PF' AND asset_scope = ? "
        "AND trigger_event = 'INFO' AND regulation_status = 'CONFIRMED' "
    )
    day = cutoff.isoformat()
    row = conn.execute(
        sql + dates + " ORDER BY effective_from DESC, rowid DESC LIMIT 1", (scope, day, day)
    ).fetchone()
    if row is None and show_future:
        row = conn.execute(
            sql + "AND effective_from > ? ORDER BY effective_from ASC, rowid ASC LIMIT 1",
            (scope, day),
        ).fetchone()
    if row is None:
        return None
    params = json.loads(row["params_json"])
    return {
        "code": row["asset_scope"],
        "version": row["version"],
        "legal_ref": row["legal_ref"],
        "effective_from": row["effective_from"],
        "applicable_as_of": row["effective_from"] <= day,
        "informational_only": True,
        "threshold_cents": params.get("annual_contributions_threshold_cents"),
    }


def _vgbl_alert(
    conn: sqlite3.Connection,
    context: str,
    cutoff: date,
    catalog: dict[str, sqlite3.Row],
    events: list[_Event],
) -> dict[str, Any] | None:
    if context != "PF":
        return None
    rule = _info_rule(conn, "VGBL_600K_INFO", cutoff)
    if rule is None or (threshold := _cents(rule["threshold_cents"])) is None:
        return None
    contributions: list[_Event] = []
    for event in events:
        row, payload = event.row, event.payload
        if catalog[row["instrument_id"]]["tax_regime"] != "VGBL":
            continue
        if catalog[row["instrument_id"]]["currency"] != "BRL":
            continue
        day = _effective_day(event)
        if day.year != cutoff.year or day > cutoff:
            continue
        if row["event_type"] == "BUY" or (
            row["event_type"] == "TRANSFER_IN"
            and _transfer_key(payload) is None
            and payload.get("same_titularity") is not True
            and (payload.get("contribution") is True or row["id"].startswith("iev_legacy:1:"))
        ):
            contributions.append(event)
    observed = sum(event.row["gross_cents"] for event in contributions)
    return (
        {
            **rule,
            "year": cutoff.year,
            "contributions_cents": observed,
            "event_ids": [event.row["id"] for event in contributions],
        }
        if observed > threshold
        else None
    )


def _position_marks(
    position: dict[str, Any], events: list[_Event], cutoff: date
) -> tuple[int | None, list[str]]:
    latest: dict[str | None, _Event] = {}
    for event in events:
        if event.row["event_type"] not in ("INTEREST", "DIVIDEND", "JCP") or (
            event.payload.get("market_value_scope") == "POSITION"
        ):
            latest[event.row["custody_id"]] = event
    totals, evidence = [], []
    for custody in position["by_custody"]:
        if custody["qty_decimal"] == "0":
            continue
        mark_event = latest.get(custody["custody_id"]) if not custody["in_transit"] else None
        if not mark_event or mark_event.payload.get("market_value_scope") != "POSITION":
            return None, []
        priced = _date(mark_event.payload.get("market_value_date", mark_event.row["trade_date"]))
        value = _cents(mark_event.payload.get("market_value_cents"))
        if priced is None or priced > cutoff or value is None:
            return None, []
        totals.append(value)
        evidence.append(mark_event.row["id"])
    return (sum(totals) if totals else None), evidence


def _lot_position(lots: list[dict[str, Any]]) -> dict[str, Any]:
    principal = _sum_known([lot["principal_cents"] for lot in lots])
    market = _sum_known([lot["market_value_cents"] for lot in lots])
    curve = _sum_known([lot["curve_balance_cents"] for lot in lots])
    quantity = (
        None
        if any(lot["qty_decimal"] is None for lot in lots)
        else _display(sum((Fraction(lot["qty_decimal"]) for lot in lots), Fraction(0)))
    )
    values = [
        lot["market_value_cents"]
        if lot["market_value_cents"] is not None
        else lot["curve_balance_cents"]
        for lot in lots
    ]
    net = _sum_known([lot["estimated_net_cents"] for lot in lots])
    method = (
        "MARKET"
        if market is not None
        else (
            "MARKET_OR_CURVE"
            if any(lot["market_value_cents"] is not None for lot in lots)
            else "CURVE"
        )
    )
    patrimony = _sum_known(values)
    return {
        "qty_decimal": quantity,
        "cost_total_cents": principal,
        "market_value_cents": market,
        "curve_balance_cents": curve,
        "patrimony_cents": patrimony,
        "patrimony_source": method if patrimony is not None else "UNAVAILABLE",
        "estimated_net_cents": net,
        "cost_status": "KNOWN" if principal is not None else "COST_UNKNOWN",
        "lot_ids": [lot["lot_id"] for lot in lots],
        "evidence_refs": sorted({ref for lot in lots for ref in lot["evidence_refs"]}),
    }


def summarize_wealth_tax_scope(
    conn: sqlite3.Connection, *, context_id: str, as_of_date: str | None = None
) -> dict[str, Any]:
    """List dated patrimonial positions and evidence without closing tax outside DEC-016."""
    with transaction(conn):
        context = require_active_context(conn, context_id)
        cutoff = _as_of(conn, as_of_date)
        day = cutoff.isoformat()
        catalog = _catalog(conn)
        events = [_Event.from_row(row) for row in _active_rows(conn, context, day)]
        reports = _reports(conn, context, cutoff, catalog, events)
        by_instrument: dict[str, list[_Event]] = defaultdict(list)
        for event in events:
            by_instrument[event.row["instrument_id"]].append(event)
        active_lots: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for lot in reports["lots"]:
            active_lots[lot["instrument_id"]].append(lot)
        vgbl = _vgbl_alert(conn, context, cutoff, catalog, events)
        decripto = _info_rule(conn, "DECRIPTO_INFO", cutoff, show_future=True)

        def flags(instrument: sqlite3.Row) -> list[dict[str, Any]]:
            result = []
            asset = instrument["asset_class"]
            if asset == "CRIPTO" and decripto is not None:
                result.append(decripto)
            if instrument["tax_regime"] == "VGBL" and vgbl is not None:
                result.append(vgbl)
            if context == "PF" and (
                asset in ("EXTERIOR", "ETF_EXTERIOR") or instrument["currency"] != "BRL"
            ):
                result.append(
                    {
                        "code": "EXTERIOR_DAA",
                        "legal_ref": "Lei 14.754/2023",
                        "informational_only": True,
                    }
                )
            if context == "PJ":
                result.append({"code": "PJ_IRPJ_CSLL", "informational_only": True})
            return result

        positions = []
        ledger = rebuild_positions(conn, context_id=context, as_of_date=day)
        non_rf = {
            p["instrument_id"]: p
            for p in ledger["positions"]
            if catalog[p["instrument_id"]]["asset_class"] not in _RF
            and (p["qty_decimal"] != "0" or p["cost_status"] != "KNOWN")
        }
        for instrument_id in sorted(set(active_lots) | non_rf.keys()):
            instrument = catalog[instrument_id]
            if instrument_id in active_lots:
                position = _lot_position(active_lots[instrument_id])
            else:
                position = non_rf[instrument_id]
                market, marked_by = _position_marks(position, by_instrument[instrument_id], cutoff)
                position = {
                    **position,
                    "market_value_cents": market,
                    "patrimony_cents": market,
                    "patrimony_source": "MARKET" if market is not None else "UNAVAILABLE",
                    "market_evidence_event_ids": marked_by,
                    "evidence_refs": sorted(
                        {
                            event.row["evidence_ref"]
                            for event in by_instrument[instrument_id]
                            if _text(event.row["evidence_ref"]) is not None
                        }
                    ),
                }
            positions.append(
                {
                    **position,
                    "instrument_id": instrument_id,
                    "context_id": context,
                    "asset_class": instrument["asset_class"],
                    "currency": instrument["currency"],
                    "name": instrument["name"],
                    "issuer": instrument["issuer"],
                    "tax_regime": instrument["tax_regime"],
                    "tax_scope_label": _label(context, instrument),
                    "informational_flags": flags(instrument),
                    "auto_tax_closed": False,
                }
            )
        report_rows = []
        for kind, entries in (
            ("POSITION", positions),
            ("LOT", [*reports["lots"], *reports["closed_lots"]]),
        ):
            for item in entries:
                if item["tax_scope_label"] != _OUT:
                    continue
                report_rows.append(
                    {
                        "record_kind": kind,
                        "context_id": context,
                        "as_of_date": day,
                        "instrument_id": item["instrument_id"],
                        "lot_id": item.get("lot_id"),
                        "asset_class": item["asset_class"],
                        "tax_regime": item["tax_regime"],
                        "currency": item["currency"],
                        "qty_decimal": item["qty_decimal"],
                        "cost_total_cents": item.get(
                            "cost_total_cents", item.get("principal_cents")
                        ),
                        "cost_status": item["cost_status"],
                        "market_value_cents": item["market_value_cents"],
                        "curve_balance_cents": item.get("curve_balance_cents"),
                        "patrimony_cents": item.get(
                            "patrimony_cents",
                            item["market_value_cents"]
                            if item["market_value_cents"] is not None
                            else item.get("curve_balance_cents"),
                        ),
                        "evidence_refs": item["evidence_refs"],
                        "tax_scope_label": _OUT,
                        "informational_flags": flags(catalog[item["instrument_id"]]),
                        "auto_tax_closed": False,
                    }
                )
        return {
            **reports,
            "positions": positions,
            "export_conference_rows": report_rows,
            "informational_flags": [vgbl] if vgbl is not None else [],
        }
