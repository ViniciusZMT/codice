"""Finance Core: Accounts CRUD and deterministic balances (FR-006, BR-001, BR-011)."""

from __future__ import annotations

import sqlite3
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso, parse_iso_date, today_in_tz
from pfo.core.confirmation import require_confirmation
from pfo.core.contexts import get_timezone, require_active_context
from pfo.core.errors import PfoError
from pfo.core.money import format_brl, validate_cents
from pfo.storage.db import bump_db_revision, transaction

VALID_CURRENCIES = frozenset({"BRL", "USD", "EUR", "GBP"})
_INCOME_NATURES = frozenset({"BASE_RECORRENTE", "DECIMO_TERCEIRO", "BONUS", "REEMBOLSO", "OUTRO"})
_EVENT_TYPES = frozenset(
    {
        "REVENUE",
        "DEDUCTION",
        "OPEX",
        "FIN_EXPENSE",
        "ASSET_ACQUISITION",
        "LOAN_PAYMENT",
        "TRANSFER",
        "TRANSIT",
        "REFUND",
        "EQUITY",
    }
)
_MAX_SAFE_CENTS = 2**53 - 1


def compute_account_balance_cents(conn: sqlite3.Connection, account_id: str) -> int:
    """Compute exact integer-cent balance: initial + sum(active transactions)."""
    row = conn.execute(
        """
        SELECT initial_balance_cents, context_id, currency
        FROM accounts WHERE id = ? AND deleted_at IS NULL
        """,
        (account_id,),
    ).fetchone()
    if row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Conta '{account_id}' não encontrada.",
            details={"account_id": account_id},
        )
    tx_row = conn.execute(
        """
        SELECT COALESCE(SUM(amount_cents), 0) AS tx_sum
        FROM transactions
        WHERE account_id = ? AND context_id = ? AND currency = ? AND deleted_at IS NULL
        """,
        (account_id, row["context_id"], row["currency"]),
    ).fetchone()
    return int(row["initial_balance_cents"]) + int(tx_row["tx_sum"])


