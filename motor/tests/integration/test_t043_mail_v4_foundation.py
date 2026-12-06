"""T-043 / TC-048: mail schema, isolated blob I/O and sanitized portable snapshots."""

from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import shutil
import sqlite3
import stat
import subprocess
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from pfo import CONTRACT_VERSION, __version__
from pfo.cli import dispatch
from pfo.core.contexts import get_config, init_system, set_config
from pfo.core.errors import PfoError
from pfo.mail_guard.blob_store import (
    CHUNK_BYTES,
    BlobRecord,
    open_blob_stream,
    read_blob_path,
    read_blob_store_owners,
    record_mail_audit,
    write_blob_bytes,
    write_blob_stream,
)
from pfo.portability.crypto import unpack_container
from pfo.portability.exporter import export_pfo_archive
from pfo.portability.importer import restore_pfo_archive
from pfo.storage import migrator
from pfo.storage.db import connect, transaction

_TIME = "2026-12-04T09:00:00Z"
_V4_TABLES = {
    "mail_accounts",
    "mail_messages",
    "mail_attachments",
    "mail_trust_assessments",
    "mail_extracted_docs",
    "mail_doc_conflicts",
    "mail_suppression_rules",
    "mail_outbox",
    "mail_audit_events",
    "mail_beneficiaries",
    "mail_external_bank_refs",
}


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        applied = migrator.apply_migrations(conn)
        assert [int(version.split("_", 1)[0]) for version in applied] == list(range(1, 20))
        assert applied[-2:] == ["018_mail_guard_v4", "019_assistant_v5"]
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, path


def _account(conn: sqlite3.Connection, profile: str, cursor: str | None = None) -> None:
    conn.execute(
        "INSERT INTO mail_accounts(account_id,profile_id,provider,email_address,sync_cursor,created_at) VALUES(?,?,'offline_eml',?,?,?)",
        (f"account_{profile}", profile, f"{profile.lower()}@fixture.invalid", cursor, _TIME),
    )


def _message(
    conn: sqlite3.Connection,
    profile: str,
    blob: BlobRecord,
    *,
    account: str | None = None,
    suffix: str = "",
) -> str:
    message_pk = f"message_{profile}{suffix}"
    conn.execute(
        """
        INSERT INTO mail_messages(message_pk,account_id,profile_id,provider_msg_id,raw_sha256,
            sender_address,received_at,subject_sanitized,blob_rel_path,ingested_at)
        VALUES (?,?,?,?,?,'no-reply@fixture.invalid',?,'Fixture sintético',?,?)
        """,
        (
            message_pk,
            account or f"account_{profile}",
            profile,
            "fixture-msg",
            blob["sha256"],
            _TIME,
            blob["blob_rel_path"],
            _TIME,
        ),
    )
    return message_pk


def _attachment(
    conn: sqlite3.Connection, profile: str, message_pk: str, blob: BlobRecord, size: str | int
) -> None:
    conn.execute(
        """
        INSERT INTO mail_attachments(attachment_pk,message_pk,profile_id,filename_sanitized,
            mime_type_detected,size_bytes,sha256,blob_rel_path,parse_status,created_at)
        VALUES (?,?,?,'fixture.txt','text/plain',?,?,?,'PENDING',?)
        """,
        (
            f"attachment_{profile}",
            message_pk,
            profile,
            size,
            blob["sha256"],
            blob["blob_rel_path"],
            _TIME,
        ),
    )


def _document(
    conn: sqlite3.Connection, profile: str, message: str, amount: str | int | None
) -> None:
    conn.execute(
        """
        INSERT INTO mail_extracted_docs(doc_id,profile_id,message_pk,attachment_pk,doc_type,
            issuer_cnpj,beneficiary_cnpj,amount_cents,recommended_action,payload_json,created_at)
        VALUES (?,?,?,?,'NFE_XML','AB12CD34000109','EF56GH78000210',?,'review','{}',?)
        """,
        (f"document_{profile}", profile, message, f"attachment_{profile}", amount, _TIME),
    )


