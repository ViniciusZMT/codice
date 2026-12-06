"""TC-028 and the accounting slice of the gold scenarios, with real bean-check."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from time import perf_counter_ns
from typing import Any

import pytest
from beancount import loader
from beancount.core import data

from pfo.accounting.beancount_exporter import export_beancount
from pfo.accounting.fixed_assets import (
    compute_asset_book_value_as_of,
    compute_asset_depreciation_for_month,
    create_fixed_asset,
    delete_fixed_asset,
    list_fixed_assets,
)
from pfo.accounting.reports import generate_balance_sheet, generate_cash_view, generate_dre
from pfo.cli import dispatch
from pfo.core.audit import list_audit
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.finance.accounts import create_account, create_transaction
from pfo.finance.bills import create_bill, pay_bill
from pfo.finance.cards import create_card, create_purchase, record_card_refund
from pfo.finance.fx import create_fx_transfer
from pfo.finance.goals import create_goal
from pfo.finance.instruments import reconcile_obligation_settlement
from pfo.finance.invoices import pay_invoice
from pfo.finance.reconcile import allocate_reconciliation, confirm_reconciliation
from pfo.finance.transfers import create_transfer
from pfo.storage.db import connect, get_db_revision, transaction
from pfo.storage.migrator import apply_migrations
from pfo.wealth.loans import create_loan

pytestmark = pytest.mark.integration
AS_OF = "2027-03-31"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
    return path


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(db_path)) as conn:
        yield conn


def _bank(
    conn: sqlite3.Connection, ctx: str, name: str, cents: int = 0, *, currency: str = "BRL"
) -> str:
    return str(
        create_account(
            conn,
            context_id=ctx,
            name=name,
            initial_balance_cents=cents,
            currency=currency,
        )["id"]
    )


def _loan(conn: sqlite3.Connection, ctx: str = "PJ") -> str:
    return str(
        create_loan(
            conn,
            context_id=ctx,
            name="Equipamento",
            principal_cents=120_000,
            term_months=12,
            system="SAC",
            start_date="2027-03-15",
            due_day=15,
            rate_monthly_decimal="0.025",
        )["id"]
    )


def _gold_pj(conn: sqlite3.Connection) -> dict[str, Any]:
    bank = _bank(conn, "PJ", "Conta PJ interna")
    service = create_bill(
        conn,
        context_id="PJ",
        direction="RECEIVABLE",
        description="Prestação do serviço",
        amount_cents=100_000,
        due_date="2027-03-09",
        recognition_date="2027-02-10",
    )
    supplier = create_bill(
        conn,
        context_id="PJ",
        direction="PAYABLE",
        description="Fornecedor",
        amount_cents=24_000,
        due_date="2027-03-14",
        recognition_date="2027-02-18",
    )
    loan = _loan(conn)
    asset = create_fixed_asset(
        conn,
        context_id="PJ",
        name="Equipamento integralmente financiado",
        acquisition_date="2027-02-01",
        in_service_date="2027-02-01",
        cost_cents=120_000,
        useful_life_months=12,
        loan_id=loan,
    )
    service_payment = {
        "context_id": "PJ",
        "account_id": bank,
        "bill_id": service["id"],
    }
    reconcile_obligation_settlement(
        conn,
        **service_payment,
        amount_cents=100_000,
        occurred_on="2027-03-12",
        movement_type="REFUND",
        end_to_end_id="refund",
        reverses_end_to_end_id="wrong-pix",
    )
    reconcile_obligation_settlement(
        conn,
        **service_payment,
        amount_cents=102_000,
        occurred_on="2027-03-09",
        end_to_end_id="service-boleto",
        interest_cents=2000,
    )
    extra = reconcile_obligation_settlement(
        conn,
        **service_payment,
        amount_cents=100_000,
        occurred_on="2027-03-11",
        end_to_end_id="wrong-pix",
    )
    assert extra["transit_balance_cents"] == 0
    assert reconcile_obligation_settlement(
        conn,
        **service_payment,
        amount_cents=100_000,
        occurred_on="2027-03-11",
        end_to_end_id="wrong-pix",
    )["duplicate"]
    pay_bill(conn, bill_id=supplier["id"], account_id=bank, paid_on="2027-03-14")
    create_transaction(
        conn,
        account_id=bank,
        amount_cents=-13_000,
        occurred_on="2027-03-15",
        economic_event_type="LOAN_PAYMENT",
        loan_id=loan,
        principal_cents=10_000,
        interest_cents=3000,
    )
    return {"asset": asset, "bank": bank, "loan": loan, "bill": service["id"]}


def _gold_pf(conn: sqlite3.Connection) -> dict[str, Any]:
    brl = _bank(conn, "PF", "Conta PF interna", 100_000)
    usd = _bank(conn, "PF", "Exterior", currency="USD")
    fx = create_fx_transfer(
        conn,
        context_id="PF",
        source_account_id=brl,
        dest_account_id=usd,
        source_amount_cents=52_000,
        dest_amount_cents=10_000,
        iof_cents=800,
        fee_cents=200,
        source_date="2027-01-04",
        dest_date="2027-01-05",
    )
    create_goal(
        conn,
        context_id="PF",
        account_id=usd,
        name="Reserva",
        target_cents=8000,
        allocated_cents=8000,
    )
    create_transaction(
        conn,
        account_id=usd,
        amount_cents=-3000,
        occurred_on="2027-01-06",
        economic_event_type="OPEX",
    )
    for _ in range(2):
        create_transaction(
            conn,
            account_id=brl,
            amount_cents=-1500,
            occurred_on="2027-01-07",
            economic_event_type="OPEX",
        )
    card = create_card(
        conn,
        context_id="PF",
        name="Cartão privado",
        limit_total_cents=200_000,
        closing_day=15,
        due_day=25,
    )
    purchase = create_purchase(
        conn,
        card_id=card["id"],
        total_cents=10_001,
        installments_count=3,
        purchase_date="2027-01-08",
        description="Compra parcelada",
    )
    record_card_refund(
        conn,
        context_id="PF",
        purchase_id=purchase["id"],
        amount_cents=1000,
        refunded_on="2027-02-07",
    )
    invoice = conn.execute(
        "SELECT i.id,x.amount_cents FROM card_invoices i JOIN card_installments x ON x.invoice_id=i.id "
        "WHERE i.card_id=? ORDER BY i.due_date LIMIT 1",
        (card["id"],),
    ).fetchone()
    pay_invoice(
        conn,
        invoice_id=invoice["id"],
        account_id=brl,
        amount_cents=invoice["amount_cents"],
        paid_on="2027-01-25",
    )
    extra = _bank(conn, "PF", "Poupança")
    create_transfer(
        conn,
        from_account_id=brl,
        to_account_id=extra,
        amount_cents=500,
        occurred_on="2027-02-01",
    )
    return {
        "brl": brl,
        "usd": usd,
        "card": card["id"],
        "fx": fx,
        "invoice_paid": invoice["amount_cents"],
    }


def test_gold_pj_competencia_caixa_balanço_and_historical_cutoff(conn: sqlite3.Connection) -> None:
    fixture = _gold_pj(conn)
    book_value = compute_asset_book_value_as_of(fixture["asset"], AS_OF)
    assert book_value == {
        "cost_cents": 120_000,
        "accumulated_depreciation_cents": 20_000,
        "net_book_value_cents": 100_000,
    }
    dre = generate_dre(conn, context_id="PJ", start_month="2027-02", end_month="2027-03")
    feb, mar = dre["monthly"]
    assert (feb["revenue_cents"], feb["opex_cents"], feb["depreciation_cents"]) == (
        100_000,
        24_000,
        10_000,
    )
    assert feb["net_income_cents"] == 66_000
    assert (mar["revenue_cents"], mar["opex_cents"], mar["depreciation_cents"]) == (0, 0, 10_000)
    assert (mar["financial_income_cents"], mar["financial_expense_cents"]) == (2_000, 3_000)
    assert mar["net_income_cents"] == -11_000
    assert dre["accrual_coverage"] == {
        "total_facts": 4,
        "explicit_count": 2,
        "fallback_count": 2,
        "explicit_percent": "50.00",
    }
    cash = generate_cash_view(conn, context_id="PJ", start_date="2027-03-01", end_date=AS_OF)
    assert (cash["inflows_cents"], cash["outflows_cents"], cash["net_cash_flow_cents"]) == (
        202_000,
        137_000,
        65_000,
    )
    assert (
        cash["transit_inflows_cents"],
        cash["transit_outflows_cents"],
        cash["transit_net_cents"],
    ) == (100_000, 100_000, 0)
    balance = generate_balance_sheet(conn, context_id="PJ", as_of_date=AS_OF)
    assert balance["loan_principal_outstanding_cents"] == 110_000
    assert balance["fixed_assets_net_cents"] == 100_000
    assert (balance["accounts_receivable_cents"], balance["accounts_payable_cents"]) == (0, 0)
    assert (
        balance["equity_cents"]
        == balance["total_assets_cents"] - balance["total_liabilities_cents"]
        == 55_000
    )
    previous = generate_balance_sheet(conn, context_id="PJ", as_of_date="2027-02-28")
    assert (previous["accounts_receivable_cents"], previous["accounts_payable_cents"]) == (
        100_000,
        24_000,
    )
    assert previous["loan_principal_outstanding_cents"] == 120_000
    assert previous["fixed_assets_net_cents"] == 110_000


def test_pf_excludes_credit_limit_and_goals_has_native_cash_and_fx_fees(
    conn: sqlite3.Connection,
) -> None:
    pf = _gold_pf(conn)
    balance = generate_balance_sheet(conn, context_id="PF", as_of_date=AS_OF)
    assert set(balance["excluded_from_balance_sheet"]) == {"credit_card_limits", "savings_goals"}
    assert balance["by_currency"]["USD"]["cash_cents"] == 7000
    assert balance["by_currency"]["USD"]["equity_cents"] == 7000
    assert balance["card_payables_cents"] == 10_001 - pf["invoice_paid"] - 1000
    assert balance["cash_cents"] == 100_000 - 53_000 - 3000 - pf["invoice_paid"]
    transit = generate_balance_sheet(conn, context_id="PF", as_of_date="2027-01-04")
    assert transit["transit_assets_cents"] == 52_000
    assert transit["cash_cents"] == 47_000
    cash = generate_cash_view(conn, context_id="PF", start_date="2027-01-01", end_date=AS_OF)
    assert cash["by_currency"]["USD"]["transfers_net_cents"] == 10_000
    assert cash["by_currency"]["USD"]["net_cash_flow_cents"] == 7000
    assert cash["transfers_net_cents"] == -53_000
    with pytest.raises(PfoError) as denied:
        generate_dre(conn, context_id="PF", start_month="2027-02", end_month="2027-03")
    assert denied.value.code == "VALIDATION_ERROR"


def test_separate_gold_books_are_independently_checked_by_real_beancount(
    conn: sqlite3.Connection,
    db_path: Path,
) -> None:
    _gold_pj(conn)
    _gold_pf(conn)
    before = get_db_revision(conn)
    pj = export_beancount(conn, context_id="PJ", as_of_date=AS_OF)
    pf = export_beancount(conn, context_id="PF", as_of_date=AS_OF)
    assert pj["validated"] and pf["validated"]
    assert pj["validation_errors"] == pf["validation_errors"] == 0
    assert "2027-04-01 balance" in pj["content"] and "2027-04-01 balance" in pf["content"]
    assert "650.00 BRL" in pj["content"] and "70.00 USD" in pf["content"]
    assert '"PFO - PJ"' in pj["content"] and '"PFO - PF"' not in pj["content"]
    assert '"PFO - PF"' in pf["content"] and '"PFO - PJ"' not in pf["content"]
    assert "StatementTransit" in pj["content"] and "Liabilities:Loans" in pj["content"]
    assert "Depreciação linear" in pj["content"] and "Assets:Fixed" in pj["content"]
    assert "FXTransit" not in pj["content"] and "USD" not in pj["content"]
    assert "@ 5.20 BRL" in pf["content"] and "Expenses:FXFees" in pf["content"]
    assert "Liabilities:CreditCards" in pf["content"] and "Estorno de cartão" in pf["content"]
    assert "StatementTransit" not in pf["content"] and "Depreciação linear" not in pf["content"]
    assert _book_balance(pj["content"], "Income:Operations") == Decimal("-1000.00")
    assert _book_balance(pj["content"], "Expenses:Operations") == Decimal("240.00")
    assert _book_balance(pj["content"], "Income:Interest") == Decimal("-20.00")
    assert _book_balance(pj["content"], "Expenses:Financial") == Decimal("30.00")
    assert _book_balance(pj["content"], "Expenses:Depreciation") == Decimal("200.00")
    assert _book_balance(pj["content"], "Liabilities:Loans") == Decimal("-1100.00")
    assert _book_balance(pj["content"], "Liabilities:StatementTransit") == 0
    assert _book_balance(pf["content"], "Expenses:FXFees") == Decimal("10.00")
    for ctx, expected in (("PJ", pj), ("PF", pf)):
        filename = f"gold-{ctx}.beancount"
        data = export_beancount(conn, context_id=ctx, as_of_date=AS_OF, output_path=filename)
        path = db_path.parent / filename
        assert data["output_path"] == str(path)
        assert path.read_text(encoding="utf-8") == expected["content"]
        completed = subprocess.run(
            ["uv", "run", "bean-check", str(path)],
            capture_output=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        print(
            f"bean-check {ctx}: exit={completed.returncode}; stdout={completed.stdout!r}; stderr={completed.stderr!r}"
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stderr == ""
    assert get_db_revision(conn) == before


def _book_balance(content: str, prefix: str) -> Decimal:
    entries, errors, _ = loader.load_string(content)
    assert not errors
    return sum(
        (
            p.units.number
            for entry in entries
            if isinstance(entry, data.Transaction)
            for p in entry.postings
            if p.account.startswith(prefix) and p.units.currency == "BRL"
        ),
        Decimal(0),
    )


def test_expense_once_with_reconciled_card_payment_and_later_refund(
    conn: sqlite3.Connection,
) -> None:
    bank = _bank(conn, "PJ", "Banco")
    card = create_card(
        conn,
        context_id="PJ",
        name="Cartão",
        limit_total_cents=80_000,
        closing_day=15,
        due_day=25,
    )
    purchase = create_purchase(
        conn,
        card_id=card["id"],
        total_cents=10_001,
        installments_count=1,
        purchase_date="2027-02-28",
        description="Compra de fevereiro",
    )
    invoice = conn.execute(
        "SELECT id FROM card_invoices WHERE card_id = ?", (card["id"],)
    ).fetchone()[0]
    record_card_refund(
        conn,
        context_id="PJ",
        purchase_id=purchase["id"],
        amount_cents=1000,
        refunded_on="2027-03-07",
    )
    paid = create_transaction(
        conn,
        account_id=bank,
        amount_cents=-4000,
        occurred_on="2027-03-09",
        economic_event_type="OPEX",
    )
    proposed = allocate_reconciliation(
        conn,
        context_id="PJ",
        allocations=[
            {
                "movement_id": paid["id"],
                "target_type": "INVOICE",
                "target_id": invoice,
                "amount_cents": 4000,
            }
        ],
    )
    ids = [proposed["allocations"][0]["id"]]
    with pytest.raises(PfoError) as challenge:
        confirm_reconciliation(conn, context_id="PJ", allocation_ids=ids)
    confirm_reconciliation(
        conn,
        context_id="PJ",
        allocation_ids=ids,
        confirm_token=challenge.value.details["confirm_token"],
    )
    dre = generate_dre(conn, context_id="PJ", start_month="2027-02", end_month="2027-03")
    assert [line["opex_cents"] for line in dre["monthly"]] == [10_001, -1000]
    balance = generate_balance_sheet(conn, context_id="PJ", as_of_date=AS_OF)
    assert balance["card_payables_cents"] == 5001
    exported = export_beancount(conn, context_id="PJ", as_of_date=AS_OF)["content"]
    assert _book_balance(exported, "Expenses:Operations") == Decimal("90.01")
    assert _book_balance(exported, "Liabilities:CreditCards") == Decimal("-50.01")


def test_fx_repeat_ratio_uses_total_price_and_asserts_interim_legs(
    conn: sqlite3.Connection,
) -> None:
    brl = _bank(conn, "PF", "BRL", 500)
    eur = _bank(conn, "PF", "EUR", currency="EUR")
    create_fx_transfer(
        conn,
        context_id="PF",
        source_account_id=brl,
        dest_account_id=eur,
        source_amount_cents=100,
        dest_amount_cents=300,
        source_date="2027-03-01",
        dest_date="2027-03-03",
    )
    partial = export_beancount(conn, context_id="PF", as_of_date="2027-03-02")
    assert "1.00 BRL" in partial["content"]
    assert "0.00 EUR" in partial["content"] and "2027-03-03 balance" in partial["content"]
    finished = export_beancount(conn, context_id="PF", as_of_date="2027-03-03")
    assert "3.00 EUR @@ 1.00 BRL" in finished["content"]
    assert "2027-03-04 balance" in finished["content"]


def test_fixed_asset_rounding_cap_scope_and_atomic_revision(conn: sqlite3.Connection) -> None:
    initial = get_db_revision(conn)
    asset = create_fixed_asset(
        conn,
        context_id="PJ",
        name="Ativo",
        acquisition_date="2027-01-25",
        in_service_date="2027-02-07",
        cost_cents=1000,
        useful_life_months=3,
    )
    assert asset["monthly_depreciation_cents"] == 333
    assert get_db_revision(conn) == initial + 1
    assert [compute_asset_depreciation_for_month(asset, f"2027-0{m}") for m in range(1, 6)] == [
        0,
        333,
        333,
        334,
        0,
    ]
    assert compute_asset_book_value_as_of(asset, "2027-01-24")["cost_cents"] == 0
    assert (
        compute_asset_book_value_as_of(asset, "2027-02-06")["accumulated_depreciation_cents"] == 0
    )
    assert compute_asset_book_value_as_of(asset, "2027-05-01")["net_book_value_cents"] == 0
    with pytest.raises(PfoError) as wrong:
        delete_fixed_asset(conn, context_id="PF", asset_id=asset["id"])
    assert wrong.value.code == "NOT_FOUND"
    assert list_fixed_assets(conn, context_id="PF") == []
    assert delete_fixed_asset(conn, context_id="PJ", asset_id=asset["id"])["deleted"]
    assert list_fixed_assets(conn, context_id="PJ") == []
    assert get_db_revision(conn) == initial + 2
    assert [log["action"] for log in list_audit(conn, entity_id=asset["id"])] == [
        "SOFT_DELETE",
        "CREATE",
    ]


def test_category_mapping_end_of_month_and_as_of_differ_from_cash(conn: sqlite3.Connection) -> None:
    bank = _bank(conn, "PJ", "Caixa")
    conn.executemany(
        "INSERT INTO accounting_category_map (category, accounting_type) VALUES (?, ?)",
        [
            ("SERVICO", "REVENUE"),
            ("DEDUCAO", "DEDUCTION"),
            ("IMOBILIZADO", "ASSET"),
            ("OPERACAO", "OPEX"),
        ],
    )
    create_bill(
        conn,
        context_id="PJ",
        direction="PAYABLE",
        description="Não é OPEX",
        amount_cents=2000,
        category="IMOBILIZADO",
        due_date=AS_OF,
    )
    create_transaction(
        conn,
        account_id=bank,
        amount_cents=9000,
        category="SERVICO",
        recognition_date=AS_OF,
        occurred_on="2027-04-01",
    )
    create_transaction(
        conn,
        account_id=bank,
        amount_cents=-500,
        category="DEDUCAO",
        occurred_on=AS_OF,
    )
    create_transaction(
        conn,
        account_id=bank,
        amount_cents=-120,
        category="OPERACAO",
        occurred_on=AS_OF,
        economic_event_type="OPEX",
        interest_cents=20,
    )
    dre = generate_dre(conn, context_id="PJ", start_month="2027-03", end_month="2027-03")
    assert dre["revenue_cents"] == 9000
    assert dre["deductions_cents"] == 500
    assert dre["opex_cents"] == 100 and dre["financial_expense_cents"] == 20
    assert dre["net_income_cents"] == 8380
    assert (
        generate_cash_view(conn, context_id="PJ", start_date="2027-03-01", end_date=AS_OF)[
            "net_cash_flow_cents"
        ]
        == -620
    )
    content = export_beancount(conn, context_id="PJ", as_of_date=AS_OF)["content"]
    assert "Competência de movimento direto" in content
    assert "2027-04-01 balance" in content


def test_export_rejects_outside_path_symlink_and_overwrite(
    conn: sqlite3.Connection,
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = db_path.parent / "must-not-overwrite.beancount"
    output.write_text("original", encoding="utf-8")
    with pytest.raises(PfoError, match="já existe"):
        export_beancount(conn, context_id="PF", as_of_date=AS_OF, output_path=output)
    assert output.read_text(encoding="utf-8") == "original"
    outside = db_path.parent.parent / "blocked.beancount"
    with pytest.raises(PfoError) as escaped:
        export_beancount(conn, context_id="PF", as_of_date=AS_OF, output_path=outside)
    assert escaped.value.code == "SECURITY_ERROR" and not outside.exists()

    link = db_path.parent / "linked.beancount"
    # Windows hosts without symlink privilege still exercise the fail-closed path.
    try:
        link.symlink_to(output)
    except OSError:
        real = Path.is_symlink

        def fake(path: Path) -> bool:
            return path == link or real(path)

        monkeypatch.setattr(Path, "is_symlink", fake)
    with pytest.raises(PfoError) as rejected:
        export_beancount(conn, context_id="PF", as_of_date=AS_OF, output_path=link)
    assert rejected.value.code == "SECURITY_ERROR"
    assert output.read_text(encoding="utf-8") == "original"


def test_all_accounting_cli_routes(db_path: Path) -> None:
    def command(tokens: list[str], payload: dict[str, Any]) -> Any:
        env, status = dispatch(
            ["accounting", *tokens, "--db", str(db_path), "--json", json.dumps(payload)]
        )
        assert status == 0, env.error
        assert env.contract_version == "5.0"
        return env.data

    inputs = {
        "context_id": "PJ",
        "name": "Máquina",
        "acquisition_date": "2027-01-15",
        "in_service_date": "2027-01-15",
        "cost_cents": 2000,
        "useful_life_months": 2,
    }
    ctx = {"context_id": "PJ"}
    asset = command(["fixed-asset", "create"], inputs)
    assert command(["fixed-asset", "list"], ctx)[0]["id"] == asset["id"]
    assert (
        command(["cash-view"], {**ctx, "start_date": "2027-01-01", "end_date": AS_OF})[
            "net_cash_flow_cents"
        ]
        == 0
    )
    assert (
        command(["dre"], {**ctx, "start_month": "2027-01", "end_month": "2027-01"})[
            "net_income_cents"
        ]
        == -1000
    )
    assert command(["balance-sheet"], {**ctx, "as_of_date": AS_OF})["fixed_assets_net_cents"] == 0
    assert (
        "Depreciação linear"
        in command(["export-beancount"], {**ctx, "as_of_date": AS_OF})["content"]
    )
    assert command(
        ["export-beancount"], {**ctx, "as_of_date": AS_OF, "output_path": "cli.beancount"}
    )["validated"]
    assert (db_path.parent / "cli.beancount").is_file()
    assert command(["fixed-asset", "delete"], {**ctx, "asset_id": asset["id"]})["deleted"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("cost_cents", 1.5),
        ("useful_life_months", 0),
        ("in_service_date", "2026-12-31"),
        ("monthly_depreciation_cents", 1001),
    ],
)
def test_fixed_asset_validation(conn: sqlite3.Connection, field: str, value: Any) -> None:
    params = {
        "context_id": "PJ",
        "name": "Ativo",
        "acquisition_date": "2027-01-01",
        "in_service_date": "2027-01-01",
        "cost_cents": 1000,
        "useful_life_months": 12,
    }
    with pytest.raises(PfoError) as bad:
        create_fixed_asset(conn, **{**params, field: value})
    assert bad.value.code == "VALIDATION_ERROR"


def test_fixed_asset_cannot_link_cross_context_loan(conn: sqlite3.Connection) -> None:
    with pytest.raises(PfoError) as missing:
        create_fixed_asset(
            conn,
            context_id="PF",
            name="Ativo",
            acquisition_date="2027-01-01",
            in_service_date="2027-01-01",
            cost_cents=1000,
            useful_life_months=1,
            loan_id=_loan(conn),
        )
    assert missing.value.code == "NOT_FOUND"


def test_nfr018_dre_annual_10000_movements_under_2500ms(conn: sqlite3.Connection) -> None:
    bank = _bank(conn, "PJ", "Benchmark")
    rows = [
        (
            f"bench-{i}",
            bank,
            "REVENUE" if i % 2 == 0 else "OPEX",
            200 if i % 2 == 0 else -125,
            f"2027-{i % 12 + 1:02d}-{i % 28 + 1:02d}",
        )
        for i in range(10_000)
    ]
    with transaction(conn, immediate=True):
        conn.executemany(
            """
            INSERT INTO transactions (id, context_id, account_id, economic_event_type,
                amount_cents, occurred_on, created_at)
            VALUES (?, 'PJ', ?, ?, ?, ?, '2027-01-01T00:00:00Z')
            """,
            rows,
        )
    begin = perf_counter_ns()
    dre = generate_dre(conn, context_id="PJ", start_month="2027-01", end_month="2027-12")
    elapsed = perf_counter_ns() - begin
    print(f"DRE anual / 10.000 lançamentos: {elapsed // 1_000_000} ms")
    assert elapsed < 2_500_000_000
    assert (dre["revenue_cents"], dre["opex_cents"], dre["net_income_cents"]) == (
        1_000_000,
        625_000,
        375_000,
    )
    assert len(dre["monthly"]) == 12
