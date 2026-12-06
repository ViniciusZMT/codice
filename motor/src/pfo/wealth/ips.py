"""Owner-supplied investment policy and contribution-only arithmetic (FR-053)."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from math import ceil, floor
from typing import Any
from unicodedata import combining, normalize

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import parse_decimal_rate, validate_cents
from pfo.storage.db import transaction
from pfo.wealth.fgc import get_fgc_status
from pfo.wealth.fixed_income_lots import _RF, _as_of, _catalog, evaluate_fixed_income_lots
from pfo.wealth.instruments import _ASSET_CLASSES
from pfo.wealth.ledger import _active_rows, _Event, _Replay
from pfo.wealth.performance import _books

_CASH = "CAIXA"
_FIXED_INCOME = "RENDA_FIXA"
_MAX_CENTS = (1 << 53) - 1
_NOTICE = (
    "Simulação matemática estritamente sobre metas cadastradas pelo Titular; "
    "não constitui recomendação de ativos ou consultoria (CVM 19/20)."
)


def _invalid(message: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", message)


def _text(value: str, key: str, limit: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or not value.isprintable()
    ):
        raise _invalid(f"Campo '{key}' exige texto válido de até {limit} caracteres.")
    return value.strip()


def _class_name(value: str) -> str:
    label = _text(value, "classe", 64)
    plain = "".join(char for char in normalize("NFKD", label) if not combining(char))
    token = "_".join(plain.upper().replace("-", " ").split())
    asset_class = {"RF": _FIXED_INCOME, "FII": "FIIS", "CASH": _CASH}.get(token, token)
    if asset_class not in _ASSET_CLASSES and asset_class not in (_CASH, _FIXED_INCOME):
        raise _invalid(
            "Informe uma classe do catálogo, não um código de negociação ou nome de ativo."
        )
    return asset_class


def _class_map(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict) or len(value) > 100:
        raise _invalid(f"Campo '{field}' exige um objeto com até 100 classes.")
    result: dict[str, Any] = {}
    for raw, item in value.items():
        key = _class_name(raw)
        if key in result:
            raise _invalid(f"Classes duplicadas em '{field}'.")
        result[key] = item
    if _FIXED_INCOME in result and _RF.intersection(result):
        raise _invalid("Use renda fixa agregada ou suas subclasses, sem sobreposição.")
    return result


def _pct(value: object, key: str) -> Decimal:
    if isinstance(value, str) and len(value) > 64:
        raise _invalid(f"Percentual inválido em '{key}'.")
    result = parse_decimal_rate(value, field_name=key)
    exponent = result.as_tuple().exponent
    if not 0 <= result <= 100 or not isinstance(exponent, int) or exponent < -18:
        raise _invalid(f"Campo '{key}' deve estar entre 0 e 100 com até 18 casas decimais.")
    return result if result else Decimal(0)


def _cents(value: object, key: str) -> int:
    result = validate_cents(value, field_name=key)
    if result > _MAX_CENTS:
        raise _invalid(f"Campo '{key}' excede a faixa segura de centavos.")
    return result


def _bands(value: dict[str, Any], weights: dict[str, Decimal]) -> dict[str, dict[str, str]]:
    result = {}
    for key, raw in _class_map(value, "bands_pct").items():
        if key not in weights:
            raise _invalid("Uma banda deve corresponder a uma classe com meta explícita.")
        target = weights[key]
        if isinstance(raw, dict):
            if set(raw) == {"min_pct", "max_pct"}:
                lower = _pct(raw["min_pct"], "bands_pct")
                upper = _pct(raw["max_pct"], "bands_pct")
            elif set(raw) == {"min", "max"}:
                lower = _pct(raw["min"], "bands_pct")
                upper = _pct(raw["max"], "bands_pct")
            else:
                raise _invalid("Informe min_pct e max_pct na banda de classe.")
        else:
            deviation = _pct(raw, "bands_pct")
            with localcontext() as dc:
                dc.prec = 28
                lower = max(Decimal(0), target - deviation)
                upper = min(Decimal(100), target + deviation)
        if not lower <= target <= upper:
            raise _invalid("A banda deve conter a meta da classe.")
        result[key] = {"min_pct": format(lower, "f"), "max_pct": format(upper, "f")}
    return result


def set_ips_policy(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    name: str,
    target_weights_pct: dict[str, Any],
    bands_pct: dict[str, Any] | None = None,
    min_reserve_cents: int = 0,
    min_liquidity_pct: object = "0",
    max_per_issuer_pct: object = None,
    max_per_class_pct: object = None,
    respect_fgc_limit: bool = False,
    set_active: bool = True,
) -> dict[str, Any]:
    """Persist explicitly supplied targets, never generating a default portfolio."""
    title = _text(name, "name", 160)
    weights = {
        key: _pct(value, "target_weights_pct")
        for key, value in _class_map(target_weights_pct, "target_weights_pct").items()
    }
    if sum(map(Fraction, weights.values())) != 100:
        raise _invalid("As metas explícitas do Titular devem somar exatamente 100%.")
    if type(respect_fgc_limit) is not bool or type(set_active) is not bool:
        raise _invalid("respect_fgc_limit e set_active devem ser booleanos.")
    limits: str | dict[str, str] | None
    if isinstance(max_per_class_pct, dict):
        limits = {
            key: format(_pct(value, "max_per_class_pct"), "f")
            for key, value in _class_map(max_per_class_pct, "max_per_class_pct").items()
        }
        if limits.keys() - weights.keys():
            raise _invalid("O teto por classe exige uma meta explícita na mesma classe.")
    else:
        limits = (
            None
            if max_per_class_pct is None
            else format(_pct(max_per_class_pct, "max_per_class_pct"), "f")
        )
    rules = {
        "target_weights_pct": {key: format(val, "f") for key, val in weights.items()},
        "bands_pct": _bands({} if bands_pct is None else bands_pct, weights),
        "min_reserve_cents": _cents(min_reserve_cents, "min_reserve_cents"),
        "min_liquidity_pct": format(_pct(min_liquidity_pct, "min_liquidity_pct"), "f"),
        "max_per_issuer_pct": None
        if max_per_issuer_pct is None
        else format(_pct(max_per_issuer_pct, "max_per_issuer_pct"), "f"),
        "max_per_class_pct": limits,
        "respect_fgc_limit": respect_fgc_limit,
    }
    with transaction(conn, immediate=True):
        context = require_active_context(conn, context_id)
        policy_id, now = new_id("ips"), now_utc_iso()
        previous: list[str] = []
        if set_active:
            previous = [
                row["id"]
                for row in conn.execute(
                    "UPDATE ips_policies SET is_active = 0, updated_at = ? WHERE context_id = ? AND is_active = 1 RETURNING id",
                    (now, context),
                )
            ]
        conn.execute(
            "INSERT INTO ips_policies (id, context_id, name, rules_json, is_active, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (policy_id, context, title, json.dumps(rules, sort_keys=True), int(set_active), now),
        )
        record_audit(
            conn,
            entity_type="ips_policies",
            entity_id=policy_id,
            action="SET_POLICY",
            before={"previous_active_policy_ids": sorted(previous)},
            after={"context_id": context, "is_active": set_active, "rules": rules},
        )
        return _policy(conn, context, policy_id)


def _policy(conn: sqlite3.Connection, context: str, policy_id: str | None) -> dict[str, Any]:
    if policy_id is None:
        row = conn.execute(
            "SELECT * FROM ips_policies WHERE context_id = ? AND is_active = 1 ORDER BY updated_at DESC, id LIMIT 1",
            (context,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM ips_policies WHERE context_id = ? AND id = ?",
            (context, _text(policy_id, "policy_id", 128)),
        ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Nenhuma política IPS correspondente neste contexto.")
    return {
        "policy_id": row["id"],
        "context_id": row["context_id"],
        "name": row["name"],
        "is_active": bool(row["is_active"]),
        "updated_at": row["updated_at"],
        **json.loads(row["rules_json"]),
        "compliance_notice": _NOTICE,
    }


@dataclass
class _Portfolio:
    values: dict[str, int]
    liquid_cash: int
    issues: set[str] = field(default_factory=set)
    issuers: dict[str, int] = field(default_factory=dict)
    missing_issuer: bool = False
    missing_conglomerate: bool = False

    @property
    def total(self) -> int:
        return sum(self.values.values())


def _aggregate_class(asset: str, targets: dict[str, str]) -> str:
    return _FIXED_INCOME if asset in _RF and _FIXED_INCOME in targets else asset


def _snapshot(
    conn: sqlite3.Connection,
    context: str,
    cutoff: date,
    targets: dict[str, str],
    supplied: dict[str, int] | None,
) -> _Portfolio:
    if supplied is not None:
        items: dict[str, int] = defaultdict(int)
        for key, value in _class_map(supplied, "current_values_by_class_cents").items():
            items[_aggregate_class(key, targets)] += _cents(value, "current_values_by_class_cents")
        return _Portfolio(dict(items), items.get(_CASH, 0))

    day = cutoff.isoformat()
    catalog = _catalog(conn)
    replay, floors = _Replay(), {}
    for row in _active_rows(conn, context, day):
        event = _Event.from_row(row)
        if row["event_type"] in ("SPLIT", "INPLIT", "CORPORATE_REORG"):
            floors[row["instrument_id"]] = row["trade_date"]
            if isinstance(target := event.payload.get("target_instrument_id"), str):
                floors[target] = row["trade_date"]
        replay.apply(event)
    quantities: dict[str, Fraction] = defaultdict(Fraction)
    unproven: set[str] = set()
    for (asset, _), position in [*replay.positions.items(), *replay.transit.items()]:
        if position.quantity_unknown or position.qty < 0:
            unproven.add(asset)
        elif position.qty:
            quantities[asset] += position.qty
    non_rf = {asset for asset in quantities if catalog[asset]["asset_class"] not in _RF}
    quotes = _books(conn, non_rf, day)
    amounts: dict[str, int] = defaultdict(int)
    result = _Portfolio({}, 0)
    if unproven:
        result.issues.add("UNPROVEN_QUANTITY")
    for asset in non_rf - unproven:
        item = catalog[asset]
        if item["currency"] != "BRL":
            result.issues.add("NO_BRL_CONVERSION")
            continue
        book = quotes.get(asset)
        quote = book.close(day, floors.get(asset, "")) if book else None
        if quote is None:
            result.issues.add("PRICE_MISSING")
            continue
        amounts[asset] = round(quantities[asset] * quote * 100)

    lots = evaluate_fixed_income_lots(conn, context_id=context, as_of_date=day)
    if not lots["allocation_complete"]:
        result.issues.add("FIXED_INCOME_LOT_UNVERIFIED")
    for lot in lots["lots"]:
        asset = lot["instrument_id"]
        if lot["currency"] != "BRL":
            result.issues.add("NO_BRL_CONVERSION")
            continue
        if asset in unproven:
            continue
        if lot["market_value_cents"] is not None:
            amounts[asset] += lot["market_value_cents"]
        elif lot["curve_source"] not in ("PRINCIPAL_ONLY", "UNAVAILABLE"):
            amounts[asset] += lot["curve_balance_cents"]
        else:
            result.issues.add("FIXED_INCOME_VALUATION_MISSING")

    values: dict[str, int] = defaultdict(int)
    issuers: dict[str, int] = defaultdict(int)
    for asset, amount in amounts.items():
        item = catalog[asset]
        values[_aggregate_class(item["asset_class"], targets)] += amount
        issuer = item["issuer"].strip().casefold()
        if issuer and issuer not in ("desconhecido", "unknown", "n/a", "não informado"):
            issuers[issuer] += amount
        else:
            result.missing_issuer = True
        if item["fgc_eligible"] and item["conglomerate_id"] is None:
            result.missing_conglomerate = True
    for row in conn.execute(
        """
        SELECT a.currency, a.blocked_cents, a.fgc_eligible, a.conglomerate_id,
            a.initial_balance_cents + COALESCE((
                SELECT SUM(t.amount_cents) FROM transactions t
                WHERE t.account_id = a.id AND t.context_id = a.context_id AND t.currency = a.currency
                  AND t.deleted_at IS NULL AND t.occurred_on <= ?
            ), 0) AS balance
        FROM accounts a WHERE a.context_id = ? AND a.deleted_at IS NULL
        """,
        (day, context),
    ):
        balance = row["balance"]
        if balance <= 0:
            continue
        if row["currency"] != "BRL":
            result.issues.add("NO_BRL_CONVERSION")
            continue
        values[_CASH] += balance
        result.liquid_cash += max(0, balance - row["blocked_cents"])
        # A bank account has no legal issuer identifier; a conglomerate is not its issuer.
        result.missing_issuer = True
        if row["fgc_eligible"] and row["conglomerate_id"] is None:
            result.missing_conglomerate = True
    result.values, result.issuers = dict(values), dict(issuers)
    return result


def _weights(values: dict[str, int], total: int | None) -> dict[str, str | None]:
    with localcontext() as dc:
        dc.prec = 32
        return {
            key: format(
                (Decimal(amount) * 100 / total).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_EVEN
                ),
                "f",
            )
            if total
            else None
            for key, amount in sorted(values.items())
        }


def _cap(policy: dict[str, Any], key: str) -> Fraction | None:
    limits = policy["max_per_class_pct"]
    if isinstance(limits, dict):
        limits = limits.get(key)
    return Fraction(limits) if limits is not None else None


def _limits_status(
    conn: sqlite3.Connection,
    policy: dict[str, Any],
    portfolio: _Portfolio,
    cutoff: date,
    supplied: bool,
) -> tuple[dict[str, Any], set[str]]:
    issues = set(portfolio.issues)
    if portfolio.missing_issuer:
        issues.add("ISSUER_METADATA_MISSING")
    if portfolio.missing_conglomerate:
        issues.add("FGC_CONGLOMERATE_MISSING")
    issuer_limit = policy["max_per_issuer_pct"]
    issuer_status = fgc_status = "NOT_CONFIGURED"
    issuer_breaches = 0
    fgc_breaches = 0
    if issuer_limit is not None:
        if supplied or portfolio.issues or portfolio.missing_issuer:
            issuer_status = "UNVERIFIED"
            issues.add(
                "ISSUER_LIMIT_UNVERIFIED_AT_CLASS_LEVEL" if supplied else "ISSUER_LIMIT_UNVERIFIED"
            )
        else:
            issuer_status = "WITHIN_LIMIT"
        if not portfolio.issues:
            threshold = portfolio.total * Fraction(issuer_limit) / 100
            issuer_breaches = sum(value > threshold for value in portfolio.issuers.values())
            if issuer_breaches:
                issuer_status = "OVER_LIMIT"
    if policy["respect_fgc_limit"]:
        if supplied:
            fgc_status = "UNVERIFIED"
            issues.add("FGC_LIMIT_UNVERIFIED_AT_CLASS_LEVEL")
        else:
            report = get_fgc_status(
                conn,
                context_id=policy["context_id"],
                as_of_date=cutoff.isoformat(),
                projection_months=0,
            )
            fgc_breaches = len(report["over_limit"])
            incomplete = (
                report["unmapped_eligible_items"]
                or report["unvalued_items"]
                or any(not item["exposure_complete"] for item in report["by_conglomerate"])
            )
            fgc_status = (
                "OVER_LIMIT"
                if fgc_breaches
                else ("UNVERIFIED" if incomplete else "WITHIN_KNOWN_ORDINARY_LIMIT")
            )
            if incomplete:
                issues.add("FGC_ORDINARY_LIMIT_UNVERIFIED")
            issues.add("FGC_GLOBAL_LIMIT_UNVERIFIED_WITHOUT_CLAIM_HISTORY")
    return {
        "issuer_limit_status": issuer_status,
        "issuer_breach_count": issuer_breaches,
        "fgc_ordinary_limit_status": fgc_status,
        "fgc_breach_count": fgc_breaches,
    }, issues


def _cash_floor(policy: dict[str, Any], total: int) -> int:
    return max(
        int(policy["min_reserve_cents"]), ceil(total * Fraction(policy["min_liquidity_pct"]) / 100)
    )


def get_ips_status(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    policy_id: str | None = None,
    as_of_date: str | None = None,
    current_values_by_class_cents: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Compare known dated portfolio values with the owner's saved policy."""
    with transaction(conn):
        context = require_active_context(conn, context_id)
        policy = _policy(conn, context, policy_id)
        cutoff = _as_of(conn, as_of_date)
        targets = policy["target_weights_pct"]
        portfolio = _snapshot(conn, context, cutoff, targets, current_values_by_class_cents)
        complete = not portfolio.issues
        total = _cents(portfolio.total, "portfolio_total_cents") if complete else None
        values = {
            key: portfolio.values.get(key, 0)
            for key in sorted(targets.keys() | portfolio.values.keys())
        }
        weights = _weights(values, total)
        bands = []
        for key, value in values.items():
            target = targets.get(key, "0")
            expected = policy["bands_pct"].get(key, {"min_pct": target, "max_pct": target})
            cap, status, over_cap = _cap(policy, key), "UNVERIFIED", None
            if total:
                actual = Fraction(value * 100, total)
                status = (
                    "UNDERWEIGHT"
                    if actual < Fraction(expected["min_pct"])
                    else "OVERWEIGHT"
                    if actual > Fraction(expected["max_pct"])
                    else "IN_BAND"
                )
                over_cap = actual > cap if cap is not None else None
            bands.append(
                {
                    "asset_class": key,
                    "value_cents": value,
                    "current_weight_pct": weights[key],
                    "target_weight_pct": target,
                    "band_pct": expected,
                    "status": status,
                    "over_class_limit": over_cap,
                }
            )
        limit_status, issues = _limits_status(
            conn, policy, portfolio, cutoff, current_values_by_class_cents is not None
        )
        if not complete:
            issues.add("ALLOCATION_WEIGHTS_UNVERIFIED")
        reserve = policy["min_reserve_cents"]
        liquidity_min = Fraction(policy["min_liquidity_pct"])
        liquidity_ok = (
            True
            if not liquidity_min
            else (portfolio.liquid_cash * 100 >= total * liquidity_min if total else None)
        )
        if liquidity_ok is None:
            issues.add("MIN_LIQUIDITY_UNVERIFIED")
        cash_pct = _weights({_CASH: portfolio.liquid_cash}, total)[_CASH]
        return {
            **policy,
            "as_of_date": cutoff.isoformat(),
            "currency": "BRL",
            "valuation_complete": complete,
            "valuation_basis": "SUPPLIED_CLASS_VALUES"
            if current_values_by_class_cents is not None
            else "MARKET_QUOTES_FIXED_INCOME_CURVE_AND_BANK_BALANCES",
            "known_value_cents": portfolio.total,
            "total_value_cents": total,
            "current_values_by_class_cents": values,
            "current_weights": weights,
            "bands": bands,
            "eligible_liquid_cash_cents": portfolio.liquid_cash,
            "liquidity_pct": cash_pct,
            "reserve_shortfall_cents": max(0, reserve - portfolio.liquid_cash),
            "reserve_met": portfolio.liquid_cash >= reserve,
            "min_liquidity_met": liquidity_ok,
            **limit_status,
            "unverified_checks": sorted(issues),
            "liquidity_method": "Só caixa BRL disponível comprova reserva/liquidez; cotação e curva não comprovam resgate imediato.",
        }