def test_schema_v4_exact_storage_and_cross_profile_foreign_keys(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, path = bank
    ddl = {
        row["name"]: row["sql"]
        for row in conn.execute(
            "SELECT name, sql FROM sqlite_schema WHERE name LIKE 'mail_%' AND type='table'"
        )
    }
    assert set(ddl) == _V4_TABLES
    assert not any("VIRTUAL TABLE" in sql.upper() or "FTS5" in sql.upper() for sql in ddl.values())
    assert (
        conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type = 'trigger'").fetchone()[0] == 0
    )
    assert {
        row["type"] for table in _V4_TABLES for row in conn.execute(f"PRAGMA table_info({table})")
    } <= {"TEXT", "INTEGER"}
    assert migrator.apply_migrations(conn) == [] and get_config(conn, "schema_version") == "5.0"
    for profile in ("PF", "PJ"):
        _account(conn, profile)
    for bad in (-1, 0, "1.25"):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE mail_accounts SET retention_days = ? WHERE profile_id = 'PJ'", (bad,)
            )
    conn.execute("UPDATE mail_accounts SET retention_days = 180 WHERE profile_id = 'PJ'")
    assert {
        tuple(row) for row in conn.execute("SELECT profile_id, retention_days FROM mail_accounts")
    } == {("PF", 365), ("PJ", 180)}
    pf = write_blob_bytes(path.parent, profile_id="PF", data=b"public test bytes, same digest")
    pj = write_blob_bytes(path.parent, profile_id="PJ", data=b"public test bytes, same digest")
    pf_message = _message(conn, "PF", pf)
    with pytest.raises(sqlite3.IntegrityError):
        _message(conn, "PJ", pj, account="account_PF")
    pj_message = _message(conn, "PJ", pj)
    with pytest.raises(sqlite3.IntegrityError):
        _message(conn, "PF", pf, suffix="_same_bytes")
    for invalid_size in (-1, "1.25"):
        with pytest.raises(sqlite3.IntegrityError):
            _attachment(conn, "PF", pf_message, pf, invalid_size)
    with pytest.raises(sqlite3.IntegrityError):
        _attachment(conn, "PJ", pf_message, pj, 1)
    _attachment(conn, "PF", pf_message, pf, 1024)
    _attachment(conn, "PJ", pj_message, pj, 1024)
    with pytest.raises(sqlite3.IntegrityError):
        _document(conn, "PF", pf_message, "100.5")
    _document(conn, "PF", pf_message, 12345)
    _document(conn, "PJ", pj_message, None)
    values = conn.execute(
        "SELECT issuer_cnpj, beneficiary_cnpj, amount_cents, typeof(amount_cents) FROM mail_extracted_docs WHERE profile_id='PF'"
    ).fetchone()
    assert tuple(values) == ("AB12CD34000109", "EF56GH78000210", 12345, "integer")
    reference = "INSERT INTO mail_external_bank_refs(bank_ref_id,profile_id,doc_id,bank_ref,bank_amount_cents,verified_at) VALUES('fixture',?,?,'bank-evidence',?,?)"
    for profile, amount in (("PJ", 1), ("PF", "1.25")):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(reference, (profile, "document_PF", amount, _TIME))
    conn.execute(reference, ("PF", "document_PF", 12345, _TIME))
    assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
    version, status = dispatch(["core", "version", "--db", str(path)])
    assert status == 0 and version.contract_version == CONTRACT_VERSION == "5.0"
    assert version.data["version"] == __version__ == "5.0.0"


class _BoundedInput(io.BytesIO):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.requests: list[int] = []

    def read(self, size: int = -1, /) -> bytes:
        assert 0 < size <= CHUNK_BYTES
        self.requests.append(size)
        return super().read(size)