def _optional_enum(value: str | None, allowed: frozenset[str], field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value.strip().upper() not in allowed:
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' inválido.")
    return value.strip().upper()


def normalize_currency(value: object) -> str:
    if not isinstance(value, str) or value.strip().upper() not in VALID_CURRENCIES:
        raise PfoError("VALIDATION_ERROR", "Moeda inválida. Use BRL, USD, EUR ou GBP.")
    return value.strip().upper()


def _source_id(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 200
        or not value.isprintable()
    ):
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' inválido.")
    return value.strip()


def create_transaction(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    amount_cents: int,
    context_id: str | None = None,
    description: str = "",
    category: str = "OUTROS",
    occurred_on: str | None = None,
    is_recurring_income: bool = False,
    income_nature: str | None = None,
    currency: str | None = None,
    economic_event_type: str | None = None,
    recognition_date: str | None = None,
    fitid: str | None = None,
    end_to_end_id: str | None = None,
    is_transit: bool = False,
    principal_cents: int = 0,
    interest_cents: int = 0,
    loan_id: str | None = None,
) -> dict[str, Any]:
    """Record a direct cash movement in the account's native currency."""
    amount = validate_cents(amount_cents, allow_zero=False, allow_negative=True)
    # Components retain their signs when imported (e.g. a financing reversal).
    principal = validate_cents(principal_cents, field_name="principal_cents", allow_negative=True)
    interest = validate_cents(interest_cents, field_name="interest_cents", allow_negative=True)
    if any(abs(number) > _MAX_SAFE_CENTS for number in (amount, principal, interest)):
        raise PfoError("VALIDATION_ERROR", "Valor em centavos acima do limite seguro.")
    if type(is_recurring_income) is not bool or type(is_transit) is not bool:
        raise PfoError(
            "VALIDATION_ERROR", "Marcadores de receita recorrente e trânsito devem ser booleanos."
        )
    if not isinstance(description, str) or not isinstance(category, str):
        raise PfoError("VALIDATION_ERROR", "Descrição e categoria devem ser texto.")
    nature = _optional_enum(income_nature, _INCOME_NATURES, "income_nature")
    event = _optional_enum(economic_event_type, _EVENT_TYPES, "economic_event_type")
    native = normalize_currency(currency) if currency is not None else None
    if is_transit and event not in (None, "TRANSIT"):
        raise PfoError("VALIDATION_ERROR", "O tipo econômico informado não é de trânsito.")
    transit = is_transit or event == "TRANSIT"
    source_fitid = _source_id(fitid, "fitid")
    source_e2e = _source_id(end_to_end_id, "end_to_end_id")
    loan = _source_id(loan_id, "loan_id")
    recognized = (
        parse_iso_date(recognition_date, field_name="recognition_date").isoformat()
        if recognition_date is not None
        else None
    )
    with transaction(conn, immediate=True):
        account = conn.execute(
            "SELECT context_id, currency FROM accounts WHERE id = ? AND deleted_at IS NULL",
            (account_id,),
        ).fetchone()
        if account is None:
            raise PfoError("NOT_FOUND", "Conta não encontrada.")
        ctx = require_active_context(
            conn, context_id if context_id is not None else str(account["context_id"])
        )
        if ctx != account["context_id"]:
            raise PfoError("NOT_FOUND", "Conta não encontrada neste contexto.")
        native = native or str(account["currency"])
        if native != account["currency"]:
            raise PfoError("VALIDATION_ERROR", "Movimento deve usar a moeda nativa da conta.")
        if (
            loan is not None
            and conn.execute(
                "SELECT 1 FROM loans WHERE id = ? AND context_id = ? AND deleted_at IS NULL",
                (loan, ctx),
            ).fetchone()
            is None
        ):
            raise PfoError("NOT_FOUND", "Financiamento não encontrado neste contexto.")
        occurred = (
            parse_iso_date(occurred_on, field_name="occurred_on")
            if occurred_on is not None
            else today_in_tz(get_timezone(conn))
        ).isoformat()
        entity, now = new_id("tx"), now_utc_iso()
        conn.execute(
            """
            INSERT INTO transactions (
                id, context_id, account_id, amount_cents, description, category, occurred_on,
                created_at, currency, base_amount_cents, is_recurring_income, income_nature,
                economic_event_type, recognition_date, fitid, end_to_end_id, is_transit,
                principal_cents, interest_cents, loan_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity,
                ctx,
                account_id,
                amount,
                description.strip(),
                category.strip().upper() or "OUTROS",
                occurred,
                now,
                native,
                amount if native == "BRL" else None,
                int(is_recurring_income),
                nature,
                "TRANSIT" if transit else event,
                recognized,
                source_fitid,
                source_e2e,
                int(transit),
                principal,
                interest,
                loan,
            ),
        )
        record_audit(
            conn,
            entity_type="transactions",
            entity_id=entity,
            action="CREATE",
            before=None,
            after={
                "context_id": ctx,
                "account_id": account_id,
                "currency": native,
                "amount_cents": amount,
                "occurred_on": occurred,
            },
        )
        bump_db_revision(conn)
        row = conn.execute("SELECT * FROM transactions WHERE id = ?", (entity,)).fetchone()
        return dict(row)


def get_account(conn: sqlite3.Connection, account_id: str) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT id, context_id, name, type, initial_balance_cents, currency,
               blocked_cents, created_at, updated_at, conglomerate_id, fgc_eligible
        FROM accounts
        WHERE id = ? AND deleted_at IS NULL
        """,
        (account_id,),
    ).fetchone()
    if row is None:
        raise PfoError(
            "NOT_FOUND",
            f"Conta '{account_id}' não encontrada.",
            details={"account_id": account_id},
        )
    require_active_context(conn, str(row["context_id"]))
    return _account_with_balance(conn, row)


def _account_with_balance(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    bal = compute_account_balance_cents(conn, str(row["id"]))
    return {
        **dict(row),
        "fgc_eligible": bool(row["fgc_eligible"]),
        "current_balance_cents": bal,
        "current_balance_brl": format_brl(bal) if row["currency"] == "BRL" else None,
    }


def _validate_conglomerate(conn: sqlite3.Connection, value: str | None) -> str | None:
    if value is None:
        return None
    ref = _source_id(value, "conglomerate_id")
    if (
        ref is None
        or conn.execute("SELECT 1 FROM financial_conglomerates WHERE id = ?", (ref,)).fetchone()
        is None
    ):
        raise PfoError("NOT_FOUND", "Conglomerado financeiro não cadastrado.")
    return ref


def create_account(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    name: str,
    account_type: str = "CORRENTE",
    initial_balance_cents: int = 0,
    currency: str = "BRL",
    blocked_cents: int = 0,
    conglomerate_id: str | None = None,
    fgc_eligible: bool = False,
) -> dict[str, Any]:
    clean_name = name.strip() if isinstance(name, str) else ""
    if not clean_name:
        raise PfoError("VALIDATION_ERROR", "Nome da conta é obrigatório.")
    init_cents = validate_cents(
        initial_balance_cents,
        field_name="initial_balance_cents",
        allow_zero=True,
        allow_negative=True,
    )
    native = normalize_currency(currency)
    blocked = validate_cents(blocked_cents, field_name="blocked_cents")
    if blocked > _MAX_SAFE_CENTS:
        raise PfoError("VALIDATION_ERROR", "Bloqueio em centavos acima do limite seguro.")
    if type(fgc_eligible) is not bool:
        raise PfoError("VALIDATION_ERROR", "fgc_eligible deve ser booleano.")
    acc_id = new_id("acc")
    now = now_utc_iso()
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        group = _validate_conglomerate(conn, conglomerate_id)
        conn.execute(
            """
            INSERT INTO accounts (
                id, context_id, name, type, initial_balance_cents, currency,
                blocked_cents, created_at, updated_at, conglomerate_id, fgc_eligible
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                acc_id,
                ctx,
                clean_name,
                account_type.strip().upper(),
                init_cents,
                native,
                blocked,
                now,
                now,
                group,
                int(fgc_eligible),
            ),
        )
        record_audit(
            conn,
            entity_type="accounts",
            entity_id=acc_id,
            action="CREATE",
            before=None,
            after={
                "id": acc_id,
                "context_id": ctx,
                "name": clean_name,
                "type": account_type.strip().upper(),
                "initial_balance_cents": init_cents,
                "currency": native,
                "blocked_cents": blocked,
                "conglomerate_id": group,
                "fgc_eligible": fgc_eligible,
            },
        )
        bump_db_revision(conn)
    return get_account(conn, acc_id)


def list_accounts(conn: sqlite3.Connection, *, context_id: str) -> dict[str, Any]:
    ctx = require_active_context(conn, context_id)
    rows = conn.execute(
        """
        SELECT id, context_id, name, type, initial_balance_cents, currency,
               blocked_cents, created_at, updated_at, conglomerate_id, fgc_eligible
        FROM accounts
        WHERE context_id = ? AND deleted_at IS NULL
        ORDER BY name ASC, id ASC
        """,
        (ctx,),
    ).fetchall()
    items = [_account_with_balance(conn, row) for row in rows]
    by_currency: dict[str, int] = {}
    for item in items:
        native = str(item["currency"])
        by_currency[native] = by_currency.get(native, 0) + int(item["current_balance_cents"])
    total_cents = by_currency.get("BRL", 0)
    return {
        "context_id": ctx,
        "accounts": items,
        "total_balance_cents": total_cents,
        "total_balance_brl": format_brl(total_cents),
        "total_balances_by_currency": by_currency,
    }


def update_account(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    name: str | None = None,
    account_type: str | None = None,
    initial_balance_cents: int | None = None,
    conglomerate_id: str | None = None,
    fgc_eligible: bool | None = None,
    clear_conglomerate: bool = False,
) -> dict[str, Any]:
    if fgc_eligible is not None and type(fgc_eligible) is not bool:
        raise PfoError("VALIDATION_ERROR", "fgc_eligible deve ser booleano.")
    if type(clear_conglomerate) is not bool or (clear_conglomerate and conglomerate_id is not None):
        raise PfoError("VALIDATION_ERROR", "Escolha vincular ou desvincular a conta.")
    with transaction(conn, immediate=True):
        row = conn.execute(
            """
            SELECT id, context_id, name, type, initial_balance_cents, currency,
                   blocked_cents, deleted_at, created_at, updated_at, conglomerate_id, fgc_eligible
            FROM accounts
            WHERE id = ? AND deleted_at IS NULL
            """,
            (account_id,),
        ).fetchone()
        if row is None:
            raise PfoError("NOT_FOUND", f"Conta '{account_id}' não encontrada.")
        require_active_context(conn, str(row["context_id"]))
        before = dict(row)
        new_name = name.strip() if name is not None else str(row["name"])
        if not new_name:
            raise PfoError("VALIDATION_ERROR", "Nome da conta não pode ser vazio.")
        new_type = account_type.strip().upper() if account_type is not None else str(row["type"])
        new_init = (
            validate_cents(
                initial_balance_cents,
                field_name="initial_balance_cents",
                allow_zero=True,
                allow_negative=True,
            )
            if initial_balance_cents is not None
            else int(row["initial_balance_cents"])
        )
        group = row["conglomerate_id"]
        if clear_conglomerate or conglomerate_id is not None:
            group = _validate_conglomerate(conn, conglomerate_id)
        eligible = bool(row["fgc_eligible"]) if fgc_eligible is None else fgc_eligible
        now = now_utc_iso()
        conn.execute(
            """
            UPDATE accounts
            SET name = ?, type = ?, initial_balance_cents = ?, updated_at = ?,
                conglomerate_id = ?, fgc_eligible = ?
            WHERE id = ?
            """,
            (new_name, new_type, new_init, now, group, int(eligible), account_id),
        )
        after = {
            **before,
            "name": new_name,
            "type": new_type,
            "initial_balance_cents": new_init,
            "conglomerate_id": group,
            "fgc_eligible": eligible,
            "updated_at": now,
        }
        record_audit(
            conn,
            entity_type="accounts",
            entity_id=account_id,
            action="UPDATE",
            before=before,
            after=after,
        )
        bump_db_revision(conn)
    return get_account(conn, account_id)


def delete_account(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT id, context_id, name, type, initial_balance_cents, currency,
               blocked_cents, deleted_at, created_at, updated_at
        FROM accounts
        WHERE id = ? AND deleted_at IS NULL
        """,
        (account_id,),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", f"Conta '{account_id}' não encontrada.")
    require_active_context(conn, str(row["context_id"]))

    tx_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE account_id = ? AND deleted_at IS NULL",
            (account_id,),
        ).fetchone()[0]
    )
    if tx_count > 0:
        require_confirmation(
            conn,
            token=confirm_token,
            operation="finance.account.delete",
            target_id=account_id,
            params={"account_id": account_id},
            impact={"linked_transactions": tx_count},
        )

    now = now_utc_iso()
    with transaction(conn, immediate=True):
        before = dict(row)
        conn.execute(
            "UPDATE accounts SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, account_id),
        )
        audit_id = record_audit(
            conn,
            entity_type="accounts",
            entity_id=account_id,
            action="SOFT_DELETE",
            before=before,
            after={**before, "deleted_at": now},
        )
        bump_db_revision(conn)
    return {"deleted": True, "account_id": account_id, "audit_id": audit_id}
