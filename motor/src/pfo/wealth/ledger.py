"""Append-only investment ledger and chronological cost reconstruction (ADR-011/012)."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import parse_iso_date
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import validate_cents
from pfo.storage.db import transaction
from pfo.wealth.instruments import get_instrument, resolve_instrument_by_ticker

_ADDITIONS = frozenset({"BUY", "BONUS", "SUBSCRIPTION", "TRANSFER_IN"})
_DISPOSALS = frozenset({"SELL", "REDEMPTION", "TRANSFER_OUT"})
_INCOME = frozenset({"DIVIDEND", "JCP", "INTEREST"})
_EVENT_TYPES = (
    _ADDITIONS
    | _DISPOSALS
    | _INCOME
    | {
        "SPLIT",
        "INPLIT",
        "RIGHTS_SELL",
        "FII_AMORTIZATION",
        "CORPORATE_REORG",
    }
)
_COST_STATUS = {"KNOWN": 0, "COST_UNKNOWN": 1, "PENDING_PROOF": 2}
_DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_MAX_CENTS = (1 << 63) - 1


def _invalid(field_name: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", f"Campo '{field_name}' inválido no evento de investimento.")


def _text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 500:
        raise _invalid(field_name)
    return value.strip()


def _decimal(value: object, field_name: str) -> Decimal:
    if type(value) is int and not 0 <= value < 10**38:
        raise _invalid(field_name)
    if type(value) is int or isinstance(value, str | Decimal):
        raw = str(value).strip()
        if len(raw) <= 100 and _DECIMAL_TEXT.fullmatch(raw):
            try:
                result = Decimal(raw)
            except InvalidOperation:
                pass
            else:
                digits = result.as_tuple()
                if (
                    result >= 0
                    and isinstance(digits.exponent, int)
                    and -24 <= digits.exponent <= 24
                    and len(digits.digits) <= 38
                    and result.adjusted() <= 37
                ):
                    return result
    raise _invalid(field_name)


def _decimal_string(value: Decimal) -> str:
    if not value:
        return "0"
    raw = format(value, "f")
    return raw.rstrip("0").rstrip(".") if "." in raw else raw


def _display(value: Fraction, *, scale: int = 24) -> str:
    # Fraction keeps every digit of the input Decimal and also represents repeating
    # quantities after a grouping. Only the JSON display is rounded.
    units = round(value * 10**scale)
    whole, fraction = divmod(abs(units), 10**scale)
    sign = "-" if units < 0 else ""
    tail = f"{fraction:0{scale}d}".rstrip("0")
    return f"{sign}{whole}.{tail}" if tail else f"{sign}{whole}"


def _cents(value: object, name: str) -> int:
    count = validate_cents(value, field_name=name)
    if count > _MAX_CENTS:
        raise _invalid(name)
    return count


def _clean_payload(value: Any, *, depth: int = 0) -> Any:
    if depth > 16:
        raise _invalid("payload")
    if value is None or type(value) in (str, int, bool):
        return value
    if isinstance(value, Decimal):
        return _decimal_string(_decimal(value, "payload"))
    if isinstance(value, list):
        return [_clean_payload(item, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or (key.endswith("_cents") and type(item) is not int):
                raise _invalid("payload")
            if isinstance(item, bool) and (
                key.endswith("_decimal") or key in {"ratio", "cost_factor"}
            ):
                raise _invalid("payload")
        return {key: _clean_payload(item, depth=depth + 1) for key, item in value.items()}
    raise _invalid("payload")


def _ratio(payload: dict[str, Any], fallback: Fraction | None = None) -> Fraction:
    value = Fraction(_decimal(payload["ratio"], "ratio")) if "ratio" in payload else fallback
    if value is None or value <= 0:
        raise _invalid("ratio")
    return value


def _transfer_key(payload: dict[str, Any]) -> str | None:
    # An explicit reference is required. Equal dates and amounts do not identify a transfer.
    primary = payload.get("transfer_id")
    alias = payload.get("transfer_pair_id")
    if primary is not None and alias is not None and primary != alias:
        raise _invalid("transfer_id")
    value = primary if primary is not None else alias
    return _text(value, "transfer_id") if value is not None else None


def _validate_payload(kind: str, payload: dict[str, Any], qty: Decimal, status: str) -> None:
    if (
        kind in _ADDITIONS | _DISPOSALS
        and qty <= 0
        and not (
            kind == "TRANSFER_IN" and payload.get("quantity_unknown") is True and status != "KNOWN"
        )
    ):
        raise _invalid("qty_decimal")
    if "quantity_unknown" in payload and (
        kind != "TRANSFER_IN"
        or type(payload["quantity_unknown"]) is not bool
        or (payload["quantity_unknown"] and status == "KNOWN")
    ):
        raise _invalid("quantity_unknown")
    if kind in {"SPLIT", "INPLIT"}:
        _ratio(payload, Fraction(qty))
    if kind == "INPLIT":
        if "retain_fractions" in payload and type(payload["retain_fractions"]) is not bool:
            raise _invalid("retain_fractions")
        if "fraction_qty_decimal" in payload:
            fraction = _decimal(payload["fraction_qty_decimal"], "fraction_qty_decimal")
            if fraction >= 1:
                raise _invalid("fraction_qty_decimal")
        if "auction_proceeds_cents" in payload:
            _cents(payload["auction_proceeds_cents"], "auction_proceeds_cents")
            if payload.get("retain_fractions") is True:
                raise _invalid("retain_fractions")
    if kind in {"TRANSFER_IN", "TRANSFER_OUT"}:
        _transfer_key(payload)
        if "same_titularity" in payload and type(payload["same_titularity"]) is not bool:
            raise _invalid("same_titularity")
    if kind == "CORPORATE_REORG":
        if "ratio" in payload:
            _ratio(payload)
        if "cost_factor" in payload:
            _decimal(payload["cost_factor"], "cost_factor")
        if "allocated_cost_cents" in payload:
            _cents(payload["allocated_cost_cents"], "allocated_cost_cents")
            if "cost_factor" in payload:
                raise _invalid("allocated_cost_cents")
        if "source_qty_after_decimal" in payload:
            _decimal(payload["source_qty_after_decimal"], "source_qty_after_decimal")
            if "target_instrument_id" not in payload:
                raise _invalid("source_qty_after_decimal")
    if kind == "RIGHTS_SELL" and "cost_basis_cents" in payload:
        _cents(payload["cost_basis_cents"], "cost_basis_cents")
    if kind in _INCOME:
        for key in ("payment_date", "ex_date"):
            if payload.get(key) is not None:
                payload[key] = parse_iso_date(payload[key], field_name=key).isoformat()


@dataclass(frozen=True)
class _Basis:
    cents: int | None
    status: str = "KNOWN"
    reasons: frozenset[str] = frozenset()


@dataclass
class _Position:
    qty: Fraction = Fraction(0)
    cents: int = 0
    status: str = "KNOWN"
    quantity_unknown: bool = False
    reasons: set[str] = field(default_factory=set)
    version: int = 0

    def mark(self, status: str, reason: str) -> None:
        if _COST_STATUS[status] > _COST_STATUS[self.status]:
            self.status = status
        self.reasons.add(reason)
        self.version += 1

    def add(self, qty: Fraction, basis: _Basis, *, quantity_unknown: bool = False) -> None:
        self.qty += qty
        self.quantity_unknown |= quantity_unknown
        if basis.cents is not None and self.status == "KNOWN":
            self.cents += basis.cents
        if _COST_STATUS[basis.status] > _COST_STATUS[self.status]:
            self.status = basis.status
        self.reasons.update(basis.reasons)
        self.version += 1

    def consume(self, qty: Fraction) -> _Basis:
        if qty > self.qty and not self.quantity_unknown:
            # A reversal or an incomplete history can leave observed disposals
            # without enough opening evidence. Do not turn them into a zero-cost sale.
            self.quantity_unknown = True
            self.mark("COST_UNKNOWN", "INSUFFICIENT_QUANTITY_EVIDENCE")
        cost = None
        if self.status == "KNOWN" and not self.quantity_unknown:
            # An exact ratio of Decimals, with one round-half-even at the cent boundary.
            cost = self.cents if qty == self.qty else round(self.cents * qty / self.qty)
            self.cents -= cost
        result = _Basis(cost, self.status, frozenset(self.reasons))
        self.qty -= qty
        self.version += 1
        if not self.quantity_unknown and not self.qty:
            self.cents = 0
            self.status = "KNOWN"
            self.reasons.clear()
        return result

    def snapshot(self) -> dict[str, Any]:
        cost = self.cents if self.status == "KNOWN" else None
        qty = _display(self.qty)
        return {
            "qty_decimal": None if self.quantity_unknown else qty,
            "quantity_unknown": self.quantity_unknown,
            "known_qty_delta_decimal": qty if self.quantity_unknown else None,
            "qty_display_rounded": not self.quantity_unknown and Fraction(qty) != self.qty,
            "cost_total_cents": cost,
            "avg_unit_cost_decimal": (
                _display(Fraction(cost, 100) / self.qty, scale=12)
                if cost is not None and self.qty > 0 and not self.quantity_unknown
                else None
            ),
            "cost_status": self.status,
            "pending_reasons": sorted(self.reasons),
        }


@dataclass(frozen=True)
class _Event:
    row: sqlite3.Row
    qty: Fraction
    price: Fraction | None
    payload: dict[str, Any]
    status: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> _Event:
        qty = Fraction(_decimal(row["qty_decimal"], "qty_decimal"))
        price = row["unit_price_decimal"]
        return cls(
            row,
            qty,
            Fraction(_decimal(price, "unit_price_decimal")) if price is not None else None,
            json.loads(row["payload_json"]),
            row["cost_status"],
        )

    def basis(self, cents: int) -> _Basis:
        if self.status == "KNOWN":
            return _Basis(cents)
        return _Basis(None, self.status, frozenset({self.status}))

    def trace(self) -> dict[str, Any]:
        return {
            "event_id": self.row["id"],
            "event_type": self.row["event_type"],
            "instrument_id": self.row["instrument_id"],
            "custody_id": self.row["custody_id"],
            "trade_date": self.row["trade_date"],
            "settle_date": self.row["settle_date"],
            "gross_cents": self.row["gross_cents"],
            "fees_cents": self.row["fees_cents"],
            "irrf_cents": self.row["irrf_cents"],
        }


@dataclass(frozen=True)
class _Arrival:
    qty: Fraction
    destination: _Position
    prior: _Position
    version: int
    status: str


class _Replay:
    def __init__(self) -> None:
        self.positions: dict[tuple[str, str | None], _Position] = {}
        self.transit: dict[tuple[str, str], _Position] = {}
        self.early: dict[tuple[str, str], _Arrival] = {}
        self.disposals: list[dict[str, Any]] = []
        self.income: list[dict[str, Any]] = []
        self.amortizations: list[dict[str, Any]] = []

    def _dispose(
        self, event: _Event, qty: Fraction, basis: _Basis, *, gross_override: int | None = None
    ) -> None:
        detail = event.trace()
        if gross_override is not None:
            detail["gross_cents"] = gross_override
            detail["disposal_kind"] = "FRACTION_AUCTION"
        if event.status != "KNOWN" and _COST_STATUS[event.status] >= _COST_STATUS[basis.status]:
            basis = event.basis(0)
        self.disposals.append(
            {
                **detail,
                "qty_sold": _display(qty),
                "cost_basis_cents": basis.cents,
                "gain_loss_cents": (
                    detail["gross_cents"] - detail["fees_cents"] - basis.cents
                    if basis.cents is not None
                    else None
                ),
                "cost_status": basis.status,
            }
        )

    def _transfer(self, event: _Event, position: _Position) -> None:
        kind = event.row["event_type"]
        key = _transfer_key(event.payload)
        transfer = (event.row["instrument_id"], key or event.row["id"])
        if kind == "TRANSFER_OUT":
            basis = position.consume(event.qty)
            if key is None and event.payload.get("same_titularity") is not True:
                return
            if arrival := self.early.pop(transfer, None):
                # Both legs can arrive out of order. Repair the provisional cost
                # only if the receiving inventory has not used that unknown basis.
                dest = arrival.destination
                if event.qty == arrival.qty and dest.version == arrival.version:
                    dest.cents = arrival.prior.cents
                    dest.status = arrival.prior.status
                    dest.reasons = arrival.prior.reasons
                    carried = (
                        basis
                        if arrival.status == "KNOWN"
                        else _Basis(None, arrival.status, frozenset({arrival.status}))
                    )
                    dest.add(Fraction(0), carried)
                else:
                    dest.mark("PENDING_PROOF", "TRANSFER_BASIS_UNRESOLVED")
                return
            transit = self.transit.setdefault(transfer, _Position())
            transit.add(event.qty, basis)
            return

        unknown_qty = event.payload.get("quantity_unknown") is True or (
            event.row["id"].startswith("iev_legacy:")
            and not event.qty
            and event.row["gross_cents"] > 0
        )
        if unknown_qty:
            position.mark("COST_UNKNOWN", "QUANTITY_UNKNOWN")
        if key is None:
            position.add(
                event.qty,
                event.basis(event.row["gross_cents"] + event.row["fees_cents"]),
                quantity_unknown=unknown_qty,
            )
        elif transfer in self.transit:
            transit = self.transit[transfer]
            if event.qty > transit.qty or unknown_qty:
                position.mark("PENDING_PROOF", "TRANSFER_QUANTITY_MISMATCH")
            observed = min(transit.qty, event.qty)
            carried = (
                transit.consume(observed)
                if observed
                else _Basis(None, "PENDING_PROOF", frozenset({"TRANSFER_BASIS_UNRESOLVED"}))
            )
            if event.status != "KNOWN":
                carried = event.basis(0)
            position.add(event.qty, carried, quantity_unknown=unknown_qty)
            if not transit.qty:
                del self.transit[transfer]
        else:
            prior = replace(position, reasons=position.reasons.copy())
            position.mark("PENDING_PROOF", "TRANSFER_WAITING_FOR_OUT")
            position.add(event.qty, event.basis(0), quantity_unknown=unknown_qty)
            if transfer not in self.early and not unknown_qty:
                self.early[transfer] = _Arrival(
                    event.qty, position, prior, position.version, event.status
                )

    def _inplit(self, event: _Event, pos: _Position) -> None:
        pos.qty /= _ratio(event.payload, event.qty)
        pos.version += 1
        remainder = pos.qty - int(pos.qty)
        fraction = (
            Fraction(_decimal(event.payload["fraction_qty_decimal"], "fraction_qty_decimal"))
            if "fraction_qty_decimal" in event.payload
            else max(Fraction(0), remainder)
        )
        proceeds = event.payload.get("auction_proceeds_cents")
        if proceeds is None and event.payload.get("retain_fractions") is not False:
            return
        if not pos.quantity_unknown and fraction > remainder:
            pos.mark("PENDING_PROOF", "AUCTION_QUANTITY_MISMATCH")
            return
        if proceeds is None or not fraction:
            if fraction or proceeds:
                pos.mark("PENDING_PROOF", "AUCTION_EVIDENCE_MISSING")
            return
        self._dispose(event, fraction, pos.consume(fraction), gross_override=proceeds)

    def _reorganize(self, event: _Event, pos: _Position) -> None:
        payload = event.payload
        factor = _ratio(payload, event.qty or Fraction(1))
        cost_factor = (
            Fraction(_decimal(payload["cost_factor"], "cost_factor"))
            if "cost_factor" in payload
            else None
        )
        allocated = payload.get("allocated_cost_cents")
        target = payload.get("target_instrument_id")
        if event.status != "KNOWN":
            pos.mark(event.status, "CORPORATE_REORG_EVIDENCE")
        if target is None:
            pos.qty *= factor
            pos.version += 1
            if pos.status == "KNOWN":
                if allocated is not None:
                    pos.cents = allocated
                elif cost_factor is not None:
                    pos.cents = round(pos.cents * cost_factor)
                elif "ratio" not in payload and not event.qty:
                    pos.mark("PENDING_PROOF", "CORPORATE_REORG_EVIDENCE")
            return

        dest = self.positions.setdefault((target, event.row["custody_id"]), _Position())
        remaining = Fraction(
            _decimal(payload.get("source_qty_after_decimal", "0"), "source_qty_after_decimal")
        )
        moved = pos.qty - remaining
        if not pos.quantity_unknown and moved <= 0:
            pos.mark("PENDING_PROOF", "CORPORATE_REORG_QUANTITY_MISMATCH")
            dest.mark("PENDING_PROOF", "CORPORATE_REORG_QUANTITY_MISMATCH")
            return
        if pos.status == "KNOWN":
            if allocated is None:
                allocated = round(
                    pos.cents * (cost_factor if cost_factor is not None else moved / pos.qty)
                )
            if allocated > pos.cents or (not remaining and allocated != pos.cents):
                pos.mark("PENDING_PROOF", "CORPORATE_REORG_COST_MISMATCH")
        if pos.status == "KNOWN":
            assert isinstance(allocated, int)
            basis = _Basis(allocated)
            pos.cents -= allocated
        else:
            basis = _Basis(None, pos.status, frozenset(pos.reasons))
        pos.qty = remaining
        pos.version += 1
        dest.add(moved * factor, basis, quantity_unknown=pos.quantity_unknown)
        if not remaining:
            pos.quantity_unknown = False
            pos.status = "KNOWN"
            pos.cents = 0
            pos.reasons.clear()

    def apply(self, event: _Event) -> None:
        row, qty = event.row, event.qty
        kind = row["event_type"]
        if kind in _INCOME:
            self.income.append(
                {
                    **event.trace(),
                    "payment_date": event.payload.get("payment_date"),
                    "ex_date": event.payload.get("ex_date"),
                    "cost_status": event.status,
                }
            )
            return
        if kind == "RIGHTS_SELL":
            self._dispose(event, qty, event.basis(event.payload.get("cost_basis_cents", 0)))
            return
        p = self.positions.setdefault((row["instrument_id"], row["custody_id"]), _Position())
        if kind in {"TRANSFER_IN", "TRANSFER_OUT"}:
            self._transfer(event, p)
        elif kind in _ADDITIONS:
            cents = row["gross_cents"]
            if kind == "BONUS":
                if not cents and event.price is not None:
                    cents = round(qty * event.price * 100)
            else:
                cents += row["fees_cents"]
            p.add(qty, event.basis(cents))
        elif kind in _DISPOSALS:
            if qty:
                self._dispose(event, qty, p.consume(qty))
            else:
                p.mark("COST_UNKNOWN", "DISPOSAL_QUANTITY_MISSING")
                self._dispose(event, qty, _Basis(None, p.status, frozenset(p.reasons)))
        elif kind == "SPLIT":
            p.qty *= _ratio(event.payload, qty)
            p.version += 1
        elif kind == "INPLIT":
            self._inplit(event, p)
        elif kind == "FII_AMORTIZATION":
            if event.status != "KNOWN":
                p.mark(event.status, "AMORTIZATION_EVIDENCE")
            excess = None
            applied = None
            if p.status == "KNOWN":
                applied = min(p.cents, row["gross_cents"])
                excess = row["gross_cents"] - applied
                p.cents -= applied
                p.version += 1
            self.amortizations.append(
                {
                    **event.trace(),
                    "cost_reduction_cents": applied,
                    "amortization_excess_cents": excess,
                    "cost_status": p.status,
                }
            )
        elif kind == "CORPORATE_REORG":
            self._reorganize(event, p)

    def snapshots(self, context: str, instrument_filter: str | None) -> list[dict[str, Any]]:
        by_instrument: dict[str, list[tuple[str | None, _Position, str | None]]] = {}
        for (instrument, custody), position in self.positions.items():
            by_instrument.setdefault(instrument, []).append((custody, position, None))
        for (instrument, transit_id), position in self.transit.items():
            by_instrument.setdefault(instrument, []).append((None, position, transit_id))
        rows: list[dict[str, Any]] = []
        for instrument, buckets in sorted(by_instrument.items()):
            if instrument_filter is not None and instrument != instrument_filter:
                continue
            total = _Position()
            by_custody: list[dict[str, Any]] = []
            for custody, p, transfer in sorted(
                buckets, key=lambda b: (b[2] is not None, b[0] or "", b[2] or "")
            ):
                total.add(
                    p.qty,
                    _Basis(
                        p.cents if p.status == "KNOWN" else None, p.status, frozenset(p.reasons)
                    ),
                    quantity_unknown=p.quantity_unknown,
                )
                by_custody.append(
                    {
                        "custody_id": custody,
                        "in_transit": transfer is not None,
                        "transfer_id": transfer,
                        **p.snapshot(),
                    }
                )
            rows.append(
                {
                    "context_id": context,
                    "instrument_id": instrument,
                    **total.snapshot(),
                    "by_custody": by_custody,
                }
            )
        return rows


def _active_rows(
    conn: sqlite3.Connection, context: str, as_of: str | None
) -> Iterator[sqlite3.Row]:
    limit = as_of or "9999-12-31"
    reversed_ids = {
        (row["instrument_id"], row["reverses_event_id"])
        for row in conn.execute(
            """
            SELECT instrument_id, reverses_event_id FROM investment_events
            WHERE context_id = ? AND event_type = 'REVERSAL' AND trade_date <= ?
            """,
            (context, limit),
        )
    }
    for row in conn.execute(
        """
        SELECT * FROM investment_events
        WHERE context_id = ? AND event_type <> 'REVERSAL' AND trade_date <= ?
        ORDER BY trade_date, created_at, id
        """,
        (context, limit),
    ):
        if (row["instrument_id"], row["id"]) not in reversed_ids:
            yield row


def rebuild_positions(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    as_of_date: str | None = None,
    instrument_id: str | None = None,
) -> dict[str, Any]:
    """Replay an inclusive effective-date snapshot. No cutoff includes all recorded dates."""
    as_of = (
        parse_iso_date(as_of_date, field_name="as_of_date").isoformat()
        if as_of_date is not None
        else None
    )
    with transaction(conn):
        ctx = require_active_context(conn, context_id)
        if instrument_id is not None:
            instrument_id = _text(instrument_id, "instrument_id")
            get_instrument(conn, instrument_id=instrument_id)
        replay = _Replay()
        for row in _active_rows(conn, ctx, as_of):
            replay.apply(_Event.from_row(row))

    def filtered(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            item
            for item in records
            if instrument_id is None or item["instrument_id"] == instrument_id
        ]

    realized = filtered(replay.disposals)
    return {
        "context_id": ctx,
        "as_of_date": as_of,
        "positions": replay.snapshots(ctx, instrument_id),
        "realized_disposals": realized,
        "realized_events": realized,
        "income_events": filtered(replay.income),
        "amortization_events": filtered(replay.amortizations),
    }


def get_positions(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    as_of_date: str | None = None,
    instrument_id: str | None = None,
) -> dict[str, Any]:
    """Read the same ledger projection as rebuild; there is no mutable position table."""
    return rebuild_positions(
        conn, context_id=context_id, as_of_date=as_of_date, instrument_id=instrument_id
    )


def _append_event(conn: sqlite3.Connection, **values: Any) -> dict[str, Any]:
    # A writer transaction serializes this rowid lookup and insert. If the
    # system clock yields an identical timestamp, the ID orders appends as made.
    sequence = conn.execute("SELECT coalesce(max(rowid), 0) + 1 FROM investment_events").fetchone()[
        0
    ]
    event_id = new_id(f"iev_{sequence:019d}")
    created_at = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    conn.execute(
        """
        INSERT INTO investment_events (
            id, context_id, instrument_id, custody_id, event_type, trade_date, settle_date,
            qty_decimal, unit_price_decimal, gross_cents, fees_cents, irrf_cents, cost_status,
            reverses_event_id, evidence_ref, payload_json, created_at
        ) VALUES (:id, :context_id, :instrument_id, :custody_id, :event_type, :trade_date, :settle_date,
            :qty_decimal, :unit_price_decimal, :gross_cents, :fees_cents, :irrf_cents, :cost_status,
            :reverses_event_id, :evidence_ref, :payload_json, :created_at)
        """,
        {
            **values,
            "id": event_id,
            "created_at": created_at,
            "payload_json": json.dumps(
                values["payload"], ensure_ascii=False, allow_nan=False, sort_keys=True
            ),
        },
    )
    audit_id = record_audit(
        conn,
        entity_type="investment_events",
        entity_id=event_id,
        action="CREATE",
        before=None,
        after={
            key: values[key]
            for key in (
                "context_id",
                "instrument_id",
                "event_type",
                "trade_date",
                "reverses_event_id",
            )
        },
    )
    rebuilt = rebuild_positions(
        conn, context_id=values["context_id"], instrument_id=values["instrument_id"]
    )
    position = next(iter(rebuilt["positions"]), None)
    return {
        **values,
        "id": event_id,
        "event_id": event_id,
        "created_at": created_at,
        "audit_id": audit_id,
        "position_snapshot": position,
        "cost_status": position["cost_status"] if position is not None else values["cost_status"],
        "event_cost_status": values["cost_status"],
    }


def record_event(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    instrument_id: str | None = None,
    ticker: str | None = None,
    custody_id: str | None = None,
    event_type: str,
    trade_date: str,
    settle_date: str | None = None,
    qty_decimal: str | int | Decimal = "0",
    unit_price_decimal: str | int | Decimal | None = None,
    gross_cents: int = 0,
    fees_cents: int = 0,
    irrf_cents: int = 0,
    cost_status: str = "KNOWN",
    evidence_ref: str | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append one event. Corrections must use reverse_event, never an in-place edit.

    Own-account transfers link by explicit transfer_id. An outbound leg with
    same_titularity but no reference remains in transit under its event ID.
    Reorganizations accept ratio and either cost_factor or allocated_cost_cents.
    A cross-instrument allocation also names target_instrument_id and, for
    partial reorganizations, source_qty_after_decimal.
    """
    kind = _text(event_type, "event_type").upper()
    status = _text(cost_status, "cost_status").upper()
    if kind not in _EVENT_TYPES:
        raise _invalid("event_type")
    if status not in _COST_STATUS:
        raise _invalid("cost_status")
    day = parse_iso_date(trade_date, field_name="trade_date").isoformat()
    settlement = (
        parse_iso_date(settle_date, field_name="settle_date").isoformat()
        if settle_date is not None
        else None
    )
    if settlement is not None and settlement < day:
        raise _invalid("settle_date")
    qty = _decimal(qty_decimal, "qty_decimal")
    price = (
        _decimal(unit_price_decimal, "unit_price_decimal")
        if unit_price_decimal is not None
        else None
    )
    gross = _cents(gross_cents, "gross_cents")
    fees = _cents(fees_cents, "fees_cents")
    irrf = _cents(irrf_cents, "irrf_cents")
    if payload is not None and not isinstance(payload, dict):
        raise _invalid("payload")
    details = _clean_payload(payload if payload is not None else {})
    _validate_payload(kind, details, qty, status)
    evidence = _text(evidence_ref, "evidence_ref") if evidence_ref is not None else None
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        key = _text(instrument_id, "instrument_id") if instrument_id is not None else None
        if ticker is not None:
            instrument = resolve_instrument_by_ticker(conn, _text(ticker, "ticker"), on_date=day)
            if instrument is None:
                raise PfoError("NOT_FOUND", "Ticker sem alias vigente na data da operação.")
            resolved = str(instrument["id"])
            if key is not None and key != resolved:
                raise _invalid("instrument_id")
            key = resolved
        if key is None:
            raise _invalid("instrument_id ou ticker")
        source_instrument = get_instrument(conn, instrument_id=key)
        custody = _text(custody_id, "custody_id") if custody_id is not None else None
        if (
            custody is not None
            and conn.execute(
                "SELECT 1 FROM custody_accounts WHERE context_id = ? AND id = ? AND deleted_at IS NULL",
                (ctx, custody),
            ).fetchone()
            is None
        ):
            raise PfoError("NOT_FOUND", "Conta de custódia não encontrada no contexto.")
        if kind == "CORPORATE_REORG" and "target_instrument_id" in details:
            target = _text(details["target_instrument_id"], "target_instrument_id")
            if target == key:
                raise _invalid("target_instrument_id")
            target_instrument = get_instrument(conn, instrument_id=target)
            if target_instrument["currency"] != source_instrument["currency"]:
                raise _invalid("target_instrument_id")
            details["target_instrument_id"] = target
        return _append_event(
            conn,
            context_id=ctx,
            instrument_id=key,
            custody_id=custody,
            event_type=kind,
            trade_date=day,
            settle_date=settlement,
            qty_decimal=_decimal_string(qty),
            unit_price_decimal=_decimal_string(price) if price is not None else None,
            gross_cents=gross,
            fees_cents=fees,
            irrf_cents=irrf,
            cost_status=status,
            reverses_event_id=None,
            evidence_ref=evidence,
            payload=details,
        )