def test_streaming_digest_duplicate_atomicity_and_profile_isolation(tmp_path: Path) -> None:
    content = b"stream fixture, not a document" * 8_000
    source = _BoundedInput(content)
    pf = write_blob_stream(tmp_path, profile_id="PF", stream=source, max_bytes=len(content))
    digest = hashlib.sha256(content).hexdigest()
    rel = f"blobs/PF/{digest[:2]}/{digest[2:4]}/{digest}"
    assert pf == {
        "sha256": digest,
        "size_bytes": len(content),
        "blob_rel_path": rel,
        "deduplicated": False,
    }
    assert len(source.requests) > 2 and source.requests[-1] == 1
    original = read_blob_path(tmp_path, profile_id="PF", blob_rel_path=rel)
    identity = original.stat()
    again = write_blob_bytes(tmp_path, profile_id="PF", data=content)
    assert again["deduplicated"] and os.path.samestat(identity, original.stat())
    assert original.stat().st_mtime_ns == identity.st_mtime_ns
    pj = write_blob_bytes(tmp_path, profile_id="PJ", data=content)
    assert (
        pj["sha256"] == digest
        and pj["blob_rel_path"].startswith("blobs/PJ/")
        and not pj["deduplicated"]
    )
    assert not os.path.samestat(identity, (tmp_path / pj["blob_rel_path"]).stat())
    with open_blob_stream(tmp_path, profile_id="PF", blob_rel_path=rel) as saved:
        assert hashlib.file_digest(saved, "sha256").hexdigest() == digest
    for owner, other in (("PF", pj), ("PJ", pf)):
        with pytest.raises(PfoError) as error:
            read_blob_path(tmp_path, profile_id=owner, blob_rel_path=other["blob_rel_path"])
        assert (
            error.value.code == "SECURITY_ERROR"
            and error.value.details["code"] == "DLP_PROFILE_BOUNDARY"
        )
    assert not list(tmp_path.glob("blobs/*/.incoming-*"))
    if os.name == "posix":
        assert stat.S_IMODE(original.stat().st_mode) == 0o600
        assert all(
            stat.S_IMODE(folder.stat().st_mode) == 0o700
            for folder in original.parents
            if folder != tmp_path and folder.is_relative_to(tmp_path)
        )


def test_blob_concurrent_writers_limits_and_corrupt_existing_bytes(tmp_path: Path) -> None:
    content = b"atomic synthetic test content"
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: write_blob_bytes(tmp_path, profile_id="PF", data=content), range(8))
        )
    assert sum(not item["deduplicated"] for item in results) == 1
    rel = results[0]["blob_rel_path"]
    saved = read_blob_path(tmp_path, profile_id="PF", blob_rel_path=rel)
    for limit in (0, len(content) - 1, True, -1):
        with pytest.raises(PfoError) as error:
            write_blob_bytes(tmp_path, profile_id="PF", data=content, max_bytes=limit)
        assert error.value.code == "VALIDATION_ERROR"
    assert [item for item in (tmp_path / "blobs" / "PF").rglob("*") if item.is_file()] == [saved]
    saved.write_bytes(b"x" * len(content))
    with pytest.raises(PfoError) as invalid:
        write_blob_bytes(tmp_path, profile_id="PF", data=content)
    assert invalid.value.code == "INTEGRITY_ERROR"
    assert saved.read_bytes() == b"x" * len(content)
    assert not list(tmp_path.glob("blobs/*/.incoming-*"))


def _dir_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        # Junction is a real reparse point and needs no Windows symlink privileges.
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True
        )


