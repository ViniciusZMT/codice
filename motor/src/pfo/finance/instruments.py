"""Offline payment instrument parsing and obligation settlement (FR-035, BR-028)."""

from __future__ import annotations

import binascii
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso, parse_iso_date
from pfo.core.contexts import require_active_context
from pfo.core.errors import PfoError
from pfo.core.idempotency import get_idempotent_result, save_idempotent_result
from pfo.core.money import validate_cents
from pfo.storage.db import bump_db_revision, transaction

_BOLETO_RESET = date(2025, 2, 22)
_MAX_SAFE_CENTS = 2**53 - 1


def _invalid(message: str) -> PfoError:
    return PfoError("VALIDATION_ERROR", message)


def _tlv(data: str) -> dict[str, str]:
    result: dict[str, str] = {}
    offset = 0
    while offset < len(data):
        header = data[offset : offset + 4]
        if re.fullmatch(r"[0-9]{4}", header) is None:
            raise _invalid("Cabeçalho TLV inválido no BR Code.")
        tag, length = header[:2], int(header[2:])
        end = offset + 4 + length
        if not length or end > len(data) or tag in result:
            raise _invalid("Comprimento ou tag TLV inválidos no BR Code.")
        result[tag] = data[offset + 4 : end]
        offset = end
    return result


def parse_brcode(br_code_raw: str) -> dict[str, Any]:
    """Read Pix EMV MPM data locally. A location is data, never fetched."""
    if not isinstance(br_code_raw, str) or len(br_code_raw) > 4096:
        raise _invalid("BR Code inválido ou acima do limite.")
    data = br_code_raw.strip()
    if not data or not data.isprintable():
        raise _invalid("BR Code inválido.")
    top = _tlv(data)
    crc = top.get("63", "")
    if (
        not data.startswith("000201")
        or not data.endswith("6304" + crc)
        or next(reversed(top)) != "63"
        or re.fullmatch(r"[0-9a-fA-F]{4}", crc) is None
    ):
        raise _invalid("Formato ou CRC do BR Code inválido.")
    expected = binascii.crc_hqx(data[:-4].encode("utf-8"), 0xFFFF)
    if expected != int(crc, 16):
        raise _invalid("CRC16 do BR Code inválido.")
    pix_templates = []
    extra: dict[str, str] = {}
    for tag, value in top.items():
        if 26 <= int(tag) <= 51:
            template = _tlv(value)
            if "00" not in template:
                raise _invalid("Template de conta sem identificador no BR Code.")
            if template["00"].casefold() == "br.gov.bcb.pix":
                pix_templates.append(template)
        elif tag == "62":
            extra = _tlv(value)
        elif tag == "64" or 80 <= int(tag) <= 99:
            _tlv(value)
    if (
        len(pix_templates) != 1
        or not top.get("59")
        or not top.get("60")
        or top.get("53") != "986"
        or ("52" in top and re.fullmatch(r"[0-9]{4}", top["52"]) is None)
        or ("58" in top and top["58"] != "BR")
        or top.get("01") not in (None, "11", "12")
    ):
        raise _invalid("Campos obrigatórios ou identificador Pix inválidos no BR Code.")
    pix = pix_templates[0]
    key, location = pix.get("01"), pix.get("25")
    if (key is None) == (location is None):
        raise _invalid("BR Code deve conter uma chave Pix ou uma localização dinâmica.")
    amount: int | None = None
    if "54" in top:
        if re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", top["54"]) is None:
            raise _invalid("Valor monetário inválido no BR Code.")
        amount = int(Decimal(top["54"]) * 100)
    return {
        "kind": "PIX_DINAMICO" if location is not None else "PIX_ESTATICO",
        "gui": pix["00"],
        "pix_key": key,
        "pix_location": location,
        "merchant_name": top["59"],
        "merchant_city": top["60"],
        "currency_code": top["53"],
        "amount_cents": amount,
        "pix_txid": extra.get("05"),
        "valid": True,
    }


