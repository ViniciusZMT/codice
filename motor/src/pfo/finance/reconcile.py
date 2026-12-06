"""Statement reconciliation is separate from import deduplication (FR-041, BR-034)."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso
from pfo.core.confirmation import require_confirmation
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.finance.fx import validate_safe_cents
from pfo.storage.db import bump_db_revision, get_db_revision, transaction

_COMPONENTS = frozenset(
    {
        "PRINCIPAL",
        "INTEREST",
        "FINE",
        "DISCOUNT",
        "IOF",
        "FEE",
        "TRANSIT_EXCESS",
        "TRANSIT_REFUND",
        "REFUND",
    }
)
_TARGET_TYPES = frozenset(
    {
        "BILL",
        "INVOICE",
        "INSTALLMENT",
        "LOAN_INSTALLMENT",
        "TRANSIT",
        "TRANSACTION",
        "PURCHASE",
    }
)
_MUTABLE = frozenset({"PROPOSED", "AMBIGUOUS"})
_COMMAND = "finance.reconcile.confirm"
_MAX_BATCH = 500
_NEAR_DAYS = 7

_TARGET_SQL = """
WITH scope(ctx) AS (VALUES (?))
SELECT 'BILL' AS kind, b.id, b.currency, b.due_date AS day, b.description AS label,
       b.amount_cents AS principal, b.amount_cents AS nominal,
       CASE WHEN b.status IN ('PAGO', 'CANCELADO') THEN 0 ELSE b.amount_cents - b.paid_cents END AS open,
       CASE WHEN b.direction = 'PAYABLE' THEN -1 ELSE 1 END AS sign, NULL AS parent
FROM bills b JOIN scope ON b.context_id = scope.ctx WHERE b.deleted_at IS NULL
UNION ALL
SELECT 'INVOICE', i.id, 'BRL', i.due_date, c.name, SUM(x.amount_cents), SUM(x.amount_cents),
       CASE WHEN i.status = 'PAGA' THEN 0 ELSE SUM(x.amount_cents) - i.paid_cents END, -1, c.id
FROM card_invoices i JOIN credit_cards c ON c.id = i.card_id
JOIN card_installments x ON x.invoice_id = i.id AND x.deleted_at IS NULL
JOIN card_purchases p ON p.id = x.purchase_id AND p.deleted_at IS NULL
JOIN scope ON scope.ctx = c.context_id WHERE c.deleted_at IS NULL GROUP BY i.id
UNION ALL
SELECT 'INSTALLMENT', x.id, 'BRL', i.due_date, p.description, x.amount_cents, x.amount_cents,
       CASE WHEN i.status = 'PAGA' THEN 0 ELSE x.amount_cents END, -1, i.id
FROM card_installments x JOIN card_invoices i ON i.id = x.invoice_id
JOIN card_purchases p ON p.id = x.purchase_id AND p.deleted_at IS NULL
JOIN credit_cards c ON c.id = i.card_id AND c.id = p.card_id
JOIN scope ON scope.ctx = c.context_id WHERE x.deleted_at IS NULL AND c.deleted_at IS NULL
UNION ALL
SELECT 'PURCHASE', p.id, 'BRL', p.purchase_date, p.description, p.total_cents, p.total_cents,
       p.total_cents, -1, c.id
FROM card_purchases p JOIN credit_cards c ON c.id = p.card_id
JOIN scope ON scope.ctx = c.context_id WHERE p.deleted_at IS NULL AND c.deleted_at IS NULL
UNION ALL
SELECT 'LOAN_INSTALLMENT', x.id, 'BRL', x.due_date, l.name, x.amortization_cents,
       x.amortization_cents + x.interest_cents + x.fees_cents,
       CASE WHEN x.status = 'PENDENTE' THEN x.amortization_cents + x.interest_cents + x.fees_cents
            ELSE 0 END, -1, l.id