def test_malformed_store_paths_and_links_are_denied(tmp_path: Path) -> None:
    for profile in ("../PJ", "pf", "C:", "PF/PJ", "ALL"):
        with pytest.raises(PfoError) as error:
            write_blob_bytes(tmp_path, profile_id=profile, data=b"local bytes")
        assert error.value.code == "VALIDATION_ERROR"
    external = tmp_path / "outside"
    external.mkdir()
    clean_location = tmp_path / "clean"
    clean_location.mkdir()
    blob = write_blob_bytes(clean_location, profile_id="PF", data=b"proof of confinement")
    for relative in (
        f"../{blob['blob_rel_path']}",
        f"/{blob['blob_rel_path']}",
        blob["blob_rel_path"].replace("/", "\\"),
        blob["blob_rel_path"].replace(blob["sha256"][:2], "XX", 1),
    ):
        with pytest.raises(PfoError) as error:
            read_blob_path(clean_location, profile_id="PF", blob_rel_path=relative)
        assert error.value.code == "SECURITY_ERROR"

    managed = tmp_path / "blobs"
    managed.mkdir(mode=0o700)
    _dir_link(managed / "PF", external)
    for operation in (
        lambda: write_blob_bytes(tmp_path, profile_id="PF", data=b"must stay local"),
        lambda: read_blob_path(tmp_path, profile_id="PF", blob_rel_path=blob["blob_rel_path"]),
    ):
        with pytest.raises(PfoError) as denied:
            operation()
        assert denied.value.code == "SECURITY_ERROR"
    assert list(external.iterdir()) == []

    # Check the final entry as well as its parent chain. The doc and target are fixtures.
    stored = clean_location / blob["blob_rel_path"]
    target = external / "ordinary.txt"
    target.write_bytes(b"proof of confinement")
    stored.unlink()
    try:
        stored.symlink_to(target)
    except OSError:
        if os.name != "nt":
            raise
        _dir_link(stored, external)
    with pytest.raises(PfoError) as error:
        read_blob_path(clean_location, profile_id="PF", blob_rel_path=blob["blob_rel_path"])
    assert error.value.code == "SECURITY_ERROR"
    with pytest.raises(PfoError) as error:
        write_blob_bytes(clean_location, profile_id="PF", data=b"proof of confinement")
    assert error.value.code == "SECURITY_ERROR"
    assert target.read_bytes() == b"proof of confinement"


