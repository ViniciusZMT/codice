"""Append-only audit trail helpers (FR-002, BR-008)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any
from uuid import uuid4

from pfo.core.clock import now_utc_iso
from pfo.storage.db import bump_db_revision_if_present, transaction


def new_id(prefix: str) -> str:
    """Generate a prefixed unique identifier."""
    return f"{prefix}_{uuid4().hex[:12]}"


def record_audit(
    conn: sqlite3.Connection,
    *,
    entity_type: str,
    entity_id: str,
    action: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    actor: str = "cli",
) -> str:
    """Append an immutable audit log record inside the caller's transaction."""
    audit_id = new_id("aud")
    before_str = (
        json.dumps(before, ensure_ascii=False, sort_keys=True) if before is not None else None
    )
    after_str = json.dumps(after, ensure_ascii=False, sort_keys=True) if after is not None else None
    with transaction(conn, immediate=True):
        conn.execute(
            """
            INSERT INTO audit_logs (id, entity_type, entity_id, action, before_json, after_json, actor, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (audit_id, entity_type, entity_id, action, before_str, after_str, actor, now_utc_iso()),
        )
        bump_db_revision_if_present(conn)
    return audit_id


def list_audit(
    conn: sqlite3.Connection,
    *,
    limit: int = 20,
    entity_type: str | None = None,
    entity_id: str | None = None,
) -> list[dict[str, Any]]:
    """Query audit logs newest-first with optional filters."""
    clauses: list[str] = []
    params: list[Any] = []
    if entity_type is not None:
        clauses.append("entity_type = ?")
        params.append(entity_type)
    if entity_id is not None:
        clauses.append("entity_id = ?")
        params.append(entity_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(limit, 500)))
    rows = conn.execute(
        f"""
        SELECT id, entity_type, entity_id, action, before_json, after_json, actor, created_at
        FROM audit_logs
        {where}
        ORDER BY rowid DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        result.append(
            {
                "id": str(row["id"]),
                "entity_type": str(row["entity_type"]),
                "entity_id": str(row["entity_id"]),
                "action": str(row["action"]),
                "before": json.loads(row["before_json"]) if row["before_json"] else None,
                "after": json.loads(row["after_json"]) if row["after_json"] else None,
                "actor": str(row["actor"]),
                "created_at": str(row["created_at"]),
            }
        )
    return result