def _mod10(digits: str) -> int:
    total = 0
    for pos, char in enumerate(reversed(digits)):
        value = int(char) * (2 if pos % 2 == 0 else 1)
        total += value - 9 if value > 9 else value
    return (-total) % 10


def _mod11_remainder(digits: str) -> int:
    return sum(int(digit) * (2 + pos % 8) for pos, digit in enumerate(reversed(digits))) % 11


def _collection_digit(digits: str, reference: str) -> int:
    if reference in ("6", "7"):
        return _mod10(digits)
    remainder = _mod11_remainder(digits)
    if remainder in (0, 1):
        return 0
    return 1 if remainder == 10 else 11 - remainder


def _collection_payload(barcode: str) -> tuple[None, None, int | None]:
    reference = barcode[2]
    if (
        barcode[0] != "8"
        or barcode[1] not in "12345679"
        or reference not in "6789"
        or _collection_digit(barcode[:3] + barcode[4:], reference) != int(barcode[3])
    ):
        raise _invalid("Código ou dígito verificador de arrecadação inválido.")
    return None, None, int(barcode[4:15]) if reference in "68" else None


def parse_boleto(code: str, *, reference_date: date | str | None = None) -> dict[str, Any]:
    """Validate the local FEBRABAN representation without contacting a bank."""
    if not isinstance(code, str) or len(code) > 120 or not re.fullmatch(r"[0-9.\s-]+", code):
        raise _invalid("Código do boleto contém caracteres inválidos.")
    digits = re.sub(r"[.\s-]", "", code)
    count = len(digits)
    if count == 47:
        kind = "BOLETO_47"
        for start, end in ((0, 9), (10, 20), (21, 31)):
            if _mod10(digits[start:end]) != int(digits[end]):
                raise _invalid("Dígito verificador de campo do boleto inválido.")
        barcode = digits[:4] + digits[32:47] + digits[4:9] + digits[10:20] + digits[21:31]
    elif count == 48:
        kind = "ARRECADACAO_48"
        if digits[0] != "8" or digits[2] not in "6789":
            raise _invalid("Identificador de arrecadação inválido.")
        blocks = [digits[start : start + 12] for start in range(0, 48, 12)]
        for block in blocks:
            if _collection_digit(block[:11], digits[2]) != int(block[11]):
                raise _invalid("Dígito verificador de campo de arrecadação inválido.")
        barcode = "".join(block[:11] for block in blocks)
    elif count == 44:
        kind, barcode = "BARRAS_44", digits
    else:
        raise _invalid("Informe um código de 44, 47 ou 48 dígitos.")

    bank: str | None
    due: str | None = None
    if kind != "BOLETO_47" and barcode.startswith("8"):
        bank, due, amount = _collection_payload(barcode)
    else:
        remainder = 11 - _mod11_remainder(barcode[:4] + barcode[5:])
        expected = 1 if remainder in (0, 10, 11) else remainder
        if barcode[3] != "9" or int(barcode[4]) != expected:
            raise _invalid("Moeda ou dígito verificador geral do boleto inválido.")
        bank, amount = barcode[:3], int(barcode[9:19])
        factor = int(barcode[5:9])
        if factor:
            ref = (
                parse_iso_date(reference_date, field_name="reference_date")
                if isinstance(reference_date, str)
                else reference_date or date.today()
            )
            if ref >= _BOLETO_RESET:
                if factor < 1000:
                    raise _invalid("Fator de vencimento inválido para o ciclo atual.")
                due = (_BOLETO_RESET + timedelta(days=factor - 1000)).isoformat()
            else:
                due = (date(1997, 10, 7) + timedelta(days=factor)).isoformat()
    return {
        "kind": kind,
        "barcode_44": barcode,
        "bank_code": bank,
        "due_date": due,
        "amount_cents": amount,
        "valid": True,
    }


