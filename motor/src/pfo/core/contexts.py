"""PF/PJ context management, system configuration, and health check (FR-001, BR-001, BR-011)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from pfo.core.audit import record_audit
from pfo.core.clock import now_utc_iso, validate_iana_timezone
from pfo.core.errors import PfoError
from pfo.core.logging import apply_secure_permissions
from pfo.storage.db import transaction
from pfo.storage.migrator import SCHEMA_VERSION, get_applied_migrations

VALID_CONTEXTS: tuple[str, str] = ("PF", "PJ")
DEFAULT_NAMES: dict[str, str] = {"PF": "Pessoa Física", "PJ": "Pessoa Jurídica"}


def set_config(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO system_config (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value, now_utc_iso()),
    )


def get_config(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM system_config WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    return str(row["value"])


def get_timezone(conn: sqlite3.Connection) -> str:
    tz = get_config(conn, "timezone", "America/Sao_Paulo")
    assert tz is not None
    validate_iana_timezone(tz)
    return tz


def init_system(
    conn: sqlite3.Connection,
    *,
    contexts: list[str],
    timezone: str = "America/Sao_Paulo",
    alert_days_bill: str = "3,0",
    alert_days_deficit: str = "5",
    encryption_enabled: bool = True,
) -> dict[str, Any]:
    """Initialize PF/PJ contexts and core system configuration (FR-001, DEC-012)."""
    validate_iana_timezone(timezone)
    normalized = [c.strip().upper() for c in contexts]
    if not normalized or any(c not in VALID_CONTEXTS for c in normalized):
        raise PfoError(
            "VALIDATION_ERROR",
            "Informe ao menos um contexto válido: ['PF'], ['PJ'] ou ['PF', 'PJ'].",
            details={"received": contexts},
        )
    active_set = set(normalized)
    now = now_utc_iso()

    with transaction(conn, immediate=True):
        set_config(conn, "schema_version", SCHEMA_VERSION)
        set_config(conn, "timezone", timezone.strip())
        set_config(conn, "alert_days_bill", alert_days_bill.strip())
        set_config(conn, "alert_days_deficit", alert_days_deficit.strip())
        set_config(conn, "encryption_enabled", "1" if encryption_enabled else "0")

        for ctx_id in VALID_CONTEXTS:
            is_active = 1 if ctx_id in active_set else 0
            existing = conn.execute(
                "SELECT id, name, is_active FROM contexts WHERE id = ?",
                (ctx_id,),
            ).fetchone()
            before = dict(existing) if existing is not None else None
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO contexts (id, name, is_active, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (ctx_id, DEFAULT_NAMES[ctx_id], is_active, now, now),
                )
            else:
                conn.execute(
                    "UPDATE contexts SET is_active = ?, updated_at = ? WHERE id = ?",
                    (is_active, now, ctx_id),
                )
            record_audit(
                conn,
                entity_type="contexts",
                entity_id=ctx_id,
                action="INIT_UPSERT",
                before=before,
                after={"id": ctx_id, "name": DEFAULT_NAMES[ctx_id], "is_active": is_active},
            )

    return {
        "schema_version": SCHEMA_VERSION,
        "timezone": timezone.strip(),
        "active_contexts": sorted(active_set),
        "inactive_contexts": [c for c in VALID_CONTEXTS if c not in active_set],
        "alert_days_bill": alert_days_bill.strip(),
        "alert_days_deficit": alert_days_deficit.strip(),
        "encryption_enabled": encryption_enabled,
    }


def list_contexts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, name, is_active, created_at, updated_at FROM contexts ORDER BY id ASC"
    ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "name": str(r["name"]),
            "is_active": bool(r["is_active"]),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }
        for r in rows
    ]


def get_active_contexts(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT id FROM contexts WHERE is_active = 1 ORDER BY id ASC").fetchall()
    return [str(r["id"]) for r in rows]


def require_active_context(conn: sqlite3.Connection, context_id: str) -> str:
    """Enforce BR-001 and BR-011: reject invalid or inactive context with CONTEXT_INACTIVE."""
    ctx = context_id.strip().upper() if isinstance(context_id, str) else ""
    if ctx not in VALID_CONTEXTS:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Contexto inválido: '{context_id}'. Use 'PF' ou 'PJ'.",
            details={"context_id": context_id},
        )
    row = conn.execute("SELECT is_active FROM contexts WHERE id = ?", (ctx,)).fetchone()
    if row is None or int(row["is_active"]) != 1:
        raise PfoError(
            "CONTEXT_INACTIVE",
            f"Contexto '{ctx}' está inativo ou não inicializado. Ative-o explicitamente antes de operar.",
            details={"context_id": ctx},
        )
    return ctx


def set_context_active(
    conn: sqlite3.Connection,
    context_id: str,
    *,
    is_active: bool,
) -> dict[str, Any]:
    ctx = context_id.strip().upper()
    if ctx not in VALID_CONTEXTS:
        raise PfoError("VALIDATION_ERROR", f"Contexto inválido: '{context_id}'.")
    now = now_utc_iso()
    val = 1 if is_active else 0
    with transaction(conn, immediate=True):
        existing = conn.execute(
            "SELECT id, name, is_active FROM contexts WHERE id = ?",
            (ctx,),
        ).fetchone()
        before = dict(existing) if existing is not None else None
        if existing is None:
            conn.execute(
                """
                INSERT INTO contexts (id, name, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ctx, DEFAULT_NAMES[ctx], val, now, now),
            )
        else:
            conn.execute(
                "UPDATE contexts SET is_active = ?, updated_at = ? WHERE id = ?",
                (val, now, ctx),
            )
        record_audit(
            conn,
            entity_type="contexts",
            entity_id=ctx,
            action="SET_ACTIVE",
            before=before,
            after={"id": ctx, "is_active": val},
        )
    return {"id": ctx, "is_active": is_active}


def get_health(conn: sqlite3.Connection, db_path: Path) -> dict[str, Any]:
    journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
    fk_enabled = bool(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
    integrity = str(conn.execute("PRAGMA integrity_check;").fetchone()[0])
    perms = apply_secure_permissions(db_path.parent, db_path)
    return {
        "status": "OK" if integrity.lower() == "ok" and fk_enabled else "DEGRADED",
        "db_path": str(db_path),
        "sqlite_version": sqlite3.sqlite_version,
        "journal_mode": journal_mode,
        "foreign_keys": fk_enabled,
        "integrity_check": integrity,
        "schema_version": get_config(conn, "schema_version", SCHEMA_VERSION),
        "migrations": get_applied_migrations(conn),
        "timezone": get_config(conn, "timezone", "America/Sao_Paulo"),
        "active_contexts": get_active_contexts(conn),
        "permissions": perms,
    }
