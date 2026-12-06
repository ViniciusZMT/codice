"""Unit & benchmark tests for T-015: Spending Radar & Micro-Leaks (FR-023, BR-018, TC-010, AC-023, NFR-012)."""

from __future__ import annotations

import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from pfo.core.audit import new_id
from pfo.core.clock import now_utc_iso
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.finance.accounts import create_account
from pfo.finance.bills import create_bill, pay_bill
from pfo.finance.cards import create_card, create_purchase
from pfo.storage.db import connect, transaction
from pfo.storage.migrator import apply_migrations
from pfo.wealth.radar import (
    is_finite_installment_description,
    normalize_merchant_description,
    scan_spending_radar,
)


def _assert_no_floats(obj: Any, path: str = "root") -> None:
    """Recursively assert that no float exists anywhere in a monetary/radar payload."""
    assert not isinstance(obj, float), f"Float proibido encontrado em {path}: {obj!r}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_floats(item, f"{path}[{idx}]")


def _insert_tx(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    account_id: str,
    description: str,
    category: str,
    amount_cents: int,
    occurred_on: str,
    transfer_group_id: str | None = None,
    invoice_id: str | None = None,
    bill_id: str | None = None,
    deleted_at: str | None = None,
) -> str:
    tx_id = new_id("tx")
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        conn.execute(
            """
            INSERT INTO transactions
                (id, context_id, account_id, bill_id, invoice_id, transfer_group_id,
                 transfer_nature, description, category, amount_cents, occurred_on,
                 deleted_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
            """,
            (
                tx_id,
                context_id,
                account_id,
                bill_id,
                invoice_id,
                transfer_group_id,
                description,
                category,
                amount_cents,
                occurred_on,
                deleted_at,
                now,
            ),
        )
    return tx_id