FROM loan_installments x JOIN loans l ON l.id = x.loan_id
JOIN scope ON scope.ctx = l.context_id WHERE l.deleted_at IS NULL
"""


def _integer(value: object) -> int:
    if type(value) is not int:
        raise PfoError(
            "INTEGRITY_ERROR", "Movimento, título ou alocação não está em centavos inteiros."
        )
    return value


@dataclass(frozen=True)
class Target:
    kind: str
    id: str
    currency: str
    day: str
    label: str
    principal: int
    nominal: int
    open: int
    sign: int
    parent: str | None
    references: frozenset[tuple[str, str]] = frozenset()


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 250:
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' inválido.")
    return value.strip()


def _distinct_ids(value: list[str], field: str) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_BATCH:
        raise PfoError("VALIDATION_ERROR", f"Informe até {_MAX_BATCH} IDs em '{field}'.")
    ids = [_text(entry, field) for entry in value]
    if len(set(ids)) != len(ids):
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' contém IDs repetidos.")
    return sorted(ids)


def _movements(conn: sqlite3.Connection, ctx: str) -> dict[str, sqlite3.Row]:
    return {
        str(row["id"]): row
        for row in conn.execute(
            """
            SELECT t.id, t.account_id, t.currency, t.amount_cents, t.description, t.occurred_on,
                   t.bill_id, t.invoice_id, t.loan_id, t.fitid, t.end_to_end_id, t.transit_group_id
            FROM transactions t JOIN accounts a
              ON a.id = t.account_id AND a.context_id = t.context_id AND a.currency = t.currency
            WHERE t.context_id = ? AND t.deleted_at IS NULL AND a.deleted_at IS NULL
            ORDER BY t.occurred_on, t.id
            """,
            (ctx,),
        )
    }


def _targets(
    conn: sqlite3.Connection,
    ctx: str,
    movements: dict[str, sqlite3.Row],
) -> dict[tuple[str, str], Target]:
    result = {}
    for r in conn.execute(_TARGET_SQL, (ctx,)):
        t = Target(
            str(r["kind"]),
            str(r["id"]),
            str(r["currency"]),
            str(r["day"]),
            str(r["label"]),
            _integer(r["principal"]),
            _integer(r["nominal"]),
            max(0, _integer(r["open"])),
            _integer(r["sign"]),
            r["parent"],
        )
        result[t.kind, t.id] = t
    for movement_id, r in movements.items():
        amount = _integer(r["amount_cents"])
        currency, day = str(r["currency"]), str(r["occurred_on"])
        t = Target(
            "TRANSACTION",
            movement_id,
            currency,
            day,
            str(r["description"]),
            abs(amount),
            abs(amount),
            abs(amount),
            -1 if amount < 0 else 1,
            r["account_id"],
            _references(r),
        )
        result[t.kind, t.id] = t
        if group := r["transit_group_id"]:
            # A group can involve two currencies, so validate the specific currency when resolving it.
            result["TRANSIT", f"{currency}/{group}"] = Target(
                "TRANSIT", group, currency, day, "", 0, 0, 0, 0, None
            )
    return result


def _ledger_allocations(conn: sqlite3.Connection, ctx: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            """
        SELECT r.* FROM reconciliation_allocations r JOIN transactions t
          ON t.id = r.movement_id AND t.context_id = r.context_id
        WHERE r.context_id = ? AND r.status <> 'REJECTED' AND t.deleted_at IS NULL
        """,
            (ctx,),
        )
    ]


def _contribution(row: dict[str, Any]) -> int:
    amount = _integer(row["amount_cents"])
    return -abs(amount) if row["component_type"] == "DISCOUNT" else abs(amount)


def _references(row: sqlite3.Row) -> frozenset[tuple[str, str]]:
    return frozenset((field, str(row[field])) for field in ("fitid", "end_to_end_id") if row[field])


def _ambiguities(movements: dict[str, sqlite3.Row]) -> dict[str, list[str]]:
    signatures: dict[tuple[Any, ...], list[sqlite3.Row]] = defaultdict(list)
    for row in movements.values():
        key = (
            row["account_id"],
            row["currency"],
            row["occurred_on"],
            row["amount_cents"],
            " ".join(str(row["description"]).casefold().split()),
        )
        signatures[key].append(row)
    result: dict[str, list[str]] = {}
    for group in signatures.values():
        if len(group) < 2:
            continue
        tokens = [_references(row) for row in group]
        counts = Counter(token for token_set in tokens for token in token_set)
        indistinguishable = [
            str(row["id"])
            for row, row_tokens in zip(group, tokens, strict=True)
            if not any(counts[token] == 1 for token in row_tokens)
        ]
        if len(indistinguishable) >= 2:
            result.update(
                (movement_id, sorted(indistinguishable)) for movement_id in indistinguishable
            )
    return result


def _score(
    movement: sqlite3.Row,
    target: Target,
    remaining: int,
) -> tuple[int, int, int, int] | None:
    if target.currency != movement["currency"] or target.open <= 0:
        return None
    if target.kind == "TRANSACTION" and target.id == movement["id"]:
        return None
    sign = -1 if movement["amount_cents"] < 0 else 1
    if target.kind != "TRANSACTION" and sign != target.sign:
        return None
    linked = (
        (target.kind == "BILL" and target.id == movement["bill_id"])
        or (target.kind == "INVOICE" and target.id == movement["invoice_id"])
        or (target.kind == "INSTALLMENT" and target.parent == movement["invoice_id"])
        or (target.kind == "LOAN_INSTALLMENT" and target.parent == movement["loan_id"])
    )
    diff = abs(remaining - target.open)
    if target.kind == "TRANSACTION":
        same_account = target.parent == movement["account_id"]
        source_refs = _references(movement)
        shared = source_refs & target.references
        if not same_account:
            shared = frozenset(ref for ref in shared if ref[0] != "fitid")
        conflicting_refs = bool(source_refs and target.references and not shared)
        matching_description = " ".join(target.label.casefold().split()) == " ".join(
            str(movement["description"]).casefold().split()
        )
        if diff or not (
            shared
            or (matching_description and same_account and not conflicting_refs)
            or (sign != target.sign and not same_account)
        ):
            return None
        linked = bool(shared)
    distance = abs(
        (date.fromisoformat(movement["occurred_on"]) - date.fromisoformat(target.day)).days
    )
    if not linked and distance > _NEAR_DAYS and diff:
        return None
    return (0 if linked else 1, 0 if diff == 0 else 1, distance, diff)


def _candidate(target: Target, remaining: int) -> dict[str, Any]:
    diff = remaining - target.open
    return {
        "target_type": target.kind,
        "target_id": target.id,
        "parent_id": target.parent,
        "currency": target.currency,
        "label": target.label,
        "date": target.day,
        "target_amount_cents": target.open,
        "principal_cents": target.principal,
        "diff_cents": diff,
        "explicit_component_required": diff > 0
        or (target.kind == "LOAN_INSTALLMENT" and remaining > target.principal),
        "can_be_partial": diff < 0,
    }


def _ambiguous_imports(
    conn: sqlite3.Connection,
    ctx: str,
    account_id: str | None,
) -> list[dict[str, Any]]:
    groups: dict[tuple[Any, ...], list[str]] = defaultdict(list)
    for row in conn.execute(
        """
        SELECT i.batch_id, i.account_id, i.fingerprint, i.staging_draft_id
        FROM import_dedup_ledger i
        JOIN staging_drafts d ON d.id = i.staging_draft_id AND d.context_id = i.context_id
        WHERE i.context_id = ? AND (? IS NULL OR i.account_id = ?) AND i.source_type = 'CSV'
          AND i.status = 'ACTIVE' AND d.status = 'PENDENTE_CONFIRMACAO'
        ORDER BY i.occurrence_index, i.staging_draft_id
        """,
        (ctx, account_id, account_id),
    ):
        groups[(row["batch_id"], row["account_id"], row["fingerprint"])].append(
            row["staging_draft_id"]
        )
    return [
        {"status": "AMBIGUOUS", "batch_id": batch, "account_id": account, "draft_ids": ids}
        for (batch, account, _), ids in groups.items()
        if len(ids) > 1
    ]


@dataclass
class _CandidateIndex:
    exact: dict[tuple[str, int], list[Target]]
    dated: dict[tuple[str, int], list[Target]]
    linked: dict[tuple[str, str], list[Target]]

    @classmethod
    def build(cls, targets: list[Target]) -> _CandidateIndex:
        index = cls(defaultdict(list), defaultdict(list), defaultdict(list))
        for item in targets:
            if item.open <= 0:
                continue
            index.exact[item.currency, item.open].append(item)
            if item.kind != "TRANSACTION":
                index.dated[item.currency, date.fromisoformat(item.day).toordinal()].append(item)
            if item.kind in {"BILL", "INVOICE"}:
                index.linked[item.kind, item.id].append(item)
            elif item.kind in {"INSTALLMENT", "LOAN_INSTALLMENT"} and item.parent:
                index.linked[item.kind, item.parent].append(item)
        return index

    def rank(
        self, movement: sqlite3.Row, remaining: int
    ) -> list[tuple[tuple[int, int, int, int], Target]]:
        currency = str(movement["currency"])
        shortlist = set(self.exact.get((currency, remaining), ()))
        for kind, link in (
            ("BILL", movement["bill_id"]),
            ("INVOICE", movement["invoice_id"]),
            ("INSTALLMENT", movement["invoice_id"]),
            ("LOAN_INSTALLMENT", movement["loan_id"]),
        ):
            shortlist.update(self.linked.get((kind, link), ()))
        ranked = [
            (score, target)
            for target in shortlist
            if (score := _score(movement, target, remaining)) is not None
        ]
        if not ranked:
            today = date.fromisoformat(movement["occurred_on"]).toordinal()
            ranked = [
                (score, target)
                for day in range(today - _NEAR_DAYS, today + _NEAR_DAYS + 1)
                for target in self.dated.get((currency, day), ())
                if (score := _score(movement, target, remaining)) is not None
            ]
        return sorted(ranked, key=lambda pair: (pair[0], pair[1].kind, pair[1].id))


def scan_reconciliation(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    account_id: str | None = None,
    movement_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Find candidates without selecting, updating, or consolidating actual cash movements."""
    with transaction(conn):
        ctx = require_active_context(conn, context_id)
        movements = _movements(conn, ctx)
        accounts = _text(account_id, "account_id") if account_id is not None else None
        if (
            accounts is not None
            and conn.execute(
                "SELECT 1 FROM accounts WHERE id = ? AND context_id = ? AND deleted_at IS NULL",
                (accounts, ctx),
            ).fetchone()
            is None
        ):
            raise PfoError("NOT_FOUND", "Conta ativa não encontrada neste contexto.")
        selected = (
            _distinct_ids(movement_ids, "movement_ids") if movement_ids is not None else movements
        )
        if any(
            mid not in movements
            or (
                movement_ids is not None
                and accounts is not None
                and movements[mid]["account_id"] != accounts
            )
            for mid in selected
        ):
            raise PfoError("NOT_FOUND", "Movimento ativo não encontrado neste recorte.")

        allocated: Counter[str] = Counter()
        applied: Counter[tuple[str, str]] = Counter()
        for allocation in _ledger_allocations(conn, ctx):
            if allocation["status"] == "CONFIRMED":
                allocated[allocation["movement_id"]] += _contribution(allocation)
                kind, component = allocation["target_type"], allocation["component_type"]
                if component == "PRINCIPAL" or (
                    kind == "LOAN_INSTALLMENT" and component in {"INTEREST", "FEE"}
                ):
                    applied[kind, allocation["target_id"]] += _contribution(allocation)
        targets = _targets(conn, ctx, movements)
        available = [
            replace(target, open=min(target.open, max(0, target.nominal - applied[key])))
            for key, target in targets.items()
        ]
        index = _CandidateIndex.build(available)
        duplicates = _ambiguities(movements)
        output = []
        for mid in selected:
            row = movements[mid]
            if accounts is not None and row["account_id"] != accounts:
                continue
            remaining = abs(_integer(row["amount_cents"])) - allocated[mid]
            if remaining <= 0:
                continue
            options = index.rank(row, remaining)
            best = [target for score, target in options if score == options[0][0]]
            similar = duplicates.get(mid, [])
            state = (
                "AMBIGUOUS" if similar or len(best) > 1 else ("PROPOSED" if best else "UNMATCHED")
            )
            candidates = [_candidate(target, remaining) for target in best]
            output.append(
                {
                    "movement_id": mid,
                    "status": state,
                    "remaining_cents": remaining,
                    "currency": row["currency"],
                    "competing_movement_ids": similar,
                    "candidates": candidates,
                    "diff_cents": candidates[0]["diff_cents"]
                    if len(candidates) == 1 and not similar
                    else None,
                }
            )
        ambiguous_imports = _ambiguous_imports(conn, ctx, accounts) if movement_ids is None else []
        status = (
            "AMBIGUOUS"
            if ambiguous_imports or any(r["status"] == "AMBIGUOUS" for r in output)
            else ("PROPOSED" if any(r["status"] == "PROPOSED" for r in output) else "UNMATCHED")
        )
        return {
            "context_id": ctx,
            "status": status,
            "movements": output,
            "ambiguous_imports": ambiguous_imports,
            "db_revision": get_db_revision(conn),
        }


