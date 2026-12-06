"""T-065: Golden E2E tests TC-060A, TC-060B, and NFR-021..NFR-024 for v5.0."""

from __future__ import annotations

import io
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from pathlib import Path
from time import perf_counter_ns
from typing import Any, NoReturn

import pytest

from pfo.cli import dispatch
from pfo.core import confirmation as core_confirmation
from pfo.core.confirmation import (
    HUMAN_APPROVAL_SECRET_ENV,
    HUMAN_APPROVER_ANCHOR_FILE_ENV,
    compute_human_approval_proof,
    human_approval_secret_fingerprint,
)
from pfo.core.contexts import get_config, init_system, set_config
from pfo.core.errors import PfoError
from pfo.finance import accounts, envelopes
from pfo.finance import staging as finance_staging
from pfo.portability.exporter import export_pfo_archive
from pfo.portability.importer import restore_pfo_archive
from pfo.storage import migrator
from pfo.storage.db import connect, get_db_revision, transaction

pytestmark = pytest.mark.e2e

_DAY = "2027-03-01"
_YESTERDAY = "2027-02-28"
_NOW = "2027-03-01T12:00:00Z"
_LEDGER_TABLES = ("transactions", "bills", "card_purchases", "card_installments")
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _safe_env() -> dict[str, str]:
    blocked = {HUMAN_APPROVAL_SECRET_ENV, HUMAN_APPROVER_ANCHOR_FILE_ENV, "PFO_PASSPHRASE"}
    return {k: v for k, v in os.environ.items() if k not in blocked}


def _cli(
    bank: Path,
    command: str,
    args: dict[str, Any],
    *extra_flags: str,
    code: int = 0,
    stdin_bytes: bytes = b"",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "pfo.cli",
            *command.split(),
            "--db",
            str(bank),
            "--json",
            json.dumps(args),
            *extra_flags,
        ],
        input=stdin_bytes,
        env=env or _safe_env(),
        capture_output=True,
        timeout=45,
        check=False,
    )
    envelope: dict[str, Any] = json.loads(proc.stdout)
    assert proc.returncode == code, (envelope, proc.stderr.decode(errors="replace"))
    assert envelope["contract_version"] == "5.0"
    assert envelope["ok"] is (code == 0)
    return envelope


def _mcp_init() -> list[dict[str, Any]]:
    return [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "T-065", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]