@pytest.mark.unit
def test_tc010_ignores_finite_installments_and_flags_silent_price_hike(tmp_path: Path) -> None:
    """TC-010 (FR-023, BR-018, AC-023): Ignore 10x purchase completely and flag +25.06% hike."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")
        acc = create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=500_000)
        card = create_card(
            conn,
            context_id="PF",
            name="Cartão Black",
            limit_total_cents=1_000_000,
            closing_day=5,
            due_day=12,
        )

        # Finite installment purchase on credit card: 10x of R$ 250,00 (250_000 total, 10 x 25_000)
        purchase = create_purchase(
            conn,
            card_id=card["id"],
            description="Notebook Pro",
            category="ELETRONICOS",
            total_cents=250_000,
            installments_count=10,
            purchase_date="2026-01-10",
        )
        assert len(purchase["installments"]) == 10
        assert all(inst["amount_cents"] == 25_000 for inst in purchase["installments"])

        # Additional finite installment description patterns in ledger transactions
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="TV OLED 01/10",
            category="ELETRONICOS",
            amount_cents=-25_000,
            occurred_on="2026-01-15",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="TV OLED 02/10",
            category="ELETRONICOS",
            amount_cents=-25_000,
            occurred_on="2026-02-15",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Sofá Parcela 3 de 12",
            category="CASA",
            amount_cents=-18_000,
            occurred_on="2026-02-20",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Geladeira 10x",
            category="CASA",
            amount_cents=-30_000,
            occurred_on="2026-02-22",
        )

        # Subscription with silent price hike: R$ 39,90 -> R$ 49,90 (+25.06%)
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Streaming Plus 01/2026",
            category="ASSINATURAS",
            amount_cents=-3990,
            occurred_on="2026-01-12",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Streaming Plus 02/2026",
            category="ASSINATURAS",
            amount_cents=-4990,
            occurred_on="2026-02-12",
        )

        result = scan_spending_radar(
            conn,
            context_id="PF",
            reference_date=date(2026, 3, 1),
        )
        _assert_no_floats(result)

        # Strictly excluded all finite installments (1 card 10x + 4 description patterns = 5)
        assert result["excluded_finite_installments_count"] == 5

        # Zero alerts referencing any finite installment
        all_alerts_text = str(
            [
                result["silent_price_hikes"],
                result["uncatalogued_recurrences"],
                result["micro_leaks"],
                result["category_spikes"],
            ]
        ).lower()
        for forbidden in ("notebook", "tv oled", "sofá", "geladeira"):
            assert forbidden not in all_alerts_text

        # Silent price hike detected with exact Decimal percentage "+25.06%"
        assert len(result["silent_price_hikes"]) == 1
        hike = result["silent_price_hikes"][0]
        assert hike["merchant"] == "streaming plus"
        assert hike["previous_cents"] == 3990
        assert hike["current_cents"] == 4990
        assert hike["increase_cents"] == 1000
        assert hike["increase_percent"] == "25.06"
        assert hike["occurrences"] == 2
        assert result["total_alerts"] == 1
    finally:
        conn.close()


@pytest.mark.unit
def test_uncatalogued_recurrences_and_catalogued_bill_exclusion(tmp_path: Path) -> None:
    """Detector 2: flags uncatalogued recurring charges <= 15% variation, skips catalogued bills."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")
        acc = create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=500_000)

        # Uncatalogued recurrence (3 distinct months, 3.34% variation <= 15%)
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Cloud Backup #101",
            category="SERVICOS",
            amount_cents=-2990,
            occurred_on="2026-01-05",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Cloud Backup #102",
            category="SERVICOS",
            amount_cents=-3090,
            occurred_on="2026-02-05",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Cloud Backup #103",
            category="SERVICOS",
            amount_cents=-2990,
            occurred_on="2026-03-05",
        )

        # Exact 15.00% variation boundary -> SHOULD be detected
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Academia Fit",
            category="SAUDE",
            amount_cents=-10_000,
            occurred_on="2026-01-10",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Academia Fit",
            category="SAUDE",
            amount_cents=-11_500,
            occurred_on="2026-02-10",
        )

        # 15.01% variation -> SHOULD NOT be detected as stable uncatalogued recurrence
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Serviço Variável",
            category="OUTROS",
            amount_cents=-10_000,
            occurred_on="2026-01-10",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Serviço Variável",
            category="OUTROS",
            amount_cents=-11_501,
            occurred_on="2026-02-10",
        )

        # Same month only (not >= 2 distinct months) -> SHOULD NOT be flagged
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Farmácia Central",
            category="SAUDE",
            amount_cents=-6500,
            occurred_on="2026-03-01",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Farmácia Central",
            category="SAUDE",
            amount_cents=-6500,
            occurred_on="2026-03-15",
        )

        # Catalogued recurring bills (recurrence_rule='MONTHLY') -> MUST NOT be flagged as uncatalogued
        for due in ("2026-01-20", "2026-02-20", "2026-03-20"):
            create_bill(
                conn,
                context_id="PF",
                direction="PAYABLE",
                description="Internet Fibra",
                category="UTILIDADES",
                amount_cents=9990,
                due_date=due,
                recurrence_rule="MONTHLY",
                reference_date=date(2026, 3, 25),
            )

        result = scan_spending_radar(
            conn,
            context_id="PF",
            reference_date=date(2026, 3, 25),
        )
        _assert_no_floats(result)

        merchants = {r["merchant"]: r for r in result["uncatalogued_recurrences"]}
        assert "cloud backup" in merchants
        assert merchants["cloud backup"]["months_count"] == 3
        assert merchants["cloud backup"]["variation_percent"] == "3.34"
        assert "academia fit" in merchants
        assert merchants["academia fit"]["variation_percent"] == "15.00"
        assert "serviço variável" not in merchants
        assert "farmácia central" not in merchants
        assert "internet fibra" not in merchants
    finally:
        conn.close()


