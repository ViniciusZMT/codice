"""Exact integer-cents monetary arithmetic and Decimal rate utilities (BR-002, NFR-001)."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from pfo.core.errors import PfoError


def validate_cents(
    value: object,
    *,
    field_name: str = "amount_cents",
    allow_zero: bool = True,
    allow_negative: bool = False,
) -> int:
    """Strictly validate integer cents, rejecting float and bool."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise PfoError(
            "VALIDATION_ERROR",
            f"Campo '{field_name}' deve ser inteiro em centavos (float proibido).",
            details={"field": field_name, "received_type": type(value).__name__},
        )
    if not allow_negative and value < 0:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Campo '{field_name}' não pode ser negativo.",
            details={"field": field_name, "value": value},
        )
    if not allow_zero and value == 0:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Campo '{field_name}' deve ser diferente de zero.",
            details={"field": field_name, "value": value},
        )
    return value


def parse_decimal_rate(value: object, *, field_name: str = "rate_decimal") -> Decimal:
    """Parse exact Decimal percentage/rate, strictly rejecting float."""
    if isinstance(value, (bool, float)):
        raise PfoError(
            "VALIDATION_ERROR",
            f"Campo '{field_name}' deve ser string ou Decimal exato (float proibido).",
            details={"field": field_name, "received_type": type(value).__name__},
        )
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (str, int)):
        try:
            dec = Decimal(str(value).strip().replace(",", "."))
        except InvalidOperation as exc:
            raise PfoError(
                "VALIDATION_ERROR",
                f"Taxa decimal inválida em '{field_name}'.",
                details={"field": field_name, "value": str(value)},
            ) from exc
    else:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Tipo inválido para '{field_name}'.",
            details={"field": field_name, "received_type": type(value).__name__},
        )
    if not dec.is_finite():
        raise PfoError(
            "VALIDATION_ERROR",
            f"Taxa decimal não finita em '{field_name}'.",
            details={"field": field_name},
        )
    return dec


def round_half_up_cents(value: Decimal) -> int:
    """Round an exact Decimal amount in cents using ROUND_HALF_UP."""
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def split_installments(total_cents: int, installments_count: int) -> list[int]:
    """Split total_cents across N installments; remainder goes to the 1st installment (BR-002)."""
    total = validate_cents(
        total_cents,
        field_name="total_cents",
        allow_zero=False,
        allow_negative=False,
    )
    if isinstance(installments_count, bool) or not isinstance(installments_count, int):
        raise PfoError(
            "VALIDATION_ERROR",
            "Número de parcelas deve ser inteiro >= 1.",
            details={"field": "installments_count"},
        )
    if installments_count < 1:
        raise PfoError(
            "VALIDATION_ERROR",
            "Número de parcelas deve ser >= 1.",
            details={"installments_count": installments_count},
        )
    base, remainder = divmod(total, installments_count)
    parts = [base] * installments_count
    parts[0] += remainder
    return parts


def format_brl(cents: int) -> str:
    """Format integer cents into BRL currency string without using float."""
    validated = validate_cents(cents, field_name="cents", allow_zero=True, allow_negative=True)
    sign = "-" if validated < 0 else ""
    abs_cents = abs(validated)
    reais, centavos = divmod(abs_cents, 100)
    reais_str = f"{reais:,}".replace(",", ".")
    return f"{sign}R$ {reais_str},{centavos:02d}"