def _largest_remainders(shares: dict[str, Fraction], cents: int) -> dict[str, int]:
    result = {key: floor(value) for key, value in shares.items()}
    rank = sorted(shares, key=lambda key: (result[key] - shares[key], key))
    for key in rank[: cents - sum(result.values())]:
        result[key] += 1
    return result


def simulate_contribution(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    contribution_cents: int,
    policy_id: str | None = None,
    as_of_date: str | None = None,
    current_values_by_class_cents: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Distribute only new cash, proportionally to post-contribution target deficits."""
    contribution = _cents(contribution_cents, "contribution_cents")
    with transaction(conn):
        context = require_active_context(conn, context_id)
        policy = _policy(conn, context, policy_id)
        cutoff = _as_of(conn, as_of_date)
        targets = policy["target_weights_pct"]
        portfolio = _snapshot(conn, context, cutoff, targets, current_values_by_class_cents)
    complete = not portfolio.issues
    total_before = portfolio.total if complete else None
    total_after = _cents(portfolio.total + contribution, "total_after_cents") if complete else None
    values = {
        key: portfolio.values.get(key, 0)
        for key in sorted(targets.keys() | portfolio.values.keys())
    }
    assigned = dict.fromkeys(sorted(targets), 0)
    target_values: dict[str, int] = {}
    cash_retained_for_floor = None
    issues = set(portfolio.issues)
    if total_after is not None:
        target_values = _largest_remainders(
            {key: total_after * Fraction(value) / 100 for key, value in targets.items()},
            total_after,
        )
        cash_retained_for_floor = min(
            contribution, max(0, _cash_floor(policy, total_after) - portfolio.liquid_cash)
        )
        deficits = {
            key: max(0, target - values[key] - (cash_retained_for_floor if key == _CASH else 0))
            for key, target in target_values.items()
        }
        total_deficit = sum(deficits.values())
        budget = min(contribution - cash_retained_for_floor, total_deficit)
        if budget:
            shares = _largest_remainders(
                {key: Fraction(budget * value, total_deficit) for key, value in deficits.items()},
                budget,
            )
            for key, amount in shares.items():
                cap = _cap(policy, key)
                capacity = (
                    max(
                        0,
                        floor(total_after * cap / 100)
                        - values[key]
                        - (cash_retained_for_floor if key == _CASH else 0),
                    )
                    if cap is not None
                    else amount
                )
                assigned[key] = min(amount, capacity)
    else:
        issues.add("ALLOCATION_WEIGHTS_UNVERIFIED")
    if policy["max_per_issuer_pct"] is not None or portfolio.missing_issuer:
        issues.add("ISSUER_LIMIT_UNVERIFIED_AT_CLASS_LEVEL")
    if policy["respect_fgc_limit"] or portfolio.missing_conglomerate:
        issues.add("FGC_LIMIT_UNVERIFIED_AT_CLASS_LEVEL")
    residual = contribution - sum(assigned.values())
    after = {key: value + assigned.get(key, 0) for key, value in values.items()}
    if residual:
        after[_CASH] = after.get(_CASH, 0) + residual
    liquid_after = portfolio.liquid_cash + residual + assigned.get(_CASH, 0)
    breaches = (
        [
            key
            for key, amount in sorted(after.items())
            if (cap := _cap(policy, key)) is not None and amount * 100 > total_after * cap
        ]
        if total_after is not None
        else None
    )
    return {
        "policy_id": policy["policy_id"],
        "context_id": context,
        "as_of_date": cutoff.isoformat(),
        "currency": "BRL",
        "contribution_cents": contribution,
        "total_before_cents": total_before,
        "total_after_cents": total_after,
        "valuation_complete": complete,
        "allocations": [
            {
                "asset_class": key,
                "amount_cents": amount,
                "target_after_cents": target_values.get(key),
            }
            for key, amount in assigned.items()
        ],
        "residual_cash_cents": residual,
        "reserved_from_contribution_cents": cash_retained_for_floor,
        "reserve_shortfall_after_cents": max(0, policy["min_reserve_cents"] - liquid_after),
        "liquidity_shortfall_after_cents": None
        if total_after is None
        else max(0, ceil(total_after * Fraction(policy["min_liquidity_pct"]) / 100) - liquid_after),
        "pre_weights": _weights(values, total_before),
        "post_weights": _weights(after, total_after),
        "post_class_limit_breaches": breaches,
        "unverified_checks": sorted(issues),
        "sells_generated": 0,
        "tax_impact_cents": 0,
        "compliance_notice": _NOTICE,
    }