def reverse_event(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    event_id: str,
    reason: str = "",
    trade_date: str | None = None,
) -> dict[str, Any]:
    """Append one reversal. Without a date it restates the original operation date."""
    target = _text(event_id, "event_id")
    note = "" if reason == "" else _text(reason, "reason")
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        prior = conn.execute(
            "SELECT * FROM investment_events WHERE context_id = ? AND id = ?", (ctx, target)
        ).fetchone()
        if prior is None:
            raise PfoError("NOT_FOUND", "Evento de investimento não encontrado no contexto.")
        if (
            prior["event_type"] == "REVERSAL"
            or conn.execute(
                "SELECT 1 FROM investment_events WHERE context_id = ? AND reverses_event_id = ? AND event_type = 'REVERSAL'",
                (ctx, target),
            ).fetchone()
            is not None
        ):
            raise PfoError("VALIDATION_ERROR", "Evento já revertido ou é uma reversão.")
        date = (
            parse_iso_date(trade_date, field_name="trade_date").isoformat()
            if trade_date is not None
            else prior["trade_date"]
        )
        if date < prior["trade_date"]:
            raise _invalid("trade_date")
        return _append_event(
            conn,
            context_id=ctx,
            instrument_id=prior["instrument_id"],
            custody_id=prior["custody_id"],
            event_type="REVERSAL",
            trade_date=date,
            settle_date=None,
            qty_decimal="0",
            unit_price_decimal=None,
            gross_cents=0,
            fees_cents=0,
            irrf_cents=0,
            cost_status="KNOWN",
            reverses_event_id=target,
            evidence_ref=None,
            payload={"reason": note},
        )
