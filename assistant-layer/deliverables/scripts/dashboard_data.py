"""Read PFO v5 report sources and provide a deterministic synthetic preview."""

from __future__ import annotations

import calendar
import json
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

CONTEXTS = ("PF", "PJ")
EXPENSE_FIELDS = ("deductions_cents", "opex_cents", "depreciation_cents", "financial_expense_cents")


def rows(data, key):
    return data.get(key, []) if data is not None else None


class Engine:
    def __init__(self, binary: str, db: Path):
        self.binary = binary
        self.db = db.resolve(strict=True)
        if not self.db.is_file():
            raise ValueError("Informe um banco PFO existente.")

    def query(self, command: str, **params):
        try:
            result = subprocess.run(
                [self.binary, "--db", str(self.db), *command.split(), "--json", json.dumps(params)],
                capture_output=True, encoding="utf-8", timeout=45, check=False,
            )
            payload = json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None
        if (result.returncode != 0 or not isinstance(payload, dict) or payload.get("ok") is not True
                or payload.get("contract_version") != "5.0"):
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    def active(self):
        result = self.query("core context list")
        if result is None:
            raise ValueError("Não foi possível verificar os contextos no Códice.")
        active = {item["id"] for item in result["contexts"] if item.get("is_active") is True}
        return tuple(ctx for ctx in CONTEXTS if ctx in active)


@contextmanager
def snapshot_engine(binary: str, db: Path):
    """Run PFO reads against a consistent copy without migrating the source."""
    source = db.resolve(strict=True)
    if not source.is_file():
        raise ValueError("Informe um banco PFO existente.")
    with TemporaryDirectory(prefix="pfo-dashboard-") as directory:
        snapshot = Path(directory) / "dashboard.db"
        try:
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live:
                with closing(sqlite3.connect(snapshot)) as copy:
                    live.backup(copy)
        except sqlite3.Error as exc:
            raise ValueError("Não foi possível ler o banco PFO.") from exc
        yield Engine(binary, snapshot)


def period(month, ref_date):
    first = date.fromisoformat(month + "-01")
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    if first > ref_date:
        raise ValueError("O mês de referência é posterior à data de referência.")
    return first, min(last, ref_date)


def brl(report):
    if report is None:
        return None
    return report.get("by_currency", {}).get("BRL", report if report.get("currency") == "BRL" else None)


def dre_totals(data):
    if data is None or not all(isinstance(data.get(k), int) for k in (*EXPENSE_FIELDS, "revenue_cents", "financial_income_cents", "net_income_cents")):
        return None
    return {
        "income": data["revenue_cents"] + data["financial_income_cents"],
        "expense": sum(data[k] for k in EXPENSE_FIELDS),
        "net": data["net_income_cents"],
        "lines": [
            ("Receita operacional", data["revenue_cents"]), ("Receita financeira", data["financial_income_cents"]),
            ("Deduções", data["deductions_cents"]), ("Despesas operacionais", data["opex_cents"]),
            ("Depreciação", data["depreciation_cents"]), ("Despesas financeiras", data["financial_expense_cents"]),
        ],
    }


