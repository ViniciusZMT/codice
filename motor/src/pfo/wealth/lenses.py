"""Opt-in descriptive calculators. No sourcing, asset selection or order generation."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.storage.db import transaction
from pfo.wealth.fixed_income_lots import _RF, _catalog, evaluate_fixed_income_lots
from pfo.wealth.fundamentals_cache import _as_of_snapshot, _at, _exact, _invalid
from pfo.wealth.instruments import _ASSET_CLASSES, get_instrument
from pfo.wealth.ips import _snapshot
from pfo.wealth.ledger import _active_rows, _Event, _Replay, rebuild_positions
from pfo.wealth.performance import _books

_METHODS = frozenset({"bazin", "arca", "graham", "bogle", "dalio"})
_BESST = frozenset({"BANCOS", "ENERGIA", "SANEAMENTO", "SEGUROS", "TELECOMUNICACOES"})
_ARCA = {
    "ACOES": "ACOES_BR",
    "ETF_ACOES": "ACOES_BR",
    "FIIS": "REAL_ESTATE",
    "CAIXA": "CAIXA_RF",
    "RENDA_FIXA": "CAIXA_RF",
    **dict.fromkeys(_RF, "CAIXA_RF"),
    "EXTERIOR": "INTERNACIONAL",
    "ETF_EXTERIOR": "INTERNACIONAL",
}
_QUADRANTS = frozenset(
    f"CRESCIMENTO_{growth}_INFLACAO_{inflation}"
    for growth in ("ALTA", "BAIXA")
    for inflation in ("ALTA", "BAIXA")
)
_NOTICE = (
    "Lente matemática escolhida pelo Titular. Resultados descritivos, não constituem "
    "recomendação de ativos, consultoria ou definição de perfil (CVM 19/20)."
)


def _reference(value: object, labels: set[str] | frozenset[str]) -> dict[str, str]:
    if not isinstance(value, dict) or value.keys() != labels:
        raise _invalid("Informe exatamente os pesos de referência de todos os blocos da lente.")
    checked = {key: _exact(item, "reference_weights_pct") for key, item in value.items()}
    if (
        any(not 0 <= item <= 100 for item in checked.values())
        or sum(map(Fraction, checked.values())) != 100
    ):
        raise _invalid("Os pesos de referência devem ser não negativos e somar exatamente 100%.")
    return {key: format(checked[key], "f") for key in sorted(checked)}


def _mapping(value: object, *, classes: bool) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > 250:
        raise _invalid("Mapeamento de quadrantes inválido.")
    result: dict[str, str] = {}
    for key, quadrant in value.items():
        if not isinstance(key, str) or not key.isascii() or not 1 <= len(key) <= 128:
            raise _invalid("Chave de quadrante inválida.")
        if classes and key not in _ASSET_CLASSES:
            raise _invalid("Classe desconhecida no mapeamento macro.")
        if not isinstance(quadrant, str) or quadrant not in _QUADRANTS:
            raise _invalid("Quadrante macro desconhecido.")
        result[key] = quadrant
    return result


def _settings(method: str, value: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "bazin": {"target_yield_decimal"},
        "arca": {"reference_weights_pct"},
        "graham": set(),
        "bogle": set(),
        "dalio": {"reference_weights_pct", "quadrants_by_class", "quadrants_by_instrument"},
    }[method]
    if not isinstance(value, dict) or value.keys() - allowed:
        raise _invalid("Parâmetros não reconhecidos para a lente escolhida.")
    data: dict[str, Any] = {}
    if method == "bazin":
        target = _exact(value.get("target_yield_decimal"), "target_yield_decimal")
        if not 0 < target <= 1:
            raise _invalid(
                "target_yield_decimal deve ser maior que 0 e até 1 (0.06 equivale a 6%)."
            )
        data["target_yield_decimal"] = format(target, "f")
    if method in ("arca", "dalio"):
        data["reference_weights_pct"] = _reference(
            value.get("reference_weights_pct"),
            set(_ARCA.values()) if method == "arca" else _QUADRANTS,
        )
    if method == "dalio":
        data["quadrants_by_class"] = _mapping(value.get("quadrants_by_class", {}), classes=True)
        data["quadrants_by_instrument"] = _mapping(
            value.get("quadrants_by_instrument", {}), classes=False
        )
    return data


def _preset(
    conn: sqlite3.Connection, preset_id: str, *, owner: str | None = None
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT * FROM lens_presets WHERE id = :id AND (
            (:owner IS NULL AND is_custom = 0 AND context_id IS NULL)
            OR (:owner IS NOT NULL AND is_custom = 1 AND context_id = :owner)
        )
        """,
        {"id": preset_id, "owner": owner},
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Preset de lente não encontrado.")
    entry = dict(row)
    try:
        settings = json.loads(entry.pop("params_json"))
    except (TypeError, ValueError) as exc:
        raise _invalid("Parâmetros inválidos no preset gravado.") from exc
    if not isinstance(settings, dict):
        raise _invalid("Parâmetros inválidos no preset gravado.")
    return {**entry, "settings": settings}


