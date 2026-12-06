"""Reversible undo via audit_logs and confirmed purge of soft-deleted rows (FR-002, BR-008, NFR-007)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from pfo.core.audit import record_audit
from pfo.core.clock import now_utc_iso
from pfo.core.confirmation import require_confirmation
from pfo.core.errors import PfoError
from pfo.storage.db import transaction

# Explicit allowlist of domain tables supporting undo/purge (100% SQL injection proof)
SOFT_DELETABLE_TABLES: frozenset[str] = frozenset(
    {
        "accounts",
        "bills",
        "transactions",
        "credit_cards",
        "card_purchases",
        "card_installments",
        "loans",
        "investments",
        "email_rules",
        "calendar_events",
    }
)

REVERSIBLE_TABLES: frozenset[str] = SOFT_DELETABLE_TABLES | frozenset(
    {
        "contexts",
        "card_invoices",
        "loan_installments",
        "investment_movements",
        "staging_drafts",
    }
)

# Purge order respecting foreign keys (children before parents)
PURGE_ORDER: tuple[str, ...] = (
    "card_installments",
    "card_purchases",
    "transactions",
    "bills",
    "credit_cards",
    "accounts",
    "loans",
    "investments",
    "email_rules",
    "calendar_events",
)


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows}


def _restore_row_snapshot(
    conn: sqlite3.Connection,
    table_name: str,
    entity_id: str,
    snapshot: dict[str, Any],
) -> None:
    if table_name not in REVERSIBLE_TABLES:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Tabela '{table_name}' não suporta restauração automática via undo.",
        )
    valid_cols = _table_columns(conn, table_name)
    cols_to_update = [c for c in snapshot if c in valid_cols and c != "id"]
    if not cols_to_update:
        return
    assignments = ", ".join(f"{col} = ?" for col in cols_to_update)
    values = [snapshot[col] for col in cols_to_update]
    values.append(entity_id)
    conn.execute(f"UPDATE {table_name} SET {assignments} WHERE id = ?", values)


def undo_audit_entry(conn: sqlite3.Connection, audit_id: str) -> dict[str, Any]:
    """Revert a previous audited mutation atomically (FR-002, NFR-007, TC-015)."""
    with transaction(conn, immediate=True):
        row = conn.execute(
            """
            SELECT id, entity_type, entity_id, action, before_json, after_json
            FROM audit_logs
            WHERE id = ?
            """,
            (audit_id,),
        ).fetchone()
        if row is None:
            raise PfoError(
                "NOT_FOUND",
                f"Registro de auditoria '{audit_id}' não encontrado.",
                details={"audit_id": audit_id},
            )

        entity_type = str(row["entity_type"])
        entity_id = str(row["entity_id"])
        action = str(row["action"])
        before: dict[str, Any] | None = (
            json.loads(str(row["before_json"])) if row["before_json"] else None
        )
        after: dict[str, Any] | None = (
            json.loads(str(row["after_json"])) if row["after_json"] else None
        )

        if entity_type not in REVERSIBLE_TABLES or not _table_exists(conn, entity_type):
            raise PfoError(
                "VALIDATION_ERROR",
                f"Ação '{action}' em '{entity_type}' não pode ser desfeita automaticamente.",
                details={"audit_id": audit_id, "entity_type": entity_type},
            )

        restored_entities: list[dict[str, str]] = []

        if action in ("SOFT_DELETE", "CASCADE_DELETE", "DELETE"):
            if before is None:
                raise PfoError(
                    "INTEGRITY_ERROR",
                    f"Registro de auditoria '{audit_id}' sem snapshot anterior para reversão.",
                )
            # Restore primary entity row
            primary_snapshot = before.get("entity", before)
            if isinstance(primary_snapshot, dict):
                _restore_row_snapshot(conn, entity_type, entity_id, primary_snapshot)
                restored_entities.append({"table": entity_type, "id": entity_id})

            # Restore cascade children (e.g., card_installments, linked transactions, bills)
            cascade_children = before.get("cascade_children")
            if isinstance(cascade_children, list):
                for child in cascade_children:
                    if not isinstance(child, dict):
                        continue
                    c_table = str(child.get("table", ""))
                    c_id = str(child.get("id", ""))
                    c_snap = child.get("snapshot")
                    if (
                        c_table in REVERSIBLE_TABLES
                        and c_id
                        and isinstance(c_snap, dict)
                        and _table_exists(conn, c_table)
                    ):
                        _restore_row_snapshot(conn, c_table, c_id, c_snap)
                        restored_entities.append({"table": c_table, "id": c_id})

        elif action in ("UPDATE", "SET_ACTIVE", "RESCHEDULE", "PAY", "LIMIT_UPDATE"):
            if before is None:
                raise PfoError(
                    "INTEGRITY_ERROR",
                    f"Registro '{audit_id}' sem estado anterior para desfazer.",
                )
            primary_snapshot = before.get("entity", before)
            if isinstance(primary_snapshot, dict):
                _restore_row_snapshot(conn, entity_type, entity_id, primary_snapshot)
                restored_entities.append({"table": entity_type, "id": entity_id})
            cascade_children = before.get("cascade_children")
            if isinstance(cascade_children, list):
                for child in cascade_children:
                    if not isinstance(child, dict):
                        continue
                    c_table = str(child.get("table", ""))
                    c_id = str(child.get("id", ""))
                    c_snap = child.get("snapshot")
                    if (
                        c_table in REVERSIBLE_TABLES
                        and c_id
                        and isinstance(c_snap, dict)
                        and _table_exists(conn, c_table)
                    ):
                        _restore_row_snapshot(conn, c_table, c_id, c_snap)
                        restored_entities.append({"table": c_table, "id": c_id})

        elif action == "CREATE":
            if entity_type in SOFT_DELETABLE_TABLES:
                conn.execute(
                    f"UPDATE {entity_type} SET deleted_at = ? WHERE id = ?",
                    (now_utc_iso(), entity_id),
                )
                restored_entities.append({"table": entity_type, "id": entity_id})
            else:
                raise PfoError(
                    "VALIDATION_ERROR",
                    f"Undo de CREATE não suportado em '{entity_type}'.",
                )
        else:
            raise PfoError(
                "VALIDATION_ERROR",
                f"Ação '{action}' não suporta undo direto.",
                details={"audit_id": audit_id, "action": action},
            )

        undo_audit_id = record_audit(
            conn,
            entity_type=entity_type,
            entity_id=entity_id,
            action="UNDO",
            before={"reverted_audit_id": audit_id, "previous_after": after},
            after={"restored_entities": restored_entities},
        )

    return {
        "reverted_audit_id": audit_id,
        "undo_audit_id": undo_audit_id,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "restored_entities": restored_entities,
    }


def _purge_targets(conn: sqlite3.Connection) -> dict[str, list[str]]:
    targets: dict[str, list[str]] = {}
    for table in PURGE_ORDER:
        if _table_exists(conn, table):
            ids = [
                str(row[0])
                for row in conn.execute(
                    f"SELECT id FROM {table} WHERE deleted_at IS NOT NULL ORDER BY id"
                )
            ]
            if ids:
                targets[table] = ids
    return targets


def _confirm_purge(
    conn: sqlite3.Connection, confirm_token: str | None, targets: dict[str, list[str]]
) -> None:
    counts = {table: len(ids) for table, ids in targets.items()}
    require_confirmation(
        conn,
        token=confirm_token,
        operation="core.purge",
        target_id="soft_deleted",
        params={"targets": targets},
        impact={"tables_to_purge": counts, "total_rows": sum(counts.values())},
    )


def purge_soft_deleted(
    conn: sqlite3.Connection,
    *,
    confirm_token: str | None,
) -> dict[str, Any]:
    """Permanently purge soft-deleted rows after explicit persisted confirmation (BR-008)."""
    if not confirm_token:
        _confirm_purge(conn, None, _purge_targets(conn))

    purged: dict[str, int] = {}
    with transaction(conn, immediate=True):
        targets = _purge_targets(conn)
        _confirm_purge(conn, confirm_token, targets)
        for table, ids in targets.items():
            changes_before = conn.total_changes
            cur = conn.executemany(
                f"DELETE FROM {table} WHERE id = ? AND deleted_at IS NOT NULL",
                [(entity_id,) for entity_id in ids],
            )
            if cur.rowcount != len(ids) or conn.total_changes - changes_before != len(ids):
                raise PfoError(
                    "INTEGRITY_ERROR", "A exclusão afetaria registros fora do escopo confirmado."
                )
            purged[table] = cur.rowcount
        record_audit(
            conn,
            entity_type="system",
            entity_id="soft_deleted",
            action="PURGE",
            before={"counts": {table: len(ids) for table, ids in targets.items()}},
            after={"purged": purged},
        )
    return {"purged": purged, "total_purged": sum(purged.values())}