def _parse_allocation(item: dict[str, Any]) -> dict[str, Any]:
    required = {"movement_id", "target_type", "target_id", "amount_cents"}
    if (
        not isinstance(item, dict)
        or not required <= item.keys()
        or item.keys() - (required | {"status", "component_type"})
    ):
        raise PfoError(
            "VALIDATION_ERROR", "Informe movimento, alvo, valor e componente da alocação."
        )
    target = _text(item["target_type"], "target_type").upper()
    component = _text(item.get("component_type", "PRINCIPAL"), "component_type").upper()
    status = _text(item.get("status", "PROPOSED"), "status").upper()
    if target not in _TARGET_TYPES or component not in _COMPONENTS or status not in _MUTABLE:
        raise PfoError("VALIDATION_ERROR", "Tipo de alvo, componente ou estado inválido.")
    if (target == "TRANSIT") != (component in {"TRANSIT_EXCESS", "TRANSIT_REFUND"}):
        raise PfoError(
            "VALIDATION_ERROR", "Alocações transitórias exigem componente e alvo de trânsito."
        )
    cents = validate_safe_cents(
        item["amount_cents"],
        field_name="amount_cents",
        allow_zero=False,
        allow_negative=component in {"DISCOUNT", "TRANSIT_REFUND"},
    )
    if component in {"DISCOUNT", "TRANSIT_REFUND"}:
        cents = -abs(cents)
    return {
        "movement_id": _text(item["movement_id"], "movement_id"),
        "target_type": target,
        "target_id": _text(item["target_id"], "target_id"),
        "component_type": component,
        "amount_cents": cents,
        "status": status,
    }


