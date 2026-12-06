"""Cross-module integration coverage for TC-020, AC-031 through AC-033 and the CLI."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from pfo.agenda import create_event, generate_briefing, mark_events_synced, sync_financial_alerts
from pfo.cli import dispatch
from pfo.core.contexts import init_system, set_config, set_context_active
from pfo.finance.accounts import create_account, update_account
from pfo.finance.bills import create_bill, pay_bill, reschedule_bill
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations

pytestmark = pytest.mark.integration


@pytest.fixture
def database(tmp_path: Path) -> Iterator[tuple[Path, sqlite3.Connection]]:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"], timezone="America/Sao_Paulo")
        yield path, conn


def _cli(
    db: Path, command: str, payload: dict[str, Any], *flags: str
) -> tuple[dict[str, Any], int]:
    envelope, code = dispatch(
        [*command.split(), "--db", str(db), "--json", json.dumps(payload), *flags]
    )
    result = envelope.model_dump()
    assert result["contract_version"] == "5.0"
    assert result["ok"] == (code == 0)
    return result, code


def _create_bill(conn: sqlite3.Connection, due: str, text: str = "Boleto teste") -> dict[str, Any]:
    return create_bill(
        conn,
        context_id="PF",
        direction="PAYABLE",
        description=text,
        amount_cents=10_000,
        due_date=due,
        reference_date="2026-12-01",
    )


def test_tc020_pay_bill_removes_alerts_and_risky_invitation_stays_outside_agenda(
    database: tuple[Path, sqlite3.Connection],
) -> None:
    db, conn = database
    account = create_account(conn, context_id="PF", name="Conta teste")
    bill = _create_bill(conn, "2026-12-08")
    ref = "2026-12-01"

    first = sync_financial_alerts(conn, context_id="PF", reference_date=ref)
    actions = {action["source_id"]: action for action in first["actions"]}
    due_d3, due_d0 = f"{bill['id']}:d3", f"{bill['id']}:d0"
    deficit = "deficit:PF:2026-12-08"
    assert actions[due_d3]["event"]["start_at_local"][:10] == "2026-12-05"
    assert actions[due_d0]["event"]["start_at_local"][:10] == "2026-12-08"
    assert actions[deficit]["event"]["start_at_local"][:10] == "2026-12-03"
    assert actions[due_d3]["event"]["start_at_local"].endswith("-03:00")
    assert all(action["action"] == "CREATE_EXTERNAL" for action in actions.values())
    assert sync_financial_alerts(conn, context_id="PF", reference_date=ref)["actions"] == []
    mark_events_synced(
        conn,
        [{"event_id": actions[due_d3]["event_id"], "external_event_id": "fake-calendar-id"}],
    )

    # Credit arrived before the bill was paid, leaving no projected shortage.
    update_account(conn, account_id=account["id"], initial_balance_cents=10_000)
    pay_bill(conn, bill_id=bill["id"], account_id=account["id"], paid_on=ref, reference_date=ref)
    second = sync_financial_alerts(conn, context_id="PF", reference_date=ref)
    assert {action["source_id"] for action in second["actions"]} == actions.keys()
    assert all(action["action"] == "DELETE_EXTERNAL" for action in second["actions"])
    mapped = next(action for action in second["actions"] if action["source_id"] == due_d3)
    assert mapped["external_event_id"] == "fake-calendar-id"
    assert (
        conn.execute("SELECT COUNT(*) FROM calendar_events WHERE deleted_at IS NULL").fetchone()[0]
        == 0
    )

    invite, code = _cli(
        db,
        "mail analyze",
        {
            "external_msg_id": "invite-test",
            "from": "calendario@nubank-atualizacao.top",
            "subject": "Convite: reunião urgente de validação da conta",
            "body": "Reunião em 08/12/2026 às 14h em https://nubank-atualizacao.top/meet",
            "links": ["https://nubank-atualizacao.top/meet"],
        },
    )
    assert code == 0
    assert invite["data"]["risk_level"] == "ALTO_GOLPE"
    assert invite["data"]["bridge_error_code"] == "HIGH_RISK_BLOCKED"
    assert invite["data"]["staging_draft_id"] is None
    assert conn.execute("SELECT COUNT(*) FROM staging_drafts").fetchone()[0] == 0


def test_ac031_reschedule_reuses_alert_id_and_scope_is_isolated(
    database: tuple[Path, sqlite3.Connection],
) -> None:
    _, conn = database
    bill = _create_bill(conn, "2026-12-08")
    set_config(conn, "alert_days_bill", "2,0,2")
    first = sync_financial_alerts(conn, context_id="PF", reference_date="2026-12-01")
    key = f"{bill['id']}:d2"
    d2 = next(item for item in first["actions"] if item["source_id"] == key)
    assert d2["event"]["start_at_local"][:10] == "2026-12-06"
    assert (
        sync_financial_alerts(conn, context_id="PJ", reference_date="2026-12-01")["actions"] == []
    )

    reschedule_bill(
        conn, bill_id=bill["id"], scheduled_payment_date="2026-12-10", reference_date="2026-12-01"
    )
    second = sync_financial_alerts(conn, context_id="PF", reference_date="2026-12-01")
    updated = next(item for item in second["actions"] if item["source_id"] == key)
    assert updated["action"] == "UPDATE_EXTERNAL"
    assert updated["event_id"] == d2["event_id"]
    assert updated["event"]["start_at_local"][:10] == "2026-12-08"
    overdue = generate_briefing(conn, reference_date="2026-12-09")["bills"][0]
    assert overdue["due_date"] == "2026-12-08"
    assert overdue["scheduled_for"] == "2026-12-10"
    assert overdue["overdue"] is True


def test_ac033_briefing_daily_weekly_uses_local_window_and_active_contexts(
    database: tuple[Path, sqlite3.Connection],
) -> None:
    db, conn = database
    for context, title, start, end in [
        ("PF", "Reunião local", "2026-12-02T01:30:00Z", "2026-12-02T02:00:00Z"),
        ("PJ", "Reunião PJ", "2026-12-06T10:00:00", "2026-12-06T11:00:00"),
        ("PF", "Reunião fora", "2026-12-08T00:00:00", "2026-12-08T01:00:00"),
    ]:
        create_event(conn, context_id=context, title=title, start_at=start, end_at=end)
    _create_bill(conn, "2026-11-30", "Vencido")
    _create_bill(conn, "2026-12-07", "Vence nesta semana")

    day = generate_briefing(conn, reference_date="2026-12-01")
    assert [event["title"] for event in day["events"]] == ["Reunião local"]
    assert [bill["description"] for bill in day["bills"]] == ["Vencido"]
    assert day["deficit_alerts"][0]["deficit_cents"] == -10_000
    assert "22:30" in day["briefing_text"]
    assert "Furo de caixa" in day["briefing_text"]

    week, code = _cli(db, "agenda briefing", {"period": "weekly", "reference_date": "2026-12-01"})
    assert code == 0
    data = week["data"]
    assert data["end_date"] == "2026-12-07"
    assert [event["title"] for event in data["events"]] == ["Reunião local", "Reunião PJ"]
    assert [bill["description"] for bill in data["bills"]] == ["Vencido", "Vence nesta semana"]
    assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == 3

    set_context_active(conn, "PJ", is_active=False)
    assert generate_briefing(conn, period="weekly", reference_date="2026-12-01")["contexts"] == [
        "PF"
    ]


def test_ac032_safe_invitation_stages_only_and_flags_schedule_conflict(
    database: tuple[Path, sqlite3.Connection],
) -> None:
    db, conn = database
    create_event(
        conn,
        context_id="PF",
        title="Reunião já na agenda",
        start_at="2026-12-18T14:00:00",
        end_at="2026-12-18T15:30:00",
    )
    response, code = _cli(
        db,
        "mail triage-batch",
        {
            "emails": [
                {
                    "external_msg_id": "invite-safe",
                    "from": "Ana <ana@parceiro-produto.com.br>",
                    "subject": "Convite de reunião: planejamento",
                    "body": "Vamos alinhar no dia 18/12/2026 das 14:00 às 15:30.",
                    "headers": {
                        "Authentication-Results": "mx.local; spf=pass; dkim=pass; dmarc=pass"
                    },
                }
            ]
        },
    )
    assert code == 0
    result = response["data"]["results"][0]
    assert result["bridge_status"] == "STAGED_AGENDA"
    drafts, code = _cli(db, "staging list", {"context_id": "PF", "target_domain": "AGENDA"})
    assert code == 0
    assert drafts["data"][0]["id"] == result["staging_draft_id"]
    assert drafts["data"][0]["status"] == "PENDENTE_CONFIRMACAO"
    assert result["agenda_conflicts"][0]["title"] == "Reunião já na agenda"
    assert any("SCHEDULE_CONFLICT" in warning for warning in response["warnings"])
    assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == 1


def _ok(db: Path, command: str, payload: dict[str, Any], *flags: str) -> Any:
    response, code = _cli(db, command, payload, *flags)
    assert code == 0, response["error"]
    return response["data"]


def test_alerts_follow_invoice_payment_and_loan_deletion(
    database: tuple[Path, sqlite3.Connection],
) -> None:
    db, conn = database
    account = _ok(
        db,
        "finance account create",
        {"context_id": "PF", "name": "Conta", "type": "CORRENTE", "initial_balance_cents": 100_000},
    )
    card = _ok(
        db,
        "finance card create",
        {
            "context_id": "PF",
            "name": "Cartão",
            "limit_total_cents": 30_000,
            "closing_day": 5,
            "due_day": 15,
        },
    )
    purchase_payload = {
        "card_id": card["id"],
        "description": "Compra",
        "total_cents": 10_000,
        "installments": 2,
        "purchase_date": "2026-12-03",
    }
    no_key, code = _cli(db, "finance card purchase create", purchase_payload)
    assert code == 2 and no_key["error"]["code"] == "VALIDATION_ERROR"
    purchase = _ok(
        db, "finance card purchase create", purchase_payload, "--idempotency-key", "test-purchase"
    )
    repeated = _ok(
        db, "finance card purchase create", purchase_payload, "--idempotency-key", "test-purchase"
    )
    assert purchase == repeated
    assert purchase["new_limit_available_cents"] == 20_000
    assert len(purchase["allocated_invoices"]) == 2
    invoice_id = purchase["allocated_invoices"][0]["invoice_id"]
    loan = _ok(
        db,
        "wealth loan create",
        {
            "context_id": "PF",
            "name": "Financiamento",
            "principal_cents": 30_000,
            "term_months": 3,
            "system": "SAC",
            "due_day": 17,
            "start_date": "2026-12-17",
            "rate_monthly_decimal": "0.01",
        },
    )
    ref = {"context_id": "PF", "reference_date": "2026-12-01"}
    actions = _ok(db, "agenda sync-alerts", ref)["actions"]
    assert {a["source_type"] for a in actions} == {"INVOICE", "LOAN"}
    assert {a["source_id"] for a in actions if a["source_id"].startswith(invoice_id)} == {
        f"{invoice_id}:d3",
        f"{invoice_id}:d0",
    }
    assert all(a["event"]["sync_status"] == "PENDENTE_SYNC" for a in actions)

    _ok(
        db,
        "finance card invoice pay",
        {
            "invoice_id": invoice_id,
            "account_id": account["id"],
            "paid_on": "2026-12-15",
        },
    )
    undo, code = _cli(db, "wealth loan delete", {"loan_id": loan["id"]})
    assert code == 6
    _ok(
        db,
        "wealth loan delete",
        {"loan_id": loan["id"]},
        "--confirm-token",
        undo["error"]["details"]["confirm_token"],
    )
    removals = _ok(db, "agenda sync-alerts", ref)["actions"]
    assert {a["source_type"] for a in removals} == {"INVOICE", "LOAN"}
    assert {a["action"] for a in removals} == {"DELETE_EXTERNAL"}
    assert [
        row["source_id"]
        for row in conn.execute(
            "SELECT source_id FROM calendar_events WHERE deleted_at IS NULL ORDER BY source_id"
        )
    ] == sorted(f"{purchase['allocated_invoices'][1]['invoice_id']}:d{d}" for d in (3, 0))


def test_cli_contract_types_privacy_and_main_module_handlers(
    database: tuple[Path, sqlite3.Connection],
) -> None:
    db, conn = database
    context = {"context_id": "PF"}
    for bad_cents in (1.5, "100", True):
        result, code = _cli(
            db,
            "finance account create",
            {**context, "name": "Inválida", "initial_balance_cents": bad_cents},
        )
        assert code == 2 and result["error"]["code"] == "VALIDATION_ERROR"
    got, code = _cli(db, "mail triage-batch", {"emails": [{"passphrase": "synthetic-value"}]})
    assert code == 10 and got["error"]["code"] == "SECURITY_ERROR"
    assert "synthetic-value" not in json.dumps(got)
    assert _ok(db, "finance forecast", {**context, "days": 30})["start_balance_cents"] == 0
    assert _ok(db, "finance report summary", context)["context_id"] == "PF"

    create = {
        **context,
        "asset_class": "ACOES",
        "ticker_or_name": "TEST3",
        "issuer": "Emissor Teste",
        "applied_on": "2026-12-01",
        "amount_cents": 25_000,
        "liquidity": "D+1",
        "reference_date": "2026-12-03",
    }
    wrong_rate, code = _cli(db, "wealth investment create", {**create, "rate_decimal": 0.1})
    assert code == 2 and wrong_rate["error"]["code"] == "VALIDATION_ERROR"
    _ok(db, "wealth investment create", create)
    research = _ok(db, "wealth investment research-payload", context)
    assert len(research) == 1
    assert set(research[0]) == {"ticker_or_name", "issuer", "asset_class", "indexer"}
    assert _ok(db, "wealth market sync", {"offline": True})["mode"] == "OFFLINE_FALLBACK"
    assert _ok(db, "wealth radar scan", context)["context_id"] == "PF"
    rule = _ok(
        db,
        "mail rules add",
        {
            "rule_type": "VIP_SENDER",
            "pattern": "contato@example.org",
            "target_category": "INFORMATIVO",
        },
    )
    assert _ok(db, "mail rules list", {})[0]["id"] == rule["id"]
    draft = _ok(
        db,
        "mail draft-send-preview",
        {"to": "contato@example.org", "subject": "Teste", "body": "Prévia de mensagem."},
    )
    assert draft["sent"] is False
    _ok(db, "mail rules delete", {"rule_id": rule["id"]})

    (db.parent / "import.csv").write_text(
        "description,due_date,amount_cents\nConta importada,2026-12-20,-10000\n", encoding="utf-8"
    )
    _ok(db, "finance import csv", {**context, "file_path": "import.csv"})
    staged = _ok(db, "staging list", context)
    assert len(staged) == 1
    assert conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 0
    approval = {"draft_id": staged[0]["id"]}
    confirm, code = _cli(db, "staging approve", approval, "--idempotency-key", "test-draft")
    assert code == 6
    approved = _ok(
        db,
        "staging approve",
        approval,
        "--idempotency-key",
        "test-draft",
        "--confirm-token",
        confirm["error"]["details"]["confirm_token"],
    )
    assert approved["status"] == "APROVADO"
    assert conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 1
    breakout, code = _cli(db, "finance import csv", {**context, "file_path": "../outside.csv"})
    assert code == 10 and breakout["error"]["code"] == "SECURITY_ERROR"


def test_cli_agenda_confirmation_and_reconcile_never_send_external(
    database: tuple[Path, sqlite3.Connection],
) -> None:
    db, conn = database
    payload = {
        "context_id": "PF",
        "title": "Reunião a confirmar",
        "start_at": "2026-12-03T10:00:00",
        "end_at": "2026-12-03T11:00:00",
        "attendees": ["contato@example.org"],
    }
    bypass, code = _cli(db, "agenda event create", {**payload, "source_type": "BILL"})
    assert code == 2 and bypass["error"]["code"] == "VALIDATION_ERROR"
    denied, code = _cli(db, "agenda event create", payload)
    assert code == 6 and denied["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == 0
    event = _ok(
        db,
        "agenda event create",
        payload,
        "--confirm-token",
        denied["error"]["details"]["confirm_token"],
    )
    pending = _ok(db, "agenda reconcile", {"external_events": []})
    assert pending["to_create_external"][0]["id"] == event["id"]
    assert pending["to_create_external"][0]["external_event_id"] is None


_GROUPS = {
    "finance account": "create list update delete",
    "finance transfer": "create delete",
    "finance bill": "create list update delete pay reschedule unpay",
    "finance card": "create list limit-update limit-status delete",
    "finance card purchase": "create list update delete",
    "finance card invoice": "list pay",
    "staging": "create list approve reject",
    "finance import": "ofx csv pdf",
    "finance": "forecast",
    "finance report": "summary",
    "wealth loan": "create list update delete simulate-amortization apply-amortization",
    "wealth investment": "create move list update delete summary research-payload",
    "wealth market": "sync",
    "wealth radar": "scan",
    "mail": "analyze triage-batch draft-send-preview",
    "mail rules": "add list delete",
    "agenda event": "create list update delete",
    "agenda": "reconcile sync-alerts briefing",
}


@pytest.mark.parametrize(
    "cmd", [f"{group} {op}" for group, ops in _GROUPS.items() for op in ops.split()]
)
def test_each_canonical_route_dispatches(cmd: str, tmp_path: Path) -> None:
    result, code = _cli(tmp_path / "pfo.db", cmd, {"unsupported_test_field": None})
    assert code == 2
    assert result["error"]["message"] == "Campo JSON não aceito para este comando."
