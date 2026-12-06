"""SQLite migration/restore regressions for the v2.1 foundation (FR-043C, NFR-017)."""

from __future__ import annotations

import io
import shutil
import sqlite3
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from pfo.core.confirmation import issue_confirmation_token, require_confirmation
from pfo.core.errors import PfoError
from pfo.portability.crypto import pack_container
from pfo.portability.importer import restore_pfo_archive, verify_pfo_archive
from pfo.portability.manifest import PfoManifest, sha256_bytes
from pfo.storage import migrator
from pfo.storage.db import bump_db_revision, connect, get_db_revision, transaction
from pfo.storage.migrator import apply_migrations, get_applied_migrations

NOW = "2026-01-01T00:00:00Z"
OLD_DRAFT = ("draft", "PF", "OFX", "FINANCE", "source-1", "MEDIO", "{}", None, "APROVADO", NOW, NOW)


def _apply_legacy(
    conn: sqlite3.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    *,
    through: int = 9,
) -> list[str]:
    legacy_dir = tmp_path / "legacy-migrations"
    legacy_dir.mkdir()
    for path in sorted(migrator.MIGRATIONS_DIR.glob("*.sql"))[:through]:
        shutil.copyfile(path, legacy_dir / path.name)
    with monkeypatch.context() as patch:
        patch.setattr(migrator, "MIGRATIONS_DIR", legacy_dir)
        patch.setattr(migrator, "SCHEMA_VERSION", version)
        return apply_migrations(conn)


