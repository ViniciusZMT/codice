"""T-058: assistant schema, current CLI contract, and NFR-024 portable restore."""

from __future__ import annotations

import json
import secrets
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from pfo.cli import main
from pfo.core.contexts import get_config, set_config
from pfo.core.errors import PfoError
from pfo.portability.exporter import export_pfo_archive
from pfo.portability.importer import restore_pfo_archive
from pfo.storage import migrator
from pfo.storage.db import bump_db_revision, connect, get_db_revision

_NOW = "2026-12-04T12:00:00Z"
_MIGRATION = "019_assistant_v5"
_ACCOUNT = ("legacy-account", "PF", "Synthetic checking", 12345)


def _apply_legacy(
    conn: sqlite3.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    through: int,
) -> list[str]:
    files = sorted(migrator.MIGRATIONS_DIR.glob("*.sql"))[:through]
    assert len(files) == through and int(files[-1].stem[:3]) == through
    legacy = tmp_path / "legacy-migrations"
    legacy.mkdir()
    for file in files:
        shutil.copyfile(file, legacy / file.name)
    with monkeypatch.context() as patch:
        patch.setattr(migrator, "MIGRATIONS_DIR", legacy)
        patch.setattr(migrator, "SCHEMA_VERSION", version)
        applied = migrator.apply_migrations(conn)
    assert applied == [file.stem for file in files]
    assert get_config(conn, "schema_version") == version
    assert (
        conn.execute(
            "SELECT name FROM sqlite_schema WHERE name IN ('agenda_events', 'assistant_preferences')"
        ).fetchall()
        == []
    )
    return applied