def get_obligation(conn: sqlite3.Connection, context_id: str, bill_id: str) -> sqlite3.Row:
    ctx = require_active_context(conn, context_id)
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM bills WHERE id = ? AND context_id = ? AND deleted_at IS NULL",
        (bill_id, ctx),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Obrigação não encontrada neste contexto.")
    if row["status"] == "CANCELADO":
        raise _invalid("Obrigação cancelada.")
    return row


def link_instrument(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    bill_id: str,
    code: str | None = None,
    br_code_raw: str | None = None,
    confirmed_link: bool = False,
    reference_date: date | str | None = None,
) -> dict[str, Any]:
    if confirmed_link is not True:
        raise PfoError("CONFIRMATION_REQUIRED", "Confirme explicitamente o vínculo do instrumento.")
    if (code is None) == (br_code_raw is None):
        raise _invalid("Informe apenas 'code' ou 'br_code_raw'.")
    parsed = (
        parse_boleto(code, reference_date=reference_date)
        if code is not None
        else parse_brcode(br_code_raw or "")
    )
    raw = br_code_raw.strip() if br_code_raw is not None else None
    barcode = parsed.get("barcode_44")
    with transaction(conn, immediate=True):
        bill = get_obligation(conn, context_id, bill_id)
        ctx = str(bill["context_id"])
        if bill["currency"] != "BRL":
            raise _invalid(
                "Instrumento em reais não pode ser vinculado a uma obrigação em outra moeda."
            )
        previous = conn.execute(
            """
            SELECT id, bill_id FROM payment_instruments
            WHERE context_id = ? AND (barcode = ? OR br_code_raw = ?) AND verified_link = 1
            """,
            (ctx, barcode, raw),
        ).fetchone()
        if previous is not None:
            if previous["bill_id"] != bill_id:
                raise _invalid("Instrumento já confirmado em outra obrigação deste contexto.")
            return {
                **parsed,
                "id": previous["id"],
                "bill_id": bill_id,
                "obligation_id": bill_id,
                "verified_link": True,
            }
        entity, now = new_id("inst"), now_utc_iso()
        conn.execute(
            """
            INSERT INTO payment_instruments
                (id, context_id, bill_id, kind, barcode, br_code_raw,
                 pix_txid, pix_location, amount_cents, due_date, status, verified_link,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ATIVO', 1, ?, ?)
            """,
            (
                entity,
                ctx,
                bill_id,
                parsed["kind"],
                barcode,
                raw,
                parsed.get("pix_txid"),
                parsed.get("pix_location"),
                parsed["amount_cents"],
                parsed.get("due_date"),
                now,
                now,
            ),
        )
        record_audit(
            conn,
            entity_type="payment_instruments",
            entity_id=entity,
            action="LINK",
            before=None,
            after={"context_id": ctx, "bill_id": bill_id, "kind": parsed["kind"]},
        )
        bump_db_revision(conn)
    return {
        **parsed,
        "id": entity,
        "bill_id": bill_id,
        "obligation_id": bill_id,
        "verified_link": True,
    }


def movement_reference(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 200
        or not value.isprintable()
    ):
        raise _invalid(f"Identificador '{field}' inválido.")
    return value.strip()


@dataclass(frozen=True)
class _Movement:
    id: str
    occurred_on: str
    amount: int
    interest: int
    external: str | None
    reverses: str | None


def _alloc_id(movement: str, component: str) -> str:
    return f"t021:{movement}:{component}"


def _write_allocation(
    conn: sqlite3.Connection,
    *,
    ctx: str,
    movement: str,
    target_type: str,
    target: str,
    amount: int,
    component: str,
    now: str,
) -> None:
    key = _alloc_id(movement, component)
    if not amount:
        conn.execute("DELETE FROM reconciliation_allocations WHERE id = ?", (key,))
        return
    conn.execute(
        """
        INSERT INTO reconciliation_allocations (id, context_id, movement_id, target_type, target_id,
            amount_cents, component_type, status, confirmed_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'CONFIRMED', ?, ?)
        ON CONFLICT(id) DO UPDATE SET amount_cents = excluded.amount_cents
        WHERE amount_cents != excluded.amount_cents
        """,
        (key, ctx, movement, target_type, target, amount, component, now, now),
    )


