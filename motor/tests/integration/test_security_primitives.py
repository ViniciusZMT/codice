"""Integration tests for T-005: persisted confirmation_tokens (TTL/single-use), idempotency, undo, purge."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from pfo.core.audit import list_audit
from pfo.core.clock import format_utc_iso, now_utc
from pfo.core.confirmation import issue_confirmation_token, require_confirmation
from pfo.core.contexts import init_system, set_context_active
from pfo.core.errors import PfoError
from pfo.core.idempotency import get_idempotent_result, save_idempotent_result
from pfo.core.undo import purge_soft_deleted, undo_audit_entry
from pfo.storage.db import connect, transaction
from pfo.storage.migrator import apply_migrations


@pytest.mark.integration
def test_confirmation_token_two_step_single_use_and_ttl(tmp_path: Path) -> None:
    """ADR-003 / AUD-010: token persisted in confirmation_tokens, single-use, TTL 5 min."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        # Step 1: calling without token issues a persisted token and raises CONFIRMATION_REQUIRED
        with pytest.raises(PfoError) as exc1:
            require_confirmation(
                conn,
                token=None,
                operation="test.delete",
                target_id="ent_1",
                params={"id": "ent_1"},
            )
        assert exc1.value.code == "CONFIRMATION_REQUIRED"
        token = exc1.value.details["confirm_token"]
        assert token.startswith("cnf_")

        # Wrong params hash must fail
        with pytest.raises(PfoError) as exc_mismatch:
            require_confirmation(
                conn,
                token=token,
                operation="test.delete",
                target_id="ent_1",
                params={"id": "ent_OTHER"},
            )
        assert exc_mismatch.value.code == "CONFIRMATION_REQUIRED"

        # Step 2: valid token succeeds and marks used_at
        require_confirmation(
            conn,
            token=token,
            operation="test.delete",
            target_id="ent_1",
            params={"id": "ent_1"},
        )

        # Replay of same token must fail (single-use)
        with pytest.raises(PfoError) as exc_reuse:
            require_confirmation(
                conn,
                token=token,
                operation="test.delete",
                target_id="ent_1",
                params={"id": "ent_1"},
            )
        assert exc_reuse.value.code == "CONFIRMATION_REQUIRED"

        # Expired token must fail
        expired = issue_confirmation_token(
            conn,
            operation="test.expire",
            target_id="ent_2",
            params={"id": "ent_2"},
            ttl_seconds=300,
        )
        past_iso = format_utc_iso(now_utc() - timedelta(minutes=10))
        with transaction(conn, immediate=True):
            conn.execute(
                "UPDATE confirmation_tokens SET expires_at = ? WHERE token = ?",
                (past_iso, expired["token"]),
            )
        with pytest.raises(PfoError) as exc_exp:
            require_confirmation(
                conn,
                token=expired["token"],
                operation="test.expire",
                target_id="ent_2",
                params={"id": "ent_2"},
            )
        assert exc_exp.value.code == "CONFIRMATION_REQUIRED"
    finally:
        conn.close()


@pytest.mark.integration
def test_idempotency_and_undo_base(tmp_path: Path) -> None:
    """TC-015 base / NFR-007: idempotency persistence, reversible undo, confirmed purge."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        with transaction(conn, immediate=True):
            save_idempotent_result(conn, key="idem_1", command="finance.create", result={"id": "x"})
        assert get_idempotent_result(conn, key="idem_1", command="finance.create") == {"id": "x"}

        with pytest.raises(PfoError):
            get_idempotent_result(conn, key="idem_1", command="different.command")

        # Mutate context PJ -> active, then undo via audit_id
        set_context_active(conn, "PJ", is_active=True)
        logs = list_audit(conn, entity_type="contexts", entity_id="PJ", limit=1)
        latest_audit_id = logs[0]["id"]

        res = undo_audit_entry(conn, latest_audit_id)
        assert res["reverted_audit_id"] == latest_audit_id
        row = conn.execute("SELECT is_active FROM contexts WHERE id = 'PJ'").fetchone()
        assert int(row["is_active"]) == 0

        # Purge requires confirm token
        with pytest.raises(PfoError) as exc_purge:
            purge_soft_deleted(conn, confirm_token=None)
        assert exc_purge.value.code == "CONFIRMATION_REQUIRED"
        tok = exc_purge.value.details["confirm_token"]
        purged = purge_soft_deleted(conn, confirm_token=tok)
        assert purged["total_purged"] == 0
    finally:
        conn.close()
