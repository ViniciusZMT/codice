"""Integration tests for T-006: .pfo portability, AES-256-GCM via stdin/env, TC-013 & TC-017."""

from __future__ import annotations

import io
import json
import shutil
import zipfile
from pathlib import Path

import pytest

from pfo.cli import dispatch
from pfo.core.contexts import get_active_contexts, init_system
from pfo.portability.crypto import pack_container
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations


@pytest.mark.integration
def test_tc013_encrypted_backup_tamper_wrong_pass_and_fallback_restore(tmp_path: Path) -> None:
    """TC-013 (FR-003, FR-004, NFR-004, AUD-011): v1 valid, v2 tampered 1 byte, wrong/right stdin."""
    db_src = tmp_path / "src" / "pfo.db"
    env_init, code = dispatch(
        [
            "core",
            "init",
            "--db",
            str(db_src),
            "--json",
            '{"contexts":["PF","PJ"],"timezone":"America/Sao_Paulo"}',
        ]
    )
    assert code == 0 and env_init.ok

    # Hard rule AUD-011: passphrase in --json MUST be rejected
    env_forbid, code_forbid = dispatch(
        [
            "portability",
            "backup",
            "--db",
            str(db_src),
            "--json",
            json.dumps({"output_path": str(tmp_path / "bad.pfo"), "passphrase": "leak"}),
        ]
    )
    assert code_forbid != 0
    assert env_forbid.error is not None
    assert env_forbid.error.code == "SECURITY_ERROR"

    # Backup v1 encrypted via --passphrase-stdin
    snap_v1 = db_src.parent / "backups" / "snap_v1.pfo"
    env_b1, code_b1 = dispatch(
        [
            "portability",
            "backup",
            "--db",
            str(db_src),
            "--json",
            json.dumps({"output_path": str(snap_v1), "encrypt": True}),
            "--passphrase-stdin",
        ],
        stdin_text="MinhaFraseForte!2026\n",
    )
    assert code_b1 == 0 and env_b1.ok
    assert env_b1.data["encrypted"] is True
    assert snap_v1.exists()

    # Backup v2 and tamper 1 byte
    snap_v2 = db_src.parent / "backups" / "snap_v2.pfo"
    env_b2, code_b2 = dispatch(
        [
            "portability",
            "backup",
            "--db",
            str(db_src),
            "--json",
            json.dumps({"output_path": str(snap_v2), "encrypt": True}),
            "--passphrase-stdin",
        ],
        stdin_text="MinhaFraseForte!2026\n",
    )
    assert code_b2 == 0 and env_b2.ok

    raw_v2 = bytearray(snap_v2.read_bytes())
    raw_v2[-5] ^= 0xFF  # Flip 1 byte in ciphertext/tag
    snap_v2.write_bytes(bytes(raw_v2))

    # Wrong passphrase on v1 MUST fail
    env_wrong, code_wrong = dispatch(
        [
            "portability",
            "verify",
            "--db",
            str(db_src),
            "--json",
            json.dumps({"input_path": str(snap_v1)}),
            "--passphrase-stdin",
        ],
        stdin_text="SenhaErrada\n",
    )
    assert code_wrong != 0
    assert env_wrong.error is not None
    assert env_wrong.error.code == "INTEGRITY_ERROR"

    # Tampered v2 MUST fail verify
    env_tamper, code_tamper = dispatch(
        [
            "portability",
            "verify",
            "--db",
            str(db_src),
            "--json",
            json.dumps({"input_path": str(snap_v2)}),
            "--passphrase-stdin",
        ],
        stdin_text="MinhaFraseForte!2026\n",
    )
    assert code_tamper != 0
    assert env_tamper.error is not None
    assert env_tamper.error.code == "INTEGRITY_ERROR"

    # Bootstrap restore with [v2, v1]: skips tampered v2 and restores v1 100% into clean VM path
    db_restored = tmp_path / "fresh_vm" / "pfo.db"
    local_backups = db_restored.parent / "backups"
    local_backups.mkdir(parents=True)
    local_v1 = Path(shutil.copy2(snap_v1, local_backups))
    local_v2 = Path(shutil.copy2(snap_v2, local_backups))
    env_rest, code_rest = dispatch(
        [
            "portability",
            "restore",
            "--db",
            str(db_restored),
            "--json",
            json.dumps({"candidate_paths": [str(local_v2), str(local_v1)]}),
            "--passphrase-stdin",
        ],
        stdin_text="MinhaFraseForte!2026\n",
    )
    assert code_rest == 0 and env_rest.ok
    assert env_rest.data["restored"] is True
    assert Path(env_rest.data["source_file"]) == local_v1.resolve()
    assert len(env_rest.data["skipped_corrupted"]) == 1

    conn_check = connect(db_restored)
    try:
        assert get_active_contexts(conn_check) == ["PF", "PJ"]
    finally:
        conn_check.close()


