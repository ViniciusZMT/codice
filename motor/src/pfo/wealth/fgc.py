"""FR-052 / BR-042: exposure by issuer conglomerate, not by custody."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import add_months, now_utc_iso
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import validate_cents
from pfo.storage.db import transaction
from pfo.wealth.fixed_income_lots import (
    _as_of,
    _catalog,
    _curve,
    _date,
    _local_cdi,
    _LotReplay,
    _rate,
)
from pfo.wealth.ledger import _active_rows, _Event

_LIMIT = 25_000_000
_QUADRENNIAL_LIMIT = 100_000_000
_ELIGIBLE_FIXED_INCOME = {"RENDA_FIXA_CDB", "RENDA_FIXA_LCI_LCA"}
_CMN_NOTE = (
    "Referência: Resolução CMN 4.222/2013, atualizada pela CMN 5.279/2026. O limite global do "
    "FGC é de R$ 1 milhão por CPF/CNPJ no período de quatro anos e depende dos acionamentos "
    "anteriores reais do titular. O saldo de garantia disponível não é conhecido por este relatório."
)


def _text(value: str, field: str, limit: int) -> str:
    normalized = value.strip() if isinstance(value, str) else ""
    if not normalized or len(normalized) > limit or not normalized.isprintable():
        raise PfoError("VALIDATION_ERROR", f"Campo {field} inválido.")
    return normalized


def upsert_conglomerate(
    conn: sqlite3.Connection,
    *,
    conglomerate_id: str | None = None,
    name: str,
    cnpj_root: str | None = None,
    fgc_limit_cents: int = _LIMIT,
) -> dict[str, Any]:
    """Register an externally verified issuer mapping; never infer it from a broker name."""
    name = _text(name, "name", 240)
    group = _text(conglomerate_id, "conglomerate_id", 128) if conglomerate_id is not None else None
    root = None
    if cnpj_root is not None:
        root = _text(cnpj_root, "cnpj_root", 20).replace(".", "").upper()
        if not re.fullmatch(r"[0-9A-Z]{8}", root):
            raise PfoError("VALIDATION_ERROR", "Raiz do CNPJ deve ter 8 caracteres.")
    limit = validate_cents(fgc_limit_cents, field_name="fgc_limit_cents", allow_zero=False)
    if limit > (1 << 63) - 1:
        raise PfoError("VALIDATION_ERROR", "Teto do conglomerado fora da faixa suportada.")
    with transaction(conn, immediate=True):
        matches = conn.execute(
            "SELECT * FROM financial_conglomerates WHERE id = ? OR cnpj_root = ? ORDER BY id",
            (group, root),
        ).fetchall()
        if len(matches) > 1 or (group is not None and matches and matches[0]["id"] != group):
            raise PfoError("AMBIGUOUS_TARGET", "Raiz do CNPJ já pertence a outro conglomerado.")
        before = dict(matches[0]) if matches else None
        entity_id = group or (str(before["id"]) if before is not None else new_id("cong"))
        row = {
            "id": entity_id,
            "name": name,
            "cnpj_root": root if root is not None else (before["cnpj_root"] if before else None),
            "fgc_limit_cents": limit,
            "updated_at": now_utc_iso(),
        }
        if before is not None and all(
            before[key] == row[key] for key in row if key != "updated_at"
        ):
            return before
        conn.execute(
            """
            INSERT INTO financial_conglomerates (id, name, cnpj_root, fgc_limit_cents, updated_at)
            VALUES (:id, :name, :cnpj_root, :fgc_limit_cents, :updated_at)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name, cnpj_root = excluded.cnpj_root,
                fgc_limit_cents = excluded.fgc_limit_cents, updated_at = excluded.updated_at
            """,
            row,
        )
        record_audit(
            conn,
            entity_type="financial_conglomerates",
            entity_id=entity_id,
            action="UPDATE" if before else "CREATE",
            before=before,
            after=row,
        )
        return row


@dataclass
class _Growth:
    curve_cents: int
    annual_rate: Decimal
    maturity: date | None

    def projected(self, start: date, future: date) -> int:
        horizon = min(future, self.maturity) if self.maturity else future
        days = max(0, (horizon - start).days)
        with localcontext() as ctx:
            ctx.prec = 60
            ctx.rounding = ROUND_HALF_EVEN
            x = self.curve_cents * ctx.power(Decimal(1) + self.annual_rate, Decimal(days) / 365)
            return int(x.to_integral_value(rounding=ROUND_HALF_EVEN))


def _bank_items(conn: sqlite3.Connection, context: str, cutoff: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT a.id, a.name, a.currency, a.conglomerate_id,
               a.initial_balance_cents + COALESCE(SUM(t.amount_cents), 0) AS balance_cents
        FROM accounts AS a LEFT JOIN transactions AS t
          ON t.account_id = a.id AND t.context_id = a.context_id AND t.currency = a.currency
          AND t.deleted_at IS NULL AND t.occurred_on <= ?
        WHERE a.context_id = ? AND a.deleted_at IS NULL AND a.fgc_eligible = 1
        GROUP BY a.id ORDER BY a.id
        """,
        (cutoff, context),
    )
    return [
        {
            "kind": "ACCOUNT",
            "account_id": row["id"],
            "name": row["name"],
            "currency": row["currency"],
            "conglomerate_id": row["conglomerate_id"],
            "exposure_cents": row["balance_cents"],
            "value_source": "ACCOUNT_BALANCE",
        }
        for row in rows
        if row["balance_cents"] > 0 or row["conglomerate_id"] is None
    ]


