"""Local CNPJ and NF-e/NFC-e access-key validation. Identifiers remain text."""

from __future__ import annotations

import re
from dataclasses import dataclass

from pfo.core.errors import PfoError

_BASE_CNPJ = re.compile(r"[A-Z0-9]{12}")
_CNPJ = re.compile(r"[A-Z0-9]{12}[0-9]{2}")
_KEY = re.compile(r"[0-9]{6}[A-Z0-9]{12}[0-9]{26}")
_KEY_BASE = re.compile(r"[0-9]{6}[A-Z0-9]{12}[0-9]{25}")
_CNPJ_WEIGHTS = ((5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2), (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2))
_UF_CODES = frozenset(
    [
        "11",
        "12",
        "13",
        "14",
        "15",
        "16",
        "17",
        "21",
        "22",
        "23",
        "24",
        "25",
        "26",
        "27",
        "28",
        "29",
        "31",
        "32",
        "33",
        "35",
        "41",
        "42",
        "43",
        "50",
        "51",
        "52",
        "53",
    ]
)


@dataclass(frozen=True, slots=True)
class NfeAccessKeyInfo:
    access_key: str
    cuf: str
    aamm: str
    cnpj: str
    model: str
    series: str
    invoice_number: str
    emission_type: str
    numeric_code: str
    check_digit: str


def _invalid(message: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", message)


def _ascii_upper(value: str) -> str:
    if not value.isascii():
        raise _invalid("O identificador fiscal deve usar somente caracteres ASCII.")
    return value.upper()


def _cnpj_text(raw: str) -> str:
    if not isinstance(raw, str) or len(raw) > 128:
        raise _invalid("CNPJ fora do formato esperado.")
    return _ascii_upper(re.sub(r"[./\s-]", "", raw))


def normalize_cnpj(raw: str) -> str:
    """Remove official display punctuation and normalize case, keeping all digits."""
    text = _cnpj_text(raw)
    if not _CNPJ.fullmatch(text):
        raise _invalid("CNPJ exige 12 caracteres alfanuméricos e dois dígitos verificadores.")
    return text


def _mod11(remainder: int) -> str:
    return str(0 if remainder < 2 else 11 - remainder)


def _digit(value: str, weights: tuple[int, ...]) -> str:
    return _mod11(
        sum((ord(char) - 48) * weight for char, weight in zip(value, weights, strict=True)) % 11
    )


def compute_cnpj_dv(base12: str) -> str:
    base = _cnpj_text(base12)
    if not _BASE_CNPJ.fullmatch(base):
        raise _invalid("A base do CNPJ exige 12 caracteres alfanuméricos.")
    first = _digit(base, _CNPJ_WEIGHTS[0])
    return first + _digit(base + first, _CNPJ_WEIGHTS[1])


def validate_cnpj(raw: str) -> bool:
    try:
        value = normalize_cnpj(raw)
    except PfoError:
        return False
    return len(set(value)) != 1 and compute_cnpj_dv(value[:12]) == value[12:]


def _key_text(raw: str) -> str:
    if not isinstance(raw, str) or len(raw) > 128:
        raise _invalid("Chave de acesso fiscal fora do formato esperado.")
    return _ascii_upper(re.sub(r"\s", "", raw)).removeprefix("NFE")


def compute_nfe_access_key_dv(base43: str) -> str:
    value = _key_text(base43)
    if not _KEY_BASE.fullmatch(value):
        raise _invalid("A base da chave NF-e/NFC-e exige 43 caracteres nas posições oficiais.")
    weights = tuple(2 + (42 - index) % 8 for index in range(43))
    return _digit(value, weights)


def validate_nfe_access_key(raw: str) -> NfeAccessKeyInfo:
    """Validate the printable key and both its own and its issuer's check digits."""
    key = _key_text(raw)
    if not _KEY.fullmatch(key):
        raise _invalid("A chave NF-e/NFC-e exige 44 caracteres nas posições oficiais.")
    cuf, aamm, cnpj, model = key[:2], key[2:6], key[6:20], key[20:22]
    if cuf not in _UF_CODES or not "01" <= aamm[2:] <= "12" or model not in ("55", "65"):
        raise _invalid("UF, mês ou modelo inválido na chave de acesso fiscal.")
    if not validate_cnpj(cnpj) or compute_nfe_access_key_dv(key[:43]) != key[43]:
        raise _invalid("CNPJ ou dígito verificador inválido na chave de acesso fiscal.")
    return NfeAccessKeyInfo(
        key,
        cuf,
        aamm,
        cnpj,
        model,
        key[22:25],
        key[25:34],
        key[34],
        key[35:43],
        key[43],
    )