def _prior_principal(conn: sqlite3.Connection, group: str, bill_id: str) -> int:
    return sum(
        int(row[0])
        for row in conn.execute(
            """
        SELECT a.amount_cents FROM reconciliation_allocations a
        JOIN transactions t ON t.id = a.movement_id
        WHERE t.transit_group_id = ? AND a.target_type = 'BILL' AND a.target_id = ?
          AND a.id = 't021:' || t.id || ':PRINCIPAL'
        """,
            (group, bill_id),
        )
    )


def _result(
    conn: sqlite3.Connection, bill: sqlite3.Row, group: str, tx_id: str, *, duplicate: bool
) -> dict[str, Any]:
    balance = sum(
        int(row[0])
        for row in conn.execute(
            """
        SELECT a.amount_cents FROM reconciliation_allocations a
        JOIN transactions t ON t.id = a.movement_id
        WHERE t.transit_group_id = ? AND a.target_type = 'TRANSIT' AND a.target_id = ?
          AND a.status = 'CONFIRMED' AND t.deleted_at IS NULL
        """,
            (group, group),
        )
    )
    return {
        "bill_id": bill["id"],
        "obligation_id": bill["id"],
        "transaction_id": tx_id,
        "paid_cents": bill["paid_cents"],
        "bill_status": bill["status"],
        "transit_group_id": group,
        "transit_balance_cents": balance,
        "duplicate": duplicate,
    }


def _reallocate(conn: sqlite3.Connection, bill: sqlite3.Row, group: str, now: str) -> None:
    bill_id, ctx = str(bill["id"]), str(bill["context_id"])
    face = int(bill["amount_cents"])
    baseline = int(bill["paid_cents"]) - _prior_principal(conn, group, bill_id)
    if not 0 <= baseline <= face:
        raise PfoError(
            "INTEGRITY_ERROR", "Saldo da obrigação incompatível com as alocações existentes."
        )
    sign = 1 if bill["direction"] == "RECEIVABLE" else -1
    movements = [
        _Movement(
            str(row["id"]),
            str(row["occurred_on"]),
            int(row["amount_cents"]) * sign,
            int(row["interest_cents"]),
            row["end_to_end_id"],
            row["reverses"],
        )
        for row in conn.execute(
            """
            SELECT t.id, t.occurred_on, t.amount_cents, t.interest_cents, t.end_to_end_id,
                   ref.target_id AS reverses
            FROM transactions t
            LEFT JOIN reconciliation_allocations ref
                ON ref.id = 't021:' || t.id || ':CORRELATION'
            WHERE t.context_id = ? AND t.bill_id = ? AND t.transit_group_id = ?
              AND t.deleted_at IS NULL
            ORDER BY t.occurred_on, COALESCE(t.end_to_end_id, t.id), t.id
            """,
            (ctx, bill_id, group),
        )
    ]
    payments = [move for move in movements if move.amount > 0]
    refunds = [move for move in movements if move.amount < 0]
    payment_refs = {move.external: move for move in payments if move.external is not None}
    available = {move.id: move.amount for move in payments}

    # Fit explicit reversals first. A reversal can arrive before the original credit.
    for refund in sorted(refunds, key=lambda move: move.reverses is None):
        to_allocate = -refund.amount
        if refund.reverses is not None:
            parent = payment_refs.get(refund.reverses)
            candidates = [parent] if parent is not None else []
        else:
            candidates = [
                pay for pay in reversed(payments) if pay.occurred_on <= refund.occurred_on
            ]
        for payment in candidates:
            applied = min(available[payment.id], to_allocate)
            available[payment.id] -= applied
            to_allocate -= applied
            if not to_allocate:
                break

    paid = baseline
    for move in movements:
        principal = interest = excess = returned = 0
        if move.amount > 0:
            net = available[move.id]
            interest = min(move.interest, net)
            principal = min(face - paid, net - interest)
            paid += principal
            excess = move.amount - interest - principal
        else:
            returned = move.amount
        for target_type, target, component, amount in (
            ("BILL", bill_id, "PRINCIPAL", principal),
            ("BILL", bill_id, "INTEREST", interest),
            ("TRANSIT", group, "TRANSIT_EXCESS", excess),
            ("TRANSIT", group, "TRANSIT_REFUND", returned),
        ):
            _write_allocation(
                conn,
                ctx=ctx,
                movement=move.id,
                target_type=target_type,
                target=target,
                component=component,
                amount=amount,
                now=now,
            )
        transit = bool(excess or returned)
        kind = "TRANSIT" if transit else ("REVENUE" if sign > 0 else "OPEX")
        conn.execute(
            """
            UPDATE transactions SET is_transit = ?, economic_event_type = ?
            WHERE id = ? AND (is_transit != ? OR economic_event_type IS NOT ?)
            """,
            (int(transit), kind, move.id, int(transit), kind),
        )
    if paid != bill["paid_cents"]:
        status = "PAGO" if paid == face else ("PARCIAL" if paid else "PENDENTE")
        conn.execute(
            "UPDATE bills SET paid_cents = ?, status = ?, updated_at = ? WHERE id = ?",
            (paid, status, now, bill_id),
        )
        record_audit(
            conn,
            entity_type="bills",
            entity_id=bill_id,
            action="RECONCILE",
            before={"paid_cents": bill["paid_cents"], "status": bill["status"]},
            after={"paid_cents": paid, "status": status},
        )


