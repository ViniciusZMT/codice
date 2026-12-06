"""Transactional SQL migration runner for SQLite WAL."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from pfo.core.clock import now_utc_iso
from pfo.storage.db import transaction

SCHEMA_VERSION = "5.0"
MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _table_has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(str(r[1]) == column for r in rows)


def _split_sql_statements(sql_text: str) -> list[str]:
    """Split SQL script cleanly using sqlite3.complete_statement."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buffer.append(line)
        candidate = "\n".join(buffer)
        if sqlite3.complete_statement(candidate):
            statements.append(candidate.strip())
            buffer = []
    if buffer:
        remainder = "\n".join(buffer).strip()
        if remainder:
            statements.append(remainder)
    return statements


def apply_migrations(conn: sqlite3.Connection) -> list[str]:
    """Apply all pending numbered SQL migrations in one atomic transaction."""
    if not conn.execute("PRAGMA foreign_keys").fetchone()[0]:
        conn.execute("PRAGMA foreign_keys = ON")
        if not conn.execute("PRAGMA foreign_keys").fetchone()[0]:
            raise sqlite3.IntegrityError("Migration requires foreign keys to be enabled.")
    applied_now: list[str] = []
    with transaction(conn, immediate=True):
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
        already_applied = {str(r[0]) for r in rows}

        migration_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
        for mig_path in migration_files:
            version = mig_path.stem
            if version in already_applied:
                continue
            sql_text = mig_path.read_text(encoding="utf-8")
            for stmt in _split_sql_statements(sql_text):
                if (
                    version == "017_v3_lens_presets_context_scope"
                    and stmt.upper().startswith("ALTER TABLE LENS_PRESETS ADD COLUMN CONTEXT_ID ")
                    and _table_has_column(conn, "lens_presets", "context_id")
                ):
                    continue
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, now_utc_iso()),
            )
            applied_now.append(version)

        if applied_now and conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.IntegrityError("Foreign key check failed after applying migrations.")

        # Ensure schema_version is recorded in system_config once 001_core exists
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='system_config'"
        ).fetchone()
        if tbl is not None:
            now = now_utc_iso()
            conn.execute(
                """
                INSERT INTO system_config (key, value, updated_at)
                VALUES ('schema_version', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                WHERE system_config.value <> excluded.value
                """,
                (SCHEMA_VERSION, now),
            )
    return applied_now


def get_applied_migrations(conn: sqlite3.Connection) -> list[str]:
    tbl = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    if tbl is None:
        return []
    rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version ASC").fetchall()
    return [str(r[0]) for r in rows]
