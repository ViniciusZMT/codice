"""Deterministic domain errors for pfo-ecosystem."""

from __future__ import annotations

from typing import Any

ERROR_EXIT_CODES: dict[str, int] = {
    "VALIDATION_ERROR": 2,
    "CONTEXT_INACTIVE": 3,
    "LIMITE_INSUFICIENTE": 4,
    "AMBIGUOUS_TARGET": 5,
    "CONFIRMATION_REQUIRED": 6,
    "HIGH_RISK_BLOCKED": 7,
    "SCHEDULE_CONFLICT": 8,
    "NOT_FOUND": 9,
    "SECURITY_ERROR": 10,
    "INTEGRITY_ERROR": 11,
    "INTERNAL_ERROR": 1,
}


class PfoError(Exception):
    """Structured deterministic error mapped directly to the CLI JSON envelope."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        warnings: list[str] | None = None,
        exit_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = details or {}
        self.warnings: list[str] = warnings or []
        self.exit_code = exit_code if exit_code is not None else ERROR_EXIT_CODES.get(code, 1)