def _seed_legacy_schema(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO contexts VALUES ('PF', 'Synthetic PF', 1, ?, ?)", (NOW, NOW))
    conn.execute(
        """
        INSERT INTO accounts (id, context_id, name, initial_balance_cents, created_at, updated_at)
        VALUES ('account', 'PF', 'Synthetic account', 13500, ?, ?)
        """,
        (NOW, NOW),
    )
    conn.executemany(
        """
        INSERT INTO transactions (id, context_id, account_id, amount_cents, occurred_on, created_at)
        VALUES (?, 'PF', 'account', ?, '2026-01-01', ?)
        """,
        [("debit", -250, NOW), ("credit", 1200, NOW), ("zero", 0, NOW)],
    )
    conn.execute(
        """
        INSERT INTO credit_cards
            (id, context_id, name, limit_total_cents, closing_day, due_day, created_at, updated_at)
        VALUES ('card', 'PF', 'Synthetic card', 42000, 5, 12, ?, ?)
        """,
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO audit_logs (id, entity_type, entity_id, action, created_at) "
        "VALUES ('audit', 'accounts', 'account', 'CREATE', ?)",
        (NOW,),
    )
    conn.execute(
        """
        INSERT INTO staging_drafts (
            id, context_id, origin, target_domain, source_ref, risk_level,
            payload_json, duplicate_warning_id, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        OLD_DRAFT,
    )


def test_upgrade_001_to_head_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        legacy = _apply_legacy(conn, tmp_path, monkeypatch, "1.0")
        assert len(legacy) == 9
        _seed_legacy_schema(conn)

        wave = apply_migrations(conn)
        expected = [path.stem for path in sorted(migrator.MIGRATIONS_DIR.glob("*.sql"))]
        assert wave == expected[len(legacy) :]
        assert [int(name[:3]) for name in wave[:4]] == [10, 11, 12, 13]
        assert get_applied_migrations(conn) == legacy + wave
        assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("SELECT * FROM staging_drafts").fetchone() == OLD_DRAFT
        indexes = conn.execute("PRAGMA index_list(staging_drafts)").fetchall()
        assert {row[1] for row in indexes} == {
            "idx_staging_status",
            "sqlite_autoindex_staging_drafts_1",
        }
        assert conn.execute(
            "SELECT currency, base_amount_cents FROM transactions ORDER BY id"
        ).fetchall() == [("BRL", 1200), ("BRL", -250), ("BRL", 0)]

        conn.execute(
            """
            INSERT INTO staging_drafts
                (id, context_id, origin, target_domain, payload_json, created_at, updated_at)
            VALUES ('mcp-draft', 'PF', 'MCP', 'FINANCE', '{}', ?, ?)
            """,
            (NOW, NOW),
        )
        conn.execute(
            """
            INSERT INTO import_dedup_ledger
                (id, context_id, source_type, batch_id, fingerprint, staging_draft_id, created_at)
            VALUES ('ledger', 'PF', 'MANUAL', 'batch', 'fingerprint', 'mcp-draft', ?)
            """,
            (NOW,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute("UPDATE import_dedup_ledger SET staging_draft_id = 'missing'")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE transactions SET fee_cents = '1.5'")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE transactions SET currency = 'JPY'")

        conn.execute("UPDATE transactions SET base_amount_cents = 1100 WHERE id = 'credit'")
        assert get_db_revision(conn) == 1
        assert bump_db_revision(conn) == 2
        before = tuple(conn.iterdump())
        assert apply_migrations(conn) == []
        assert tuple(conn.iterdump()) == before
        assert get_db_revision(conn) == 2


def test_late_failure_rolls_back_entire_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        _apply_legacy(conn, tmp_path, monkeypatch, "1.1")
        _seed_legacy_schema(conn)
        # Conflict late in 012, after 011's backfill and the staging table swap.
        conn.execute("CREATE TABLE accounting_category_map (id TEXT PRIMARY KEY)")
        before = tuple(conn.iterdump())
        with pytest.raises(sqlite3.OperationalError, match="already exists"):
            apply_migrations(conn)
        assert tuple(conn.iterdump()) == before
        assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)


@pytest.mark.parametrize("source_version", ["1.0", "1.1", "2.1"])
def test_restore_migrates_legacy_and_invalidates_pending_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_version: str
) -> None:
    source = tmp_path / "source.db"
    params = {"operation_value": "synthetic"}
    used_token = "used-synthetic-fixture"
    with closing(sqlite3.connect(source, isolation_level=None)) as conn:
        through = 12 if source_version == "2.1" else 9
        _apply_legacy(conn, tmp_path, monkeypatch, source_version, through=through)
        _seed_legacy_schema(conn)
        if source_version == "2.1":
            # v2.1 writers provide the base amount. Restore must not rerun the old backfill.
            conn.execute("UPDATE transactions SET base_amount_cents = amount_cents + 1")
        token = issue_confirmation_token(
            conn, operation="test.restore", target_id="fixture", params=params
        )["token"]
        conn.execute(
            "INSERT INTO confirmation_tokens "
            "(token, operation, target_id, params_hash, expires_at, used_at, created_at) "
            "VALUES (?, 'test.restore', 'fixture', 'hash', ?, ?, ?)",
            (used_token, NOW, NOW, NOW),
        )
    db_bytes = source.read_bytes()
    archive = tmp_path / "synthetic.pfo"
    manifest = PfoManifest(
        schema_version=source_version,
        app_version=f"{source_version}.0",
        created_at=NOW,
        db_sha256=sha256_bytes(db_bytes),
        db_size_bytes=len(db_bytes),
        encrypted=False,
        unencrypted_consent=True,
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("manifest.json", manifest.model_dump_json())
        zf.writestr("pfo.db", db_bytes)
    archive.write_bytes(pack_container(buffer.getvalue(), encrypt=False, passphrase=None))
    assert verify_pfo_archive(archive)["schema_version"] == source_version
    target = tmp_path / "restored.db"

    confirm_token = None
    if source_version == "1.1":
        target.write_bytes(db_bytes)
        with pytest.raises(PfoError) as exc:
            restore_pfo_archive(target_db_path=target, input_path=archive)
        assert exc.value.code == "CONFIRMATION_REQUIRED"
        confirm_token = exc.value.details["confirm_token"]
        with closing(sqlite3.connect(target)) as conn:
            assert len(get_applied_migrations(conn)) == 9

    report, warnings = restore_pfo_archive(
        target_db_path=target, input_path=archive, confirm_token=confirm_token
    )

    assert warnings == []
    assert report["schema_version"] == "5.0"
    assert report["source_schema_version"] == source_version
    assert source.read_bytes() == db_bytes
    with closing(connect(target)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert get_applied_migrations(conn) == [
            path.stem for path in sorted(migrator.MIGRATIONS_DIR.glob("*.sql"))
        ]
        assert (
            conn.execute("SELECT value FROM system_config WHERE key = 'schema_version'").fetchone()[
                0
            ]
            == "5.0"
        )
        expected_total = 953 if source_version == "2.1" else 950
        assert (
            conn.execute("SELECT SUM(base_amount_cents) FROM transactions").fetchone()[0]
            == expected_total
        )
        assert conn.execute("SELECT initial_balance_cents FROM accounts").fetchone()[0] == 13500
        assert conn.execute("SELECT limit_total_cents FROM credit_cards").fetchone()[0] == 42000
        assert conn.execute("SELECT action FROM audit_logs").fetchone()[0] == "CREATE"
        assert tuple(conn.execute("SELECT * FROM staging_drafts").fetchone()) == OLD_DRAFT
        assert conn.execute("SELECT COUNT(*) FROM confirmation_tokens").fetchone()[0] == 0
        for legacy_token in (token, used_token):
            with pytest.raises(PfoError) as rejected:
                require_confirmation(
                    conn,
                    token=legacy_token,
                    operation="test.restore",
                    target_id="fixture",
                    params=params,
                )
            assert rejected.value.code == "CONFIRMATION_REQUIRED"
    assert token.encode() not in target.read_bytes()
    assert used_token.encode() not in target.read_bytes()


def test_confirmation_metadata_rejects_context_channel_and_stale_revision(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "pfo.db")) as conn:
        apply_migrations(conn)
        _seed_legacy_schema(conn)
        operation = {"operation": "test.update", "target_id": "account", "params": {"a": 1}}
        token = issue_confirmation_token(conn, **operation, context_id="PF")["token"]
        row = conn.execute(
            "SELECT context_id, db_revision, channel FROM confirmation_tokens WHERE token = ?",
            (token,),
        ).fetchone()
        assert tuple(row) == ("PF", 1, "CLI")
        with pytest.raises(PfoError, match="contexto, canal ou revisão"):
            require_confirmation(conn, token=token, **operation, context_id="PJ")
        with pytest.raises(PfoError, match="contexto, canal ou revisão"):
            require_confirmation(conn, token=token, **operation, context_id="PF", channel="OTHER")
        with pytest.raises(PfoError, match="canal MCP"):
            require_confirmation(conn, token=token, **operation, context_id="PF", channel="MCP")
        with pytest.raises(PfoError, match="canal MCP"):
            issue_confirmation_token(conn, **operation, context_id="PF", channel="MCP")
        assert conn.execute("SELECT COUNT(*) FROM confirmation_tokens").fetchone()[0] == 1
        assert bump_db_revision(conn) == 2
        with pytest.raises(PfoError, match="contexto, canal ou revisão"):
            require_confirmation(conn, token=token, **operation, context_id="PF")
        with pytest.raises(PfoError, match="não é mais atual"):
            issue_confirmation_token(conn, **operation, context_id="PF", db_revision=1)
        fresh = issue_confirmation_token(conn, **operation, context_id="PF", db_revision=2)["token"]
        require_confirmation(conn, token=fresh, **operation, context_id="PF", db_revision=2)
        assert (
            conn.execute(
                "SELECT used_at FROM confirmation_tokens WHERE token = ?", (fresh,)
            ).fetchone()[0]
            is not None
        )


def test_db_revision_is_atomic_on_rollback_and_concurrent_bumps(tmp_path: Path) -> None:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        with pytest.raises(RuntimeError, match="abort"), transaction(conn, immediate=True):
            assert bump_db_revision(conn) == 2
            raise RuntimeError("abort")
        assert get_db_revision(conn) == 1

    def bump(_: int) -> int:
        with closing(connect(path)) as worker:
            return bump_db_revision(worker)

    with ThreadPoolExecutor(max_workers=4) as executor:
        assert sorted(executor.map(bump, range(8))) == list(range(2, 10))
    with closing(connect(path)) as conn:
        assert get_db_revision(conn) == 9