def reconcile_obligation_settlement(
    conn: sqlite3.Connection,
    *,
    context_id: str,
    bill_id: str,
    account_id: str,
    amount_cents: int,
    occurred_on: str,
    movement_type: Literal["SETTLEMENT", "REFUND"] = "SETTLEMENT",
    end_to_end_id: str | None = None,
    idempotency_key: str | None = None,
    reverses_end_to_end_id: str | None = None,
    instrument_id: str | None = None,
    interest_cents: int = 0,
) -> dict[str, Any]:
    """Record observed cash, then replay this obligation's allocations deterministically.

    Cash rows are never collapsed. Unmatched refunds create a temporary negative
    clearing allocation. T-026 may call this service for confirmed statement rows
    instead of writing the same cash row a second time.
    """
    amount = validate_cents(amount_cents, allow_zero=False)
    interest = validate_cents(interest_cents, field_name="interest_cents")
    if (
        amount > _MAX_SAFE_CENTS
        or interest >= amount
        or movement_type not in ("SETTLEMENT", "REFUND")
    ):
        raise _invalid("Tipo, valor ou juros do movimento inválidos.")
    e2e = movement_reference(end_to_end_id, "end_to_end_id")
    key = movement_reference(idempotency_key, "idempotency_key")
    reverses = movement_reference(reverses_end_to_end_id, "reverses_end_to_end_id")
    if not (e2e or key) or (reverses is not None and reverses == e2e):
        raise _invalid("Informe uma identidade única para o movimento.")
    if (movement_type == "REFUND" and interest) or (movement_type == "SETTLEMENT" and reverses):
        raise _invalid("Juros ou vínculo de estorno incompatíveis com o tipo de movimento.")
    when = parse_iso_date(occurred_on, field_name="occurred_on").isoformat()
    command = "finance.instrument.settlement"
    with transaction(conn, immediate=True):
        bill = get_obligation(conn, context_id, bill_id)
        ctx = str(bill["context_id"])
        group = f"obligation:{bill_id}"
        sign = 1 if bill["direction"] == "RECEIVABLE" else -1
        signed = amount * (sign if movement_type == "SETTLEMENT" else -sign)
        account = conn.execute(
            "SELECT currency FROM accounts WHERE id = ? AND context_id = ? AND deleted_at IS NULL",
            (account_id, ctx),
        ).fetchone()
        if account is None:
            raise PfoError("NOT_FOUND", "Conta não encontrada neste contexto.")
        if account["currency"] != bill["currency"]:
            raise _invalid("Movimento e obrigação devem ter a mesma moeda.")
        if (
            instrument_id is not None
            and conn.execute(
                """SELECT id FROM payment_instruments WHERE id = ? AND bill_id = ? AND context_id = ?
               AND verified_link = 1 AND status != 'CANCELADO'""",
                (instrument_id, bill_id, ctx),
            ).fetchone()
            is None
        ):
            raise _invalid("Instrumento não confirmado nesta obrigação.")
        cache_key = f"{command}:{ctx}:{key}" if key else None
        requested = [bill_id, account_id, signed, when, e2e, interest, reverses]
        cached = get_idempotent_result(conn, key=cache_key, command=command) if cache_key else None
        if cached is not None:
            if cached["params"] != requested:
                raise _invalid("A chave de idempotência já identifica outro movimento.")
            return _result(conn, bill, group, str(cached["transaction_id"]), duplicate=True)
        if e2e is not None:
            prior = conn.execute(
                """
                SELECT t.id, t.bill_id, t.account_id, t.amount_cents, t.occurred_on, t.end_to_end_id,
                       t.interest_cents, t.transit_group_id, t.deleted_at, ref.target_id
                FROM transactions t LEFT JOIN reconciliation_allocations ref
                  ON ref.id = 't021:' || t.id || ':CORRELATION'
                WHERE t.context_id = ? AND t.end_to_end_id = ?
                """,
                (ctx, e2e),
            ).fetchall()
            if prior:
                row = prior[0]
                if (
                    len(prior) != 1
                    or row["transit_group_id"] != group
                    or row["deleted_at"] is not None
                    or [row[i] for i in (1, 2, 3, 4, 5, 6, 9)] != requested
                ):
                    raise _invalid("O identificador externo já pertence a outro movimento.")
                if cache_key:
                    save_idempotent_result(
                        conn,
                        key=cache_key,
                        command=command,
                        result={"transaction_id": row["id"], "params": requested},
                    )
                    bump_db_revision(conn)
                return _result(conn, bill, group, str(row["id"]), duplicate=True)

        entity, now = new_id("tx"), now_utc_iso()
        conn.execute(
            """
            INSERT INTO transactions (id, context_id, account_id, bill_id, description, category,
                amount_cents, occurred_on, currency, base_amount_cents, interest_cents,
                end_to_end_id, transit_group_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity,
                ctx,
                account_id,
                bill_id,
                bill["description"],
                bill["category"],
                signed,
                when,
                bill["currency"],
                signed if bill["currency"] == "BRL" else None,
                interest,
                e2e,
                group,
                now,
            ),
        )
        if reverses is not None:
            # A zero-value correlation stores a matching hint, not a booked allocation.
            conn.execute(
                """
                INSERT INTO reconciliation_allocations (id, context_id, movement_id, target_type,
                    target_id, amount_cents, component_type, status, created_at)
                VALUES (?, ?, ?, 'TRANSACTION', ?, 0, 'REFUND', 'PROPOSED', ?)
                """,
                (_alloc_id(entity, "CORRELATION"), ctx, entity, reverses, now),
            )
        _reallocate(conn, bill, group, now)
        record_audit(
            conn,
            entity_type="transactions",
            entity_id=entity,
            action="RECONCILE",
            before=None,
            after={"bill_id": bill_id, "context_id": ctx, "type": movement_type},
        )
        if cache_key:
            save_idempotent_result(
                conn,
                key=cache_key,
                command=command,
                result={"transaction_id": entity, "params": requested},
            )
        bump_db_revision(conn)
        return _result(conn, get_obligation(conn, ctx, bill_id), group, entity, duplicate=False)