def _investment_items(
    conn: sqlite3.Connection, context: str, cutoff: date
) -> tuple[list[dict[str, Any]], list[tuple[str, _Growth]], list[dict[str, Any]]]:
    catalog = _catalog(conn)
    replay = _LotReplay(context, cutoff, catalog)
    excluded = []
    for row in _active_rows(conn, context, cutoff.isoformat()):
        instrument = catalog[row["instrument_id"]]
        if instrument["fgc_eligible"] != 1:
            continue
        if instrument["asset_class"] in _ELIGIBLE_FIXED_INCOME:
            replay.apply(_Event.from_row(row))
        else:
            # An eligibility checkbox is not a guarantee for Treasury, stock, ETF, etc.
            excluded.append(
                {"instrument_id": instrument["id"], "reason": "PRODUCT_OUT_OF_FGC_SCOPE"}
            )
    cdi = _local_cdi(conn, cutoff)
    items = []
    growing: list[tuple[str, _Growth]] = []
    for lot in replay.lots():
        if not lot.active:
            continue
        instrument = lot.instrument
        group = instrument["conglomerate_id"]
        curve, source, _ = _curve(lot, cutoff, cdi)
        rate = _rate(lot.contract.get("rate_annual_decimal"))
        maturity = _date(lot.contract.get("maturity_date"))
        items.append(
            {
                "kind": "INVESTMENT",
                "instrument_id": instrument["id"],
                "lot_id": lot.lot_id,
                "name": instrument["name"],
                "issuer": instrument["issuer"],
                "currency": instrument["currency"],
                "conglomerate_id": group,
                "exposure_cents": curve,
                "value_source": source,
                "in_transit": lot.in_transit,
                "rate_annual_decimal": str(rate) if rate is not None else None,
                "maturity_date": maturity.isoformat() if maturity else None,
                "evidence_refs": sorted(lot.evidence),
            }
        )
        if (
            group is not None
            and instrument["currency"] == "BRL"
            and curve is not None
            and rate is not None
        ):
            growing.append((group, _Growth(curve, rate, maturity)))
    unique_excluded = {item["instrument_id"]: item for item in excluded}
    return items, growing, [unique_excluded[key] for key in sorted(unique_excluded)]


