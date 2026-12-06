"""Render and validate one context's double-entry Beancount ledger."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path
from typing import Any

from beancount import loader

from pfo.accounting.fixed_assets import compute_asset_depreciation_for_month, list_fixed_assets
from pfo.accounting.reports import (
    _MOVEMENT_CTE,
    _allocations,
    _bank_accounts,
    _bills,
    _card_principals,
    _card_targets,
    _cards,
    _cents,
    _investments,
    _linked_principals,
    _loan_principal,
    _loans,
    _rows,
)
from pfo.core.clock import add_months, parse_iso_date
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.logging import ensure_safe_path_within
from pfo.core.money import parse_decimal_rate
from pfo.storage.db import transaction

_OPENING = "Equity:Opening-Balances"
_UNCLASSIFIED = "Equity:Unclassified"
_TRANSIT = "Liabilities:StatementTransit"
_CAPITAL = "Assets:AcquisitionClearing"
_FX_FEES = "Expenses:FXFees"
_FINANCE_CHARGES = "Expenses:Financial"
_INTEREST_INCOME = "Income:Interest"


def _id(value: object) -> str:
    return "A" + sha256(str(value).encode()).hexdigest()[:24]


def _sub(parent: str, id_value: object) -> str:
    return f"{parent}:{_id(id_value)}"


def _money(cents: int) -> str:
    units, remainder = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}{units}.{remainder:02d}"


def _bill_account(bill: dict[str, Any]) -> str:
    base = "Assets:Receivables" if bill["direction"] == "RECEIVABLE" else "Liabilities:Payables"
    return _sub(base, bill["id"])


def _economic_account(kind: str | None) -> str:
    return {
        "REVENUE": "Income:Operations",
        "DEDUCTION": "Income:Deductions",
        "OPEX": "Expenses:Operations",
        "FIN_EXPENSE": _FINANCE_CHARGES,
        "ASSET": _CAPITAL,
        "ASSET_ACQUISITION": _CAPITAL,
        "LIABILITY": "Liabilities:Unclassified",
        "EQUITY": "Equity:OwnerCapital",
        "TRANSIT": _TRANSIT,
        "TRANSFER": "Equity:OtherTransfers",
    }.get(kind or "", _UNCLASSIFIED)


@dataclass(frozen=True)
class Posting:
    account: str
    amount: int
    currency: str
    price: str = ""


@dataclass
class Book:
    entries: list[tuple[str, int, str, list[Posting]]] = field(default_factory=list)
    accounts: set[str] = field(default_factory=lambda: {_OPENING})

    def add(self, day: str, order: int, memo: str, pieces: list[Posting]) -> None:
        actual = [p for p in pieces if p.amount]
        if not actual:
            return
        self.accounts.update(p.account for p in actual)
        self.entries.append((day, order, memo, actual))

    def pair(
        self, day: str, order: int, memo: str, debit: str, credit: str, cents: int, ccy: str
    ) -> None:
        self.add(day, order, memo, [Posting(debit, cents, ccy), Posting(credit, -cents, ccy)])

    def render(self, *, context_id: str, bank_accounts: list[dict[str, Any]], cutoff: date) -> str:
        first = min((entry[0] for entry in self.entries), default=cutoff.isoformat())
        lines = [
            f'option "title" "PFO - {context_id}"',
            'option "operating_currency" "BRL"',
            "",
        ]
        self.accounts.update(_sub("Assets:Bank", row["id"]) for row in bank_accounts)
        lines.extend(f"{first} open {account}" for account in sorted(self.accounts))
        lines.append("")
        for day, _, memo, pieces in sorted(self.entries, key=lambda entry: entry[:3]):
            lines.append(f'{day} * "{memo}"')
            for p in pieces:
                lines.append(f"  {p.account}  {_money(p.amount)} {p.currency}{p.price}")
            lines.append("")
        next_day = (cutoff + timedelta(days=1)).isoformat()
        for row in bank_accounts:
            bank = _sub("Assets:Bank", row["id"])
            lines.append(
                f"{next_day} balance {bank}  {_money(_cents(row['balance_cents']))} {row['currency']}"
            )
        return "\n".join(lines) + "\n"


def _is_loan_draw(row: dict[str, Any]) -> bool:
    return bool(
        row["currency"] == "BRL"
        and row["loan_id"]
        and row["amount_cents"] > 0
        and row["kind"] not in {"REFUND", "LOAN_PAYMENT"}
    )


def _post_loan_and_assets(
    book: Book,
    assets: list[dict[str, Any]],
    loans: list[dict[str, Any]],
    movements: list[dict[str, Any]],
    cutoff: date,
) -> None:
    day = cutoff.isoformat()
    drawn: Counter[str] = Counter()
    funding_day: dict[str, str] = {}
    for t in movements:
        if _is_loan_draw(t) and t["occurred_on"] <= day:
            drawn[t["loan_id"]] += t["amount_cents"]
            funding_day.setdefault(t["loan_id"], t["occurred_on"])
    capital = {loan["id"]: _cents(loan["principal_cents"]) for loan in loans}
    remaining: dict[str, int] = dict(capital)
    acquires: dict[str, str] = {}
    for asset in assets:
        arrived = asset["acquisition_date"]
        if arrived > day:
            continue
        value = _cents(asset["cost_cents"])
        loan_id = asset["loan_id"]
        financed = min(value, max(0, remaining.get(loan_id, 0) - drawn[loan_id]))
        fixed = _sub("Assets:Fixed", asset["id"])
        pieces = [Posting(fixed, value, "BRL")]
        if funded := financed:
            remaining[loan_id] -= funded
            acquires.setdefault(loan_id, arrived)
            pieces.append(Posting(_sub("Liabilities:Loans", loan_id), -funded, "BRL"))
        if financed != value:
            pieces.append(Posting(_CAPITAL, -(value - financed), "BRL"))
        book.add(arrived, 12, "Aquisição de imobilizado", pieces)
        service = parse_iso_date(asset["in_service_date"])
        month = service.replace(day=1)
        for elapsed in range(asset["useful_life_months"]):
            when = service if elapsed == 0 else month
            if when > cutoff:
                break
            dep = compute_asset_depreciation_for_month(asset, when.isoformat()[:7])
            book.pair(
                when.isoformat(),
                40,
                "Depreciação linear",
                "Expenses:Depreciation",
                _sub("Assets:AccumulatedDepreciation", asset["id"]),
                dep,
                "BRL",
            )
            if (month.year, month.month) == (cutoff.year, cutoff.month):
                break
            month = add_months(month, 1)
    for loan in loans:
        lid = loan["id"]
        originated = min(
            loan["start_date"],
            acquires.get(lid, loan["start_date"]),
            funding_day.get(lid, loan["start_date"]),
        )
        if originated <= day:
            book.pair(
                originated,
                11,
                "Reconhecimento de financiamento",
                _sub("Assets:FinancingClearing", lid),
                _sub("Liabilities:Loans", lid),
                remaining[lid],
                "BRL",
            )


def _fx_sources(conn: sqlite3.Connection, ctx: str) -> dict[str, str]:
    return {
        str(group): str(native)
        for group, native in conn.execute(
            """
        SELECT transfer_group_id,currency FROM transactions
        WHERE context_id = ? AND deleted_at IS NULL AND transfer_group_id IS NOT NULL
            AND fx_rate_decimal IS NOT NULL AND amount_cents < 0
        """,
            (ctx,),
        )
    }


def _post_fx(book: Book, row: dict[str, Any], *, bank: str, src_currency: str | None) -> None:
    amount = _cents(row["amount_cents"])
    source = src_currency or row["currency"]
    currency = row["currency"]
    bridge = _sub("Assets:FXTransit", row["transfer_group_id"])
    if amount < 0:
        fees = _cents(row["iof_cents"]) + _cents(row["fee_cents"])
        if fees > -amount:
            raise PfoError("INTEGRITY_ERROR", "Encargos cambiais excedem o débito.")
        book.add(
            row["occurred_on"],
            25,
            "Câmbio: débito observado",
            [
                Posting(bank, amount, currency),
                Posting(bridge, -amount - fees, currency),
                Posting(_FX_FEES, fees, currency),
            ],
        )
        return
    base = _cents(row["base_amount_cents"])
    if src_currency is None or currency == source or base <= 0:
        raise PfoError("INTEGRITY_ERROR", "Crédito cambial sem contrapartida histórica válida.")
    rate = parse_decimal_rate(row["fx_rate_decimal"])
    if rate <= 0 or not -18 <= rate.adjusted() <= 15 or len(rate.as_tuple().digits) > 32:
        raise PfoError("INTEGRITY_ERROR", "Taxa histórica do câmbio inválida.")
    with localcontext() as dc:
        dc.prec = 80
        # A repeating quotient has no finite unit price. Use the exact observed total.
        priced = (
            f" @ {rate:f} {source}"
            if Decimal(amount) * rate == base
            else f" @@ {_money(base)} {source}"
        )
    book.add(
        row["occurred_on"],
        26,
        "Câmbio: crédito observado",
        [
            Posting(bank, amount, currency, priced),
            Posting(bridge, -base, source),
        ],
    )


def _post_bank(
    book: Book,
    row: dict[str, Any],
    *,
    day: str,
    bill_map: dict[str, dict[str, Any]],
    allocations: list[dict[str, Any]],
    card_targets: dict[tuple[str, str], str],
    fx_sources: dict[str, str],
    transfer_counts: Counter[str],
) -> None:
    amount, cash_day, ccy = _cents(row["amount_cents"]), row["occurred_on"], row["currency"]
    sign = 1 if amount > 0 else -1
    bank = _sub("Assets:Bank", row["account_id"])
    group = row["transfer_group_id"]
    if group is not None:
        if cash_day <= day:
            if row["fx_rate_decimal"] is not None:
                _post_fx(book, row, bank=bank, src_currency=fx_sources.get(group))
            else:
                counter = (
                    _sub("Assets:InternalTransfers", group)
                    if transfer_counts[group] > 1
                    else "Equity:OwnerTransfers"
                )
                book.pair(cash_day, 25, "Transferência", bank, counter, amount, ccy)
        return

    parts = [Posting(bank, amount, ccy)]
    interest = _cents(row["actual_interest"])
    fees = _cents(row["fee_cents"]) + _cents(row["iof_cents"])
    transit = _cents(row["cash_transit"])
    if transit:
        parts.append(Posting(_TRANSIT, -transit, ccy))
    if interest and transit != amount:
        parts.append(
            Posting(_INTEREST_INCOME if sign > 0 else _FINANCE_CHARGES, -sign * interest, ccy)
        )
    if fees:
        parts.append(Posting(_FINANCE_CHARGES, fees, ccy))
    principals = _linked_principals(row, allocations, bill_map)
    for bid, value in principals:
        parts.append(Posting(_bill_account(bill_map[bid]), -sign * value, ccy))
    for split in allocations:
        if split["target_type"] == "BILL" and split["component_type"] == "DISCOUNT":
            parts.append(
                Posting(
                    "Income:SettlementDiscounts" if sign < 0 else "Expenses:SettlementDiscounts",
                    sign * abs(_cents(split["amount_cents"])),
                    ccy,
                )
            )
    loan_principal = _loan_principal(row, allocations)
    for lid, value in loan_principal:
        parts.append(Posting(_sub("Liabilities:Loans", lid), -sign * value, ccy))
    card_principal = _card_principals(
        row, allocations, card_targets, sum(value for _, value in principals + loan_principal)
    )
    for cid, value in card_principal:
        parts.append(Posting(_sub("Liabilities:CreditCards", cid), -sign * value, ccy))
    balance = -sum(p.amount for p in parts)
    if balance:
        if _is_loan_draw(row):
            counter = _sub("Assets:FinancingClearing", row["loan_id"])
        elif (
            principals
            or loan_principal
            or card_principal
            or transit
            or row["bill_id"] is not None
            or row["invoice_id"] is not None
        ):
            counter = _UNCLASSIFIED
        else:
            economic = _economic_account(row["kind"])
            if (
                row["recognition_date"]
                and row["accrual_day"] != cash_day
                and economic
                in {
                    "Income:Operations",
                    "Income:Deductions",
                    "Expenses:Operations",
                }
            ):
                counter = _sub(
                    "Assets:AccrualClearing" if amount > 0 else "Liabilities:AccrualClearing",
                    row["id"],
                )
                if row["accrual_day"] <= day:
                    book.pair(
                        row["accrual_day"],
                        15,
                        "Competência de movimento direto",
                        economic,
                        counter,
                        balance,
                        ccy,
                    )
            else:
                counter = economic
        parts.append(Posting(counter, balance, ccy))
    if cash_day <= day:
        book.add(cash_day, 30, "Movimento bancário observado", parts)


def _gen_book(conn: sqlite3.Connection, ctx: str, cutoff: date) -> tuple[str, int]:
    day = cutoff.isoformat()
    book = Book()
    banks = _bank_accounts(conn, ctx, day)
    movement_rows = _rows(
        conn,
        _MOVEMENT_CTE + " SELECT * FROM tx ORDER BY occurred_on,id",
        ctx=ctx,
        end=day,
    )
    assets = list_fixed_assets(conn, context_id=ctx)
    _post_loan_and_assets(book, assets, _loans(conn, ctx), movement_rows, cutoff)
    bill_map = {row["id"]: row for row in _bills(conn, ctx, day)}
    for bill in bill_map.values():
        signed = _cents(bill["amount_cents"]) * (1 if bill["direction"] == "RECEIVABLE" else -1)
        book.pair(
            bill["accrual_day"],
            15,
            "Competência de obrigação",
            _bill_account(bill),
            _economic_account(bill["kind"]),
            signed,
            bill["currency"],
        )
    for row in _cards(conn, ctx, day):
        book.pair(
            row["day"],
            16,
            "Compra de cartão" if row["event"] == "PURCHASE" else "Estorno de cartão",
            _economic_account(row["kind"]),
            _sub("Liabilities:CreditCards", row["card_id"]),
            _cents(row["amount_cents"]),
            "BRL",
        )
    for investment in _investments(conn, ctx, day):
        book.pair(
            day,
            45,
            "Posição de investimentos na data do livro",
            _sub("Assets:Investments", investment["id"]),
            "Equity:InvestmentValuation",
            _cents(investment["balance_cents"]),
            investment["currency"],
        )
    alloc = _allocations(conn, ctx, day)
    card_targets = _card_targets(conn, ctx)
    sources = _fx_sources(conn, ctx)
    transfers: Counter[str] = Counter(
        t["transfer_group_id"] for t in movement_rows if t["transfer_group_id"]
    )
    for row in movement_rows:
        _post_bank(
            book,
            row,
            day=day,
            bill_map=bill_map,
            allocations=alloc.get(row["id"], []),
            card_targets=card_targets,
            fx_sources=sources,
            transfer_counts=transfers,
        )
    anchor = min((item[0] for item in book.entries), default=day)
    for bank in banks:
        book.pair(
            anchor,
            0,
            "Saldo inicial registrado",
            _sub("Assets:Bank", bank["id"]),
            _OPENING,
            _cents(bank["initial_balance_cents"]),
            bank["currency"],
        )
    return book.render(context_id=ctx, bank_accounts=banks, cutoff=cutoff), len(book.entries)


def _reject_links(candidate: Path) -> None:
    for part in (candidate, *candidate.parents):
        junction_check = getattr(part, "is_junction", None)
        if part.is_symlink() or (junction_check is not None and junction_check()):
            raise PfoError(
                "SECURITY_ERROR", "Links e junções não são permitidos no caminho do livro."
            )


def _output_destination(conn: sqlite3.Connection, raw: str | Path) -> Path:
    database = next(
        (str(row[2]) for row in conn.execute("PRAGMA database_list") if row[1] == "main"), ""
    )
    if not database:
        raise PfoError("SECURITY_ERROR", "A exportação em arquivo exige banco local em disco.")
    base = Path(database).parent
    candidate = base / Path(raw).expanduser()
    _reject_links(candidate)
    dest = ensure_safe_path_within(base, candidate)
    if dest.suffix.casefold() != ".beancount":
        raise PfoError("VALIDATION_ERROR", "O destino deve terminar em .beancount.")
    return dest


def _publish(destination: Path, content: str) -> None:
    tmp: Path | None = None
    try:
        _reject_links(destination)
        with tempfile.NamedTemporaryFile(
            dir=destination.parent,
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=".bean-export-",
            delete=False,
        ) as stream:
            tmp = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        _reject_links(destination)
        os.link(tmp, destination)
    except FileExistsError as exc:
        raise PfoError(
            "VALIDATION_ERROR", "O livro de destino já existe. Escolha outro nome."
        ) from exc
    except OSError as exc:
        raise PfoError(
            "VALIDATION_ERROR", "Não foi possível publicar o livro no destino solicitado."
        ) from exc
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def export_beancount(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    as_of_date: str,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    cutoff = parse_iso_date(as_of_date, field_name="as_of_date")
    if cutoff == date.max:
        raise PfoError("VALIDATION_ERROR", "A data não admite asserção no dia seguinte.")
    dest = _output_destination(conn, output_path) if output_path is not None else None
    with transaction(conn):
        ctx = require_active_context(conn, context_id)
        content, count = _gen_book(conn, ctx, cutoff)
    _, errors, _ = loader.load_string(content)
    if errors:
        raise PfoError(
            "INTEGRITY_ERROR",
            "O livro não passou na validação Beancount.",
            details={
                "error_count": len(errors),
                "error_types": sorted({type(e).__name__ for e in errors}),
            },
        )
    result: dict[str, Any] = {
        "context_id": ctx,
        "as_of_date": cutoff.isoformat(),
        "transaction_count": count,
        "validated": True,
        "validation_errors": 0,
    }
    if dest is not None:
        _publish(dest, content)
        result["output_path"] = str(dest)
    else:
        result["content"] = content
    return result
