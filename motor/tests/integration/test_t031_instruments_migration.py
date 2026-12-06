"""T-031: Stable instrument identity and transactional legacy portability."""

from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from pfo.core.confirmation import issue_confirmation_token
from pfo.core.contexts import get_config, init_system
from pfo.core.errors import PfoError
from pfo.finance.staging import approve_staging_draft
from pfo.portability.crypto import pack_container
from pfo.portability.importer import restore_pfo_archive, verify_pfo_archive
from pfo.portability.manifest import PfoManifest, sha256_bytes
from pfo.storage import migrator
from pfo.storage.db import connect, get_db_revision
from pfo.storage.staging_store import create_staging_draft
from pfo.wealth import instruments

STAMP = "2025-01-01T00:00:00Z"
LEGACY_DRAFT = (
    "draft-old",
    "PF",
    "OFX",
    "FINANCE",
    "source",
    "MEDIO",
    "{}",
    None,
    "APROVADO",
    STAMP,
    STAMP,
)
LEGACY_DEDUP = (
    "dedup-old",
    "PF",
    None,
    "OFX",
    "batch",
    "old",
    "prior",
    "REPLACE",
    2,
    "fingerprint",
    None,
    "draft-old",
    "REPLACED",
    STAMP,
)


def _prepare_legacy(
    conn: sqlite3.Connection, directory: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> list[str]:
    legacy = directory / "legacy-migrations"
    legacy.mkdir()
    for path in sorted(migrator.MIGRATIONS_DIR.glob("*.sql")):
        if int(path.stem[:3]) <= 12:
            (legacy / path.name).write_bytes(path.read_bytes())
    with monkeypatch.context() as patch:
        patch.setattr(migrator, "MIGRATIONS_DIR", legacy)
        patch.setattr(migrator, "SCHEMA_VERSION", version)
        applied = migrator.apply_migrations(conn)

    conn.executemany(
        "INSERT INTO contexts VALUES (?, ?, 1, ?, ?)",
        [(context, context, STAMP, STAMP) for context in ("PF", "PJ")],
    )
    conn.executemany(
        """
        INSERT INTO investments
            (id, context_id, asset_class, tax_regime, ticker_or_name, issuer, liquidity,
             applied_on, currency, deleted_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 'D+1', '2025-01-02', ?, ?, ?, ?)
        """,
        [
            (
                "known",
                "PF",
                "ACOES",
                "RENDA_VARIAVEL",
                "OLD3",
                "Broker 1",
                "BRL",
                None,
                STAMP,
                STAMP,
            ),
            ("unknown", "PJ", "CRIPTO", "CRIPTO", "XYZ", "Broker 1", "USD", None, STAMP, STAMP),
            (
                "retired",
                "PF",
                "ACOES",
                "RENDA_VARIAVEL",
                "RET3",
                "Broker 1",
                "BRL",
                STAMP,
                STAMP,
                STAMP,
            ),
        ],
    )
    conn.executemany(
        """
        INSERT INTO investment_movements
            (id, investment_id, movement_type, amount_cents, quantity_decimal, occurred_on, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ("ap", "known", "APORTE", 125_043, "10.12500001", "2025-01-02", STAMP),
            ("res", "known", "RESGATE", 21_400, "1.00000001", "2025-01-03", STAMP),
            ("prov", "known", "PROVENTO", 1_400, "1", "2025-01-04", STAMP),
            ("p2", "unknown", "PROVENTO", 125, "1", "2025-01-04", STAMP),
            ("removed", "retired", "APORTE", 1_000, "1", "2025-01-02", STAMP),
        ],
    )
    conn.execute(
        "INSERT INTO staging_drafts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", LEGACY_DRAFT
    )
    conn.execute(
        "INSERT INTO import_dedup_ledger VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        LEGACY_DEDUP,
    )
    return applied


def _assert_migrated_records(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert (
        conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type = 'trigger'").fetchone()[0] == 0
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sqlite_schema WHERE name IN ('staging_drafts_v3', 'import_dedup_ledger_v3')"
        ).fetchone()[0]
        == 0
    )
    assert tuple(conn.execute("SELECT * FROM staging_drafts").fetchone()) == LEGACY_DRAFT
    assert tuple(conn.execute("SELECT * FROM import_dedup_ledger").fetchone()) == LEGACY_DEDUP
    assert "idx_staging_status" in {
        row[1] for row in conn.execute("PRAGMA index_list(staging_drafts)")
    }
    assert conn.execute("SELECT COUNT(*) FROM investments").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM investment_movements").fetchone()[0] == 5
    assert [
        tuple(row)
        for row in conn.execute("SELECT id, currency, fgc_eligible FROM instruments ORDER BY id")
    ] == [("known", "BRL", 0), ("unknown", "USD", 0)]
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT context_id, broker_name FROM custody_accounts ORDER BY context_id"
        )
    ] == [("PF", "Broker 1"), ("PJ", "Broker 1")]
    assert [
        tuple(row)
        for row in conn.execute("SELECT ticker, valid_from FROM instrument_aliases ORDER BY ticker")
    ] == [("OLD3", "2025-01-02"), ("XYZ", "2025-01-02")]
    assert [
        tuple(row)
        for row in conn.execute(
            """
        SELECT event_type, qty_decimal, gross_cents, cost_status, evidence_ref
        FROM investment_events WHERE instrument_id = 'known' ORDER BY trade_date, id
        """
        )
    ] == [
        ("TRANSFER_IN", "10.12500001", 125_043, "KNOWN", "investment_movements:ap"),
        ("REDEMPTION", "1.00000001", 21_400, "KNOWN", "investment_movements:res"),
        ("DIVIDEND", "1", 1_400, "KNOWN", "investment_movements:prov"),
    ]
    unknown = conn.execute(
        """
        SELECT cost_status, gross_cents, unit_price_decimal, payload_json
        FROM investment_events WHERE instrument_id = 'unknown' AND event_type = 'TRANSFER_IN'
        """
    ).fetchone()
    assert tuple(unknown)[:3] == ("COST_UNKNOWN", 0, None)
    assert json.loads(unknown[3])["quantity_unknown"] is True
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM investment_events WHERE instrument_id = 'unknown'"
        ).fetchone()[0]
        == 2
    )


def test_atomic_migration_preserves_staging_fks_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        prior = _prepare_legacy(conn, tmp_path, monkeypatch, "2.1")
        assert len(prior) == 12
        expected = [path.stem for path in sorted(migrator.MIGRATIONS_DIR.glob("*.sql"))]
        wave = migrator.apply_migrations(conn)
        assert wave == expected[len(prior) :]
        assert wave[0] == "013_v3_instruments_ledger"
        assert migrator.get_applied_migrations(conn) == expected
        _assert_migrated_records(conn)
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute("UPDATE import_dedup_ledger SET staging_draft_id = 'missing'")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute(
                "UPDATE investment_events SET custody_id = 'cust_legacy:unknown' "
                "WHERE instrument_id = 'known'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute("UPDATE investment_events SET fees_cents = '0.25'")
        before = list(conn.iterdump())
        assert migrator.apply_migrations(conn) == []
        assert list(conn.iterdump()) == before


def test_malformed_legacy_amount_rolls_back_the_whole_013(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        prior = _prepare_legacy(conn, tmp_path, monkeypatch, "2.1")
        conn.execute("UPDATE investment_movements SET amount_cents = '1.25' WHERE id = 'ap'")
        before = list(conn.iterdump())
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            migrator.apply_migrations(conn)
        assert migrator.get_applied_migrations(conn) == prior
        assert list(conn.iterdump()) == before
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


@pytest.mark.parametrize("source_version", ["2.0", "2.1"])
def test_restore_legacy_pfo_preserves_proven_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_version: str
) -> None:
    source = tmp_path / "synthetic-source.db"
    with closing(sqlite3.connect(source, isolation_level=None)) as conn:
        _prepare_legacy(conn, tmp_path, monkeypatch, source_version)
    data = source.read_bytes()
    manifest = PfoManifest(
        schema_version=source_version,
        app_version=f"{source_version}.0",
        created_at=STAMP,
        db_sha256=sha256_bytes(data),
        db_size_bytes=len(data),
        encrypted=False,
        unencrypted_consent=True,
    )
    archive = tmp_path / "synthetic.pfo"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("manifest.json", manifest.model_dump_json())
        zf.writestr("pfo.db", data)
    archive.write_bytes(pack_container(buffer.getvalue(), encrypt=False, passphrase=None))
    assert verify_pfo_archive(archive)["schema_version"] == source_version
    target = tmp_path / "restored.db"
    result, warnings = restore_pfo_archive(target_db_path=target, input_path=archive)
    assert not warnings
    assert result["source_schema_version"] == source_version
    assert result["schema_version"] == "5.0"
    assert source.read_bytes() == data
    with closing(connect(target)) as conn:
        assert get_config(conn, "schema_version") == "5.0"
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        _assert_migrated_records(conn)


def test_alias_reuses_identity_on_inclusive_dates_and_rejects_overlap(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "catalog.db")) as conn:
        migrator.apply_migrations(conn)
        revision = get_db_revision(conn)
        equity = instruments.create_instrument(
            conn,
            asset_class="ACOES",
            name="Equity Example",
            issuer="Issuer",
            tax_regime="RENDA_VARIAVEL",
        )
        iid = equity["id"]
        instruments.add_instrument_alias(
            conn, instrument_id=iid, ticker=" old3 ", valid_from="2025-01-01", valid_to="2025-05-31"
        )
        instruments.add_instrument_alias(
            conn, instrument_id=iid, ticker="NEW3", valid_from="2025-06-01"
        )
        assert instruments.get_instrument(conn, instrument_id=iid) == equity
        assert instruments.list_instruments(conn) == [equity]
        assert (
            instruments.resolve_instrument_by_ticker(conn, "old3", on_date="2025-05-31") == equity
        )
        assert (
            instruments.resolve_instrument_by_ticker(conn, "new3", on_date="2025-06-01") == equity
        )
        assert instruments.resolve_instrument_by_ticker(conn, "OLD3", on_date="2025-06-01") is None
        assert instruments.resolve_instrument_by_ticker(conn, "NEW3", on_date="2025-05-31") is None
        with pytest.raises(PfoError) as overlap:
            instruments.add_instrument_alias(
                conn, instrument_id=iid, ticker="OLD3", valid_from="2025-05-31"
            )
        assert overlap.value.code == "AMBIGUOUS_TARGET"
        assert get_db_revision(conn) == revision + 3
        assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 3


def test_custody_isolates_context_and_soft_delete(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "custody.db")) as conn:
        migrator.apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        revision = get_db_revision(conn)
        pf = instruments.create_custody_account(conn, context_id="PF", broker_name="Broker 1")
        pj = instruments.create_custody_account(conn, context_id="PJ", broker_name="Broker 1")
        with pytest.raises(PfoError) as wrong_context:
            instruments.delete_custody_account(conn, context_id="PJ", custody_id=pf["id"])
        assert wrong_context.value.code == "NOT_FOUND"
        assert instruments.list_custody_accounts(conn, context_id="PF") == [pf]
        assert instruments.list_custody_accounts(conn, context_id="PJ") == [pj]
        assert instruments.delete_custody_account(conn, context_id="PF", custody_id=pf["id"])[
            "deleted_at"
        ]
        assert instruments.list_custody_accounts(conn, context_id="PF") == []
        assert instruments.list_custody_accounts(conn, context_id="PJ") == [pj]
        assert conn.execute("SELECT COUNT(*) FROM custody_accounts").fetchone()[0] == 2
        assert get_db_revision(conn) == revision + 3


@pytest.mark.parametrize("origin", ["B3_XLSX", "B3_CSV", "SINACOR_PDF", "COTAHIST"])
def test_v3_origin_stays_in_wealth_quarantine(tmp_path: Path, origin: str) -> None:
    with closing(connect(tmp_path / "staging.db")) as conn:
        migrator.apply_migrations(conn)
        init_system(conn, contexts=["PF"])
        draft = create_staging_draft(
            conn, context_id="PF", origin=origin, target_domain="WEALTH", payload={}
        )
        assert draft["status"] == "PENDENTE_CONFIRMACAO"
        row = conn.execute("SELECT origin, target_domain FROM staging_drafts").fetchone()
        assert tuple(row) == (origin, "WEALTH")
        assert conn.execute("SELECT COUNT(*) FROM investment_events").fetchone()[0] == 0
        with pytest.raises(PfoError) as blocked:
            create_staging_draft(
                conn, context_id="PF", origin="MCP", target_domain="WEALTH", payload={}
            )
        assert blocked.value.code == "VALIDATION_ERROR"


def test_wealth_draft_cannot_use_generic_approval(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "quarantine.db")) as conn:
        migrator.apply_migrations(conn)
        init_system(conn, contexts=["PF"])
        draft = create_staging_draft(
            conn,
            context_id="PF",
            origin="B3_CSV",
            target_domain="WEALTH",
            payload={"title": "Fixture", "start_at": STAMP, "end_at": "2025-01-01T01:00:00Z"},
        )
        draft_id = draft["id"]
        with pytest.raises(PfoError, match="permanece em quarentena"):
            approve_staging_draft(conn, draft_id=draft_id, idempotency_key="fixture")
        assert conn.execute("SELECT COUNT(*) FROM confirmation_tokens").fetchone()[0] == 0

        token = issue_confirmation_token(
            conn,
            operation="staging.approve",
            target_id=draft_id,
            params={"draft_id": draft_id, "overrides": {}},
        )["token"]
        revision = get_db_revision(conn)
        with pytest.raises(PfoError, match="permanece em quarentena"):
            approve_staging_draft(
                conn, draft_id=draft_id, confirm_token=token, idempotency_key="fixture"
            )
        assert conn.execute("SELECT used_at FROM confirmation_tokens").fetchone()[0] is None
        assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM investment_events").fetchone()[0] == 0
        assert (
            conn.execute("SELECT status FROM staging_drafts").fetchone()[0]
            == "PENDENTE_CONFIRMACAO"
        )
        assert get_db_revision(conn) == revision