def get_fgc_status(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    as_of_date: str | None = None,
    projection_months: int = 24,
) -> dict[str, Any]:
    """Report known exposure under configured limits, not the amount a claim will pay."""
    if type(projection_months) is not int or not 0 <= projection_months <= 120:
        raise PfoError("VALIDATION_ERROR", "projection_months deve ser inteiro entre 0 e 120.")
    with transaction(conn):
        context = require_active_context(conn, context_id)
        cutoff = _as_of(conn, as_of_date)
        try:
            add_months(cutoff, projection_months)
        except ValueError as exc:
            raise PfoError(
                "VALIDATION_ERROR", "Horizonte FGC fora do calendário suportado."
            ) from exc
        catalog = {
            row["id"]: dict(row)
            for row in conn.execute("SELECT * FROM financial_conglomerates ORDER BY name, id")
        }
        investments, growing, excluded = _investment_items(conn, context, cutoff)
        banks = _bank_items(conn, context, cutoff.isoformat())
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        unmapped, unavailable = [], []
        total_known = 0
        for item in [*investments, *banks]:
            group = item["conglomerate_id"]
            value = item["exposure_cents"]
            if group not in catalog:
                unmapped.append({**item, "reason": "UNMAPPED_CONGLOMERATE"})
            if item["currency"] != "BRL" or value is None:
                unavailable.append(
                    {
                        **item,
                        "reason": "NO_BRL_CONVERSION"
                        if item["currency"] != "BRL"
                        else "VALUE_UNKNOWN",
                    }
                )
            elif value > 0:
                total_known += value
            if group in catalog:
                grouped[group].append(item)
        forecasts: dict[str, list[_Growth]] = defaultdict(list)
        for group, investment in growing:
            forecasts[group].append(investment)
        by_group, over, projected = [], [], []
        for group in catalog:
            if group not in grouped:
                continue
            refs = grouped[group]
            rule = catalog[group]
            limit = rule["fgc_limit_cents"]
            balances = {
                kind: sum(
                    max(0, item["exposure_cents"])
                    for item in refs
                    if item["kind"] == kind
                    and item["currency"] == "BRL"
                    and item["exposure_cents"] is not None
                )
                for kind in ("ACCOUNT", "INVESTMENT")
            }
            amount = sum(balances.values())
            excess = max(0, amount - limit)
            group_view = {
                "conglomerate_id": group,
                "name": rule["name"],
                "cnpj_root": rule["cnpj_root"],
                "fgc_limit_cents": limit,
                "exposure_cents": amount,
                "investment_exposure_cents": balances["INVESTMENT"],
                "account_exposure_cents": balances["ACCOUNT"],
                "excess_cents": excess,
                "exposure_complete": all(
                    item["currency"] == "BRL"
                    and item["exposure_cents"] is not None
                    and item["value_source"] not in ("PRINCIPAL_ONLY", "CDI_CACHE_PROJECTION")
                    for item in refs
                ),
                "items": refs,
            }
            by_group.append(group_view)
            if excess:
                over.append(group_view)
                continue
            positions = forecasts[group]
            if not any(item.annual_rate > 0 for item in positions):
                continue
            static = amount - sum(item.curve_cents for item in positions)
            for month in range(1, projection_months + 1):
                day = add_months(cutoff, month)
                estimate = static + sum(item.projected(cutoff, day) for item in positions)
                if estimate > limit:
                    projected.append(
                        {
                            "conglomerate_id": group,
                            "name": rule["name"],
                            "months_to_breach": month,
                            "projected_breach_date": day.isoformat(),
                            "projected_exposure_cents": estimate,
                            "fgc_limit_cents": limit,
                        }
                    )
                    break
        return {
            "context_id": context,
            "as_of_date": cutoff.isoformat(),
            "projection_months": projection_months,
            "by_conglomerate": by_group,
            "over_limit": over,
            "projected_breaches": sorted(
                projected, key=lambda item: (item["months_to_breach"], item["conglomerate_id"])
            ),
            "total_known_exposure_cents": total_known,
            "total_mapped_exposure_cents": sum(item["exposure_cents"] for item in by_group),
            "global_quadrennial_limit_cents": _QUADRENNIAL_LIMIT,
            "global_remaining_guarantee_cents": None,
            "cmn_5279_2026_note": _CMN_NOTE,
            "unmapped_eligible_items": unmapped,
            "unvalued_items": unavailable,
            "excluded_ineligible_products": excluded,
            "methodology_note": (
                "Agrupamento pelo emissor cadastrado; valores BRL conhecidos. A projeção mantém "
                "contas e itens sem taxa anual constantes, sem presumir reinvestimento no vencimento. "
                "Curva com CDI em cache é estimativa; principal sozinho não comprova juros acumulados."
            ),
        }
