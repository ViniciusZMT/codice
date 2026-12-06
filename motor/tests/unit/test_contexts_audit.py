"""Unit/integration tests for T-004: SQLite WAL, migrations, contexts (TC-001), audit trail."""

from __future__ import annotations

from pathlib import Path

import pytest

from pfo.cli import dispatch
from pfo.core.audit import list_audit
from pfo.core.contexts import get_active_contexts, init_system, require_active_context
from pfo.core.errors import PfoError
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations


@pytest.mark.unit
def test_tc001_inactive_context_blocked(tmp_path: Path) -> None:
    """TC-001 (FR-001, BR-011): PF active, PJ inactive -> operating on PJ fails with CONTEXT_INACTIVE."""
    db_path = tmp_path / "pfo.db"
    conn = connect(db_path)
    try:
        apply_migrations(conn)
        init_res = init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")
        assert init_res["active_contexts"] == ["PF"]
        assert init_res["inactive_contexts"] == ["PJ"]
        assert require_active_context(conn, "PF") == "PF"

        with pytest.raises(PfoError) as exc_info:
            require_active_context(conn, "PJ")
        assert exc_info.value.code == "CONTEXT_INACTIVE"
        assert get_active_contexts(conn) == ["PF"]
    finally:
        conn.close()


@pytest.mark.unit
def test_cli_init_health_and_audit(tmp_path: Path) -> None:
    db_path = tmp_path / "pfo.db"
    env_init, code = dispatch(
        [
            "core",
            "init",
            "--db",
            str(db_path),
            "--json",
            '{"contexts":["PF","PJ"],"timezone":"America/Sao_Paulo"}',
        ]
    )
    assert code == 0
    assert env_init.ok is True
    assert env_init.data["active_contexts"] == ["PF", "PJ"]

    env_health, code_h = dispatch(["core", "health", "--db", str(db_path)])
    assert code_h == 0
    assert env_health.data["status"] == "OK"
    assert env_health.data["journal_mode"].lower() == "wal"
    assert env_health.data["foreign_keys"] is True

    conn = connect(db_path)
    try:
        logs = list_audit(conn, limit=10)
        assert len(logs) >= 2
        assert {entry["entity_id"] for entry in logs} >= {"PF", "PJ"}
    finally:
        conn.close()
