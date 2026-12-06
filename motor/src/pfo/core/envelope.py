"""Canonical JSON response envelope (contract_version 5.0)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from pfo.core.errors import PfoError


class ErrorPayload(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class Envelope(BaseModel):
    contract_version: Literal["5.0"] = "5.0"
    ok: bool
    data: Any = None
    warnings: list[str] = Field(default_factory=list)
    error: ErrorPayload | None = None


def ok_response(data: Any, warnings: list[str] | None = None) -> Envelope:
    return Envelope(
        ok=True,
        data=data,
        warnings=list(warnings) if warnings else [],
        error=None,
    )


def error_response(
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
) -> Envelope:
    return Envelope(
        ok=False,
        data=None,
        warnings=list(warnings) if warnings else [],
        error=ErrorPayload(code=code, message=message, details=details or {}),
    )


def from_exception(exc: PfoError) -> Envelope:
    return error_response(
        exc.code,
        exc.message,
        details=exc.details,
        warnings=exc.warnings,
    )