def local_indicators(db, context, first, last, include_expenses, include_transfers, include_mail, include_history):
    """Read only aggregates for v5 data without a matching CLI summary."""
    result = {}
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            if include_expenses:
                # Combine direct debits and purchases; exclude settlement of card invoices and internal transfers.
                # Refunds are counted in the period they were recorded. Only BRL entries are compared.
                result["expenses"] = conn.execute("""
                    WITH activity(category, cents) AS (
                        SELECT category, -amount_cents
                        FROM transactions
                        WHERE context_id = :ctx AND currency = 'BRL' AND occurred_on BETWEEN :start AND :end
                          AND amount_cents < 0 AND transfer_group_id IS NULL AND invoice_id IS NULL
                          AND COALESCE(is_transit, 0) = 0 AND deleted_at IS NULL
                        UNION ALL
                        SELECT p.category, p.total_cents
                        FROM card_purchases p JOIN credit_cards c ON c.id = p.card_id
                        WHERE c.context_id = :ctx AND p.purchase_date BETWEEN :start AND :end
                          AND p.deleted_at IS NULL
                        UNION ALL
                        SELECT p.category, -r.amount_cents FROM card_refunds r
                        JOIN card_purchases p ON p.id = r.purchase_id
                        JOIN credit_cards c ON c.id = p.card_id
                        WHERE c.context_id = :ctx AND r.refunded_on BETWEEN :start AND :end
                          AND r.deleted_at IS NULL AND p.deleted_at IS NULL
                    )
                    SELECT COALESCE(NULLIF(category, ''), 'Sem categoria'), SUM(cents) AS total
                    FROM activity GROUP BY 1 ORDER BY total DESC, 1
                """, {"ctx": context, "start": first.isoformat(), "end": last.isoformat()}).fetchall()
            if include_transfers:
                result["transfers"] = dict(conn.execute("""
                    SELECT item.transfer_nature, SUM(ABS(item.amount_cents))
                    FROM transactions item
                    WHERE item.context_id = ? AND item.currency = 'BRL' AND item.occurred_on BETWEEN ? AND ?
                      AND item.deleted_at IS NULL AND item.transfer_nature IN
                        ('PRO_LABORE', 'DISTRIBUICAO_LUCROS', 'APORTE', 'REEMBOLSO')
                      AND EXISTS (SELECT 1 FROM transactions other
                        WHERE other.transfer_group_id = item.transfer_group_id
                          AND other.context_id <> item.context_id AND other.deleted_at IS NULL)
                    GROUP BY item.transfer_nature
                """, (context, first.isoformat(), last.isoformat())).fetchall())
            if include_mail:
                # Counts only; never select addresses, subjects, contents or attachments.
                result["mail"], result["beneficiary_alert"] = conn.execute("""
                    SELECT COUNT(*), COUNT(CASE WHEN json_type(c.diff_summary_json, '$.beneficiary_cnpj') IS NOT NULL THEN 1 END)
                    FROM mail_doc_conflicts c JOIN mail_extracted_docs d ON d.doc_id = c.incoming_doc_id
                    WHERE c.profile_id = ? AND d.profile_id = c.profile_id
                      AND c.status = 'OPEN' AND d.doc_type = 'BOLETO' AND substr(c.created_at, 1, 10) <= ?
                """, (context, last.isoformat())).fetchone()
            if include_history:
                # Closed months with actual movements. Invoice payments contribute to
                # cash outflow here, while transfers and transit never count as spending.
                spending = conn.execute("""
                    SELECT substr(occurred_on, 1, 7),
                           SUM(CASE WHEN amount_cents < 0 THEN -amount_cents ELSE 0 END)
                    FROM transactions WHERE context_id = ? AND currency = 'BRL' AND deleted_at IS NULL
                      AND transfer_group_id IS NULL AND COALESCE(is_transit, 0) = 0
                      AND occurred_on < ? AND amount_cents <> 0
                    GROUP BY 1 ORDER BY 1 DESC LIMIT 6
                """, (context, first.isoformat())).fetchall()
                result["history_count"] = len(spending)
                result["insufficient_history"] = len(spending) < 2
                if len(spending) >= 2:
                    result["average_spend"] = int(
                        round(Decimal(sum(amount for _, amount in spending)) / len(spending))
                    )
    except sqlite3.Error:
        # A report can still show supported data when an optional schema is unavailable.
        pass
    return result


_RF_CLASSES = frozenset({"RENDA_FIXA_CDB", "RENDA_FIXA_LCI_LCA", "TESOURO_DIRETO"})