def _mcp(
    bank: Path,
    *calls: tuple[str, dict[str, Any]],
    profile: str = "PF",
) -> list[dict[str, Any]]:
    requests = list(_mcp_init())
    for req_id, (tool_name, arguments) in enumerate(calls, start=2):
        requests.append(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
        )
    proc = subprocess.run(
        [sys.executable, "-m", "pfo.mcp.server", "--db", str(bank), "--context", profile],
        input="".join(json.dumps(item) + "\n" for item in requests).encode(),
        env=_safe_env(),
        capture_output=True,
        timeout=45,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    messages = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [m["id"] for m in messages] == list(range(1, len(calls) + 2))
    out: list[dict[str, Any]] = []
    for message in messages[1:]:
        result = message["result"]
        envelope = result["structuredContent"]
        assert envelope["contract_version"] == "5.0"
        assert result["isError"] is (not envelope["ok"])
        out.append(envelope)
    return out


def _ledger_sha256(conn: sqlite3.Connection) -> str:
    digest = sha256()
    for table in _LEDGER_TABLES:
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
        digest.update(table.encode("ascii"))
        digest.update(json.dumps([tuple(r) for r in rows], sort_keys=True).encode("utf-8"))
    return digest.hexdigest()


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[Path]:
    db_path = tmp_path / "golden_v5.db"
    with closing(connect(db_path)) as conn:
        migrator.apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"], timezone="America/Sao_Paulo")
        accounts.create_account(
            conn, context_id="PF", name="Conta Ouro PF", initial_balance_cents=500_000
        )
    yield db_path


def test_tc060a_golden_agenda_conflict_and_briefing_dedupe(bank: Path) -> None:
    """TC-060A: Check-slot TIGHT_BUFFER, create local event, briefing reflects without dupes."""
    dentist = {
        "title": "Dentista",
        "start_at": f"{_DAY}T15:30:00-03:00",
        "end_at": f"{_DAY}T16:30:00-03:00",
        "location_type": "PRESENCIAL",
    }
    meeting_slot = {
        "start_at": f"{_DAY}T14:00:00-03:00",
        "end_at": f"{_DAY}T15:00:00-03:00",
        "location_type": "ONLINE",
        "external_events": [dentist],
    }

    cli_check = _cli(bank, "agenda check-slot", {"context_id": "PF", **meeting_slot})["data"]
    [mcp_check_env] = _mcp(bank, ("pfo_agenda_check_slot", meeting_slot))
    mcp_check = mcp_check_env["data"]

    for check in (cli_check, mcp_check):
        assert check["status"] == "TIGHT_BUFFER"
        assert check["gap_min"] == 30
        assert check["untrusted_external"] is True
        assert len(check["suggested_slots"]) == 2

    # Every suggested slot must validate as OK in a follow-up check-slot call
    for slot in cli_check["suggested_slots"]:
        recheck = _cli(
            bank,
            "agenda check-slot",
            {
                "context_id": "PF",
                "start_at": slot["start_at"],
                "end_at": slot["end_at"],
                "location_type": "ONLINE",
                "external_events": [dentist],
            },
        )["data"]
        assert recheck["status"] == "OK"

    with closing(connect(bank)) as conn:
        rev_before = get_db_revision(conn)

    # Confirm creation of local event "Reunião Contabilidade"
    created = _cli(
        bank,
        "agenda create",
        {
            "context_id": "PF",
            "title": "Reunião Contabilidade",
            "start_at": f"{_DAY}T14:00:00-03:00",
            "end_at": f"{_DAY}T15:00:00-03:00",
            "location_type": "ONLINE",
        },
    )["data"]
    assert created["db_revision"] > rev_before
    assert created["event"]["title"] == "Reunião Contabilidade"

    # Briefing (CLI and MCP) with the same external Dentist event
    briefing_args = {
        "reference_date": _DAY,
        "horizon_days": 1,
        "external_events": [dentist],
    }
    cli_brief = _cli(bank, "assistant briefing", {"context_id": "PF", **briefing_args})["data"]
    [mcp_brief_env] = _mcp(bank, ("pfo_assistant_briefing", briefing_args))
    mcp_brief = mcp_brief_env["data"]

    for brief in (cli_brief, mcp_brief):
        assert len(brief["agenda_items"]) == 2
        assert len(brief["conflicts_today"]) == 1
        assert brief["conflicts_today"][0]["conflict_type"] == "TIGHT_BUFFER"
        assert brief["conflicts_today"][0]["gap_min"] == 30
        assert brief["untrusted_external"] is True

    # External event must never be persisted to agenda_events
    with closing(connect(bank)) as conn:
        rows = conn.execute("SELECT title FROM agenda_events WHERE context_id='PF'").fetchall()
        assert [r[0] for r in rows] == ["Reunião Contabilidade"]
        assert get_db_revision(conn) == created["db_revision"]


def test_tc060b_golden_quick_batch_impact_security_and_human_promotion(
    bank: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TC-060B: MCP quick-batch stages 2 drafts, preserves ledger SHA-256 until human proof."""
    with closing(connect(bank)) as conn:
        acct = conn.execute("SELECT id FROM accounts WHERE context_id='PF'").fetchone()[0]
        envelopes.create_envelope(
            conn,
            context_id="PF",
            category="MERCADO",
            basis="COMPETENCIA_COMPRA",
            monthly_limit_cents=20_000,
        )
        envelopes.create_envelope(
            conn,
            context_id="PF",
            category="COMBUSTIVEL",
            basis="COMPETENCIA_COMPRA",
            monthly_limit_cents=10_000,
        )
        # Seed >= 2 closed months prior to 2027-02 for MERCADO; < 2 closed months for COMBUSTIVEL
        for dt, cents in [("2026-12-10", 2_000), ("2027-01-10", 4_000)]:
            accounts.create_transaction(
                conn,
                account_id=acct,
                occurred_on=dt,
                category="MERCADO",
                amount_cents=-cents,
                description="Historico mercado",
            )
        rev_before = get_db_revision(conn)
        sha_before = _ledger_sha256(conn)

    batch_args = {
        "idempotency_key": "tc060b-batch-01",
        "items": [
            {
                "amount_cents": 8500,
                "date": _YESTERDAY,
                "category": "MERCADO",
                "payment_method": "CREDITO",
                "description": "Mercado ontem",
                "currency": "BRL",
            },
            {
                "amount_cents": 4200,
                "date": _DAY,
                "category": "COMBUSTIVEL",
                "payment_method": "DEBITO",
                "description": "Gasolina hoje",
                "currency": "BRL",
            },
        ],
    }

    first_env, replay_env, auto_denied = _mcp(
        bank,
        ("pfo_finance_quick_batch", batch_args),
        ("pfo_finance_quick_batch", batch_args),
        ("pfo_finance_quick_batch", {**batch_args, "auto_approve": True}),
    )
    assert first_env["ok"] is True and replay_env["ok"] is True
    assert auto_denied["ok"] is False and auto_denied["error"]["code"] == "VALIDATION_ERROR"

    first = first_env["data"]
    replay = replay_env["data"]
    assert first["batch_status"] == "STAGED"
    assert first["origin"] == "MCP"
    assert first["items_count"] == 2
    assert first["total_batch_cents"] == 12_700
    assert first["idempotent_replay"] is False
    assert replay["idempotent_replay"] is True
    assert replay["draft_ids"] == first["draft_ids"]

    impact = {item["category"]: item for item in first["impact_summary"]}
    assert isinstance(impact["MERCADO"]["envelope_pct"], int)
    assert isinstance(impact["MERCADO"]["delta_vs_avg_6m_pct"], int)
    assert impact["MERCADO"]["avg_6m_cents"] == 3000
    assert impact["COMBUSTIVEL"]["avg_6m_status"] == "INSUFFICIENT_HISTORY"
    assert impact["COMBUSTIVEL"]["delta_vs_avg_6m_pct"] is None
    assert impact["COMBUSTIVEL"]["month_total_cents"] == 4200
    assert impact["COMBUSTIVEL"]["envelope_pct"] == 42

    # Ledger must remain 100% untouched before human approval
    with closing(connect(bank)) as conn:
        assert _ledger_sha256(conn) == sha_before
        assert get_db_revision(conn) > rev_before
        drafts = conn.execute(
            "SELECT id, origin, status FROM staging_drafts ORDER BY rowid"
        ).fetchall()
        assert len(drafts) == 2
        assert all(d["origin"] == "MCP" and d["status"] == "PENDENTE_CONFIRMACAO" for d in drafts)

    # MCP cannot approve staging drafts
    [mcp_approve_denied] = _mcp(bank, ("pfo_staging_approve", {"draft_id": first["draft_ids"][0]}))
    assert mcp_approve_denied["ok"] is False
    assert mcp_approve_denied["error"]["code"] == "SECURITY_ERROR"

    # Human promotion via CLI with confirm_token + OS-anchored human_approval_proof
    secret = secrets.token_hex(32)
    anchor_file = bank.parent / "human_anchor.sha256"
    anchor_file.write_text(human_approval_secret_fingerprint(secret), encoding="ascii")
    monkeypatch.setenv(HUMAN_APPROVAL_SECRET_ENV, secret)
    monkeypatch.setattr(
        finance_staging,
        "require_human_approval_proof",
        partial(core_confirmation.require_human_approval_proof, trust_anchor_path=anchor_file),
    )

    for idx, draft_id in enumerate(first["draft_ids"]):
        challenge_env, rc = dispatch(
            [
                "staging",
                "approve",
                "--db",
                str(bank),
                "--json",
                json.dumps({"draft_id": draft_id}),
                "--idempotency-key",
                f"human-promote-{idx}",
            ]
        )
        assert rc == 6 and not challenge_env.ok
        details = challenge_env.error.details
        confirm_token = str(details["confirm_token"])
        proof = compute_human_approval_proof(
            secret,
            token=confirm_token,
            context_id="PF",
            db_revision=int(details["db_revision"]),
            target_id=draft_id,
            params_hash=str(details["params_hash"]),
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO(proof + "\n"))
        promoted_env, rc_ok = dispatch(
            [
                "staging",
                "approve",
                "--db",
                str(bank),
                "--json",
                json.dumps({"draft_id": draft_id}),
                "--idempotency-key",
                f"human-promote-{idx}",
                "--confirm-token",
                confirm_token,
                "--human-approval-proof-stdin",
            ]
        )
        assert rc_ok == 0 and promoted_env.ok

    with closing(connect(bank)) as conn:
        assert _ledger_sha256(conn) != sha_before
        statuses = [
            r[0]
            for r in conn.execute(
                "SELECT status FROM staging_drafts WHERE context_id='PF' ORDER BY rowid"
            ).fetchall()
        ]
        assert statuses == ["APROVADO", "APROVADO"]
        ledger_total = sum(
            conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            for tbl in ("transactions", "bills", "card_purchases")
        )
        assert ledger_total == 4


def test_nfr021_latency_1000_local_and_50_external_events(bank: Path) -> None:
    """NFR-021: check-slot and briefing p95 < 150 ms with 1,000 local + 50 external events."""
    base_dt = datetime.fromisoformat(_DAY).replace(hour=3, tzinfo=UTC)

    def ts(i: int, minutes: int = 0) -> str:
        return (base_dt + timedelta(minutes=i * 8 + minutes)).isoformat().replace("+00:00", "Z")

    with closing(connect(bank)) as conn, transaction(conn, immediate=True):
        conn.executemany(
            """
            INSERT INTO agenda_events(id, context_id, title, start_at, end_at, location_type,
                status, source, created_at, updated_at)
            VALUES (?, 'PF', 'Evento carga', ?, ?, 'ONLINE', 'CONFIRMED', 'LOCAL', ?, ?)
            """,
            [(f"ev-{i}", ts(i), ts(i, 12), _NOW, _NOW) for i in range(1000)],
        )

    external = [
        {"title": f"Ext {i}", "start_at": ts(i * 19), "end_at": ts(i * 19, 10)} for i in range(50)
    ]
    check_args = {
        "start_at": f"{_DAY}T14:00:00-03:00",
        "end_at": f"{_DAY}T15:00:00-03:00",
        "location_type": "ONLINE",
        "external_events": external,
    }
    brief_args = {"reference_date": _DAY, "horizon_days": 7, "external_events": external}

    def p95_ms(samples_us: list[int]) -> float:
        ordered = sorted(samples_us)
        return ordered[(95 * len(ordered) + 99) // 100 - 1] / 1000.0

    def measure_cli(command: str, args: dict[str, Any]) -> list[int]:
        argv = [
            *command.split(),
            "--db",
            str(bank),
            "--json",
            json.dumps({"context_id": "PF", **args}),
        ]
        samples: list[int] = []
        for idx in range(21):
            t0 = perf_counter_ns()
            env, rc = dispatch(argv)
            _ = env.model_dump_json()
            elapsed_us = (perf_counter_ns() - t0) // 1_000
            assert rc == 0 and env.ok
            if idx > 0:
                samples.append(elapsed_us)
        return samples

    check_cli_us = measure_cli("agenda check-slot", check_args)
    brief_cli_us = measure_cli("assistant briefing", brief_args)

    def measure_mcp(tool_name: str, args: dict[str, Any]) -> list[int]:
        samples: list[int] = []
        with subprocess.Popen(
            [sys.executable, "-m", "pfo.mcp.server", "--db", str(bank), "--context", "PF"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_safe_env(),
        ) as proc:
            assert proc.stdin is not None and proc.stdout is not None
            stdin, stdout = proc.stdin, proc.stdout

            def call_mcp(payload: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
                wire = "".join(json.dumps(x) + "\n" for x in payload).encode()
                t0 = perf_counter_ns()
                stdin.write(wire)
                stdin.flush()
                line = stdout.readline()
                elapsed = (perf_counter_ns() - t0) // 1_000
                return elapsed, json.loads(line)

            try:
                call_mcp(_mcp_init())
                for idx in range(35):
                    us, rep = call_mcp(
                        [
                            {
                                "jsonrpc": "2.0",
                                "id": idx + 2,
                                "method": "tools/call",
                                "params": {"name": tool_name, "arguments": args},
                            }
                        ]
                    )
                    assert rep["result"]["structuredContent"]["ok"]
                    if idx >= 5:
                        samples.append(us)
            finally:
                stdin.close()
                assert proc.wait(timeout=10) == 0
        return samples

    check_mcp_us = measure_mcp("pfo_agenda_check_slot", check_args)
    brief_mcp_us = measure_mcp("pfo_assistant_briefing", brief_args)

    def stats(samples_us: list[int]) -> tuple[float, float, float]:
        ordered = sorted(samples_us)
        p50 = ordered[(50 * len(ordered) + 99) // 100 - 1] / 1000.0
        p95 = ordered[(95 * len(ordered) + 99) // 100 - 1] / 1000.0
        mx = ordered[-1] / 1000.0
        return p50, p95, mx

    c_cli, b_cli = stats(check_cli_us), stats(brief_cli_us)
    c_mcp, b_mcp = stats(check_mcp_us), stats(brief_mcp_us)
    print(
        f"NFR-021 (1000 local + 50 external): "
        f"check-slot CLI p50={c_cli[0]:.2f}ms p95={c_cli[1]:.2f}ms max={c_cli[2]:.2f}ms | "
        f"check-slot MCP p50={c_mcp[0]:.2f}ms p95={c_mcp[1]:.2f}ms max={c_mcp[2]:.2f}ms | "
        f"briefing CLI p50={b_cli[0]:.2f}ms p95={b_cli[1]:.2f}ms max={b_cli[2]:.2f}ms | "
        f"briefing MCP p50={b_mcp[0]:.2f}ms p95={b_mcp[1]:.2f}ms max={b_mcp[2]:.2f}ms"
    )
    assert max(c_cli[1], b_cli[1], c_mcp[1], b_mcp[1]) < 150.0


def test_nfr022_nfr023_nfr024_and_skill_06_compliance(
    bank: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NFR-022 (TZ determinism), NFR-023 (0 network), NFR-024 (.pfo v1.1..v4.0), Skill 06."""

    # NFR-023: Block all socket/network calls
    def no_net(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("Rede proibida em fluxos v5.0 (NFR-023)")

    monkeypatch.setattr(socket, "socket", no_net)
    monkeypatch.setattr(socket, "create_connection", no_net)

    # NFR-022: Naive timestamps assume America/Sao_Paulo, convert to UTC int, emit warning
    env_naive, rc = dispatch(
        [
            "agenda",
            "check-slot",
            "--db",
            str(bank),
            "--json",
            json.dumps(
                {
                    "context_id": "PF",
                    "start_at": f"{_DAY}T14:00",
                    "end_at": f"{_DAY}T15:00",
                }
            ),
        ]
    )
    assert rc == 0 and env_naive.ok
    assert any("America/Sao_Paulo" in w for w in env_naive.warnings)

    env_brief, rc_b = dispatch(
        [
            "assistant",
            "briefing",
            "--db",
            str(bank),
            "--json",
            json.dumps({"context_id": "PF", "reference_date": _DAY, "horizon_days": 1}),
        ]
    )
    assert rc_b == 0 and env_brief.ok

    # NFR-024: Import .pfo snapshots from v1.1, v2.1, v3.0, and v4.0 into v5.0 runtime
    version_through = [("1.1", 9), ("2.1", 12), ("3.0", 17), ("4.0", 18)]
    for version, through in version_through:
        src = tmp_path / f"src_{version}.db"
        arc = tmp_path / f"arc_{version}.pfo"
        dst = tmp_path / f"dst_{version}.db"
        pw = secrets.token_urlsafe(16)
        legacy_dir = tmp_path / f"legacy_mig_{version}"
        legacy_dir.mkdir()
        for sql_file in sorted(migrator.MIGRATIONS_DIR.glob("*.sql"))[:through]:
            shutil.copyfile(sql_file, legacy_dir / sql_file.name)
        with closing(connect(src)) as conn:
            with monkeypatch.context() as patch:
                patch.setattr(migrator, "MIGRATIONS_DIR", legacy_dir)
                patch.setattr(migrator, "SCHEMA_VERSION", version)
                migrator.apply_migrations(conn)
            set_config(conn, "schema_version", version)
            set_config(conn, "db_revision", "25")
            export_pfo_archive(conn, output_path=arc, passphrase=pw)

        with closing(connect(dst)) as conn:
            migrator.apply_migrations(conn)
            set_config(conn, "db_revision", "30")
        with pytest.raises(PfoError) as chal:
            restore_pfo_archive(
                target_db_path=dst,
                input_path=arc,
                passphrase=pw,
                operation="portability.import",
            )
        receipt, _ = restore_pfo_archive(
            target_db_path=dst,
            input_path=arc,
            passphrase=pw,
            operation="portability.import",
            confirm_token=chal.value.details["confirm_token"],
        )
        assert receipt["schema_version"] == "5.0"
        assert receipt["source_schema_version"] == version
        with closing(connect(dst)) as conn:
            assert get_config(conn, "schema_version") == "5.0"
            assert get_db_revision(conn) > 30
            applied = [r[0] for r in conn.execute("SELECT version FROM schema_migrations")]
            assert "019_assistant_v5" in applied

    # Skill 06 compliance check
    skill_text = (_REPO_ROOT / "skills" / "06_assistant_ops.md").read_text(encoding="utf-8")
    assert "Zero Textão" in skill_text
    assert 'contract_version: "5.0"' in skill_text
    assert "check-slot" in skill_text