def _validate_targets(
    rows: list[dict[str, Any]],
    movements: dict[str, sqlite3.Row],
    targets: dict[tuple[str, str], Target],
) -> set[tuple[str, str]]:
    principal_targets: set[tuple[str, str]] = set()
    for row in rows:
        mid, kind, target_id = row["movement_id"], row["target_type"], row["target_id"]
        if mid not in movements:
            raise PfoError("NOT_FOUND", "Movimento ativo não encontrado neste contexto.")
        movement = movements[mid]
        key = (kind, f"{movement['currency']}/{target_id}" if kind == "TRANSIT" else target_id)
        target = targets.get(key)
        if target is None:
            raise PfoError("NOT_FOUND", "Alvo ativo não encontrado neste contexto.")
        if target.currency != movement["currency"] or (kind == "TRANSACTION" and target_id == mid):
            raise PfoError(
                "VALIDATION_ERROR", "Moeda incompatível ou movimento alocado a si mesmo."
            )
        component = row["component_type"]
        if kind not in {"TRANSIT", "TRANSACTION"}:
            sign = -1 if movement["amount_cents"] < 0 else 1
            if sign != target.sign and component != "REFUND":
                raise PfoError("VALIDATION_ERROR", "Sentido do movimento incompatível com o alvo.")
            if component == "PRINCIPAL" and target.open <= 0:
                raise PfoError("VALIDATION_ERROR", "Alvo sem valor aberto para alocar principal.")
        if component == "PRINCIPAL":
            principal_targets.add((kind, target_id))
    return principal_targets