@pytest.mark.unit
def test_micro_leaks_by_merchant_and_category(tmp_path: Path) -> None:
    """Detector 3: accumulates micro-expenses <= threshold with count >= micro_min_count."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")
        acc = create_account(conn, context_id="PF", name="Conta PF", initial_balance_cents=500_000)

        # 6 identical micro-expenses at same merchant (R$ 15,00 each -> R$ 90,00)
        for day in range(1, 7):
            _insert_tx(
                conn,
                context_id="PF",
                account_id=acc["id"],
                description="Café da Esquina",
                category="ALIMENTACAO",
                amount_cents=-1500,
                occurred_on=f"2026-03-{day:02d}",
            )

        # 5 distinct delivery merchants <= R$ 50,00 in same category -> category-level micro-leak
        for idx in range(1, 6):
            _insert_tx(
                conn,
                context_id="PF",
                account_id=acc["id"],
                description=f"Lanchonete Express {idx}",
                category="DELIVERY",
                amount_cents=-2500,
                occurred_on=f"2026-03-{idx + 10:02d}",
            )

        # 5 expenses ABOVE threshold (R$ 50,01 = 5001) -> MUST NOT trigger micro_leaks
        for day in range(1, 6):
            _insert_tx(
                conn,
                context_id="PF",
                account_id=acc["id"],
                description="Almoço Executivo",
                category="RESTAURANTE",
                amount_cents=-5001,
                occurred_on=f"2026-03-{day + 15:02d}",
            )

        # Only 4 micro-expenses (< 5) -> MUST NOT trigger micro_leaks
        for day in range(1, 5):
            _insert_tx(
                conn,
                context_id="PF",
                account_id=acc["id"],
                description="Estacionamento",
                category="TRANSPORTE",
                amount_cents=-1000,
                occurred_on=f"2026-03-{day + 20:02d}",
            )

        result = scan_spending_radar(
            conn,
            context_id="PF",
            micro_threshold_cents=5000,
            micro_min_count=5,
            reference_date=date(2026, 3, 30),
        )
        _assert_no_floats(result)

        leaks = result["micro_leaks"]
        assert len(leaks) == 2

        by_cat = {item["category"]: item for item in leaks}
        assert by_cat["ALIMENTACAO"]["merchant"] == "café da esquina"
        assert by_cat["ALIMENTACAO"]["count"] == 6
        assert by_cat["ALIMENTACAO"]["total_cents"] == 9000
        assert by_cat["ALIMENTACAO"]["total_brl"] == "R$ 90,00"
        assert by_cat["ALIMENTACAO"]["average_cents"] == 1500

        assert by_cat["DELIVERY"]["group_by"] == "category"
        assert by_cat["DELIVERY"]["count"] == 5
        assert by_cat["DELIVERY"]["total_cents"] == 12_500
        assert by_cat["DELIVERY"]["total_brl"] == "R$ 125,00"
        assert by_cat["DELIVERY"]["average_cents"] == 2500
    finally:
        conn.close()


@pytest.mark.unit
def test_category_spikes_exact_decimal_threshold(tmp_path: Path) -> None:
    """Detector 4: latest month >= 1.5x average of previous months using exact Decimal."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")
        acc = create_account(
            conn, context_id="PF", name="Conta PF", initial_balance_cents=2_000_000
        )

        # LAZER: Jan 100_000, Feb 100_000, Mar 180_000 -> 1.80x (+80.00%) -> SPIKE
        for dt, amt in (
            ("2026-01-15", -100_000),
            ("2026-02-15", -100_000),
            ("2026-03-15", -180_000),
        ):
            _insert_tx(
                conn,
                context_id="PF",
                account_id=acc["id"],
                description=f"Show {dt}",
                category="LAZER",
                amount_cents=amt,
                occurred_on=dt,
            )

        # TRANSPORTE: exact 1.50x boundary -> SPIKE
        for dt, amt in (
            ("2026-01-10", -100_000),
            ("2026-02-10", -100_000),
            ("2026-03-10", -150_000),
        ):
            _insert_tx(
                conn,
                context_id="PF",
                account_id=acc["id"],
                description=f"Combustível {dt}",
                category="TRANSPORTE",
                amount_cents=amt,
                occurred_on=dt,
            )

        # MORADIA: 1.49999x (just below 1.5x) -> NO SPIKE
        for dt, amt in (
            ("2026-01-05", -100_000),
            ("2026-02-05", -100_000),
            ("2026-03-05", -149_999),
        ):
            _insert_tx(
                conn,
                context_id="PF",
                account_id=acc["id"],
                description=f"Condomínio {dt}",
                category="MORADIA",
                amount_cents=amt,
                occurred_on=dt,
            )

        # EDUCACAO: only 1 month of history -> NO SPIKE
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc["id"],
            description="Curso Especial",
            category="EDUCACAO",
            amount_cents=-500_000,
            occurred_on="2026-03-20",
        )

        result = scan_spending_radar(
            conn,
            context_id="PF",
            reference_date=date(2026, 3, 31),
        )
        _assert_no_floats(result)

        spikes = {s["category"]: s for s in result["category_spikes"]}
        assert set(spikes.keys()) == {"LAZER", "TRANSPORTE"}
        assert spikes["LAZER"]["spike_ratio"] == "1.80"
        assert spikes["LAZER"]["increase_percent"] == "80.00"
        assert spikes["LAZER"]["latest_cents"] == 180_000
        assert spikes["LAZER"]["previous_average_cents"] == 100_000
        assert spikes["TRANSPORTE"]["spike_ratio"] == "1.50"
        assert spikes["TRANSPORTE"]["increase_percent"] == "50.00"
    finally:
        conn.close()