def test_audit_is_append_only_atomic_and_rejects_credentials(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = bank
    args = {
        "profile_id": "PF",
        "entity_type": "mail_messages",
        "entity_id": "fixture",
        "actor": "system",
        "action": "INGESTED",
    }
    first = record_mail_audit(conn, **args, details={"size_bytes": 200, "cache_hit": False})
    second = record_mail_audit(
        conn,
        **{**args, "actor": "human", "action": "REVIEWED"},
        details={"reason_code": "APPROVED_LOCAL_TEST"},
    )
    entries = conn.execute("SELECT * FROM mail_audit_events ORDER BY rowid").fetchall()
    assert [(row["audit_id"], row["actor"]) for row in entries] == [
        (first, "system"),
        (second, "human"),
    ]
    assert all(row["occurred_at"].endswith("Z") and row["profile_id"] == "PF" for row in entries)
    assert json.loads(entries[0]["details_json"]) == {"size_bytes": 200, "cache_hit": False}
    with pytest.raises(PfoError) as unsafe:
        record_mail_audit(
            conn, **args, details={"nested": [{"access_token": "SYNTHETIC-NOT-A-SECRET"}]}
        )
    assert unsafe.value.code == "SECURITY_ERROR"
    with pytest.raises(RuntimeError), transaction(conn, immediate=True):
        record_mail_audit(conn, **args, details={"rolled_back": True})
        raise RuntimeError("fixture rollback")
    assert conn.execute("SELECT COUNT(*) FROM mail_audit_events").fetchone()[0] == 2


def test_tc048_backup_strips_sync_cursors_and_never_reads_raw_blobs(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, path = bank
    old, live = "previous-synthetic-cursor-0001", "live-synthetic-cursor-000000002"
    raw = b"Synthetic raw MIME body: external to SQLite. Fixture marker ABC0123XYZ."
    blob = write_blob_bytes(path.parent, profile_id="PF", data=raw)
    conn.execute("PRAGMA secure_delete = OFF")
    _account(conn, "PF", old)
    _account(conn, "PJ", None)
    conn.execute("UPDATE mail_accounts SET sync_cursor = ? WHERE profile_id='PF'", (live,))
    _message(conn, "PF", blob)
    archive = path.with_name("privacy.pfo")
    passphrase = secrets.token_urlsafe(24)
    backup, _ = export_pfo_archive(conn, output_path=archive, passphrase=passphrase)
    assert backup["schema_version"] == "5.0" and backup["encrypted"]
    payload, encrypted = unpack_container(archive.read_bytes(), passphrase=passphrase)
    assert encrypted
    with zipfile.ZipFile(io.BytesIO(payload)) as sealed:
        assert set(sealed.namelist()) == {"manifest.json", "pfo.db"}
        manifest = json.loads(sealed.read("manifest.json"))
        assert {
            "mail_blobs",
            "mail_sync_cursors",
            "mail_raw_bodies",
            "plugin_api_keys",
            "passphrase",
        } <= set(manifest["excluded_secrets"])
        assert manifest["row_counts"]["mail_messages"] == 1
        snapshot = sealed.read("pfo.db")
    assert all(marker not in snapshot for marker in (old.encode(), live.encode(), raw))
    assert (
        conn.execute("SELECT sync_cursor FROM mail_accounts WHERE profile_id='PF'").fetchone()[0]
        == live
    )
    assert (
        read_blob_path(
            path.parent, profile_id="PF", blob_rel_path=blob["blob_rel_path"]
        ).read_bytes()
        == raw
    )
    restored_path = path.parent / "restore-test" / "pfo.db"
    result, _ = restore_pfo_archive(
        target_db_path=restored_path, input_path=archive, passphrase=passphrase
    )
    assert result["source_schema_version"] == result["schema_version"] == "5.0"
    with closing(connect(restored_path)) as restored:
        blob_root = restored_path.parent / "blobs"
        entries = list(blob_root.iterdir())
        assert {entry.name for entry in entries} == {".blob_store.lock", ".blob_store_owners.json"}
        assert all(entry.is_file() and not entry.is_symlink() for entry in entries)
        assert read_blob_store_owners(restored_path.parent) == {restored_path.resolve()}
        assert (
            restored.execute(
                "SELECT COUNT(*) FROM mail_accounts WHERE sync_cursor IS NOT NULL"
            ).fetchone()[0]
            == 0
        )
        assert (
            restored.execute("SELECT blob_rel_path FROM mail_messages").fetchone()[0]
            == blob["blob_rel_path"]
        )
        assert (
            restored.execute(
                "SELECT COUNT(*) FROM sqlite_schema WHERE upper(sql) LIKE '%USING FTS5%'"
            ).fetchone()[0]
            == 0
        )


def test_restore_v3_archive_applies_pending_migrations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    migrations = tmp_path / "through-017"
    migrations.mkdir()
    legacy_files = sorted(
        file for file in migrator.MIGRATIONS_DIR.glob("*.sql") if file.name < "018_"
    )
    assert len(legacy_files) == 17
    for file in legacy_files:
        shutil.copyfile(file, migrations / file.name)
    archive, destination = tmp_path / "legacy.pfo", tmp_path / "fresh.db"
    key = secrets.token_urlsafe(24)
    with monkeypatch.context() as legacy:
        legacy.setattr(migrator, "MIGRATIONS_DIR", migrations)
        legacy.setattr(migrator, "SCHEMA_VERSION", "3.0")
        with closing(connect(tmp_path / "legacy.db")) as source:
            assert migrator.apply_migrations(source) == [file.stem for file in legacy_files]
            init_system(source, contexts=["PF", "PJ"])
            set_config(source, "schema_version", "3.0")
            source.execute(
                "INSERT INTO email_rules(id,rule_type,pattern,target_category,created_at) VALUES ('fixture','BLOCKED_DOMAIN','fixture.invalid','SPAM',?)",
                (_TIME,),
            )
            result, _ = export_pfo_archive(source, output_path=archive, passphrase=key)
            assert result["schema_version"] == "3.0"
    restored, _ = restore_pfo_archive(
        target_db_path=destination, input_path=archive, passphrase=key
    )
    assert restored["source_schema_version"] == "3.0" and restored["schema_version"] == "5.0"
    with closing(connect(destination)) as conn:
        assert migrator.get_applied_migrations(conn) == [file.stem for file in legacy_files] + [
            "018_mail_guard_v4",
            "019_assistant_v5",
        ]
        assert tuple(conn.execute("SELECT rule_type, pattern FROM email_rules").fetchone()) == (
            "BLOCKED_DOMAIN",
            "fixture.invalid",
        )
        assert conn.execute("SELECT COUNT(*) FROM mail_accounts").fetchone()[0] == 0
        assert (
            conn.execute("PRAGMA foreign_key_check").fetchone() is None
            and migrator.apply_migrations(conn) == []
        )