def _check_totals(
    rows: list[dict[str, Any]],
    movements: dict[str, sqlite3.Row],
    targets: dict[tuple[str, str], Target],
    movement_ids: set[str],
    principal_targets: set[tuple[str, str]],
    *,
    exact: bool,
) -> None:
    amounts: Counter[str] = Counter()
    principal: Counter[tuple[str, str]] = Counter()
    discounts: Counter[tuple[str, str, str]] = Counter()
    same_target_principal: Counter[tuple[str, str, str]] = Counter()
    for row in rows:
        mid = row["movement_id"]
        component = row["component_type"]
        kind, target_id = row["target_type"], row["target_id"]
        cents = _contribution(row)
        if mid in movement_ids:
            amounts[mid] += cents
            if component == "DISCOUNT":
                discounts[mid, kind, target_id] -= cents
            if component == "PRINCIPAL":
                same_target_principal[mid, kind, target_id] += cents
        if component == "PRINCIPAL":
            principal[kind, target_id] += cents
    if any(value > same_target_principal[key] for key, value in discounts.items()):
        raise PfoError(
            "VALIDATION_ERROR", "Desconto exige principal suficiente no mesmo alvo e movimento."
        )
    for mid in movement_ids:
        total = abs(_integer(movements[mid]["amount_cents"]))
        if not 0 <= amounts[mid] <= total:
            raise PfoError(
                "VALIDATION_ERROR",
                "Alocações ultrapassam o valor real do movimento.",
                details={
                    "movement_id": mid,
                    "movement_cents": total,
                    "allocated_cents": amounts[mid],
                },
            )
        if exact and amounts[mid] != total:
            raise PfoError(
                "VALIDATION_ERROR",
                "Diferença não explicada. Aloque o valor restante ou indique componente explícito.",
                details={"movement_id": mid, "diff_cents": total - amounts[mid]},
            )
    for key in principal_targets:
        if principal[key] > targets[key].principal:
            raise PfoError("VALIDATION_ERROR", "Principal alocado ultrapassa o limite do alvo.")