@pytest.mark.unit
def test_context_isolation_soft_delete_and_bill_deduplication(tmp_path: Path) -> None:
    """Enforces BR-001/BR-011 context isolation, soft-deletes, transfer/invoice exclusion, and no bill double-count."""
    conn = connect(tmp_path / "pfo.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        # Inactive context MUST fail with CONTEXT_INACTIVE
        with pytest.raises(PfoError) as exc_ctx:
            scan_spending_radar(conn, context_id="PJ", reference_date=date(2026, 3, 31))
        assert exc_ctx.value.code == "CONTEXT_INACTIVE"

        # Activate both PF and PJ
        init_system(conn, contexts=["PF", "PJ"], timezone="America/Sao_Paulo")
        acc_pf = create_account(
            conn, context_id="PF", name="Conta PF", initial_balance_cents=500_000
        )
        acc_pj = create_account(
            conn, context_id="PJ", name="Conta PJ", initial_balance_cents=500_000
        )

        # PJ expense must not leak into PF
        _insert_tx(
            conn,
            context_id="PJ",
            account_id=acc_pj["id"],
            description="SaaS PJ",
            category="SOFTWARE",
            amount_cents=-10_000,
            occurred_on="2026-01-10",
        )
        _insert_tx(
            conn,
            context_id="PJ",
            account_id=acc_pj["id"],
            description="SaaS PJ",
            category="SOFTWARE",
            amount_cents=-20_000,
            occurred_on="2026-02-10",
        )

        # PF ignored records: transfer, invoice payment, credit, soft-deleted
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc_pf["id"],
            description="Transferência",
            category="TRANSFERENCIA",
            amount_cents=-50_000,
            occurred_on="2026-03-01",
            transfer_group_id="trf_001",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc_pf["id"],
            description="Pagamento Fatura",
            category="CARTAO",
            amount_cents=-80_000,
            occurred_on="2026-03-05",
            invoice_id="inv_001",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc_pf["id"],
            description="Salário",
            category="RECEITA",
            amount_cents=500_000,
            occurred_on="2026-03-05",
        )
        _insert_tx(
            conn,
            context_id="PF",
            account_id=acc_pf["id"],
            description="Excluída",
            category="OUTROS",
            amount_cents=-15_000,
            occurred_on="2026-03-06",
            deleted_at=now_utc_iso(),
        )

        # Paid bill: creates BOTH bills row and linked transaction row -> must count as 1 record!
        bill = create_bill(
            conn,
            context_id="PF",
            direction="PAYABLE",
            description="Energia Elétrica",
            category="UTILIDADES",
            amount_cents=22_000,
            due_date="2026-03-10",
            reference_date=date(2026, 3, 10),
        )
        pay_bill(
            conn,
            bill_id=bill["id"],
            account_id=acc_pf["id"],
            paid_on="2026-03-10",
            reference_date=date(2026, 3, 10),
        )

        # À vista card purchase (installments_count == 1) -> counted as 1 record
        card = create_card(
            conn,
            context_id="PF",
            name="Card PF",
            limit_total_cents=500_000,
            closing_day=5,
            due_day=12,
        )
        create_purchase(
            conn,
            card_id=card["id"],
            description="Livraria Cultura",
            category="EDUCACAO",
            total_cents=8900,
            installments_count=1,
            purchase_date="2026-03-12",
        )

        pf_result = scan_spending_radar(conn, context_id="PF", reference_date=date(2026, 3, 31))
        assert pf_result["records_analyzed"] == 2
        assert pf_result["total_alerts"] == 0

        pj_result = scan_spending_radar(conn, context_id="PJ", reference_date=date(2026, 3, 31))
        assert pj_result["records_analyzed"] == 2
        assert len(pj_result["silent_price_hikes"]) == 1
        assert pj_result["silent_price_hikes"][0]["merchant"] == "saas pj"
    finally:
        conn.close()


@pytest.mark.unit
def test_description_helpers() -> None:
    """Verify installment pattern matching and merchant normalization edge cases."""
    assert is_finite_installment_description("Notebook 1/10") is True
    assert is_finite_installment_description("TV OLED 03/12") is True
    assert is_finite_installment_description("Celular Parcela 2 de 12") is True
    assert is_finite_installment_description("Sofá parc. 5 de 10") is True
    assert is_finite_installment_description("Geladeira 10x") is True
    assert is_finite_installment_description("Compra 2X sem juros") is True

    # Must NOT produce false positives on dates, month/year, or 1x à vista
    assert is_finite_installment_description("Streaming Plus 01/2026") is False
    assert is_finite_installment_description("Fatura 10/02/2026") is False
    assert is_finite_installment_description("Assinatura 1x") is False
    assert is_finite_installment_description("Netflix") is False

    assert normalize_merchant_description("Streaming Plus 01/2026") == "streaming plus"
    assert normalize_merchant_description("Streaming Plus - 2026-02") == "streaming plus"
    assert normalize_merchant_description("Vivo Fibra Ref. 03/2026") == "vivo fibra"
    assert normalize_merchant_description("Spotify Premium Jan/2026") == "spotify premium"
    assert normalize_merchant_description("AWS Cloud Fatura 88412") == "aws cloud"
    assert normalize_merchant_description("Merchant 42") == "merchant 42"


