"""E2E Golden Test TC-040, Skills CVM/Privacy Audit TC-039, and NFR-021..025 Benchmarks."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import time
import zipfile
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook

from pfo.agenda.alerts_bridge import sync_financial_alerts
from pfo.core.contexts import init_system
from pfo.finance.forecast import compute_forecast
from pfo.portability.crypto import pack_container
from pfo.portability.importer import restore_pfo_archive
from pfo.portability.manifest import PfoManifest, sha256_bytes
from pfo.storage import migrator
from pfo.storage.db import connect
from pfo.storage.migrator import apply_migrations
from pfo.wealth.fundamentals_cache import (
    build_fundamentals_research_queries,
    ingest_fundamentals,
)
from pfo.wealth.importers.b3_xlsx import import_b3_xlsx
from pfo.wealth.instruments import (
    add_instrument_alias,
    create_custody_account,
    create_instrument,
)
from pfo.wealth.ledger import rebuild_positions, record_event
from pfo.wealth.lenses import evaluate_lens
from pfo.wealth.performance import calculate_performance, upsert_market_price
from pfo.wealth.tax_engine import close_tax_month, darf_due_date
from pfo.wealth.tax_rules import (
    get_irrf_credits,
    get_loss_buckets,
    record_loss_bucket,
)

pytestmark = pytest.mark.e2e

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _create_asset(
    conn: sqlite3.Connection,
    *,
    name: str,
    ticker: str,
    asset_class: str = "ACOES",
    issuer: str = "Emissor Sintetico",
) -> str:
    asset_id = str(
        create_instrument(
            conn,
            asset_class=asset_class,
            name=name,
            issuer=issuer,
            currency="BRL",
            tax_regime="RENDA_VARIAVEL",
        )["id"]
    )
    add_instrument_alias(
        conn,
        instrument_id=asset_id,
        ticker=ticker,
        valid_from="2020-01-01",
    )
    return asset_id


def _build_tc040_scenario(
    conn: sqlite3.Connection,
    *,
    missing_material_evidence: bool = False,
) -> dict[str, Any]:
    """Build deterministic offline TC-040 scenario across 2 brokers, DT, bonus, FII, IRRF, Forecast, Agenda."""
    broker_a = str(
        create_custody_account(conn, context_id="PF", broker_name="Corretora Alfa")["id"]
    )
    broker_b = str(
        create_custody_account(conn, context_id="PF", broker_name="Corretora Beta")["id"]
    )

    petr4 = _create_asset(conn, name="Petrobras PN", ticker="PETR4", asset_class="ACOES")
    vale3 = _create_asset(conn, name="Vale ON", ticker="VALE3", asset_class="ACOES")
    itub4 = _create_asset(conn, name="Itau Unibanco PN", ticker="ITUB4", asset_class="ACOES")
    hglg11 = _create_asset(conn, name="CSHG Logistica FII", ticker="HGLG11", asset_class="FIIS")

    # Prejuízo anterior na cesta SWING_ACTIONS (R$ 1.000,00 = 100_000 cents)
    record_loss_bucket(
        conn,
        context_id="PF",
        bucket_type="SWING_ACTIONS",
        month_ref="2026-09",
        opening_cents=0,
        delta_cents=100_000,
        closing_cents=100_000,
    )

    # 1) PETR4 na Corretora Alfa: Compra 100 @ R$ 100,00 (R$ 10.000,00) + Bonificação 20 com custo atribuído R$ 50,00 (R$ 1.000,00)
    #    Total após bonificação: 120 ações, custo total R$ 11.000,00.
    #    Venda de todas as 120 ações por R$ 14.000,00 -> Lucro = R$ 3.000,00 (300_000 cents).
    record_event(
        conn,
        context_id="PF",
        instrument_id=petr4,
        custody_id=broker_a,
        event_type="BUY",
        trade_date="2026-08-10",
        qty_decimal="100",
        gross_cents=1_000_000,
        fees_cents=0,
        evidence_ref="nota:alfa:001",
    )
    record_event(
        conn,
        context_id="PF",
        instrument_id=petr4,
        custody_id=broker_a,
        event_type="BONUS",
        trade_date="2026-09-15",
        qty_decimal="20",
        unit_price_decimal="50.00",
        gross_cents=100_000,
        evidence_ref=None if missing_material_evidence else "fato-relevante:petr4:bonif",
    )
    record_event(
        conn,
        context_id="PF",
        instrument_id=petr4,
        custody_id=broker_a,
        event_type="SELL",
        trade_date="2026-10-05",
        qty_decimal="120",
        gross_cents=1_400_000,
        fees_cents=0,
        irrf_cents=700,
        evidence_ref="nota:alfa:002",
    )

    # 2) VALE3 na Corretora Beta: Compra 200 @ R$ 50,00 (R$ 10.000,00), Venda 200 @ R$ 60,00 (R$ 12.000,00)
    #    Soma de vendas comuns de ações no CPF = R$ 14.000 + R$ 12.000 = R$ 26.000 > R$ 20.000 -> Tributável!
    #    Lucro VALE3 = R$ 2.000,00 (200_000 cents).
    #    Lucro total SWING_ACTIONS = 300_000 + 200_000 = 500_000 cents.
    #    Compensando prejuízo anterior (100_000) -> Base = 400_000 cents -> IR 15% = 60_000 cents.
    record_event(
        conn,
        context_id="PF",
        instrument_id=vale3,
        custody_id=broker_b,
        event_type="BUY",
        trade_date="2026-08-20",
        qty_decimal="200",
        gross_cents=1_000_000,
        fees_cents=0,
        evidence_ref="nota:beta:001",
    )
    record_event(
        conn,
        context_id="PF",
        instrument_id=vale3,
        custody_id=broker_b,
        event_type="SELL",
        trade_date="2026-10-12",
        qty_decimal="200",
        gross_cents=1_200_000,
        fees_cents=0,
        irrf_cents=600,
        evidence_ref="nota:beta:002",
    )

    # 3) ITUB4 Day Trade parcial na Corretora Alfa (mesmo pregão/ativo/intermediário):
    #    Compra 100 @ R$ 30,00 (R$ 3.000,00) e vende 40 @ R$ 35,00 (R$ 1.400,00) no mesmo dia 2026-10-15.
    #    Day Trade = 40 ações: venda 140_000 - custo 120_000 = Lucro 20_000 cents -> IR 20% = 4_000 cents.
    record_event(
        conn,
        context_id="PF",
        instrument_id=itub4,
        custody_id=broker_a,
        event_type="BUY",
        trade_date="2026-10-15",
        qty_decimal="100",
        gross_cents=300_000,
        fees_cents=0,
        evidence_ref="nota:alfa:003",
    )
    record_event(
        conn,
        context_id="PF",
        instrument_id=itub4,
        custody_id=broker_a,
        event_type="SELL",
        trade_date="2026-10-15",
        qty_decimal="40",
        gross_cents=140_000,
        fees_cents=0,
        irrf_cents=200,
        evidence_ref="nota:alfa:003",
    )

    # 4) HGLG11 (FII) na Corretora Beta: Compra 100 @ R$ 150,00 (R$ 15.000,00), Venda 100 @ R$ 160,00 (R$ 16.000,00)
    #    Lucro FII = R$ 1.000,00 (100_000 cents) -> IR 20% = 20_000 cents (cesta FII independente).
    record_event(
        conn,
        context_id="PF",
        instrument_id=hglg11,
        custody_id=broker_b,
        event_type="BUY",
        trade_date="2026-07-05",
        qty_decimal="100",
        gross_cents=1_500_000,
        fees_cents=0,
        evidence_ref="nota:beta:003",
    )
    record_event(
        conn,
        context_id="PF",
        instrument_id=hglg11,
        custody_id=broker_b,
        event_type="SELL",
        trade_date="2026-10-20",
        qty_decimal="100",
        gross_cents=1_600_000,
        fees_cents=0,
        irrf_cents=800,
        evidence_ref="nota:beta:004",
    )

    # 5) Provento anunciado (DIVIDEND) com payment_date dentro do horizonte do Forecast (ref 2026-11-05 -> +12d = 2026-11-17)
    record_event(
        conn,
        context_id="PF",
        instrument_id=itub4,
        custody_id=broker_a,
        event_type="DIVIDEND",
        trade_date="2026-10-28",
        qty_decimal="0",
        gross_cents=45_000,
        irrf_cents=0,
        payload={"payment_date": "2026-11-17", "announced": True},
        evidence_ref="aviso-provento:itub4:2026-10",
    )

    closing_res = close_tax_month(conn, context_id="PF", month_ref="2026-10")
    forecast_res = compute_forecast(conn, context_id="PF", days=30, reference_date="2026-11-05")
    agenda_res = sync_financial_alerts(conn, context_id="PF", reference_date="2026-11-05")
    losses_res = get_loss_buckets(conn, context_id="PF", up_to_month="2026-10")
    irrf_res = get_irrf_credits(conn, context_id="PF", month_ref="2026-10")
    darf_events = [
        dict(row)
        for row in conn.execute(
            "SELECT title, start_at, source_type, source_id FROM calendar_events WHERE source_id LIKE 'darf_6015:%' ORDER BY source_id, start_at"
        ).fetchall()
    ]

    return {
        "closing": closing_res,
        "forecast": forecast_res,
        "agenda": agenda_res,
        "losses": losses_res,
        "irrf": irrf_res,
        "darf_events": darf_events,
    }


def test_tc040_golden_tax_reproducible_and_pending_guard(tmp_path: Path) -> None:
    """TC-040: 2x offline deterministic tax close + Forecast/Agenda + PENDENTE/null when evidence missing."""
    db_a = tmp_path / "golden_a.db"
    db_b = tmp_path / "golden_b.db"

    with closing(connect(db_a)) as conn_a:
        apply_migrations(conn_a)
        init_system(conn_a, contexts=["PF", "PJ"])
        run_a = _build_tc040_scenario(conn_a, missing_material_evidence=False)
        # Re-fechamento idempotente no mesmo banco A
        reclose_a = close_tax_month(conn_a, context_id="PF", month_ref="2026-10")

    with closing(connect(db_b)) as conn_b:
        apply_migrations(conn_b)
        init_system(conn_b, contexts=["PF", "PJ"])
        run_b = _build_tc040_scenario(conn_b, missing_material_evidence=False)

    closing_a = run_a["closing"]
    closing_b = run_b["closing"]

    assert closing_a["status"] == "FECHADO"
    assert closing_b["status"] == "FECHADO"
    assert closing_a["darf_code"] == "6015"
    assert closing_a["due_date"] == darf_due_date("2026-10")

    # Imposto bruto esperado:
    # SWING_ACTIONS: (300_000 + 200_000 - 100_000) * 15% = 60_000 cents
    # DAY_TRADE: 20_000 * 20% = 4_000 cents
    # FII: 100_000 * 20% = 20_000 cents
    # Total bruto = 84_000 cents; IRRF retido = 700 + 600 + 200 + 800 = 2_300 cents -> DARF líquido = 81_700 cents
    assert closing_a["tax_due_cents"] == 81_700
    assert closing_a["tax_due_cents"] == closing_b["tax_due_cents"]
    assert reclose_a["tax_due_cents"] == closing_a["tax_due_cents"]
    assert reclose_a["memory_json"] == closing_a["memory_json"]
    assert closing_a["memory_json"]["buckets"] == closing_b["memory_json"]["buckets"]
    assert sorted(
        closing_a["memory_json"]["irrf_source_modes"].values(), key=lambda d: sorted(d.items())
    ) == sorted(
        closing_b["memory_json"]["irrf_source_modes"].values(), key=lambda d: sorted(d.items())
    )
    assert [
        (b["bucket_type"], b["month_ref"], b["opening_cents"], b["delta_cents"], b["closing_cents"])
        for b in run_a["losses"]
    ] == [
        (b["bucket_type"], b["month_ref"], b["opening_cents"], b["delta_cents"], b["closing_cents"])
        for b in run_b["losses"]
    ]
    assert sorted(
        (c["month_ref"], c["amount_cents"], c["consumed_cents"]) for c in run_a["irrf"]
    ) == sorted((c["month_ref"], c["amount_cents"], c["consumed_cents"]) for c in run_b["irrf"])

    # Forecast recebeu o provento anunciado (45_000 cents)
    assert run_a["forecast"]["total_inflows_cents"] >= 45_000
    assert run_a["forecast"]["total_inflows_cents"] == run_b["forecast"]["total_inflows_cents"]

    # Agenda recebeu lembrete vinculado do DARF 6015 idêntico nas duas execuções
    assert len(run_a["darf_events"]) >= 1
    assert run_a["darf_events"] == run_b["darf_events"]
    assert any("6015" in ev["title"] for ev in run_a["darf_events"])

    # Remoção de 1 documento material -> DEVE retornar PENDENTE e tax_due_cents = None (null no JSON)
    db_missing = tmp_path / "golden_missing_doc.db"
    with closing(connect(db_missing)) as conn_m:
        apply_migrations(conn_m)
        init_system(conn_m, contexts=["PF", "PJ"])
        run_m = _build_tc040_scenario(conn_m, missing_material_evidence=True)

    closing_m = run_m["closing"]
    assert closing_m["status"] == "PENDENTE"
    assert closing_m["tax_due_cents"] is None
    assert json.loads(json.dumps(closing_m))["tax_due_cents"] is None
    assert len(closing_m["pending_reasons"]) >= 1

    # Cestas de prejuízo e IRRF NÃO podem ser consumidos quando PENDENTE
    swing_bucket = next(b for b in run_m["losses"] if b["bucket_type"] == "SWING_ACTIONS")
    assert swing_bucket["closing_cents"] == 100_000
    assert all(c["consumed_cents"] == 0 for c in run_m["irrf"])
    # ZERO lembrete DARF 6015 criado na Agenda quando PENDENTE
    assert run_m["darf_events"] == []


def test_tc039_skills_cvm_compliance_and_20_queries_privacy(tmp_path: Path) -> None:
    """TC-039: Audit Skills 02/06 CVM 19/20 guardrails + 20 Agent-as-Data-Feeder queries with 0% PII."""
    skill_02 = (_REPO_ROOT / "skills" / "02_wealth_radar.md").read_text(encoding="utf-8")
    skill_06 = (_REPO_ROOT / "skills" / "06_investments_pro.md").read_text(encoding="utf-8")

    for skill_text in (skill_02, skill_06):
        assert "CVM 19/20" in skill_text
        assert "BR-017" in skill_text
        assert "BR-019" in skill_text
        assert "BR-035" in skill_text
        assert "BR-044" in skill_text
        lowered = skill_text.lower()
        assert "proibido" in lowered
        assert "recomenda" in lowered
        assert "compre agora" not in lowered
        assert "venda tudo" not in lowered

    db_path = tmp_path / "privacy.db"
    with closing(connect(db_path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        broker = str(
            create_custody_account(
                conn,
                context_id="PF",
                broker_name="Corretora Secreta XPTO",
            )["id"]
        )
        # 10 tickers públicos B3 -> 2+ templates por ticker = >= 20 queries
        tickers = [
            "PETR4",
            "VALE3",
            "ITUB4",
            "BBAS3",
            "WEGE3",
            "HGLG11",
            "KNRI11",
            "MXRF11",
            "BOVA11",
            "IVVB11",
        ]
        for idx, ticker in enumerate(tickers):
            asset_id = _create_asset(
                conn,
                name=f"Ativo {ticker} Titular Joao 12345678900",
                ticker=ticker,
                asset_class="FIIS"
                if ticker.endswith("11") and ticker != "BOVA11" and ticker != "IVVB11"
                else "ACOES",
            )
            record_event(
                conn,
                context_id="PF",
                instrument_id=asset_id,
                custody_id=broker,
                event_type="BUY",
                trade_date="2026-01-15",
                qty_decimal=str(100 + idx),
                gross_cents=543_210 + idx * 1000,
                evidence_ref="nota:privacidade:001",
            )

        res = build_fundamentals_research_queries(conn, context_id="PF")

    queries = res["suggested_queries"]
    assert len(queries) >= 20
    forbidden_fragments = [
        "100",
        "101",
        "543210",
        "5432",
        "corretora",
        "secreta",
        "xpto",
        "joao",
        "12345678900",
        "cpf",
        "cnpj",
        "saldo",
        "cota",
        "preco medio",
    ]
    for query in queries[:20]:
        q_lower = query.lower()
        for fragment in forbidden_fragments:
            assert fragment not in q_lower, f"PII/portfolio leak '{fragment}' in query: {query}"


def test_nfr021_to_nfr025_benchmarks_and_isolation(tmp_path: Path) -> None:
    """NFR-021..025: zero-float B3 XLSX, 5k events < 3.0s, .pfo v2->v3 100%, cache isolation."""
    # --- NFR-021: B3 XLSX sem float ---
    xlsx_path = tmp_path / "b3_negociacao.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Negociação"
    ws.append(
        [
            "Data do Negócio",
            "Tipo de Movimentação",
            "Código de Negociação",
            "Instituição",
            "Quantidade",
            "Preço",
            "Valor",
            "Taxas",
            "IRRF",
        ]
    )
    ws.append(
        [
            date(2026, 2, 3),
            "Compra",
            "PETR4",
            "Corretora Alfa",
            Decimal("0.12345678"),
            Decimal("12.3456"),
            "1,52",
            "0,07",
            "0,02",
        ]
    )
    wb.save(xlsx_path)

    # --- NFR-022: 5.000 eventos < 3,0s por operação ---
    db_bench = tmp_path / "bench_5k.db"
    with closing(connect(db_bench)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])

        broker = str(
            create_custody_account(conn, context_id="PF", broker_name="Corretora Alfa")["id"]
        )
        tickers = ["PETR4", "VALE3", "ITUB4", "BBAS3", "WEGE3"]
        assets = [_create_asset(conn, name=f"Ativo {t}", ticker=t) for t in tickers]

        imported = import_b3_xlsx(conn, context_id="PF", file_path=xlsx_path)
        assert imported["imported_count"] == 1
        draft_id = imported["draft_ids"][0]
        draft_row = conn.execute(
            "SELECT payload_json FROM staging_drafts WHERE id = ?",
            (draft_id,),
        ).fetchone()
        assert draft_row is not None
        first_item = json.loads(draft_row["payload_json"])
        assert first_item["qty_decimal"] == "0.12345678"
        assert first_item["unit_price_decimal"] == "12.3456"

        # Inserção em lote de 5.000 eventos válidos em investment_events
        base_day = date(2025, 1, 2)
        rows_to_insert: list[tuple[Any, ...]] = []
        for idx in range(5000):
            asset_id = assets[idx % len(assets)]
            day_str = (base_day + timedelta(days=idx % 600)).isoformat()
            ev_type = "BUY" if idx % 5 != 4 else "SELL"
            qty = "10" if ev_type == "BUY" else "2"
            gross = 10_000 if ev_type == "BUY" else 2_500
            rows_to_insert.append(
                (
                    f"iev_bench_{idx:05d}",
                    "PF",
                    asset_id,
                    broker,
                    ev_type,
                    day_str,
                    day_str,
                    qty,
                    "10.00",
                    gross,
                    0,
                    0,
                    "KNOWN",
                    "{}",
                    f"nota:bench:{idx:05d}",
                    None,
                    "2025-01-02T00:00:00Z",
                )
            )
        conn.executemany(
            """
            INSERT INTO investment_events (
                id, context_id, instrument_id, custody_id, event_type,
                trade_date, settle_date, qty_decimal, unit_price_decimal,
                gross_cents, fees_cents, irrf_cents, cost_status,
                payload_json, evidence_ref, reverses_event_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_insert,
        )
        conn.commit()

        for asset_id in assets:
            upsert_market_price(
                conn,
                instrument_id=asset_id,
                price_date="2025-01-02",
                close_decimal="10.00",
                source="benchmark",
            )
            upsert_market_price(
                conn,
                instrument_id=asset_id,
                price_date="2026-10-31",
                close_decimal="12.50",
                source="benchmark",
            )

        t0 = time.perf_counter()
        positions_res = rebuild_positions(conn, context_id="PF", as_of_date="2026-10-31")
        t_rebuild = time.perf_counter() - t0
        assert len(positions_res["positions"]) == len(assets)

        t0 = time.perf_counter()
        perf_res = calculate_performance(
            conn,
            context_id="PF",
            start_date="2025-01-02",
            end_date="2026-10-31",
        )
        t_perf = time.perf_counter() - t0
        assert "twr_pct" in perf_res

        t0 = time.perf_counter()
        tax_res = close_tax_month(conn, context_id="PF", month_ref="2026-10")
        t_tax = time.perf_counter() - t0
        assert tax_res["status"] in {"FECHADO", "ISENTO"}

        print(
            f"\n[NFR-022 5000 eventos] rebuild_positions={t_rebuild:.4f}s | "
            f"calculate_performance={t_perf:.4f}s | close_tax_month={t_tax:.4f}s"
        )
        assert t_rebuild < 3.0
        assert t_perf < 3.0
        assert t_tax < 3.0

        # --- NFR-025: Isolamento contábil de asset_fundamentals_cache ---
        before_snapshot = {
            "events": [
                dict(r)
                for r in conn.execute(
                    "SELECT id, instrument_id, event_type, qty_decimal, gross_cents, cost_status FROM investment_events ORDER BY id"
                ).fetchall()
            ],
            "positions": rebuild_positions(conn, context_id="PF", as_of_date="2026-10-31")[
                "positions"
            ],
            "closings": [
                dict(r)
                for r in conn.execute(
                    "SELECT month_ref, status, tax_due_cents, memory_json FROM tax_monthly_closings ORDER BY month_ref"
                ).fetchall()
            ],
        }
        sha_before = _canonical_sha256(before_snapshot)

        ingest_fundamentals(
            conn,
            instrument_id=assets[0],
            metrics={"lpa": "-2.00", "vpa": "25.00", "dy_5y_pct": "850.00"},
            source_name="RI Publico Teste",
            source_url="https://ri.example.org/dados",
            fetched_at="2026-10-31T10:00:00Z",
            ttl_hours=1,
        )
        lens_graham = evaluate_lens(conn, context_id="PF", lens="graham", as_of="2026-10-31")
        assert any(item.get("status") == "GRAHAM_NA" for item in lens_graham.get("results", []))
        # Expirar cache diretamente
        conn.execute("UPDATE asset_fundamentals_cache SET expires_at = '2020-01-01T00:00:00Z'")
        conn.commit()
        close_tax_month(conn, context_id="PF", month_ref="2026-10")

        after_snapshot = {
            "events": [
                dict(r)
                for r in conn.execute(
                    "SELECT id, instrument_id, event_type, qty_decimal, gross_cents, cost_status FROM investment_events ORDER BY id"
                ).fetchall()
            ],
            "positions": rebuild_positions(conn, context_id="PF", as_of_date="2026-10-31")[
                "positions"
            ],
            "closings": [
                dict(r)
                for r in conn.execute(
                    "SELECT month_ref, status, tax_due_cents, memory_json FROM tax_monthly_closings ORDER BY month_ref"
                ).fetchall()
            ],
        }
        sha_after = _canonical_sha256(after_snapshot)
        assert sha_before == sha_after
        print(f"[NFR-025 Cache Isolation] SHA-256 identical: {sha_before}")

    # --- NFR-023: Retrocompatibilidade .pfo v2.0/v2.1 -> v3.0 ---
    legacy_db = tmp_path / "legacy_v2.db"
    legacy_dir = tmp_path / "legacy_sql"
    legacy_dir.mkdir()
    for path in sorted(migrator.MIGRATIONS_DIR.glob("*.sql")):
        if int(path.stem[:3]) <= 12:
            (legacy_dir / path.name).write_bytes(path.read_bytes())

    stamp = "2026-01-01T00:00:00Z"
    with closing(connect(legacy_db)) as lconn:
        old_dir = migrator.MIGRATIONS_DIR
        old_ver = migrator.SCHEMA_VERSION
        try:
            migrator.MIGRATIONS_DIR = legacy_dir
            migrator.SCHEMA_VERSION = "2.1.0"
            apply_migrations(lconn)
        finally:
            migrator.MIGRATIONS_DIR = old_dir
            migrator.SCHEMA_VERSION = old_ver

        lconn.executemany(
            "INSERT INTO contexts VALUES (?, ?, 1, ?, ?)",
            [(ctx, ctx, stamp, stamp) for ctx in ("PF", "PJ")],
        )
        lconn.executemany(
            """
            INSERT INTO investments
                (id, context_id, asset_class, tax_regime, ticker_or_name, issuer, liquidity,
                 applied_on, currency, deleted_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'D+1', '2026-01-02', ?, NULL, ?, ?)
            """,
            [
                (
                    "inv_known",
                    "PF",
                    "ACOES",
                    "RENDA_VARIAVEL",
                    "PETR4",
                    "Corretora Alfa",
                    "BRL",
                    stamp,
                    stamp,
                ),
                (
                    "inv_unknown",
                    "PF",
                    "ACOES",
                    "RENDA_VARIAVEL",
                    "MGLU3",
                    "Corretora Alfa",
                    "BRL",
                    stamp,
                    stamp,
                ),
            ],
        )
        lconn.execute(
            """
            INSERT INTO investment_movements
                (id, investment_id, movement_type, amount_cents, quantity_decimal, occurred_on, created_at)
            VALUES ('imov_1', 'inv_known', 'APORTE', 500000, '100', '2026-01-02', ?)
            """,
            (stamp,),
        )
        lconn.commit()

    db_bytes = legacy_db.read_bytes()
    zip_buf = io.BytesIO()
    manifest = PfoManifest(
        schema_version="2.1",
        app_version="2.1.0",
        created_at=stamp,
        db_sha256=sha256_bytes(db_bytes),
        db_size_bytes=len(db_bytes),
        encrypted=True,
        files=[],
    )
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", manifest.model_dump_json())
        zf.writestr("pfo.db", db_bytes)

    archive_path = tmp_path / "legacy_v21.pfo"
    archive_path.write_bytes(
        pack_container(zip_buf.getvalue(), encrypt=True, passphrase="legacy-passphrase-123")
    )

    restored_db = tmp_path / "restored_v3.db"
    restore_res, restore_warnings = restore_pfo_archive(
        target_db_path=restored_db,
        input_path=archive_path,
        passphrase="legacy-passphrase-123",
    )
    assert not restore_warnings
    assert restore_res["schema_version"] == "5.0"

    with closing(connect(restored_db)) as rconn:
        migrated_events = [
            dict(r)
            for r in rconn.execute(
                "SELECT instrument_id, event_type, gross_cents, unit_price_decimal, cost_status, payload_json "
                "FROM investment_events ORDER BY gross_cents DESC"
            ).fetchall()
        ]
        assert len(migrated_events) == 2
        assert all(ev["event_type"] == "TRANSFER_IN" for ev in migrated_events)
        known_ev = next(ev for ev in migrated_events if ev["cost_status"] == "KNOWN")
        unknown_ev = next(ev for ev in migrated_events if ev["cost_status"] == "COST_UNKNOWN")
        assert known_ev["gross_cents"] == 500_000
        assert unknown_ev["unit_price_decimal"] is None
        assert json.loads(unknown_ev["payload_json"])["quantity_unknown"] is True

        rebuilt = rebuild_positions(rconn, context_id="PF", as_of_date="2026-10-31")["positions"]
        known_pos = next(p for p in rebuilt if p["instrument_id"] == "inv_known")
        unknown_pos = next(p for p in rebuilt if p["instrument_id"] == "inv_unknown")
        assert known_pos["cost_status"] == "KNOWN"
        assert known_pos["cost_total_cents"] == 500_000
        assert unknown_pos["cost_status"] == "COST_UNKNOWN"
        assert unknown_pos["cost_total_cents"] is None
        print("[NFR-023 Portability v2.1->v3.0] 100% migrated: KNOWN=500000, COST_UNKNOWN=None")