def register_custom_lens(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    name: str,
    methodology: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Persist owner-selected typed calculator parameters, never code or expressions."""
    if not isinstance(methodology, str) or methodology not in _METHODS:
        raise _invalid("Informe uma metodologia suportada para o preset personalizado.")
    if not isinstance(name, str) or not name.strip() or len(name) > 160 or not name.isprintable():
        raise _invalid("Nome de preset inválido.")
    if not isinstance(params, dict):
        raise _invalid("Parâmetros do preset devem ser um objeto.")
    with transaction(conn, immediate=True):
        context = require_active_context(conn, context_id)
        defaults = _preset(conn, methodology)["settings"]
        settings = _settings(methodology, {**defaults, **params})
        preset_id = new_id("lens")
        conn.execute(
            "INSERT INTO lens_presets (id, context_id, name, methodology_type, params_json, is_custom, updated_at) VALUES (?, ?, ?, 'CUSTOM', ?, 1, ?)",
            (
                preset_id,
                context,
                name.strip(),
                json.dumps({"methodology": methodology, **settings}, sort_keys=True),
                now_utc_iso(),
            ),
        )
        record_audit(
            conn,
            entity_type="lens_presets",
            entity_id=preset_id,
            action="REGISTER_CUSTOM",
            before=None,
            after={"methodology": methodology, "context_id": context},
        )
        return {
            "preset_id": preset_id,
            "context_id": context,
            "methodology": methodology,
            "compliance_notice": _NOTICE,
        }


def _selected(
    conn: sqlite3.Connection,
    context_id: str,
    lens: str,
    preset_id: str | None,
    params: dict[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(lens, str) or lens not in _METHODS | {"custom"}:
        raise _invalid("Selecione explicitamente uma lente suportada.")
    if params is not None and not isinstance(params, dict):
        raise _invalid("Parâmetros da lente devem ser um objeto.")
    if lens == "custom":
        if not isinstance(preset_id, str) or not preset_id or len(preset_id) > 128 or params:
            raise _invalid("Custom exige preset_id registrado, sem substituir seus parâmetros.")
        row = _preset(conn, preset_id, owner=context_id)
        saved = row["settings"]
        method = saved.pop("methodology", None)
        if (
            not row["is_custom"]
            or row["methodology_type"] != "CUSTOM"
            or not isinstance(method, str)
            or method not in _METHODS
        ):
            raise _invalid("Preset personalizado não corresponde a uma metodologia suportada.")
        return method, _settings(method, saved)
    if preset_id is not None:
        raise _invalid("preset_id só se aplica à lente custom.")
    row = _preset(conn, lens)
    return lens, _settings(lens, {**row["settings"], **(params or {})})


def _decimal_text(value: Decimal) -> str:
    """Fixed display precision; computations and boundary checks precede formatting."""
    display = value.quantize(Decimal("0.000000000001"), rounding=ROUND_HALF_EVEN)
    return format(display, "f").rstrip("0").rstrip(".") if display else "0"


def _number(metrics: dict[str, str], key: str) -> Decimal | None:
    return Decimal(metrics[key]) if key in metrics else None


def _cache_tags(asset: str, cache: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "instrument_id": asset,
        "anomaly_status": cache["anomaly_status"] if cache else None,
        "is_expired": cache["is_expired"] if cache else None,
        "anomalies": cache["anomalies"] if cache else [],
        "cache_status": "PRESENT" if cache else "MISSING",
    }


def _asset_lens(
    method: str, settings: dict[str, Any], metrics: dict[str, str], price: Decimal | None
) -> dict[str, Any]:
    if method == "graham":
        lpa, vpa = _number(metrics, "lpa"), _number(metrics, "vpa")
        valid = lpa is not None and vpa is not None and lpa > 0 and vpa > 0
        intrinsic = (
            (Decimal("22.5") * lpa * vpa).sqrt()
            if lpa is not None and vpa is not None and valid
            else None
        )
        return {
            "status": "OK" if valid else "GRAHAM_NA",
            "intrinsic_value_decimal": _decimal_text(intrinsic) if intrinsic is not None else None,
        }
    dividends = _number(metrics, "avg_div_5y_decimal")
    target_yield = Decimal(settings["target_yield_decimal"])
    ceiling = dividends / target_yield if dividends is not None and dividends >= 0 else None
    sector = metrics.get("sector")
    return {
        "status": "OK" if ceiling is not None else "BAZIN_NA",
        "ceiling_price_decimal": _decimal_text(ceiling) if ceiling is not None else None,
        "is_besst_sector": sector in _BESST if sector is not None else None,
        "target_yield_decimal": settings["target_yield_decimal"],
        "price_vs_ceiling_pct": _decimal_text((price / ceiling - 1) * 100)
        if ceiling and price is not None and price >= 0
        else None,
    }


def _track_quote_floors(rows: Iterator[sqlite3.Row], floors: dict[str, str]) -> Iterator[_Event]:
    for row in rows:
        event = _Event.from_row(row)
        if row["event_type"] in ("SPLIT", "INPLIT", "CORPORATE_REORG"):
            floors[row["instrument_id"]] = row["trade_date"]
            if isinstance(target := event.payload.get("target_instrument_id"), str):
                floors[target] = row["trade_date"]
        yield event


def _valuations(
    conn: sqlite3.Connection, context: str, day: str
) -> tuple[dict[str, int | None], dict[str, sqlite3.Row]]:
    """Price dated ledger units in BRL. Do not turn cost or unavailable positions into zero."""
    catalog = _catalog(conn)
    replay = _Replay()
    floors: dict[str, str] = {}
    for event in _track_quote_floors(_active_rows(conn, context, day), floors):
        replay.apply(event)
    qty: dict[str, Fraction] = defaultdict(Fraction)
    unverified: set[str] = set()
    for (asset, _), position in [*replay.positions.items(), *replay.transit.items()]:
        if position.quantity_unknown or position.qty < 0:
            unverified.add(asset)
        elif position.qty:
            qty[asset] += position.qty
    rf_totals: dict[str, int] = defaultdict(int)
    if any(catalog[asset]["asset_class"] in _RF for asset in qty.keys() | unverified):
        report = evaluate_fixed_income_lots(conn, context_id=context, as_of_date=day)
        unverified.update(item["instrument_id"] for item in report["unallocated_events"])
        for lot in report["lots"]:
            asset = lot["instrument_id"]
            if lot["currency"] != "BRL":
                unverified.add(asset)
            elif lot["market_value_cents"] is not None:
                rf_totals[asset] += lot["market_value_cents"]
            elif lot["curve_source"] not in ("PRINCIPAL_ONLY", "UNAVAILABLE"):
                rf_totals[asset] += lot["curve_balance_cents"]
            else:
                unverified.add(asset)
    books = _books(conn, set(qty), day)
    values: dict[str, int | None] = {}
    for asset in sorted(qty.keys() | unverified | rf_totals.keys()):
        book = books.get(asset)
        price = book.close(day, floors.get(asset, "")) if book else None
        values[asset] = None
        if catalog[asset]["currency"] != "BRL" or asset in unverified:
            continue
        if catalog[asset]["asset_class"] in _RF:
            values[asset] = rf_totals.get(asset)
        elif price is not None:
            values[asset] = round(price * qty[asset] * 100)
    return values, catalog


def _deltas(
    values: dict[str, int],
    weights: dict[str, str],
    *,
    unknown: int,
    complete: bool,
) -> list[dict[str, Any]]:
    total = sum(values.values()) + unknown
    output = []
    for label, reference in weights.items():
        amount = values.get(label, 0)
        weight = Decimal(amount) * 100 / total if total and complete else None
        output.append(
            {
                "bucket": label,
                "value_cents": amount,
                "reference_pct": reference,
                "weight_pct": _decimal_text(weight) if weight is not None else None,
                "delta_pp": _decimal_text(weight - Decimal(reference))
                if weight is not None
                else None,
            }
        )
    return output


def _bogle(rows: list[dict[str, Any]]) -> dict[str, Any]:
    known = sum(row["value_cents"] for row in rows if row["value_cents"] is not None)
    complete = all(row["value_cents"] is not None for row in rows)
    fraction = Fraction(0)
    covered = 0
    classes: dict[str, int] = defaultdict(int)
    for row in rows:
        value, expense = row["value_cents"], row["expense_ratio_pct"]
        row["weight_of_known_pct"] = (
            _decimal_text(Decimal(value) * 100 / known) if known and value is not None else None
        )
        if value is None:
            continue
        classes[row["asset_class"]] += value
        if (
            expense is not None
            and not row["is_expired"]
            and "expense_ratio_pct" not in row["anomalies"]
        ):
            covered += value
            fraction += value * Fraction(expense) / 100
    verified = bool(known and complete and covered == known)
    return {
        "weighted_expense_ratio_pct": _decimal_text(
            Decimal(fraction.numerator * 100) / (fraction.denominator * known)
        )
        if verified
        else None,
        "estimated_annual_fee_cents": round(fraction) if verified else None,
        "known_subset_annual_fee_cents": round(fraction) if covered else None,
        "expense_data_covered_cents": covered,
        "valuation_complete": complete,
        "known_value_cents": known,
        "concentration_by_class": [
            {
                "asset_class": cls,
                "value_cents": amount,
                "weight_of_known_pct": _decimal_text(Decimal(amount) * 100 / known)
                if known
                else None,
            }
            for cls, amount in sorted(classes.items())
        ],
    }


def evaluate_lens(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    lens: str,
    instrument_id: str | None = None,
    params: dict[str, Any] | None = None,
    preset_id: str | None = None,
    as_of: str | None = None,
    current_values_by_class_cents: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Calculate the explicitly selected descriptive lens with snapshot provenance."""
    cutoff: datetime = _at(as_of, day_end=True)
    day = cutoff.date().isoformat()
    with transaction(conn), localcontext() as dc:
        dc.prec = 100
        context = require_active_context(conn, context_id)
        method, settings = _selected(conn, context, lens, preset_id, params)
        if current_values_by_class_cents is not None and method != "arca":
            raise _invalid("Valores explícitos por classe só se aplicam à lente ARCA.")
        if instrument_id is not None and method not in ("bazin", "graham"):
            raise _invalid("A seleção de um instrumento só se aplica às lentes Bazin e Graham.")
        values: dict[str, int | None] = {}
        catalog: dict[str, sqlite3.Row] = {}
        if method in ("bogle", "dalio"):
            values, catalog = _valuations(conn, context, day)
            assets = list(values)
        elif method == "arca" and current_values_by_class_cents is not None:
            assets = []  # An explicit scenario must not read the holder's position or marks.
        elif instrument_id is not None:
            assets = [get_instrument(conn, instrument_id=instrument_id)["id"]]
        else:
            holdings = rebuild_positions(conn, context_id=context, as_of_date=day)["positions"]
            assets = sorted({row["instrument_id"] for row in holdings if row["qty_decimal"] != "0"})
        books = _books(conn, set(assets), day) if method == "bazin" else {}
        floors: dict[str, str] = {}
        if books:
            for _ in _track_quote_floors(_active_rows(conn, context, day), floors):
                pass
        rows = []
        for asset in assets:
            snapshot = _as_of_snapshot(conn, asset, cutoff)
            metrics = snapshot["metrics"] if snapshot is not None else {}
            row = _cache_tags(asset, snapshot)
            if method in ("bazin", "graham"):
                price = _number(metrics, "current_price_decimal") if method == "bazin" else None
                source = "FUNDAMENTALS_CACHE" if price is not None and price > 0 else None
                if source is None:
                    book = books.get(asset)
                    close = book.close(day, floors.get(asset, "")) if book else None
                    if close is not None:
                        price = Decimal(close.numerator) / close.denominator
                        source = "MARKET_PRICE_HISTORY"
                row.update(_asset_lens(method, settings, metrics, price if source else None))
                if method == "bazin":
                    row["current_price_source"] = source
            elif method in ("bogle", "dalio"):
                row.update(asset_class=catalog[asset]["asset_class"], value_cents=values[asset])
                if method == "bogle":
                    row["expense_ratio_pct"] = metrics.get("expense_ratio_pct")
            rows.append(row)

        output: dict[str, Any] = {
            "context_id": context,
            "lens": lens,
            "methodology": method,
            "preset_id": preset_id or lens,
            "as_of": cutoff.isoformat(),
            "results": rows,
            "compliance_notice": _NOTICE,
        }
        if method == "arca":
            portfolio = _snapshot(conn, context, cutoff.date(), {}, current_values_by_class_cents)
            buckets: dict[str, int] = defaultdict(int)
            unclassified = 0
            for asset_class, amount in portfolio.values.items():
                if bucket := _ARCA.get(asset_class):
                    buckets[bucket] += amount
                else:
                    unclassified += amount
            output.update(
                arca_deltas=_deltas(
                    buckets,
                    settings["reference_weights_pct"],
                    unknown=unclassified,
                    complete=not portfolio.issues,
                ),
                valuation_complete=not portfolio.issues,
                unclassified_value_cents=unclassified,
                unverified_checks=sorted(portfolio.issues),
            )
        elif method == "dalio":
            exposures: dict[str, int] = defaultdict(int)
            unclassified = 0
            complete = all(row["value_cents"] is not None for row in rows)
            for row in rows:
                assignment = settings["quadrants_by_instrument"].get(
                    row["instrument_id"], settings["quadrants_by_class"].get(row["asset_class"])
                )
                row["macro_quadrant"] = assignment
                if row["value_cents"] is not None:
                    if assignment is None:
                        unclassified += row["value_cents"]
                    else:
                        exposures[assignment] += row["value_cents"]
            output.update(
                dalio_deltas=_deltas(
                    exposures,
                    settings["reference_weights_pct"],
                    unknown=unclassified,
                    complete=complete,
                ),
                valuation_complete=complete,
                classification_complete=complete
                and all(row["macro_quadrant"] is not None for row in rows),
                unclassified_value_cents=unclassified,
                methodology_note="Quadrantes atribuídos pelo Titular; referência equitativa é apenas cenário ilustrativo. A análise cobre os instrumentos do ledger.",
            )
        elif method == "bogle":
            output.update(_bogle(rows))
        return output