def _seed_old_account(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO contexts VALUES ('PF', 'Synthetic PF', 1, ?, ?)", (_NOW, _NOW))
    conn.execute(
        """
        INSERT INTO accounts (id, context_id, name, initial_balance_cents, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (*_ACCOUNT, _NOW, _NOW),
    )


def _assert_clean_v5(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("SELECT name FROM sqlite_schema WHERE type = 'trigger'").fetchall() == []
    assert get_config(conn, "schema_version") == "5.0"
    assert migrator.get_applied_migrations(conn)[-1] == _MIGRATION
    assert migrator.apply_migrations(conn) == []


def _assert_legacy_data(conn: sqlite3.Connection) -> None:
    assert (
        tuple(
            conn.execute(
                "SELECT id, context_id, name, initial_balance_cents FROM accounts"
            ).fetchone()
        )
        == _ACCOUNT
    )
    assert conn.execute("SELECT COUNT(*) FROM agenda_events").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM assistant_preferences").fetchone()[0] == 0


def test_new_database_has_frozen_agenda_ddl_and_enforces_constraints(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "new.db")) as conn:
        migrations = migrator.apply_migrations(conn)
        assert [int(name[:3]) for name in migrations] == list(range(1, 20))
        _assert_clean_v5(conn)
        _seed_old_account(conn)
        assert [tuple(row)[1:] for row in conn.execute("PRAGMA table_info(agenda_events)")] == [
            ("id", "TEXT", 0, None, 1),
            ("context_id", "TEXT", 1, None, 0),
            ("title", "TEXT", 1, None, 0),
            ("start_at", "TEXT", 1, None, 0),
            ("end_at", "TEXT", 1, None, 0),
            ("location_type", "TEXT", 1, None, 0),
            ("buffer_before_min", "INTEGER", 1, "0", 0),
            ("buffer_after_min", "INTEGER", 1, "0", 0),
            ("status", "TEXT", 1, None, 0),
            ("source", "TEXT", 1, None, 0),
            ("external_ref", "TEXT", 0, None, 0),
            ("created_at", "TEXT", 1, None, 0),
            ("updated_at", "TEXT", 1, None, 0),
        ]
        assert [
            tuple(row)[1:] for row in conn.execute("PRAGMA table_info(assistant_preferences)")
        ] == [
            ("context_id", "TEXT", 0, None, 1),
            ("default_duration_min", "INTEGER", 1, "60", 0),
            ("buffer_online_min", "INTEGER", 1, "15", 0),
            ("buffer_presencial_min", "INTEGER", 1, "45", 0),
            ("workday_start", "TEXT", 1, "'08:00'", 0),
            ("workday_end", "TEXT", 1, "'19:00'", 0),
            ("briefing_horizon_days", "INTEGER", 1, "1", 0),
            ("updated_at", "TEXT", 1, None, 0),
        ]
        for table in ("agenda_events", "assistant_preferences"):
            assert [
                tuple(row)[2:5] for row in conn.execute(f"PRAGMA foreign_key_list({table})")
            ] == [("contexts", "context_id", "id")]
        assert [
            row["name"] for row in conn.execute("PRAGMA index_info(idx_agenda_ctx_window)")
        ] == [
            "context_id",
            "status",
            "start_at",
            "end_at",
        ]

        conn.execute(
            """
            INSERT INTO agenda_events (
                id, context_id, title, start_at, end_at, location_type, status, source,
                created_at, updated_at
            ) VALUES ('event', 'PF', 'Synthetic event', ?, ?, 'ONLINE', 'CONFIRMED', 'LOCAL', ?, ?)
            """,
            ("2026-12-04T09:00:00-03:00", "2026-12-04T10:00:00-03:00", _NOW, _NOW),
        )
        conn.execute(
            "INSERT INTO assistant_preferences (context_id, updated_at) VALUES ('PF', ?)", (_NOW,)
        )
        for table in ("agenda_events", "assistant_preferences"):
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                conn.execute(f"UPDATE {table} SET context_id = 'MISSING'")

        for column in ("location_type", "status", "source"):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                conn.execute(f"UPDATE agenda_events SET {column} = 'OTHER'")
        for table, column, minimum in (
            ("agenda_events", "buffer_before_min", 0),
            ("agenda_events", "buffer_after_min", 0),
            ("assistant_preferences", "default_duration_min", 1),
            ("assistant_preferences", "buffer_online_min", 0),
            ("assistant_preferences", "buffer_presencial_min", 0),
            ("assistant_preferences", "briefing_horizon_days", 1),
        ):
            for invalid in (minimum - 1, "1.5", "not an integer"):
                with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                    conn.execute(f"UPDATE {table} SET {column} = ?", (invalid,))
            conn.execute(f"UPDATE {table} SET {column} = ?", (minimum,))

        plan = conn.execute(
            """
            EXPLAIN QUERY PLAN SELECT id FROM agenda_events
            WHERE context_id = ? AND status = ? AND start_at < ? AND end_at > ?
            """,
            ("PF", "CONFIRMED", "2026-12-04T11:00:00-03:00", "2026-12-04T09:00:00-03:00"),
        ).fetchall()
        assert any("idx_agenda_ctx_window" in row["detail"] for row in plan)


def test_upgrade_v4_database_is_additive_and_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(connect(tmp_path / "v4.db")) as conn:
        legacy = _apply_legacy(conn, tmp_path, monkeypatch, "4.0", 18)
        _seed_old_account(conn)
        before = bump_db_revision(conn)
        assert migrator.apply_migrations(conn) == [_MIGRATION]
        assert migrator.get_applied_migrations(conn) == [*legacy, _MIGRATION]
        assert get_db_revision(conn) == before
        _assert_legacy_data(conn)
        after_upgrade = tuple(conn.iterdump())
        _assert_clean_v5(conn)
        assert tuple(conn.iterdump()) == after_upgrade


def test_core_version_reports_v5(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["core", "version", "--db", str(tmp_path / "unused.db")]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["ok"] is True and reply["contract_version"] == "5.0"
    assert reply["data"]["contract_version"] == "5.0" and reply["data"]["version"] == "5.0.0"


@pytest.mark.parametrize(
    ("source_version", "through", "source_revision", "target_revision"),
    [("1.1", 9, None, 40), ("2.1", 12, 50, 40), ("3.0", 17, 31, 40), ("4.0", 18, 40, 40)],
)
def test_legacy_pfo_import_preserves_data_and_monotonic_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_version: str,
    through: int,
    source_revision: int | None,
    target_revision: int,
) -> None:
    source, archive, target, fresh = (
        tmp_path / name for name in ("legacy.db", "legacy.pfo", "target.db", "fresh.db")
    )
    passphrase = secrets.token_urlsafe(24)
    with closing(connect(source)) as conn:
        _apply_legacy(conn, tmp_path, monkeypatch, source_version, through)
        _seed_old_account(conn)
        if source_revision is not None:
            set_config(conn, "db_revision", str(source_revision))
        assert get_config(conn, "db_revision") == (
            None if source_revision is None else str(source_revision)
        )
        backup, _ = export_pfo_archive(conn, output_path=archive, passphrase=passphrase)
        assert backup["schema_version"] == source_version

    bootstrap, _ = restore_pfo_archive(
        target_db_path=fresh, input_path=archive, passphrase=passphrase
    )
    assert bootstrap["source_schema_version"] == source_version
    assert bootstrap["schema_version"] == "5.0"
    with closing(connect(fresh)) as conn:
        _assert_clean_v5(conn)
        _assert_legacy_data(conn)
        bootstrap_revision = get_db_revision(conn)
        assert bootstrap_revision == (source_revision if source_revision is not None else 1)

    with closing(connect(target)) as conn:
        migrator.apply_migrations(conn)
        set_config(conn, "db_revision", str(target_revision))

    def import_archive(confirm_token: str | None = None) -> dict[str, Any]:
        receipt, _ = restore_pfo_archive(
            target_db_path=target,
            input_path=archive,
            passphrase=passphrase,
            operation="portability.import",
            confirm_token=confirm_token,
        )
        return receipt

    for previous in (target_revision, max(target_revision, bootstrap_revision) + 1):
        with pytest.raises(PfoError) as challenge:
            import_archive()
        assert challenge.value.code == "CONFIRMATION_REQUIRED"
        with closing(connect(target)) as conn:
            assert get_db_revision(conn) == previous
        receipt = import_archive(challenge.value.details["confirm_token"])
        assert receipt["restored"] is True and receipt["schema_version"] == "5.0"
        assert receipt["source_schema_version"] == source_version
        with closing(connect(target)) as conn:
            _assert_clean_v5(conn)
            _assert_legacy_data(conn)
            assert get_db_revision(conn) == max(previous, bootstrap_revision) + 1
