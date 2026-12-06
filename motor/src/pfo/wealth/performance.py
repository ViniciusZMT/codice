"""FR-051: exact unitized performance, dated XIRR and comparable public series."""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, localcontext
from fractions import Fraction
from itertools import pairwise
from typing import Any

from pfo.core.audit import record_audit
from pfo.core.clock import parse_iso_date
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import parse_decimal_rate, validate_cents
from pfo.finance.accounts import normalize_currency
from pfo.storage.db import transaction
from pfo.wealth.ledger import _active_rows, _Event, _Replay, _transfer_key

_BENCHMARKS = ("CDI", "IPCA", "IPCA_PLUS", "IMA_B", "IBOV", "IFIX")
_TOTAL_RETURN = frozenset({"CDI", "IBOV", "IFIX", "IMA_B"})
_MAX_POINTS = 10_000
_MAX_CENTS = (1 << 63) - 1
_AMBIGUOUS = "XIRR_AMBIGUOUS"
_TOL = Decimal("1e-28")
_NPV_TOL = Decimal("1e-32")
_NOTE = (
    "TWR encadeia a variação das cotas e remove os fluxos externos. A avaliação informada "
    "em cada data é após o fluxo. Retorno simples é resultado sobre o capital aportado, "
    "sem ponderação temporal; XIRR é a taxa anualizada sobre fluxos em datas reais (ACT/365). "
    "Drawdown e volatilidade usam cotas, não valores nominais da carteira."
)


