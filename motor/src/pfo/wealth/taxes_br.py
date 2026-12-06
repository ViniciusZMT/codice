"""Brazilian investment tax estimator: IOF <= 30d + Regressive IR & class rules (FR-020, BR-016, TC-008)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from pfo.core.money import round_half_up_cents

# Official Brazilian IOF regressive table on fixed-income yield for holding periods 1..29 days
IOF_PERCENT_BY_DAY: dict[int, int] = {
    1: 96,
    2: 93,
    3: 90,
    4: 86,
    5: 83,
    6: 80,
    7: 76,
    8: 73,
    9: 70,
    10: 66,
    11: 63,
    12: 60,
    13: 56,
    14: 53,
    15: 50,
    16: 46,
    17: 43,
    18: 40,
    19: 36,
    20: 33,
    21: 30,
    22: 26,
    23: 23,
    24: 20,
    25: 16,
    26: 13,
    27: 10,
    28: 6,
    29: 3,
}

DISCLAIMER_BR = (
    "Estimativa informativa de tributação brasileira (IOF/IR); não substitui apuração oficial "
    "ou contador."
)


def iof_rate_percent(holding_days: int) -> Decimal:
    """Return exact Decimal IOF percentage (0..96) for holding_days."""
    if holding_days <= 0:
        return Decimal("96")
    if holding_days >= 30:
        return Decimal("0")
    return Decimal(IOF_PERCENT_BY_DAY[holding_days])


def regressive_ir_rate_percent(holding_days: int) -> Decimal:
    """Official Brazilian regressive IR table for fixed income (22.5% to 15.0%)."""
    if holding_days <= 180:
        return Decimal("22.5")
    if holding_days <= 360:
        return Decimal("20.0")
    if holding_days <= 720:
        return Decimal("17.5")
    return Decimal("15.0")


def previdencia_regressive_ir_percent(holding_days: int) -> Decimal:
    """Brazilian regressive pension table (35% down to 10% over 10 years)."""
    years = holding_days // 365
    if years < 2:
        return Decimal("35.0")
    if years < 4:
        return Decimal("30.0")
    if years < 6:
        return Decimal("25.0")
    if years < 8:
        return Decimal("20.0")
    if years < 10:
        return Decimal("15.0")
    return Decimal("10.0")


def estimate_net_position(
    *,
    asset_class: str,
    tax_regime: str,
    invested_cents: int,
    gross_value_cents: int,
    holding_days: int,
) -> dict[str, Any]:
    """Compute gross and estimated net value in exact integer cents without float (FR-020, TC-008)."""
    gross_gain = gross_value_cents - invested_cents
    regime = tax_regime.strip().upper()
    cls = asset_class.strip().upper()

    iof_pct = Decimal("0")
    ir_pct = Decimal("0")
    iof_cents = 0
    ir_cents = 0
    rule_note = ""

    if regime == "ISENTO":
        rule_note = "Regime isento de IR/IOF (ex.: LCI/LCA/rendimentos isentos)."
    elif regime == "REGRESSIVO_RF":
        if gross_gain > 0:
            iof_pct = iof_rate_percent(holding_days)
            iof_cents = round_half_up_cents(Decimal(gross_gain) * iof_pct / Decimal("100"))
            ir_base = max(0, gross_gain - iof_cents)
            ir_pct = regressive_ir_rate_percent(holding_days)
            ir_cents = round_half_up_cents(Decimal(ir_base) * ir_pct / Decimal("100"))
        rule_note = (
            f"Tabela regressiva RF (IOF {iof_pct}% + IR {ir_pct}% sobre ganho líquido de IOF)."
        )
    elif regime == "RENDA_VARIAVEL":
        if gross_gain > 0:
            ir_pct = Decimal("20.0") if cls == "FIIS" else Decimal("15.0")
            ir_cents = round_half_up_cents(Decimal(gross_gain) * ir_pct / Decimal("100"))
        rule_note = (
            "FIIs: ganho de capital estimado em 20% (dividendos geralmente isentos)."
            if cls == "FIIS"
            else "Ações: ganho de capital swing trade estimado em 15% (atenção à isenção PF <= R$ 20 mil/mês em vendas)."
        )
    elif regime == "CRIPTO":
        if gross_gain > 0:
            ir_pct = Decimal("15.0")
            ir_cents = round_half_up_cents(Decimal(gross_gain) * ir_pct / Decimal("100"))
        rule_note = (
            "Cripto: ganho de capital estimado em 15% (atenção à faixa de isenção PF vigente)."
        )
    elif regime == "PGBL":
        ir_pct = previdencia_regressive_ir_percent(holding_days)
        if gross_value_cents > 0:
            ir_cents = round_half_up_cents(Decimal(gross_value_cents) * ir_pct / Decimal("100"))
        rule_note = f"PGBL: IR regressivo estimado ({ir_pct}%) sobre o montante total resgatado."
    elif regime == "VGBL":
        ir_pct = previdencia_regressive_ir_percent(holding_days)
        if gross_gain > 0:
            ir_cents = round_half_up_cents(Decimal(gross_gain) * ir_pct / Decimal("100"))
        rule_note = f"VGBL: IR regressivo estimado ({ir_pct}%) somente sobre o rendimento."

    net_value_cents = gross_value_cents - iof_cents - ir_cents
    net_gain_cents = net_value_cents - invested_cents

    return {
        "invested_cents": invested_cents,
        "gross_value_cents": gross_value_cents,
        "gross_gain_cents": gross_gain,
        "holding_days": holding_days,
        "iof_rate_percent": str(iof_pct),
        "iof_cents": iof_cents,
        "ir_rate_percent": str(ir_pct),
        "ir_cents": ir_cents,
        "net_value_cents": net_value_cents,
        "net_gain_cents": net_gain_cents,
        "tax_regime": regime,
        "tax_note": f"{rule_note} {DISCLAIMER_BR}",
    }
