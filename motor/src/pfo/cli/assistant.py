"""CLI adapters for local capture and the read-only assistant briefing."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, TypeVar

from pydantic import BaseModel, ConfigDict, ValidationError

from pfo.assistant import build_assistant_briefing
from pfo.assistant.quick_batch import run_quick_batch
from pfo.core.errors import PfoError
from pfo.storage.db import connect, maintenance_lock
from pfo.storage.migrator import apply_migrations

if TYPE_CHECKING:
    from pathlib import Path

    from pfo.cli import CliArgs, HandlerFn

_Model = TypeVar("_Model", bound=BaseModel)


class _AssistantPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    context_id: str


class _BatchPayload(_AssistantPayload):
    items: object
    idempotency_key: str | None = None
    stage_only: bool = False


class _BriefingPayload(_AssistantPayload):
    reference_date: str | None = None
    external_events: object = None
    horizon_days: int | None = None


def _validate(model: type[_Model], args: CliArgs) -> _Model:
    if args.confirm_token is not None or args.passphrase_stdin or args.last_limit is not None:
        raise PfoError("VALIDATION_ERROR", "Flag não aceita para este comando.")
    try:
        return model.model_validate(args.payload)
    except ValidationError as exc:
        raise PfoError("VALIDATION_ERROR", "Payload inválido para este comando.") from exc


def _quick_batch(args: CliArgs, path: Path, _stdin: str | None) -> tuple[object, list[str]]:
    payload = _validate(_BatchPayload, args)
    key = args.idempotency_key
    if "idempotency_key" in payload.model_fields_set:
        if payload.idempotency_key is None or (key is not None and key != payload.idempotency_key):
            raise PfoError("VALIDATION_ERROR", "Chaves de idempotência incompatíveis no comando.")
        key = payload.idempotency_key
    if key is None or not key.strip():
        raise PfoError("VALIDATION_ERROR", "Informe idempotency_key no JSON ou --idempotency-key.")
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        data = dict(
            run_quick_batch(
                conn,
                context_id=payload.context_id,
                items=payload.items,
                idempotency_key=key,
                channel="CLI",
                stage_only=payload.stage_only,
            )
        )
    raw_warnings = data.pop("warnings", [])
    warnings = (
        [warning for warning in raw_warnings if isinstance(warning, str)]
        if isinstance(raw_warnings, list)
        else []
    )
    return data, warnings


def _briefing(args: CliArgs, path: Path, _stdin: str | None) -> tuple[object, list[str]]:
    payload = _validate(_BriefingPayload, args)
    if args.idempotency_key is not None:
        raise PfoError("VALIDATION_ERROR", "O briefing não aceita chave de idempotência.")
    if not path.is_file():
        raise PfoError("NOT_FOUND", "Banco local não encontrado.")
    try:
        with (
            maintenance_lock(path, exclusive=False),
            closing(
                sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, isolation_level=None)
            ) as conn,
        ):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema = OFF")
            conn.execute("PRAGMA query_only = ON")
            result = build_assistant_briefing(
                conn,
                context_id=payload.context_id,
                reference_date=payload.reference_date,
                external_events=payload.external_events,
                horizon_days=payload.horizon_days,
            )
    except sqlite3.Error as exc:
        raise PfoError("INTEGRITY_ERROR", "Banco indisponível ou não inicializado.") from exc
    data = dict(result)
    data.pop("warnings")
    return data, result["warnings"]


def assistant_commands() -> dict[tuple[str, ...], HandlerFn]:
    return {
        ("finance", "quick-batch"): _quick_batch,
        ("assistant", "briefing"): _briefing,
    }
