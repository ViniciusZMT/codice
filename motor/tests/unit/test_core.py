"""Unit tests for T-003 core primitives: Money (TC-002 base), Clock IANA (NFR-014), Envelope, Logging."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from pfo.cli import dispatch
from pfo.core.clock import (
    add_months,
    parse_iso_date,
    parse_local_to_utc_iso,
    utc_iso_to_local_iso,
    validate_iana_timezone,
)
from pfo.core.errors import PfoError
from pfo.core.logging import ensure_safe_path_within, log_event, redact_payload
from pfo.core.money import (
    format_brl,
    parse_decimal_rate,
    round_half_up_cents,
    split_installments,
    validate_cents,
)


@pytest.mark.unit
def test_tc002_base_split_installments_remainder_on_first() -> None:
    """TC-002 (BR-002): 10000 cents in 3x => [3334, 3333, 3333], exact sum 10000."""
    parts = split_installments(10000, 3)
    assert parts == [3334, 3333, 3333]
    assert sum(parts) == 10000

    parts_10 = split_installments(10001, 10)
    assert parts_10[0] == 1001
    assert all(p == 1000 for p in parts_10[1:])
    assert sum(parts_10) == 10001


@pytest.mark.unit
def test_money_rejects_float_and_bool() -> None:
    """NFR-001: float and bool are strictly forbidden for monetary cents and rates."""
    with pytest.raises(PfoError) as exc_float:
        validate_cents(10.50)
    assert exc_float.value.code == "VALIDATION_ERROR"

    with pytest.raises(PfoError):
        validate_cents(True)

    with pytest.raises(PfoError) as exc_rate:
        parse_decimal_rate(0.015)
    assert exc_rate.value.code == "VALIDATION_ERROR"

    assert parse_decimal_rate("0.0085") == Decimal("0.0085")
    assert round_half_up_cents(Decimal("123.5")) == 124
    assert format_brl(123456) == "R$ 1.234,56"
    assert format_brl(-12000) == "-R$ 120,00"


@pytest.mark.unit
def test_clock_iana_zero_drift_nfr014() -> None:
    """NFR-014 / BR-023: explicit IANA timezone round-trip with 0-minute drift."""
    validate_iana_timezone("America/Sao_Paulo")
    with pytest.raises(PfoError):
        validate_iana_timezone("Invalid/Zone")

    utc_iso = parse_local_to_utc_iso("2026-12-10T09:30:00", "America/Sao_Paulo")
    assert utc_iso == "2026-12-10T12:30:00Z"

    local_back = utc_iso_to_local_iso(utc_iso, "America/Sao_Paulo")
    assert local_back == "2026-12-10T09:30:00-03:00"

    assert add_months(parse_iso_date("2026-01-31"), 1) == parse_iso_date("2026-02-28")
    assert datetime(2026, 12, 10, 12, 30, tzinfo=UTC).isoformat().startswith("2026-12-10")


@pytest.mark.unit
def test_logging_redaction_and_path_traversal(tmp_path: Path) -> None:
    sanitized = redact_payload(
        {"passphrase": "secret", "amount_cents": 50000, "cnpj": "123", "safe": "ok"}
    )
    assert sanitized["passphrase"] == "[REDACTED]"
    assert sanitized["amount_cents"] == "[REDACTED]"
    assert sanitized["cnpj"] == "[REDACTED]"
    assert sanitized["safe"] == "ok"

    log_event("test.event", home_dir=tmp_path, details={"passphrase": "xyz", "ok": True})
    log_file = tmp_path / "logs" / "pfo.jsonl"
    content = log_file.read_text(encoding="utf-8")
    assert "xyz" not in content
    parsed = json.loads(content.strip())
    assert parsed["details"]["passphrase"] == "[REDACTED]"

    with pytest.raises(PfoError) as exc_path:
        ensure_safe_path_within(tmp_path, tmp_path.parent / "escape.db")
    assert exc_path.value.code == "SECURITY_ERROR"


@pytest.mark.unit
def test_cli_core_version_contract() -> None:
    env, code = dispatch(["core", "version"])
    assert code == 0
    assert env.contract_version == "5.0"
    assert env.ok is True
    assert env.data["contract_version"] == "5.0"
    assert env.data["mode"] == "headless-cli"