def allocate_reconciliation(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    allocations: list[dict[str, Any]],
) -> dict[str, Any]:
    if not isinstance(allocations, list) or not 1 <= len(allocations) <= _MAX_BATCH:
        raise PfoError("VALIDATION_ERROR", f"Informe de 1 a {_MAX_BATCH} alocações.")
    parsed = [_parse_allocation(item) for item in allocations]
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        movements = _movements(conn, ctx)
        targets = _targets(conn, ctx, movements)
        principal = _validate_targets(parsed, movements, targets)
        mids = {row["movement_id"] for row in parsed}
        prior = _ledger_allocations(conn, ctx)
        _check_totals(prior + parsed, movements, targets, mids, principal, exact=False)
        created = []
        for row in parsed:
            item = {
                "id": new_id("rec"),
                "context_id": ctx,
                **row,
                "created_at": now_utc_iso(),
                "confirmed_at": None,
            }
            conn.execute(
                """
                INSERT INTO reconciliation_allocations (id, context_id, movement_id, target_type,
                    target_id, amount_cents, component_type, status, created_at)
                VALUES (:id, :context_id, :movement_id, :target_type,
                    :target_id, :amount_cents, :component_type, :status, :created_at)
                """,
                item,
            )
            record_audit(
                conn,
                entity_type="reconciliation_allocations",
                entity_id=item["id"],
                action="PROPOSE",
                before=None,
                after=item,
            )
            created.append(item)
        revision = bump_db_revision(conn)
    return {"context_id": ctx, "allocations": created, "db_revision": revision}