def _enrich_ledger_and_ips(db, query, data, positions, last):
    """Populate cost-basis concentration and IPS fallback when market/curve valuation is incomplete."""
    catalog = {}
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            for inst_id, asset_class, currency in conn.execute(
                "SELECT id, asset_class, currency FROM instruments"
            ):
                catalog[str(inst_id)] = (str(asset_class), str(currency))
    except sqlite3.Error:
        return

    brl_costs = []
    cost_by_class = {}
    for pos in positions:
        if pos.get("quantity_unknown"):
            continue
        cost = pos.get("cost_total_cents")
        if not isinstance(cost, int) or isinstance(cost, bool) or cost <= 0:
            continue
        asset_class, currency = catalog.get(str(pos.get("instrument_id")), ("", ""))
        if currency != "BRL" or not asset_class:
            continue
        brl_costs.append(cost)
        cost_by_class[asset_class] = cost_by_class.get(asset_class, 0) + cost

    if brl_costs:
        total_cost = sum(brl_costs)
        data["ledger_total_cents"] = total_cost
        data["concentration"] = Decimal(max(brl_costs)) * 100 / Decimal(total_cost)

    ips = data.get("ips")
    if ips and ips.get("valuation_complete") is not True and cost_by_class:
        targets = ips.get("target_weights_pct") or {}
        existing = ips.get("current_values_by_class_cents") or {}
        merged = {}
        agg_costs = {}
        for asset_class, amount in cost_by_class.items():
            key = "RENDA_FIXA" if asset_class in _RF_CLASSES and "RENDA_FIXA" in targets else asset_class
            agg_costs[key] = agg_costs.get(key, 0) + amount
        for key in sorted(set(existing) | set(agg_costs)):
            val = existing.get(key, 0)
            if not isinstance(val, int) or val <= 0:
                val = agg_costs.get(key, 0)
            if val > 0:
                merged[key] = val
        liquid_cash = ips.get("eligible_liquid_cash_cents")
        if isinstance(liquid_cash, int) and liquid_cash > 0 and merged.get("CAIXA", 0) <= 0:
            merged["CAIXA"] = liquid_cash
        if merged:
            fallback = query(
                "wealth ips status",
                as_of_date=last.isoformat(),
                current_values_by_class_cents=merged,
            )
            if fallback is not None:
                data["ips"] = fallback
                data["ips_cost_basis"] = True


def collect_live(engine, mode, contexts, month, ref_date, amortization, extra_expense):
    first, last = period(month, ref_date)
    snapshot = {}
    for ctx in contexts:
        def query(command, **params):
            return engine.query(command, context_id=ctx, **params)

        data = {}
        summary = query("finance report summary", reference_date=ref_date.isoformat(), days=60)
        summary = summary or {}
        forecast = summary.get("forecast")
        if forecast is None:
            forecast = query("finance forecast", reference_date=ref_date.isoformat(), days=60)
        data["forecast"] = forecast
        data["balance_now"] = (forecast or {}).get("start_balance_cents")
        if data["balance_now"] is None:
            accounts = summary.get("accounts", {})
            brl_accounts = [a["current_balance_cents"] for a in accounts.get("items", [])
                            if a.get("currency") == "BRL" and isinstance(a.get("current_balance_cents"), int)]
            if brl_accounts:
                data["balance_now"] = sum(brl_accounts)
        data["cards"] = summary.get("cards", {}).get("items")
        data["invoices"] = summary.get("open_invoices", {}).get("items")
        data["bills"] = summary.get("upcoming_bills", {}).get("items")

        if mode in {"leigo", "analise-geral"}:
            data["envelopes"] = rows(query("finance envelope status", reference_month=month), "envelopes")
            radar = query("wealth radar scan", reference_date=ref_date.isoformat())
            data["radar"] = radar
            if mode == "leigo":
                start_at = ref_date.isoformat() + "T00:00:00-03:00"
                end_at = (ref_date + timedelta(days=6)).isoformat() + "T23:59:59-03:00"
                data["agenda"] = rows(query("agenda list", start_from=start_at, end_until=end_at), "events")

        if mode in {"empresarial", "dre-indicadores", "analise-geral"}:
            if ctx == "PJ":
                prior = (first - timedelta(days=1)).isoformat()[:7]
                dre = query("accounting dre", start_month=prior if mode == "dre-indicadores" else month, end_month=month)
                monthly = (dre or {}).get("monthly", [])
                current = next((row for row in monthly if row.get("month") == month), None)
                data["dre"] = dre_totals(brl(current))
                previous = next((row for row in monthly if row.get("month") == prior), None)
                data["previous_dre"] = dre_totals(brl(previous))
                data["accrual_facts"] = (dre or {}).get("accrual_coverage", {}).get("total_facts")
            if mode != "analise-geral":
                data["cash"] = brl(query("accounting cash-view", start_date=first.isoformat(), end_date=last.isoformat()))
        if mode in {"empresarial", "dre-indicadores", "investimentos"}:
            data["balance_sheet"] = brl(query("accounting balance-sheet", as_of_date=last.isoformat()))
        if mode == "dre-indicadores" or (ctx == "PF" and mode in {"profissional", "analise-geral"}):
            data["dti"] = query("finance dti", reference_month=month)
        if mode in {"profissional", "analise-geral", "investimentos"}:
            data["loans"] = query("wealth loan list")
        if mode in {"profissional", "investimentos"}:
            data["ips"] = query("wealth ips status", as_of_date=last.isoformat())
            data["fgc"] = query("wealth fgc status", as_of_date=last.isoformat())
            ledger = query("wealth ledger positions", as_of_date=last.isoformat())
            positions = (ledger or {}).get("positions", [])
            if ledger is not None:
                data["cost_unknown"] = sum(row.get("cost_status") == "COST_UNKNOWN" for row in positions)
                data["pending"] = sum(row.get("cost_status") == "PENDING_PROOF" for row in positions)
                data["uses_ledger"] = bool(positions)
            if positions:
                _enrich_ledger_and_ips(engine.db, query, data, positions, last)
            if mode == "investimentos":
                data["positions"] = query("wealth investment summary", reference_date=last.isoformat())
            if amortization:
                loan = next((x for x in (data["loans"] or {}).get("loans", [])
                             if x.get("outstanding_principal_cents", 0) > 0), None)
                if loan:
                    data["amortization"] = engine.query(
                        "wealth loan simulate-amortization", loan_id=loan["id"], extra_payment_cents=amortization
                    )
        if mode == "empresarial" and extra_expense:
            data["what_if"] = query("finance what-if", reference_date=ref_date.isoformat(),
                                   reference_month=month, days=60,
                                   extra_expenses=[{"due_date": ref_date.isoformat(), "amount_cents": extra_expense,
                                                    "description": "Despesa adicional simulada"}])
        data.update(local_indicators(engine.db, ctx, first, last, mode == "analise-geral",
                                     mode == "empresarial", mode in {"empresarial", "analise-geral"},
                                     mode in {"leigo", "dre-indicadores"}))
        snapshot[ctx] = data
    return snapshot