@pytest.mark.e2e
def test_nfr012_radar_10000_records_under_3s(tmp_path: Path) -> None:
    """NFR-012: Spending radar must analyze 10,000 records in strictly < 3.0 seconds."""
    conn = connect(tmp_path / "pfo_bench.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")
        acc = create_account(
            conn, context_id="PF", name="Conta Benchmark", initial_balance_cents=100_000_000
        )

        ref_date = date(2026, 6, 30)
        start_date = ref_date - timedelta(days=175)
        now = now_utc_iso()
        categories = ("ALIMENTACAO", "TRANSPORTE", "SAUDE", "UTILIDADES", "LAZER", "SERVICOS")

        rows: list[tuple[Any, ...]] = []
        # 2 silent price hike records + 9,998 diverse transactions = 10,000 records
        rows.append(
            (
                "tx_hike_01",
                "PF",
                acc["id"],
                None,
                None,
                None,
                None,
                "Assinatura Nuvem 05/2026",
                "SERVICOS",
                -3990,
                "2026-05-10",
                None,
                now,
            )
        )
        rows.append(
            (
                "tx_hike_02",
                "PF",
                acc["id"],
                None,
                None,
                None,
                None,
                "Assinatura Nuvem 06/2026",
                "SERVICOS",
                -4990,
                "2026-06-10",
                None,
                now,
            )
        )

        for i in range(9_998):
            day_offset = i % 175
            occ = (start_date + timedelta(days=day_offset)).isoformat()
            cat = categories[i % len(categories)]
            if i < 50:
                desc = "Café Rápido"
                amt = -1200
            else:
                desc = f"Comércio {i % 400}"
                amt = -((i % 200) * 100 + 500)
            rows.append(
                (
                    f"tx_bench_{i:05d}",
                    "PF",
                    acc["id"],
                    None,
                    None,
                    None,
                    None,
                    desc,
                    cat,
                    amt,
                    occ,
                    None,
                    now,
                )
            )

        with transaction(conn, immediate=True):
            conn.executemany(
                """
                INSERT INTO transactions
                    (id, context_id, account_id, bill_id, invoice_id, transfer_group_id,
                     transfer_nature, description, category, amount_cents, occurred_on,
                     deleted_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

        t0 = time.perf_counter()
        result = scan_spending_radar(
            conn,
            context_id="PF",
            lookback_days=180,
            reference_date=ref_date,
        )
        elapsed = time.perf_counter() - t0
        print(
            f"\n[NFR-012] scan_spending_radar(10_000 records): {elapsed:.4f}s "
            f"(alerts={result['total_alerts']})"
        )

        assert result["records_analyzed"] == 10_000
        assert elapsed < 3.0, f"NFR-012 violado: {elapsed:.4f}s >= 3.0s"
        assert any(h["merchant"] == "assinatura nuvem" for h in result["silent_price_hikes"])
        assert any(m["merchant"] == "café rápido" for m in result["micro_leaks"])
        assert result["total_alerts"] > 0
        _assert_no_floats(result)
    finally:
        conn.close()


@pytest.mark.unit
def test_radar_validation_rejects_float_and_invalid_params(tmp_path: Path) -> None:
    """Reject float micro_threshold_cents and non-positive parameters."""
    conn = connect(tmp_path / "pfo_val.db")
    try:
        apply_migrations(conn)
        init_system(conn, contexts=["PF"], timezone="America/Sao_Paulo")

        with pytest.raises(PfoError) as exc_float:
            scan_spending_radar(
                conn,
                context_id="PF",
                micro_threshold_cents=50.0,  # type: ignore[arg-type]
                reference_date=date(2026, 3, 31),
            )
        assert exc_float.value.code == "VALIDATION_ERROR"

        with pytest.raises(PfoError) as exc_days:
            scan_spending_radar(
                conn,
                context_id="PF",
                lookback_days=0,
                reference_date=date(2026, 3, 31),
            )
        assert exc_days.value.code == "VALIDATION_ERROR"

        with pytest.raises(PfoError) as exc_min:
            scan_spending_radar(
                conn,
                context_id="PF",
                micro_min_count=0,
                reference_date=date(2026, 3, 31),
            )
        assert exc_min.value.code == "VALIDATION_ERROR"
    finally:
        conn.close()