def confirm_reconciliation(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    allocation_ids: list[str],
    confirm_token: str | None = None,
    action: str = "CONFIRM",
    channel: str = "CLI",
) -> dict[str, Any]:
    ids = _distinct_ids(allocation_ids, "allocation_ids")
    decision = _text(action, "action").upper()
    if decision not in {"CONFIRM", "REJECT"}:
        raise PfoError("VALIDATION_ERROR", "Ação inválida. Use CONFIRM ou REJECT.")
    if channel != "CLI":
        raise PfoError("CONFIRMATION_REQUIRED", "Conciliação exige confirmação humana fora do MCP.")
    pending: PfoError | None = None
    result: dict[str, Any] = {}
    with transaction(conn, immediate=True):
        ctx = require_active_context(conn, context_id)
        revision = get_db_revision(conn)
        ledger = _ledger_allocations(conn, ctx)
        by_id = {
            row["id"]: row
            for row in ledger
            if row["status"] in _MUTABLE and row["amount_cents"] != 0
        }
        if any(allocation_id not in by_id for allocation_id in ids):
            raise PfoError("NOT_FOUND", "Alocação pendente não encontrada neste contexto.")
        chosen = [by_id[allocation_id] for allocation_id in ids]
        if decision == "CONFIRM":
            movements = _movements(conn, ctx)
            targets = _targets(conn, ctx, movements)
            principal = _validate_targets(chosen, movements, targets)
            _check_totals(
                [row for row in ledger if row["status"] == "CONFIRMED"] + chosen,
                movements,
                targets,
                {row["movement_id"] for row in chosen},
                principal,
                exact=True,
            )
        try:
            require_confirmation(
                conn,
                token=confirm_token,
                operation=_COMMAND,
                target_id=ctx,
                context_id=ctx,
                db_revision=revision,
                params={"allocation_ids": ids, "action": decision},
                impact={"allocations": chosen},
                channel=channel,
            )
        except PfoError as exc:
            if confirm_token is not None or exc.code != "CONFIRMATION_REQUIRED":
                raise
            pending = exc  # Commit the challenge before surfacing it to the CLI.
        if pending is None:
            state = "CONFIRMED" if decision == "CONFIRM" else "REJECTED"
            at = now_utc_iso() if state == "CONFIRMED" else None
            changed = []
            for row in chosen:
                conn.execute(
                    "UPDATE reconciliation_allocations SET status = ?, confirmed_at = ? WHERE id = ? AND context_id = ?",
                    (state, at, row["id"], ctx),
                )
                after = {**row, "status": state, "confirmed_at": at}
                record_audit(
                    conn,
                    entity_type="reconciliation_allocations",
                    entity_id=row["id"],
                    action=decision,
                    before=row,
                    after=after,
                )
                changed.append(after)
            result = {
                "context_id": ctx,
                "status": state,
                "allocations": changed,
                "db_revision": bump_db_revision(conn),
            }
    if pending is not None:
        raise pending
    return result