def _invalid(message: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", message)


def _exact_value(value: object, key: str) -> Decimal:
    if (
        not isinstance(value, Decimal | int | str)
        or isinstance(value, bool)
        or len(str(value)) > 100
    ):
        raise _invalid(f"Campo {key} deve ser decimal exato.")
    parsed = parse_decimal_rate(value, field_name=key)
    exponent = parsed.as_tuple().exponent
    if (
        not isinstance(exponent, int)
        or exponent < -40
        or len(parsed.as_tuple().digits) > 50
        or parsed <= 0
        or parsed.adjusted() > 24
    ):
        raise _invalid(f"Campo {key} fora da faixa de cotação suportada.")
    return parsed


def _decimal_string(value: Decimal) -> str:
    raw = format(value, "f")
    return raw.rstrip("0").rstrip(".") if "." in raw else raw


def _source(value: str) -> str:
    source = value.strip() if isinstance(value, str) else ""
    if not source or len(source) > 160 or not source.isprintable():
        raise _invalid("Fonte da série inválida.")
    return source


def _benchmark(value: str) -> str:
    code = value.strip().upper().replace("-", "_") if isinstance(value, str) else ""
    if code == "IPCA+":
        code = "IPCA_PLUS"
    if code not in _BENCHMARKS:
        raise _invalid("Benchmark não suportado.")
    return code


def upsert_market_price(
    conn: sqlite3.Connection,
    *,
    instrument_id: str,
    price_date: str,
    close_decimal: str | Decimal | int,
    source: str = "MANUAL",
    replace_existing: bool = True,
) -> dict[str, Any]:
    """Record a public close; imported quotes can elect not to override conflicts."""
    day = parse_iso_date(price_date, field_name="price_date").isoformat()
    close = _decimal_string(_exact_value(close_decimal, "close_decimal"))
    safe_source = _source(source)
    if type(replace_existing) is not bool:
        raise _invalid("replace_existing deve ser booleano.")
    with transaction(conn, immediate=True):
        if (
            conn.execute("SELECT 1 FROM instruments WHERE id = ?", (instrument_id,)).fetchone()
            is None
        ):
            raise PfoError("NOT_FOUND", "Instrumento da cotação não cadastrado.")
        previous = conn.execute(
            "SELECT * FROM market_prices_history WHERE instrument_id = ? AND price_date = ?",
            (instrument_id, day),
        ).fetchone()
        before = dict(previous) if previous is not None else None
        row = {
            "instrument_id": instrument_id,
            "price_date": day,
            "close_decimal": close,
            "source": safe_source,
        }
        if previous is not None:
            same = _exact_value(previous["close_decimal"], "close_decimal") == Decimal(close)
            if same and (previous["source"] == safe_source or not replace_existing):
                return dict(previous)
            if not replace_existing:
                raise PfoError(
                    "AMBIGUOUS_TARGET",
                    "Existe outra cotação aprovada para este instrumento e data.",
                )
        conn.execute(
            """
            INSERT INTO market_prices_history (instrument_id, price_date, close_decimal, source)
            VALUES (:instrument_id, :price_date, :close_decimal, :source)
            ON CONFLICT(instrument_id, price_date) DO UPDATE SET
                close_decimal = excluded.close_decimal, source = excluded.source
            """,
            row,
        )
        record_audit(
            conn,
            entity_type="market_prices_history",
            entity_id=f"{instrument_id}:{day}",
            action="UPDATE" if before else "CREATE",
            before=before,
            after=row,
        )
        return row


def upsert_benchmark_point(
    conn: sqlite3.Connection,
    *,
    code: str,
    ref_date: str,
    value_decimal: str | Decimal | int,
    source: str = "MANUAL",
) -> dict[str, Any]:
    """Upsert a *level* of the supplied index, not an incremental return."""
    benchmark = _benchmark(code)
    day = parse_iso_date(ref_date, field_name="ref_date").isoformat()
    row = {
        "code": benchmark,
        "ref_date": day,
        "value_decimal": _decimal_string(_exact_value(value_decimal, "value_decimal")),
        "source": _source(source),
    }
    with transaction(conn, immediate=True):
        previous = conn.execute(
            "SELECT * FROM benchmark_series WHERE code = ? AND ref_date = ?", (benchmark, day)
        ).fetchone()
        before = dict(previous) if previous is not None else None
        if row == before:
            return row
        conn.execute(
            """
            INSERT INTO benchmark_series (code, ref_date, value_decimal, source)
            VALUES (:code, :ref_date, :value_decimal, :source)
            ON CONFLICT (code, ref_date) DO UPDATE SET
                value_decimal = excluded.value_decimal, source = excluded.source
            """,
            row,
        )
        record_audit(
            conn,
            entity_type="benchmark_series",
            entity_id=f"{benchmark}:{day}",
            action="UPDATE" if before else "CREATE",
            before=before,
            after=row,
        )
        return row


def _percent(pct: Decimal) -> str:
    rounded = pct.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
    return "0.00" if rounded == 0 else format(rounded, "f")


def _point_date(value: Any) -> date:
    return parse_iso_date(value, field_name="date")


@dataclass(frozen=True)
class _Point:
    day: date
    value: int
    flow: int = 0


def _cents(value: Any, field: str, *, signed: bool = False) -> int:
    cents = validate_cents(value, field_name=field, allow_negative=signed)
    if abs(cents) > _MAX_CENTS:
        raise _invalid(f"Campo {field} fora da faixa suportada.")
    return cents


def _field(point: dict[str, Any], *aliases: str, default: Any = None) -> Any:
    provided = [point[name] for name in aliases if name in point]
    if len(provided) > 1:
        raise _invalid("Campos equivalentes não podem ser repetidos em uma avaliação.")
    return provided[0] if provided else default


def _explicit(values: list[dict[str, Any]], start: date, end: date, currency: str) -> list[_Point]:
    if not isinstance(values, list) or len(values) > _MAX_POINTS:
        raise _invalid("Informe uma lista de avaliações dentro do limite suportado.")
    collected: list[_Point] = []
    for value in values:
        if not isinstance(value, dict):
            raise _invalid("Avaliação deve ser um objeto.")
        point_currency = normalize_currency(value.get("currency", currency))
        if point_currency != currency:
            raise _invalid("Avaliação em outra moeda, sem conversão explícita.")
        day = _point_date(_field(value, "date", "valuation_date"))
        if not start <= day <= end:
            raise _invalid("Data da avaliação fora da janela solicitada.")
        flow = _cents(
            _field(value, "external_flow_cents", "flow_cents", default=0),
            "external_flow_cents",
            signed=True,
        )
        before = value.get("value_before_flow_cents")
        after = _field(value, "value_cents", "valuation_cents", "portfolio_value_cents")
        if before is not None:
            pre = _cents(before, "value_before_flow_cents")
            if after is not None and pre + flow != after:
                raise _invalid("Avaliação antes/depois não reconcilia com o fluxo.")
            after = pre + flow if after is None else after
        final = _cents(after, "value_cents")
        if final - flow < 0:
            raise _invalid("Avaliação antes do fluxo não pode ser negativa.")
        collected.append(_Point(day, final, flow))
    ordered: list[_Point] = []
    for point in sorted(collected, key=lambda item: item.day):
        if ordered and ordered[-1].day == point.day:
            prev = ordered[-1]
            if prev.flow or not point.flow or point.value - point.flow != prev.value:
                raise _invalid("Duas avaliações conflitantes na mesma data.")
            ordered[-1] = point
        else:
            ordered.append(point)
    return ordered


def _sign_changes(terms: list[tuple[int, int]]) -> int:
    return sum(terms[i - 1][1] * terms[i][1] < 0 for i in range(1, len(terms)))


def _npv(terms: list[tuple[int, int]], x: Decimal) -> Decimal:
    # Scaling by a positive exponential stabilizes large positive/negative rates
    # without changing any signs or roots. ACT/365 uses integer day distances.
    anchor = terms[0][0] if x >= 0 else terms[-1][0]
    return sum(
        (Decimal(value) * (-(Decimal(day - anchor) / 365) * x).exp() for day, value in terms),
        Decimal(0),
    )


def _bisect_root(terms: list[tuple[int, int]], left: Decimal, right: Decimal) -> Decimal:
    left_value = _npv(terms, left)
    for _ in range(200):
        mid = (left + right) / 2
        value = _npv(terms, mid)
        if not value or right - left <= _TOL:
            return mid
        if (left_value < 0) == (value < 0):
            left, left_value = mid, value
        else:
            right = mid
    raise ArithmeticError("XIRR did not converge")


def _roots(
    terms: list[tuple[int, int]], left: Decimal, right: Decimal, *, scan: bool = False
) -> tuple[list[Decimal], bool]:
    changes = _sign_changes(terms)
    if not changes:
        return [], False
    points = [left, right]
    if scan:
        # A scan covers the globally bounded log-rate interval. It supplements,
        # but cannot substitute for, splitting at derivative roots (near tangencies).
        points.extend(left + (right - left) * i / 64 for i in range(1, 64))
        if left < 0 < right:
            points.append(Decimal(0))
    if changes > 1:
        if len(terms) > 48:
            return [], True  # Cannot certify uniqueness for a long alternating cash-flow series.
        first = terms[0][0]
        # Derivative after factoring the first exponent; the omitted scale is positive.
        derived = [(d - first, -(d - first) * c) for d, c in terms[1:]]
        critical, uncertain = _roots(derived, left, right)
        if uncertain:
            return [], True
        points.extend(critical)
    points = sorted(set(points))
    exact_points: list[tuple[Decimal, Decimal]] = [(x, _npv(terms, x)) for x in points]
    crossings = []
    tangent_or_boundary = False
    for i, (x, val) in enumerate(exact_points):
        if abs(val) <= _NPV_TOL:
            if 0 < i < len(exact_points) - 1:
                before, after = exact_points[i - 1][1], exact_points[i + 1][1]
                if (before < 0) != (after < 0):
                    crossings.append(x)
                else:
                    tangent_or_boundary = True
            else:
                tangent_or_boundary = True
        if i and abs(val) > _NPV_TOL:
            prev, prior = exact_points[i - 1]
            if abs(prior) > _NPV_TOL and (val < 0) != (prior < 0):
                crossings.append(_bisect_root(terms, prev, x))
    return crossings, tangent_or_boundary


def _xirr_bounds(terms: list[tuple[int, int]]) -> tuple[Decimal, Decimal]:
    """Cauchy-style bounds on x = ln(1+r) for all positive real 1+r."""
    total = sum(abs(cash) for _, cash in terms)
    first, last = abs(terms[0][1]), abs(terms[-1][1])
    first_gap, last_gap = terms[1][0] - terms[0][0], terms[-1][0] - terms[-2][0]
    # In either tail, divide NPV by the dominant term's exponential. Each
    # other term is then bounded by exp(-gap * |x| / 365) times its magnitude.
    # These endpoints leave a factor of two of dominance for rounding margin.
    left = min(Decimal(-1), -(2 * Decimal(total - last) / last).ln() * 365 / last_gap)
    right = max(Decimal(1), (2 * Decimal(total - first) / first).ln() * 365 / first_gap)
    return left, right


def solve_xirr(cash_flows: Iterable[tuple[date, int]]) -> dict[str, Any]:
    """Return a rate only when signs and critical points prove one crossing."""
    combined: dict[date, int] = defaultdict(int)
    for day, value in cash_flows:
        combined[day] += _cents(value, "cash_flow_cents", signed=True)
    cash = sorted((day, value) for day, value in combined.items() if value)
    ambiguous = {"xirr_status": _AMBIGUOUS, "xirr_pct": None}
    if len(cash) < 2:
        return ambiguous
    first = cash[0][0]
    terms = [((day - first).days, value) for day, value in cash]
    changes = _sign_changes(terms)
    if not changes or (changes > 1 and len(terms) > 48):
        return ambiguous
    try:
        with localcontext() as ctx:
            ctx.prec = 56
            left, right = _xirr_bounds(terms)
            exponent_span = max(-left, right) * max(Decimal(1), Decimal(terms[-1][0]) / 365)
            if exponent_span >= Decimal(min(ctx.Emax, -ctx.Emin) - ctx.prec) * Decimal(10).ln():
                return ambiguous
            # With one sign change, Descartes applied in exp(-x / 365) ensures
            # a single positive root. Multiple changes require interval certification.
            roots, uncertain = _roots(terms, left, right, scan=changes > 1)
            if uncertain or len(roots) != 1 or not left < roots[0] < right:
                return ambiguous
            pct = (roots[0].exp() - 1) * 100
            if pct <= -100:
                return ambiguous  # Rounded below the representable distance from the boundary.
            if pct.adjusted() > 40:
                return {"xirr_status": "OK", "xirr_pct": format(pct, ".40E")}
            display = _percent(pct)
            return {
                "xirr_status": "OK",
                "xirr_pct": format(pct, "f").rstrip("0") if display == "-100.00" else display,
            }
    except (DecimalException, ArithmeticError):
        return ambiguous


@dataclass
class _QuoteBook:
    days: list[str]
    values: list[Fraction]

    def close(self, day: str, floor: str = "") -> Fraction | None:
        index = bisect_right(self.days, day) - 1
        return self.values[index] if index >= 0 and self.days[index] >= floor else None


def _books(conn: sqlite3.Connection, instruments: set[str], end: str) -> dict[str, _QuoteBook]:
    buckets: dict[str, _QuoteBook] = defaultdict(lambda: _QuoteBook([], []))
    asset_ids = sorted(instruments)
    for offset in range(0, len(asset_ids), 500):
        batch = asset_ids[offset : offset + 500]
        placeholders = ", ".join("?" for _ in batch)
        for row in conn.execute(
            f"""
            SELECT instrument_id, price_date, close_decimal FROM market_prices_history
            WHERE instrument_id IN ({placeholders}) AND price_date <= ?
            ORDER BY instrument_id, price_date
            """,
            (*batch, end),
        ):
            book = buckets[row["instrument_id"]]
            book.days.append(row["price_date"])
            book.values.append(Fraction(_exact_value(row["close_decimal"], "close_decimal")))
    return buckets


def _event_flow(
    event: _Event, books: dict[str, _QuoteBook], internal: set[tuple[str, str]]
) -> tuple[str, int | None]:
    row, payload = event.row, event.payload
    day = row["trade_date"]
    kind = row["event_type"]
    if kind in ("INTEREST", "DIVIDEND", "JCP"):
        payment = payload.get("payment_date") or row["settle_date"] or day
        return _point_date(payment).isoformat(), -max(
            0, row["gross_cents"] - row["irrf_cents"] - row["fees_cents"]
        )
    if kind in ("TRANSFER_IN", "TRANSFER_OUT"):
        key = _transfer_key(payload)
        if key and (row["instrument_id"], key) in internal:
            return day, 0  # Same profile; the ledger tracks the asset including time in transit.
        if key or payload.get("same_titularity") is True:
            return day, None  # An incomplete internal link must not create a return or an inflow.
        book = books.get(row["instrument_id"])
        if book is None or (close := book.close(day)) is None or event.qty <= 0:
            return day, None
        amount = round(event.qty * close * 100)
        return day, amount if kind == "TRANSFER_IN" else -amount
    if kind in ("BUY", "SUBSCRIPTION"):
        return day, row["gross_cents"] + row["fees_cents"] if row["gross_cents"] > 0 else None
    if kind in ("SELL", "REDEMPTION", "RIGHTS_SELL"):
        return day, -max(0, row["gross_cents"] - row["fees_cents"] - row["irrf_cents"])
    if kind == "FII_AMORTIZATION":
        return day, -max(0, row["gross_cents"] - row["fees_cents"] - row["irrf_cents"])
    if kind == "INPLIT" and type(payload.get("auction_proceeds_cents")) is int:
        return day, -max(
            0, payload["auction_proceeds_cents"] - row["fees_cents"] - row["irrf_cents"]
        )
    return day, 0


def _active_value(
    replay: _Replay,
    day: str,
    books: dict[str, _QuoteBook],
    floors: dict[str, str],
    currencies: dict[str, str],
    currency: str,
) -> tuple[int | None, list[str]]:
    total = Fraction(0)
    issues: set[str] = set()
    for (asset, _), position in [*replay.positions.items(), *replay.transit.items()]:
        if position.quantity_unknown or position.qty < 0:
            issues.add(f"UNPROVEN_QUANTITY:{asset}")
            continue
        if not position.qty:
            continue
        if currencies.get(asset) != currency:
            issues.add(f"NO_CURRENCY_CONVERSION:{asset}")
            continue
        book = books.get(asset)
        close = book.close(day, floors.get(asset, "")) if book is not None else None
        if close is None:
            issues.add(f"PRICE_MISSING:{asset}")
            continue
        total += position.qty * close * 100
    amount = round(total)
    if amount > _MAX_CENTS:
        issues.add("VALUATION_OUT_OF_RANGE")
    return (None if issues else amount), sorted(issues)


def _ledger_points(
    conn: sqlite3.Connection,
    context: str,
    start: date,
    end: date,
    currency: str,
) -> tuple[list[_Point], list[dict[str, Any]]]:
    first, last = start.isoformat(), end.isoformat()
    events = [_Event.from_row(row) for row in _active_rows(conn, context, last)]
    dates = {first, last}
    instruments: set[str] = set()
    legs: dict[tuple[str, str], dict[str, list[_Event]]] = defaultdict(lambda: defaultdict(list))
    for event in events:
        row = event.row
        instruments.add(row["instrument_id"])
        if isinstance(target := event.payload.get("target_instrument_id"), str):
            instruments.add(target)
        kind = row["event_type"]
        if kind in ("TRANSFER_IN", "TRANSFER_OUT") and (key := _transfer_key(event.payload)):
            legs[(row["instrument_id"], key)][kind].append(event)
        if row["trade_date"] >= first:
            dates.add(row["trade_date"])
    internal = {
        key
        for key, sides in legs.items()
        if sides["TRANSFER_IN"]
        and sides["TRANSFER_OUT"]
        and max(item.row["trade_date"] for item in sides["TRANSFER_OUT"])
        <= min(item.row["trade_date"] for item in sides["TRANSFER_IN"])
        and sum((item.qty for item in sides["TRANSFER_OUT"]), Fraction(0))
        == sum((item.qty for item in sides["TRANSFER_IN"]), Fraction(0))
    }
    books = _books(conn, instruments, last)
    for book in books.values():
        dates.update(day for day in book.days if first <= day <= last)
    currencies = {
        row["id"]: row["currency"]
        for row in conn.execute("SELECT id, currency FROM instruments")
        if row["id"] in instruments
    }
    flows: dict[str, int] = defaultdict(int)
    unproven: dict[str, list[str]] = defaultdict(list)
    for event in events:
        day, amount = _event_flow(event, books, internal)
        if not first <= day <= last:
            continue
        asset = event.row["instrument_id"]
        if amount is None:
            unproven[day].append(f"UNPROVEN_EXTERNAL_FLOW:{event.row['id']}")
        elif amount and currencies.get(asset) != currency:
            unproven[day].append(f"NO_CURRENCY_CONVERSION:{asset}")
        elif amount:
            flows[day] += amount
        if amount or amount is None:
            dates.add(day)
    if len(dates) > _MAX_POINTS:
        raise _invalid("A janela excede o limite de avaliações suportado.")
    replay = _Replay()
    cursor = 0
    floors: dict[str, str] = {}
    points: list[_Point] = []
    issues: list[dict[str, Any]] = []
    for day in sorted(dates):
        while cursor < len(events) and events[cursor].row["trade_date"] <= day:
            event = events[cursor]
            kind = event.row["event_type"]
            if kind in ("SPLIT", "INPLIT", "CORPORATE_REORG"):
                floors[event.row["instrument_id"]] = event.row["trade_date"]
                if target := event.payload.get("target_instrument_id"):
                    floors[target] = event.row["trade_date"]
            replay.apply(event)
            cursor += 1
        value, problems = _active_value(replay, day, books, floors, currencies, currency)
        amount = flows.get(day, 0)
        problems.extend(unproven.get(day, []))
        if abs(amount) > _MAX_CENTS:
            problems.append("FLOW_OUT_OF_RANGE")
        if value is None or problems:
            required = day in (first, last) or bool(amount) or day in unproven
            issues.append({"date": day, "required": required, "reasons": sorted(set(problems))})
        else:
            points.append(_Point(date.fromisoformat(day), value, amount))
    return points, issues


def _unitize(points: list[_Point]) -> tuple[list[dict[str, Any]], list[Decimal], Decimal, Decimal]:
    unit, peak, drawdown = Decimal(1), Decimal(1), Decimal(0)
    first = points[0]
    previous = first.value
    returns: list[Decimal] = []
    series = [
        {
            "date": first.day.isoformat(),
            "value_cents": first.value,
            "external_flow_cents": first.flow,
            "unit_value_decimal": "1",
            "units_decimal": str(first.value),
            "period_return_pct": None,
        }
    ]
    for point in points[1:]:
        after = Decimal(point.value)
        before = point.value - point.flow
        if before < 0 or (not previous and before) or (unit == 0 and point.value):
            raise ArithmeticError(
                "missing before-flow valuation or a series restarted after total loss"
            )
        factor = Decimal(before) / previous if previous else Decimal(1)
        unit *= factor
        if previous:
            returns.append(factor - 1)
        previous = point.value
        peak = max(peak, unit)
        drawdown = min(drawdown, unit / peak - 1)
        series.append(
            {
                "date": point.day.isoformat(),
                "value_cents": point.value,
                "external_flow_cents": point.flow,
                "unit_value_decimal": _decimal_string(unit),
                "units_decimal": _decimal_string(after / unit) if unit else None,
                "period_return_pct": _percent((factor - 1) * 100),
            }
        )
    return series, returns, unit - 1, drawdown


def _volatility(
    points: list[_Point], returns: list[Decimal], currency: str, coverage: str
) -> dict[str, Any]:
    frequency = (
        "DAILY"
        if len(points) > 1 and all((b.day - a.day).days == 1 for a, b in pairwise(points))
        else "IRREGULAR_VALUATION_POINTS"
    )
    count = len(returns)
    deviation = None
    if count >= 2:
        mean = sum(returns, Decimal(0)) / count
        variance = sum(((value - mean) * (value - mean) for value in returns), Decimal(0)) / (
            count - 1
        )
        deviation = _percent(variance.sqrt() * 100)
    return {
        "volatility_pct": deviation,
        "frequency": frequency,
        "currency": currency,
        "sample_points": count,
        "valuation_points": len(points),
        "coverage_ratio": coverage,
        "annualized": False,
    }


def calculate_performance(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    start_date: str,
    end_date: str,
    currency: str = "BRL",
    valuation_points: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Measure the investment perimeter with after-flow marks and explicit coverage."""
    start = parse_iso_date(start_date, field_name="start_date")
    end = parse_iso_date(end_date, field_name="end_date")
    if end <= start:
        raise _invalid("end_date deve ser posterior a start_date.")
    native = normalize_currency(currency)
    with transaction(conn):
        ctx = require_active_context(conn, context_id)
        if valuation_points is None:
            points, issues = _ledger_points(conn, ctx, start, end, native)
        else:
            points, issues = _explicit(valuation_points, start, end, native), []
    for boundary in (start, end):
        if not any(point.day == boundary for point in points) and not any(
            issue["date"] == boundary.isoformat() for issue in issues
        ):
            issues.append(
                {
                    "date": boundary.isoformat(),
                    "required": True,
                    "reasons": ["BOUNDARY_VALUATION_MISSING"],
                }
            )
    with localcontext() as precise:
        precise.prec = 56
        precise.rounding = ROUND_HALF_EVEN
        coverage = format(
            (Decimal(len(points)) / ((end - start).days + 1)).quantize(Decimal("0.0000")), "f"
        )
        base: dict[str, Any] = {
            "context_id": ctx,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "currency": native,
            "performance_status": "INSUFFICIENT_VALUATION",
            "twr_pct": None,
            "twr_decimal": None,
            "simple_return_pct": None,
            "xirr_pct": None,
            "xirr_status": _AMBIGUOUS,
            "max_drawdown_pct": None,
            "volatility": _volatility(points, [], native, coverage),
            "unitized_series": [],
            "sample_points": len(points),
            "coverage_ratio": coverage,
            "valuation_issues": issues,
            "valuation_source": "EXPLICIT"
            if valuation_points is not None
            else "LEDGER_MARKET_HISTORY",
            "methodology_note": _NOTE,
        }
        if len(points) < 2 or not points[0].value or any(issue["required"] for issue in issues):
            return base
        try:
            series, returns, twr, max_drawdown = _unitize(points)
        except ArithmeticError:
            issues.append({"required": True, "reasons": ["UNITIZATION_REQUIRES_VALID_OPENING"]})
            return base
        opening, terminal = points[0], points[-1]
        net_inflows = sum(point.flow for point in points[1:])
        total_invested = opening.value + sum(max(0, point.flow) for point in points[1:])
        profit = terminal.value - opening.value - net_inflows
        amounts = [
            (opening.day, -opening.value),
            *((p.day, -p.flow) for p in points[1:] if p.flow),
            (terminal.day, terminal.value),
        ]
        xirr = solve_xirr(amounts)
        return {
            **base,
            **xirr,
            "performance_status": "OK",
            "twr_pct": _percent(twr * 100),
            "twr_decimal": _decimal_string(twr),
            "simple_return_pct": _percent(Decimal(profit) * 100 / total_invested),
            "max_drawdown_pct": _percent(max_drawdown * 100),
            "volatility": _volatility(points, returns, native, coverage),
            "unitized_series": series,
            "investment_pnl_cents": profit,
            "net_external_flows_cents": net_inflows,
        }


def compare_benchmarks(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    start_date: str,
    end_date: str,
    currency: str = "BRL",
    valuation_points: list[dict[str, Any]] | None = None,
    benchmarks: list[str] | None = None,
) -> dict[str, Any]:
    """Require benchmark levels at the same calendar boundaries and in BRL."""
    if benchmarks is not None and not isinstance(benchmarks, list):
        raise _invalid("benchmarks deve ser uma lista.")
    codes = (
        tuple(dict.fromkeys(_benchmark(item) for item in benchmarks))
        if benchmarks is not None
        else _BENCHMARKS
    )
    with transaction(conn):
        portfolio = calculate_performance(
            conn,
            context_id=context_id,
            start_date=start_date,
            end_date=end_date,
            currency=currency,
            valuation_points=valuation_points,
        )
        start_date, end_date = portfolio["start_date"], portfolio["end_date"]
        comparisons = []
        with localcontext() as precise:
            precise.prec = 56
            for code in codes:
                data: dict[str, Any] = {
                    "code": code,
                    "currency": "BRL",
                    "total_return_index": code in _TOTAL_RETURN,
                    "start_date": start_date,
                    "end_date": end_date,
                    "return_pct": None,
                    "excess_return_pct": None,
                    "dividends_added": False,
                }
                if portfolio["currency"] != "BRL":
                    comparisons.append({**data, "status": "CURRENCY_MISMATCH"})
                    continue
                points = conn.execute(
                    """
                    SELECT ref_date, value_decimal, source FROM benchmark_series
                    WHERE code = ? AND ref_date IN (?, ?) ORDER BY ref_date
                    """,
                    (code, start_date, end_date),
                ).fetchall()
                if len(points) != 2:
                    comparisons.append({**data, "status": "INSUFFICIENT_COVERAGE"})
                    continue
                start, end = (
                    _exact_value(point["value_decimal"], "value_decimal") for point in points
                )
                benchmark_return = end / start - 1
                twr = portfolio["twr_decimal"]
                comparisons.append(
                    {
                        **data,
                        "status": "OK" if twr is not None else "PORTFOLIO_UNAVAILABLE",
                        "return_pct": _percent(benchmark_return * 100),
                        "excess_return_pct": (
                            _percent((Decimal(twr) - benchmark_return) * 100)
                            if twr is not None
                            else None
                        ),
                        "start_level_decimal": _decimal_string(start),
                        "end_level_decimal": _decimal_string(end),
                        "sources": sorted({point["source"] for point in points}),
                    }
                )
    return {
        "context_id": portfolio["context_id"],
        "start_date": start_date,
        "end_date": end_date,
        "currency": portfolio["currency"],
        "portfolio": portfolio,
        "benchmarks": comparisons,
        "methodology_note": "A comparação usa níveis no mesmo intervalo, sem adicionar proventos.",
    }