def collect_demo(contexts, ref_date):
    """Use the approved examples; all figures here are explicitly illustrative."""
    def forecast(start, values):
        points = [{"date": (ref_date + timedelta(days=offset)).isoformat(), "end_balance_cents": value}
                  for offset, value in zip((0, 12, 24, 36, 44, 60), values)]
        deficits = [{"date": row["date"], "deficit_cents": row["end_balance_cents"]} for row in points
                    if row["end_balance_cents"] < 0]
        return {"start_balance_cents": start, "end_balance_cents": values[-1], "daily_series": points,
                "deficit_days": deficits}
    def offset(days):
        return (ref_date + timedelta(days=days)).isoformat()
    def ips_band(name, value, target, low, high):
        return {"asset_class": name, "current_weight_pct": value, "target_weight_pct": target,
                "band_pct": {"min_pct": low, "max_pct": high},
                "status": "OVERWEIGHT" if value > high else "IN_BAND"}
    def fgc_row(name, exposure):
        return {"name": name, "exposure_cents": exposure, "fgc_limit_cents": 25000000, "exposure_complete": True}
    amortization = {"system": "SAC", "extra_payment_cents": 500000, "non_destructive": True,
                    "reduce_term": {"interest_saved_cents": 184000, "first_installment_cents": 126000},
                    "reduce_installment": {"interest_saved_cents": 98000, "first_installment_cents": 109000}}
    pf = {
        "balance_now": 248060, "forecast": forecast(248060, [248060, 295000, 122000, 120000, -42000, -42000]),
        "cards": [{"id": "pf-card", "limit_total_cents": 300000, "committed_cents": 186000,
                   "limit_available_cents": 114000}],
        "invoices": [{"card_id": "pf-card", "due_date": offset(10), "remaining_cents": 74260}],
        "bills": [{"description": "Internet", "direction": "PAYABLE", "due_date": offset(2), "remaining_cents": 12990},
                  {"description": "Energia", "direction": "PAYABLE", "due_date": offset(6), "remaining_cents": 18120}],
        "agenda": [{"title": "Dentista", "start_at": offset(4) + "T14:30:00-03:00"}],
        "envelopes": [{"category": n, "spent_cents": s, "effective_limit_cents": limit,
                       "utilization_percent": p} for n, s, limit, p in
                      [("Mercado", 68400, 76000, 90), ("Transporte", 21600, 45000, 48), ("Farmácia", 18800, 18000, 104.4)]],
        "radar": {"uncatalogued_recurrences": [{"merchant": "Clube de leitura", "average_cents": 2490},
                                              {"merchant": "Armazenamento extra", "average_cents": 1290}], "total_alerts": 2},
        "dti": {"dti_base_percent": None, "insufficient_income": True, "base_income_months": []},
        "cash": {"inflows_cents": 720000, "outflows_cents": 546000, "net_cash_flow_cents": 174000},
        "balance_sheet": {"total_assets_cents": 27640000, "total_liabilities_cents": 7840000, "equity_cents": 19800000},
        "loans": {"total_outstanding_cents": 7840000, "loans": [{"outstanding_principal_cents": 7840000}]},
        "amortization": amortization, "commitments": 164000, "average_spend": 134000,
        "insufficient_history": True,
        "ips": {"bands": [ips_band("RENDA_FIXA", 64, 60, 55, 65), ips_band("ACOES", 20, 25, 20, 30),
                          ips_band("FIIS", 10, 10, 8, 12), ips_band("CAIXA", 6, 5, 3, 5)], "liquidity_pct": "31"},
        "fgc": {"by_conglomerate": [fgc_row("Conglomerado A", 17500000), fgc_row("Conglomerado B", 22000000),
                                   fgc_row("Conglomerado C", 8000000)]},
        "positions": {"total_value_cents": 62500000}, "concentration": 24, "cost_unknown": 1, "pending": 1,
        "expenses": [("Mercado", 68400), ("Moradia", 64000), ("Saúde", 34000), ("Educação", 29500),
                     ("Transporte", 21600), ("Outros", 17700), ("Assinaturas", 15200),
                     ("Serviços", 14800), ("Lazer", 14800)],
    }
    pj = {
        "balance_now": 2185000, "forecast": forecast(2185000, [2185000, 2300000, 2190000, 2480000, 2390000, 2714000]),
        "dre": {"income": 1840000, "expense": 1120000, "net": 720000,
                "lines": [("Serviços", 1360000), ("Produtos", 480000), ("Equipe e serviços", 620000),
                          ("Fornecedores", 330000), ("Estrutura", 170000)], "income_lines": 2},
        "cash": {"inflows_cents": 1690000, "outflows_cents": 1060000, "net_cash_flow_cents": 630000},
        "balance_sheet": {"total_assets_cents": 5780000, "total_liabilities_cents": 1520000, "equity_cents": 4260000},
        "accrual_facts": 5, "average_spend": 1040000, "commitments": 830000,
        "cards": [{"limit_total_cents": 300000, "committed_cents": 162000, "limit_available_cents": 138000}],
        "invoices": [], "bills": [{"description": "Fornecedor", "direction": "PAYABLE", "due_date": offset(7),
                                   "remaining_cents": 140000}],
        "mail": 2, "beneficiary_alert": 1, "envelopes": [], "radar": {"total_alerts": 0},
        "transfers": {"PRO_LABORE": 200000, "DISTRIBUICAO_LUCROS": 150000, "APORTE": 80000, "REEMBOLSO": 18000},
        "what_if": {"read_only_isolated": True, "baseline": {"forecast": {"end_balance_cents": 2714000}},
                    "simulated": {"forecast": {"end_balance_cents": 2610000}}},
        "expenses": [("Equipe", 620000), ("Fornecedores", 330000), ("Estrutura", 170000)],
        "positions": {"total_value_cents": 8000000}, "fgc": {"by_conglomerate": [fgc_row("Conglomerado C", 8000000)]},
        "loans": {"total_outstanding_cents": 1520000, "loans": [{"outstanding_principal_cents": 1520000}]},
    }
    demo = {"PF": pf, "PJ": pj}
    return {ctx: demo[ctx] for ctx in contexts}
