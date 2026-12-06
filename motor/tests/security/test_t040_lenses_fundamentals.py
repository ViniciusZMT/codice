"""TC-038/039: public-only queries and no coupling between web facts and financial records."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from pfo.cli import dispatch
from pfo.core.contexts import init_system
from pfo.core.errors import PfoError
from pfo.portability.exporter import export_pfo_archive
from pfo.storage import migrator
from pfo.storage.db import connect, transaction
from pfo.storage.migrator import apply_migrations, get_applied_migrations
from pfo.wealth.fundamentals_cache import (
    build_fundamentals_research_queries,
    get_fundamentals,
    ingest_fundamentals,
)
from pfo.wealth.instruments import add_instrument_alias, create_custody_account, create_instrument
from pfo.wealth.ledger import rebuild_positions, record_event, reverse_event
from pfo.wealth.lenses import evaluate_lens, register_custom_lens
from pfo.wealth.performance import upsert_market_price
from pfo.wealth.tax_engine import close_tax_month

DAY = "2026-11-10"
CAPTURED = f"{DAY}T10:00:00Z"
PUBLIC_SOURCE = "https://public.example.org/relatorio/indicadores.pdf"
_MIGRATION_016 = "016_v3_lenses_fundamentals_cache"
_MIGRATION_017 = "017_v3_lens_presets_context_scope"


def _expected_migration_chain() -> list[str]:
    return [file.stem for file in sorted(migrator.MIGRATIONS_DIR.glob("*.sql"))]


@pytest.fixture
def bank(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    path = tmp_path / "pfo.db"
    with closing(connect(path)) as conn:
        apply_migrations(conn)
        init_system(conn, contexts=["PF", "PJ"])
        yield conn, path


def _instrument(
    conn: sqlite3.Connection,
    name: str,
    *,
    cls: str = "ACOES",
    issuer: str = "Emissor de teste",
    alias: str | None = None,
) -> str:
    asset: str = create_instrument(
        conn, name=name, issuer=issuer, asset_class=cls, tax_regime="RENDA_VARIAVEL"
    )["id"]
    if alias is not None:
        add_instrument_alias(conn, instrument_id=asset, ticker=alias, valid_from="2026-01-01")
    return asset


def _event(conn: sqlite3.Connection, asset: str, **kwargs: Any) -> str:
    event: str = record_event(
        conn,
        **{
            "context_id": "PF",
            "instrument_id": asset,
            "event_type": "BUY",
            "trade_date": "2026-11-04",
            "qty_decimal": "5",
            "gross_cents": 20755,
            "evidence_ref": "fixture-document",
            **kwargs,
        },
    )["id"]
    return event


def _cache(
    conn: sqlite3.Connection, asset: str, metrics: dict[str, Any], **kwargs: Any
) -> dict[str, Any]:
    return ingest_fundamentals(
        conn,
        **{
            "instrument_id": asset,
            "metrics": metrics,
            "source_name": "Relatório público de teste",
            "source_url": PUBLIC_SOURCE,
            "fetched_at": CAPTURED,
            **kwargs,
        },
    )


def _evaluate(conn: sqlite3.Connection, lens: str, **kwargs: Any) -> dict[str, Any]:
    return evaluate_lens(conn, **{"context_id": "PF", "lens": lens, "as_of": DAY, **kwargs})


def _fingerprint(conn: sqlite3.Connection) -> str:
    # Sort on each ledger's stable row order, including every field and nullable cent value.
    entries = [
        [tuple(row) for row in conn.execute(statement)]
        for statement in (
            "SELECT * FROM investment_events ORDER BY id",
            "SELECT * FROM tax_monthly_closings ORDER BY id",
            "SELECT * FROM tax_rules_effective_from ORDER BY id",
            "SELECT * FROM loss_carryforward_buckets ORDER BY id",
            "SELECT * FROM irrf_credits_ledger ORDER BY id",
            "SELECT * FROM accounts ORDER BY id",
            "SELECT * FROM transactions ORDER BY id",
            "SELECT * FROM investments ORDER BY id",
        )
    ]
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def test_tc038_anomaly_expiry_and_financial_byte_isolation(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = bank
    asset = _instrument(conn, "Ação de teste", alias="PETR4")
    _event(conn, asset)
    _event(conn, asset, event_type="SELL", trade_date=DAY, qty_decimal="1", gross_cents=10_000)
    close_tax_month(conn, context_id="PF", month_ref="2026-11")
    assert conn.execute("SELECT COUNT(*) FROM tax_monthly_closings").fetchone()[0] == 1
    begin = _fingerprint(conn)
    basis = rebuild_positions(conn, context_id="PF")
    observed = _cache(
        conn,
        asset,
        {"LPA": "-2", "VPA": "10", "dy_5y_pct": "850", "expense_ratio_pct": "10.1"},
        ttl_hours=1,
    )
    assert observed["anomaly_status"] == "ANOMALY_CHECK_REQUIRED"
    assert observed["anomalies"] == ["dy_5y_pct", "expense_ratio_pct"]
    assert (
        get_fundamentals(conn, instrument_id=asset, as_of="2026-11-10T07:59:59-03:00")["is_expired"]
        is False
    )
    assert (
        get_fundamentals(conn, instrument_id=asset, as_of="2026-11-10T08:00:00-03:00")["is_expired"]
        is True
    )
    [first] = _evaluate(conn, "graham", instrument_id=asset)["results"]
    assert first["is_expired"] and first["anomaly_status"] == "ANOMALY_CHECK_REQUIRED"
    assert first["status"] == "GRAHAM_NA" and first["intrinsic_value_decimal"] is None
    _cache(
        conn,
        asset,
        {"lpa": 2, "vpa": "5", "dy_pct": "7.1234567812345678"},
        fetched_at="2026-11-11T12:37:15.000010Z",
    )
    revised = get_fundamentals(conn, instrument_id=asset, as_of="2026-11-11")
    assert (
        revised["metrics"]["dy_pct"] == "7.1234567812345678" and revised["anomaly_status"] == "OK"
    )
    [second] = _evaluate(conn, "graham", instrument_id=asset, as_of="2026-11-11")["results"]
    assert second["intrinsic_value_decimal"] == "15" and not second["is_expired"]
    assert _fingerprint(conn) == begin
    assert rebuild_positions(conn, context_id="PF") == basis
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE entity_type='asset_fundamentals_cache'"
        ).fetchone()[0]
        == 2
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://public.example.org/resultados",
        "file:///arquivo.html",
        "https://",
        "https://[bad",
        "https://investidor.b3.com.br/",
        "https://www.b3.com.br/pt_br/market-data-e-indices/series-historicas/",
        "https://bvmf.bmfbovespa.com.br/InstDados/SerHist/COTAHIST_A2026.ZIP",
        "https://public.example.org/%FF",
        "https://localhost/relatorio",
    ],
)
def test_source_restrictions(bank: tuple[sqlite3.Connection, Path], url: str) -> None:
    conn, _ = bank
    asset = _instrument(conn, "Fonte inválida")
    with pytest.raises(PfoError) as error:
        _cache(conn, asset, {"lpa": 2}, source_url=url)
    assert error.value.code == "VALIDATION_ERROR"
    assert conn.execute("SELECT COUNT(*) FROM asset_fundamentals_cache").fetchone()[0] == 0


@pytest.mark.parametrize(
    "bad", [True, 1.125, "NaN", "2e999999", "not a metric", {"value": "1.2"}, ["1"]]
)
def test_numeric_metrics_reject_implicit_or_nonfinite_values(
    bank: tuple[sqlite3.Connection, Path], bad: Any
) -> None:
    conn, path = bank
    asset = _instrument(conn, "Métrica inválida")
    result, code = _cli(
        path,
        "fundamentals",
        "ingest",
        instrument_id=asset,
        metrics={"lpa": bad},
        source_name="Fonte",
        source_url=PUBLIC_SOURCE,
    )
    assert code != 0 and result["error"]["code"] == "VALIDATION_ERROR"


def test_all_outlier_bounds_and_exact_dates(bank: tuple[sqlite3.Connection, Path]) -> None:
    conn, _ = bank
    asset = _instrument(conn, "Sanidade")
    bad = _cache(
        conn,
        asset,
        {
            "dy_pct": "-0.01",
            "dy_5y_pct": "100.01",
            "p_l": "500.01",
            "p_vp": "100.01",
            "expense_ratio_pct": "-0.01",
            "payout_pct": "300.01",
        },
    )
    assert bad["anomalies"] == [
        "dy_5y_pct",
        "dy_pct",
        "expense_ratio_pct",
        "p_l",
        "p_vp",
        "payout_pct",
    ]
    adjusted = _cache(
        conn,
        asset,
        {
            "dy_pct": "0",
            "dy_5y_pct": "100",
            "p_l": "500",
            "p_vp": "100",
            "expense_ratio_pct": "10",
            "payout_pct": "300",
        },
        fetched_at="2026-11-10T07:00:00-03:00",
    )
    assert adjusted["anomaly_status"] == "OK" and adjusted["anomalies"] == []
    assert conn.execute("SELECT COUNT(*) FROM asset_fundamentals_cache").fetchone()[0] == 1
    with pytest.raises(PfoError) as error:
        get_fundamentals(conn, instrument_id=asset, as_of="2026-11-09")
    assert error.value.code == "NOT_FOUND"


def _cli(path: Path, group: str, verb: str, **data: Any) -> tuple[dict[str, Any], int]:
    envelope, code = dispatch(
        ["wealth", group, verb, "--db", str(path), "--json", json.dumps(data)]
    )
    return envelope.model_dump(), code


def test_all_selectable_lenses_and_custom_preserve_neutral_outputs(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, path = bank
    stock = _instrument(conn, "Ação", alias="ITUB4")
    fii = _instrument(conn, "Imobiliário", cls="FIIS", alias="HGLG11")
    _event(conn, stock, qty_decimal="3.125")
    _event(conn, fii, qty_decimal="1.25")
    _event(conn, stock, context_id="PJ", qty_decimal="5")
    upsert_market_price(
        conn, instrument_id=stock, price_date=DAY, close_decimal="96", source="TEST"
    )
    upsert_market_price(conn, instrument_id=fii, price_date=DAY, close_decimal="80", source="TEST")
    _cache(
        conn,
        stock,
        {
            "lpa": 2,
            "vpa": 5,
            "avg_div_5y_decimal": "3",
            "current_price_decimal": "55",
            "sector": "Bancos",
            "expense_ratio_pct": "0.2",
        },
    )
    _cache(conn, fii, {"expense_ratio_pct": "1.0"})
    bazin = _evaluate(conn, "bazin", instrument_id=stock)
    [b] = bazin["results"]
    assert (b["ceiling_price_decimal"], b["price_vs_ceiling_pct"], b["is_besst_sector"]) == (
        "50",
        "10",
        True,
    )
    assert b["current_price_source"] == "FUNDAMENTALS_CACHE"
    by_asset = {row["instrument_id"]: row for row in _evaluate(conn, "graham")["results"]}
    assert (
        by_asset[stock]["intrinsic_value_decimal"] == "15"
        and by_asset[fii]["status"] == "GRAHAM_NA"
    )
    arca = _evaluate(
        conn,
        "arca",
        current_values_by_class_cents={
            "ACOES": 30000,
            "FIIS": 10000,
            "TESOURO_DIRETO": 5000,
            "ETF_EXTERIOR": 5000,
        },
    )
    delta = {item["bucket"]: item["delta_pp"] for item in arca["arca_deltas"]}
    assert delta == {
        "ACOES_BR": "35",
        "REAL_ESTATE": "-5",
        "CAIXA_RF": "-15",
        "INTERNACIONAL": "-15",
    }
    bogle = _evaluate(conn, "bogle")
    assert bogle["estimated_annual_fee_cents"] == 160
    assert bogle["weighted_expense_ratio_pct"] == "0.4"
    assert {
        row["asset_class"]: row["weight_of_known_pct"] for row in bogle["concentration_by_class"]
    } == {"ACOES": "75", "FIIS": "25"}
    quadrant = "CRESCIMENTO_ALTA_INFLACAO_BAIXA"
    dalio = _evaluate(conn, "dalio", params={"quadrants_by_class": {"ACOES": quadrant}})
    assert dalio["unclassified_value_cents"] == 10000
    overall = {row["bucket"]: row["delta_pp"] for row in dalio["dalio_deltas"]}
    assert overall[quadrant] == "50"
    assert _evaluate(conn, "dalio")["unclassified_value_cents"] == 40000
    custom = register_custom_lens(
        conn,
        context_id="PF",
        name="Cenário do titular",
        methodology="bazin",
        params={"target_yield_decimal": "0.1"},
    )
    result, code = _cli(
        path,
        "lenses",
        "evaluate",
        context="PF",
        lens="custom",
        instrument_id=stock,
        preset_id=custom["preset_id"],
        as_of_date=DAY,
    )
    assert code == 0 and result["contract_version"] == "5.0"
    assert result["data"]["results"][0]["ceiling_price_decimal"] == "30"
    assert {
        row["instrument_id"] for row in _evaluate(conn, "bogle", context_id="PJ")["results"]
    } == {stock}
    for output in (bazin, arca, bogle, dalio, result["data"]):
        serialized = json.dumps(output, ensure_ascii=False)
        assert (
            re.search(r"\b(?:comprar|vender|recomendado|strong buy)\b", serialized, flags=re.I)
            is None
        )
        assert "CVM 19/20" in output["compliance_notice"]


def test_partial_valuation_and_expired_cost_do_not_assert_full_coverage(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, _ = bank
    stock = _instrument(conn, "Com cotação")
    no_price = _instrument(conn, "Sem cotação")
    _event(conn, stock)
    _event(conn, no_price)
    upsert_market_price(conn, instrument_id=stock, price_date=DAY, close_decimal="2", source="TEST")
    _cache(conn, stock, {"expense_ratio_pct": "3", "avg_div_5y_decimal": "0.06"}, ttl_hours=1)
    [bazin] = _evaluate(conn, "bazin", instrument_id=stock)["results"]
    assert bazin["current_price_source"] == "MARKET_PRICE_HISTORY"
    assert bazin["price_vs_ceiling_pct"] == "100"
    bogle = _evaluate(conn, "bogle")
    assert (
        bogle["estimated_annual_fee_cents"] is None and bogle["weighted_expense_ratio_pct"] is None
    )
    assert bogle["expense_data_covered_cents"] == 0 and not bogle["valuation_complete"]
    assert _evaluate(conn, "arca")["valuation_complete"] is False
    with pytest.raises(PfoError):
        _evaluate(conn, "bazin", instrument_id=stock, params={"target_yield_decimal": 0.06})
    with pytest.raises(PfoError):
        _evaluate(conn, "custom", preset_id="bazin")
    with pytest.raises(PfoError):
        _evaluate(conn, "")


def test_tc039_exactly_twenty_queries_from_public_metadata_only(
    bank: tuple[sqlite3.Connection, Path],
) -> None:
    conn, path = bank
    # Synthetic markers represent private names, broker IDs, document numbers, units and amounts.
    forbidden = [
        "Titular Ficcao Silva",
        "Corretora Privada 123456",
        "123.456.789-00",
        "741234234",
        "83.7654321",
        "BBAS3",
        "VALE3",
        "XYZW99",
    ]
    tickers = {
        "PETR4",
        "ITUB4",
        "BOVA11",
        "HGLG11",
        "VISC11",
        "ABEV3",
        "ALOS3",
        "B3SA3",
        "BBDC4",
        "BBSE3",
    }
    custody = create_custody_account(conn, context_id="PF", broker_name=forbidden[1])["id"]
    with transaction(conn, immediate=True):
        for public in sorted(tickers):
            asset = _instrument(conn, forbidden[0], alias=public, issuer=forbidden[2])
            _event(
                conn,
                asset,
                custody_id=custody,
                qty_decimal=forbidden[4],
                gross_cents=int(forbidden[3]),
            )
        pj_only = _instrument(conn, forbidden[0], alias="BBAS3")
        _event(conn, pj_only, context_id="PJ")
        rejected = _instrument(conn, "VALE3 Titular Ficcao Silva", alias="XYZW99")
        _event(conn, rejected)
        canceled = _instrument(conn, "já fora da carteira", alias="VALE3")
        canceled_event = _event(conn, canceled)
        reverse_event(conn, context_id="PF", event_id=canceled_event, trade_date=DAY)
    response, code = _cli(path, "fundamentals", "research-queries", context="PF")
    assert code == 0
    data = response["data"]
    assert data == build_fundamentals_research_queries(conn, context_id="PF")
    queries = data["suggested_queries"]
    assert len(set(queries)) == len(queries) == 20
    assert {q.split()[0] for q in queries} == tickers
    assert all(not any(marker in query for marker in forbidden) for query in queries)
    assert not re.search(r"\b(?:comprar|vender|recomendado|strong buy)\b", " ".join(queries), re.I)


@pytest.mark.parametrize(("owner", "other"), [("PF", "PJ"), ("PJ", "PF")])
def test_custom_preset_scoped_before_parameter_resolution(
    bank: tuple[sqlite3.Connection, Path], owner: str, other: str
) -> None:
    conn, _ = bank
    asset = _instrument(conn, "Sob revisão")
    _cache(conn, asset, {"avg_div_5y_decimal": "12"})
    private = register_custom_lens(
        conn,
        context_id=owner,
        name="Titular privado",
        methodology="bazin",
        params={"target_yield_decimal": "0.125"},
    )
    evaluated = _evaluate(
        conn, "custom", context_id=owner, instrument_id=asset, preset_id=private["preset_id"]
    )
    assert evaluated["results"][0]["target_yield_decimal"] == "0.125"
    for identifier in (private["preset_id"], "no-such-preset"):
        with pytest.raises(PfoError) as failure:
            _evaluate(conn, "custom", context_id=other, instrument_id=asset, preset_id=identifier)
        assert failure.value.code == "NOT_FOUND"
        assert failure.value.message == "Preset de lente não encontrado."
        assert failure.value.details == {}
    public = _evaluate(conn, "bazin", context_id=other, instrument_id=asset)
    assert public["results"][0]["target_yield_decimal"] == "0.06"


def test_migration_idempotence_and_cli_get(bank: tuple[sqlite3.Connection, Path]) -> None:
    conn, path = bank
    assert apply_migrations(conn) == []
    applied = get_applied_migrations(conn)
    assert applied == _expected_migration_chain()
    assert applied[15:17] == [_MIGRATION_016, _MIGRATION_017]
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM lens_presets WHERE is_custom=0 AND context_id IS NULL"
        ).fetchone()[0]
        == 5
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO lens_presets (id, context_id, name, methodology_type, params_json, is_custom, updated_at) VALUES ('invalid-owner-fixture', 'invalid', 'Órfão', 'CUSTOM', '{}', 1, ?)",
            (CAPTURED,),
        )
    sql = [
        row[0]
        for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE name IN ('lens_presets','asset_fundamentals_cache') ORDER BY name"
        )
    ]
    assert len(sql) == 2 and not re.search(r"\b(?:REAL|FLOAT|TRIGGER)\b", " ".join(sql), re.I)
    asset = _instrument(conn, "Fonte sintética")
    data, code = _cli(
        path,
        "fundamentals",
        "ingest",
        instrument_id=asset,
        metrics={"lpa": "1.0000000001"},
        source_name="Fonte",
        source_url=PUBLIC_SOURCE,
        fetched_at=CAPTURED,
    )
    assert code == 0 and data["data"]["source_url"] == PUBLIC_SOURCE
    retrieved, code = _cli(path, "fundamentals", "get", instrument_id=asset, as_of=DAY)
    assert code == 0 and retrieved["data"]["metrics"]["lpa"] == "1.0000000001"


@pytest.mark.parametrize("route", ["upgrade", "restore"])
def test_migrate_original_016_profiles_and_presets_without_guessing_ownership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    legacy_migrations = tmp_path / "migrations-through-016"
    legacy_migrations.mkdir()
    legacy_files = sorted(
        file for file in migrator.MIGRATIONS_DIR.glob("*.sql") if file.stem <= _MIGRATION_016
    )
    assert len(legacy_files) == 16 and legacy_files[-1].stem == _MIGRATION_016
    for file in legacy_files:
        shutil.copyfile(file, legacy_migrations / file.name)
    original = tmp_path / "original.db"
    archive = tmp_path / "previous.pfo"
    passphrase = secrets.token_urlsafe(24)
    orphan = (
        "legacy-private",
        "Parâmetro privado legado",
        "CUSTOM",
        '{"methodology":"bazin","target_yield_decimal":"0.48793"}',
        1,
        CAPTURED,
    )
    with monkeypatch.context() as legacy:
        legacy.setattr(migrator, "MIGRATIONS_DIR", legacy_migrations)
        with closing(connect(original)) as conn:
            assert apply_migrations(conn) == [file.stem for file in legacy_files]
            assert "context_id" not in {
                row["name"] for row in conn.execute("PRAGMA table_info(lens_presets)")
            }
            init_system(conn, contexts=["PF", "PJ"])
            asset = _instrument(conn, "Ativo do arquivo legado")
            _cache(conn, asset, {"avg_div_5y_decimal": "6"})
            conn.execute("INSERT INTO lens_presets VALUES (?, ?, ?, ?, ?, ?)", orphan)
            before = [tuple(row) for row in conn.execute("SELECT * FROM lens_presets ORDER BY id")]
            if route == "restore":
                snapshot, _ = export_pfo_archive(conn, output_path=archive, passphrase=passphrase)
                assert snapshot["encrypted"] and get_applied_migrations(conn)[-1] == _MIGRATION_016

    target = original
    if route == "restore":
        target = tmp_path / "restored.db"
        result, code = dispatch(
            [
                "portability",
                "restore",
                "--db",
                str(target),
                "--passphrase-stdin",
                "--json",
                json.dumps({"input_path": str(archive)}),
            ],
            stdin_text=passphrase + "\n",
        )
        assert code == 0 and result.ok and result.data["restored"] and result.data["encrypted"]
    with closing(connect(target)) as migrated:
        chain = _expected_migration_chain()
        assert chain[15:17] == [_MIGRATION_016, _MIGRATION_017]
        if route == "upgrade":
            assert apply_migrations(migrated) == chain[len(legacy_files) :]
        assert get_applied_migrations(migrated) == chain
        assert apply_migrations(migrated) == []
        assert migrated.execute("PRAGMA foreign_key_check").fetchone() is None
        after = [tuple(row) for row in migrated.execute("SELECT * FROM lens_presets ORDER BY id")]
        assert after == [(*row, None) for row in before]
        assert (*orphan, None) in after
        assert [
            row["name"] for row in migrated.execute("PRAGMA index_info(idx_lens_presets_context)")
        ] == ["context_id", "is_custom"]
        args = {
            "name": "Novo preset",
            "methodology": "bazin",
            "params": {"target_yield_decimal": "0.2"},
        }
        with pytest.raises(TypeError, match="context_id"):
            register_custom_lens(migrated, **args)

        for owner, other in (("PF", "PJ"), ("PJ", "PF")):
            [public] = _evaluate(migrated, "bazin", context_id=owner, instrument_id=asset)[
                "results"
            ]
            assert public["ceiling_price_decimal"] == "100"
            new = register_custom_lens(migrated, context_id=owner, **args)
            [owned] = _evaluate(
                migrated,
                "custom",
                context_id=owner,
                instrument_id=asset,
                preset_id=new["preset_id"],
            )["results"]
            assert new["context_id"] == owner and owned["ceiling_price_decimal"] == "30"
            for preset_id, context in ((orphan[0], owner), (new["preset_id"], other)):
                with pytest.raises(PfoError) as failure:
                    _evaluate(
                        migrated,
                        "custom",
                        context_id=context,
                        instrument_id=asset,
                        preset_id=preset_id,
                    )
                assert failure.value.code == "NOT_FOUND"
                assert failure.value.message == "Preset de lente não encontrado."
                assert failure.value.details == {}


@pytest.mark.parametrize("route", ["upgrade", "restore"])
def test_migrate_scoped_016_variant_converges_cleanly_on_017(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    scoped_migrations = tmp_path / "migrations-scoped-016"
    scoped_migrations.mkdir()
    legacy_files = sorted(
        file for file in migrator.MIGRATIONS_DIR.glob("*.sql") if file.stem <= _MIGRATION_016
    )
    assert len(legacy_files) == 16 and legacy_files[-1].stem == _MIGRATION_016
    for file in legacy_files:
        shutil.copyfile(file, scoped_migrations / file.name)
    # Emulate the intermediate 5559b28 variant where 016 already created context_id
    # before 017 existed in schema_migrations.
    scoped_016_path = scoped_migrations / f"{_MIGRATION_016}.sql"
    scoped_016_sql = scoped_016_path.read_text(encoding="utf-8").replace(
        "is_custom INTEGER NOT NULL DEFAULT 0 CHECK (is_custom IN (0, 1)),",
        (
            "is_custom INTEGER NOT NULL DEFAULT 0 CHECK (is_custom IN (0, 1)),\n"
            "    context_id TEXT REFERENCES contexts(id),"
        ),
    )
    scoped_016_sql = scoped_016_sql.replace(
        "VALUES\n",
        "VALUES\n",
    )
    scoped_016_path.write_text(
        scoped_016_sql
        + "\nCREATE INDEX IF NOT EXISTS idx_lens_presets_context ON lens_presets (context_id, is_custom);\n",
        encoding="utf-8",
    )

    original = tmp_path / "scoped_original.db"
    archive = tmp_path / "scoped_previous.pfo"
    passphrase = secrets.token_urlsafe(24)
    with monkeypatch.context() as scoped:
        scoped.setattr(migrator, "MIGRATIONS_DIR", scoped_migrations)
        with closing(connect(original)) as conn:
            assert apply_migrations(conn) == [file.stem for file in legacy_files]
            assert "context_id" in {
                row["name"] for row in conn.execute("PRAGMA table_info(lens_presets)")
            }
            init_system(conn, contexts=["PF", "PJ"])
            asset = _instrument(conn, "Ativo variante 016 com dono")
            _cache(conn, asset, {"avg_div_5y_decimal": "6"})
            pf_preset = register_custom_lens(
                conn,
                context_id="PF",
                name="Preset PF pré-017",
                methodology="bazin",
                params={"target_yield_decimal": "0.10"},
            )
            pj_preset = register_custom_lens(
                conn,
                context_id="PJ",
                name="Preset PJ pré-017",
                methodology="bazin",
                params={"target_yield_decimal": "0.20"},
            )
            before = [
                tuple(row)
                for row in conn.execute(
                    "SELECT id, name, methodology_type, params_json, is_custom, context_id "
                    "FROM lens_presets ORDER BY id"
                )
            ]
            if route == "restore":
                snapshot, _ = export_pfo_archive(conn, output_path=archive, passphrase=passphrase)
                assert snapshot["encrypted"] and get_applied_migrations(conn)[-1] == _MIGRATION_016

    target = original
    if route == "restore":
        target = tmp_path / "scoped_restored.db"
        result, code = dispatch(
            [
                "portability",
                "restore",
                "--db",
                str(target),
                "--passphrase-stdin",
                "--json",
                json.dumps({"input_path": str(archive)}),
            ],
            stdin_text=passphrase + "\n",
        )
        assert code == 0 and result.ok and result.data["restored"] and result.data["encrypted"]

    with closing(connect(target)) as migrated:
        chain = _expected_migration_chain()
        assert chain[15:17] == [_MIGRATION_016, _MIGRATION_017]
        if route == "upgrade":
            assert apply_migrations(migrated) == chain[len(legacy_files) :]
        assert get_applied_migrations(migrated) == chain
        assert apply_migrations(migrated) == []
        assert migrated.execute("PRAGMA foreign_key_check").fetchone() is None
        after = [
            tuple(row)
            for row in migrated.execute(
                "SELECT id, name, methodology_type, params_json, is_custom, context_id "
                "FROM lens_presets ORDER BY id"
            )
        ]
        assert after == before
        [pf_res] = _evaluate(
            migrated,
            "custom",
            context_id="PF",
            instrument_id=asset,
            preset_id=pf_preset["preset_id"],
        )["results"]
        [pj_res] = _evaluate(
            migrated,
            "custom",
            context_id="PJ",
            instrument_id=asset,
            preset_id=pj_preset["preset_id"],
        )["results"]
        assert pf_res["ceiling_price_decimal"] == "60"
        assert pj_res["ceiling_price_decimal"] == "30"
        for blocked_preset, wrong_ctx in (
            (pf_preset["preset_id"], "PJ"),
            (pj_preset["preset_id"], "PF"),
        ):
            with pytest.raises(PfoError) as failure:
                _evaluate(
                    migrated,
                    "custom",
                    context_id=wrong_ctx,
                    instrument_id=asset,
                    preset_id=blocked_preset,
                )
            assert failure.value.code == "NOT_FOUND"
            assert failure.value.details == {}
