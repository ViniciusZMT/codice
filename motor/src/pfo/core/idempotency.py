"""Idempotency key persistence for safe CLI retries."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from pfo.core.clock import now_utc_iso
from pfo.core.errors import PfoError


def get_idempotent_result(
    conn: sqlite3.Connection,
    *,
    key: str,
    command: str,
) -> dict[str, Any] | None:
    """Return previously stored response for an idempotency key if present."""
    row = conn.execute(
        "SELECT command, response_json FROM idempotency_keys WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return None
    if str(row["command"]) != command:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Chave de idempotência '{key}' já utilizada em outro comando ('{row['command']}').",
            details={"idempotency_key": key, "existing_command": str(row["command"])},
        )
    loaded: dict[str, Any] = json.loads(str(row["response_json"]))
    return loaded


def save_idempotent_result(
    conn: sqlite3.Connection,
    *,
    key: str,
    command: str,
    result: dict[str, Any],
) -> None:
    """Persist response JSON inside the active transaction."""
    conn.execute(
        """
        INSERT INTO idempotency_keys (key, command, response_json, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (key, command, json.dumps(result, ensure_ascii=False, sort_keys=True), now_utc_iso()),
    )