@pytest.mark.integration
def test_tc017_migration_between_agents_and_schema_version_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TC-017 (FR-005, BR-009, NFR-006): export A -> import B clean; incompatible schema rejected."""
    db_a = tmp_path / "agent_a" / "pfo.db"
    conn_a = connect(db_a)
    try:
        apply_migrations(conn_a)
        init_system(conn_a, contexts=["PF"], timezone="America/Cuiaba")
    finally:
        conn_a.close()

    monkeypatch.setenv("PFO_PASSPHRASE", "ChaveEnvSegura#99")
    pkg = db_a.parent / "backups" / "migration.pfo"
    export_args = [
        "portability",
        "export",
        "--db",
        str(db_a),
        "--json",
        json.dumps({"output_path": str(pkg), "encrypt": True}),
    ]
    challenge, challenge_code = dispatch(export_args)
    assert challenge_code == 6 and challenge.error is not None
    assert challenge.error.code == "CONFIRMATION_REQUIRED" and not pkg.exists()
    env_exp, code_exp = dispatch(
        [*export_args, "--confirm-token", challenge.error.details["confirm_token"]]
    )
    assert code_exp == 0 and env_exp.ok

    db_b = tmp_path / "agent_b" / "pfo.db"
    local_backups = db_b.parent / "backups"
    local_backups.mkdir(parents=True)
    local_pkg = Path(shutil.copy2(pkg, local_backups))
    env_imp, code_imp = dispatch(
        [
            "portability",
            "import",
            "--db",
            str(db_b),
            "--json",
            json.dumps({"input_path": str(local_pkg)}),
        ]
    )
    assert code_imp == 0 and env_imp.ok

    env_hb, _ = dispatch(["core", "health", "--db", str(db_b)])
    assert env_hb.data["timezone"] == "America/Cuiaba"
    assert env_hb.data["active_contexts"] == ["PF"]

    # Build a synthetic .pfo with incompatible schema_version "99.0" -> must reject without corrupting db_b
    bad_pkg = local_backups / "incompatible_v99.pfo"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    "format_version": "1.0",
                    "schema_version": "99.0",
                    "app_version": "99.0.0",
                    "created_at": "2026-12-03T00:00:00Z",
                    "db_sha256": "0" * 64,
                    "db_size_bytes": 4,
                    "encrypted": False,
                    "unencrypted_consent": True,
                    "row_counts": {},
                }
            ),
        )
        zf.writestr("pfo.db", b"fake")
    bad_pkg.write_bytes(pack_container(buf.getvalue(), encrypt=False, passphrase=None))

    env_bad, code_bad = dispatch(
        [
            "portability",
            "import",
            "--db",
            str(db_b),
            "--json",
            json.dumps({"input_path": str(bad_pkg)}),
        ]
    )
    assert code_bad != 0
    assert env_bad.error is not None
    assert env_bad.error.code == "INTEGRITY_ERROR"

    # db_b must remain untouched and healthy
    env_hb2, code_hb2 = dispatch(["core", "health", "--db", str(db_b)])
    assert code_hb2 == 0 and env_hb2.data["timezone"] == "America/Cuiaba"

    # Unencrypted backup emits explicit risk warning (DEC-008)
    plain_pkg = local_backups / "plain.pfo"
    payload = {"output_path": str(plain_pkg), "encrypt": False}
    args = ["portability", "backup", "--db", str(db_b), "--json"]
    env_denied, code_denied = dispatch([*args, json.dumps(payload)])
    assert code_denied != 0 and env_denied.error is not None
    assert env_denied.error.code == "CONFIRMATION_REQUIRED"
    assert not plain_pkg.exists()
    confirmed_args = [*args, json.dumps({**payload, "unencrypted_consent": True})]
    requested, request_code = dispatch(confirmed_args)
    assert request_code == 6 and requested.error is not None
    assert requested.error.code == "CONFIRMATION_REQUIRED" and not plain_pkg.exists()
    env_plain, code_plain = dispatch(
        [*confirmed_args, "--confirm-token", requested.error.details["confirm_token"]]
    )
    assert code_plain == 0 and env_plain.ok
    assert any("SEM criptografia" in w for w in env_plain.warnings)
