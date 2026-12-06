"""CLI bindings for the v5 agenda, separate from the legacy calendar commands."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pfo.agenda import service

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pfo.cli import CliArgs, HandlerFn, _Service


def _with_warnings(handler: HandlerFn) -> HandlerFn:
    def invoke(args: CliArgs, db_path: Path, stdin_text: str | None) -> tuple[object, list[str]]:
        data, _ = handler(args, db_path, stdin_text)
        warnings: list[str] = data.pop("warnings")
        return data, warnings

    return invoke


def agenda_commands(expose: Callable[[_Service], HandlerFn]) -> dict[tuple[str, ...], HandlerFn]:
    """Register only the v5 commands. The shared adapter validates every JSON field."""
    return {
        ("agenda", "check-slot"): _with_warnings(expose(service.check_slot)),
        ("agenda", "create"): _with_warnings(expose(service.create_agenda_event)),
        ("agenda", "list"): _with_warnings(expose(service.list_agenda_events)),
        ("agenda", "cancel"): expose(service.cancel_agenda_event),
    }
