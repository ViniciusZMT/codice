"""Headless CLI JSON entrypoint for pfo-ecosystem (contract_version 5.0, kebab-case)."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from inspect import Parameter, signature
from math import isfinite
from pathlib import Path
from typing import Any, BinaryIO, Literal, Never, cast, get_type_hints

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from pfo import CONTRACT_VERSION, __version__
from pfo.accounting import beancount_exporter, fixed_assets
from pfo.accounting import reports as accounting_reports
from pfo.agenda import events as agenda_events
from pfo.agenda import generate_briefing, reconcile_calendar, sync_financial_alerts
from pfo.cli.agenda import agenda_commands
from pfo.cli.assistant import assistant_commands
from pfo.core.audit import list_audit
from pfo.core.contexts import (
    get_health,
    init_system,
    list_contexts,
    set_context_active,
)
from pfo.core.envelope import Envelope, error_response, from_exception, ok_response
from pfo.core.errors import PfoError
from pfo.core.logging import ensure_safe_path_within, log_event
from pfo.core.undo import purge_soft_deleted, undo_audit_entry
from pfo.finance import (
    accounts,
    bills,
    cards,
    checkpoints,
    dti,
    envelopes,
    forecast,
    fx,
    goals,
    instruments,
    invoices,
    pix_auto,
    reconcile,
    reports,
    rules,
    staging,
    transfers,
    what_if,
)
from pfo.mail_guard import bridge as mail_bridge
from pfo.mail_guard import rules_engine
from pfo.mail_guard.connectors.base import MailConnector, Provider
from pfo.mail_guard.outbound_guard import AttachmentInput, OutboundAttachment
from pfo.mail_guard.suppression import SuppressionMatch
from pfo.portability.crypto import assert_no_passphrase_in_payload, resolve_passphrase
from pfo.portability.exporter import export_pfo_archive
from pfo.portability.importer import restore_pfo_archive, verify_pfo_archive
from pfo.storage.db import connect, get_db_path
from pfo.storage.migrator import apply_migrations
from pfo.wealth import (
    fgc,
    fixed_income_lots,
    fundamentals_cache,
    investments,
    ips,
    lenses,
    loans,
    market_client,
    performance,
    radar,
    research_sanitizer,
    tax_engine,
    tax_rules,
)
from pfo.wealth import instruments as wealth_instruments
from pfo.wealth import ledger as wealth_ledger
from pfo.wealth.importers.b3_xlsx import import_b3_xlsx
from pfo.wealth.importers.cotahist import import_cotahist
from pfo.wealth.importers.csv_canonical import import_csv as import_wealth_csv
from pfo.wealth.importers.sinacor_pdf import import_sinacor_pdf


class CliArgs:
    """Parsed canonical CLI invocation."""

    def __init__(
        self,
        command_path: tuple[str, ...],
        payload: dict[str, Any],
        *,
        db_path: Path | None = None,
        idempotency_key: str | None = None,
        confirm_token: str | None = None,
        human_approval_proof: str | None = None,
        human_approval_proof_stdin: bool = False,
        passphrase_stdin: bool = False,
        last_limit: int | None = None,
    ) -> None:
        self.command_path = command_path
        self.payload = payload
        self.db_path = db_path
        self.idempotency_key = idempotency_key
        self.confirm_token = confirm_token
        self.human_approval_proof = human_approval_proof
        self.human_approval_proof_stdin = human_approval_proof_stdin
        self.passphrase_stdin = passphrase_stdin
        self.last_limit = last_limit


def _parse_argv(argv: list[str]) -> CliArgs:
    command_parts: list[str] = []
    raw_json: str | None = None
    db_override: Path | None = None
    idempotency_key: str | None = None
    confirm_token: str | None = None
    approval_proof: str | None = None
    approval_proof_stdin = False
    passphrase_stdin = False
    last_limit: int | None = None

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--json":
            if i + 1 >= len(argv):
                raise PfoError("VALIDATION_ERROR", "Flag --json exige um payload JSON.")
            raw_json = argv[i + 1]
            i += 2
        elif arg == "--db":
            if i + 1 >= len(argv):
                raise PfoError("VALIDATION_ERROR", "Flag --db exige caminho do banco.")
            db_override = Path(argv[i + 1])
            i += 2
        elif arg == "--idempotency-key":
            if i + 1 >= len(argv):
                raise PfoError("VALIDATION_ERROR", "Flag --idempotency-key exige valor.")
            idempotency_key = argv[i + 1]
            i += 2
        elif arg == "--confirm-token":
            if i + 1 >= len(argv):
                raise PfoError("VALIDATION_ERROR", "Flag --confirm-token exige valor.")
            confirm_token = argv[i + 1]
            i += 2
        elif arg == "--human-approval-proof" or arg.startswith("--human-approval-proof="):
            inline_proof = arg.startswith("--human-approval-proof=")
            if approval_proof is not None or (not inline_proof and i + 1 >= len(argv)):
                raise PfoError("VALIDATION_ERROR", "Informe apenas uma prova de aprovação.")
            approval_proof = arg.split("=", 1)[1] if inline_proof else argv[i + 1]
            i += 1 if inline_proof else 2
        elif arg == "--human-approval-proof-stdin":
            if approval_proof_stdin:
                raise PfoError("VALIDATION_ERROR", "Informe apenas uma prova de aprovação.")
            approval_proof_stdin = True
            i += 1
        elif arg == "--passphrase-stdin":
            passphrase_stdin = True
            i += 1
        elif arg == "--last":
            if i + 1 >= len(argv):
                raise PfoError("VALIDATION_ERROR", "Flag --last exige inteiro positivo.")
            try:
                last_limit = int(argv[i + 1])
            except ValueError as exc:
                raise PfoError("VALIDATION_ERROR", "Flag --last deve ser inteiro.") from exc
            i += 2
        elif arg.startswith("--"):
            if "passphrase" in arg.lower() or "password" in arg.lower():
                raise PfoError(
                    "SECURITY_ERROR",
                    "Frase-secreta proibida como argumento CLI. Use --passphrase-stdin ou PFO_PASSPHRASE.",
                )
            raise PfoError("VALIDATION_ERROR", f"Flag desconhecida: '{arg}'.")
        else:
            command_parts.append(arg)
            i += 1

    if (approval_proof is not None or approval_proof_stdin) and (
        command_parts != ["staging", "approve"]
        or not confirm_token
        or (approval_proof is not None and approval_proof_stdin)
        or passphrase_stdin
    ):
        raise PfoError(
            "VALIDATION_ERROR", "Use uma única prova de aprovação com staging approve e token."
        )

    payload: dict[str, Any] = {}
    if raw_json is not None:
        try:
            parsed = json.loads(
                raw_json, parse_constant=_reject_json_constant, parse_float=_finite_float
            )
        except json.JSONDecodeError as exc:
            raise PfoError(
                "VALIDATION_ERROR",
                f"Payload --json inválido: {exc.msg}",
            ) from exc
        if not isinstance(parsed, dict):
            raise PfoError("VALIDATION_ERROR", "Payload --json deve ser um objeto JSON.")
        payload = parsed

    return CliArgs(
        tuple(command_parts),
        payload,
        db_path=db_override,
        idempotency_key=idempotency_key,
        confirm_token=confirm_token,
        human_approval_proof=approval_proof,
        human_approval_proof_stdin=approval_proof_stdin,
        passphrase_stdin=passphrase_stdin,
        last_limit=last_limit,
    )


def _read_passphrase_if_requested(args: CliArgs, stdin_text: str | None) -> str | None:

    if args.passphrase_stdin:
        raw = stdin_text if stdin_text is not None else sys.stdin.read()
        return resolve_passphrase(stdin_passphrase=raw.rstrip("\r\n"))
    return resolve_passphrase()


HandlerFn = Callable[[CliArgs, Path, str | None], tuple[Any, list[str]]]


def _handle_core_version(
    args: CliArgs, db_path: Path, stdin_text: str | None
) -> tuple[Any, list[str]]:
    del args, db_path, stdin_text
    return (
        {
            "app": "pfo-ecosystem",
            "version": __version__,
            "contract_version": CONTRACT_VERSION,
            "mode": "headless-cli",
        },
        [],
    )


def _handle_core_init(
    args: CliArgs, db_path: Path, stdin_text: str | None
) -> tuple[Any, list[str]]:
    del stdin_text
    conn = connect(db_path)
    try:
        apply_migrations(conn)
        contexts = args.payload.get("contexts")
        if not isinstance(contexts, list) or not all(isinstance(x, str) for x in contexts):
            raise PfoError(
                "VALIDATION_ERROR",
                "Campo 'contexts' obrigatório (ex.: ['PF'], ['PJ'] ou ['PF','PJ']).",
            )
        timezone = str(args.payload.get("timezone", "America/Sao_Paulo"))
        alert_days_bill = str(args.payload.get("alert_days_bill", "3,0"))
        alert_days_deficit = str(args.payload.get("alert_days_deficit", "5"))
        encryption_enabled = bool(args.payload.get("encryption_enabled", True))
        data = init_system(
            conn,
            contexts=contexts,
            timezone=timezone,
            alert_days_bill=alert_days_bill,
            alert_days_deficit=alert_days_deficit,
            encryption_enabled=encryption_enabled,
        )
        return data, []
    finally:
        conn.close()


def _handle_core_health(
    args: CliArgs, db_path: Path, stdin_text: str | None
) -> tuple[Any, list[str]]:
    del args, stdin_text
    conn = connect(db_path)
    try:
        apply_migrations(conn)
        return get_health(conn, db_path), []
    finally:
        conn.close()


def _handle_core_audit(
    args: CliArgs, db_path: Path, stdin_text: str | None
) -> tuple[Any, list[str]]:
    del stdin_text
    conn = connect(db_path)
    try:
        apply_migrations(conn)
        limit = (
            args.last_limit if args.last_limit is not None else int(args.payload.get("limit", 20))
        )
        entity_type = args.payload.get("entity_type")
        entity_id = args.payload.get("entity_id")
        logs = list_audit(
            conn,
            limit=limit,
            entity_type=str(entity_type) if entity_type is not None else None,
            entity_id=str(entity_id) if entity_id is not None else None,
        )
        return {"audit_logs": logs, "count": len(logs)}, []
    finally:
        conn.close()


def _handle_core_undo(
    args: CliArgs, db_path: Path, stdin_text: str | None
) -> tuple[Any, list[str]]:
    del stdin_text
    audit_id = args.payload.get("audit_id")
    if not isinstance(audit_id, str) or not audit_id.strip():
        raise PfoError("VALIDATION_ERROR", "Campo 'audit_id' obrigatório para undo.")
    conn = connect(db_path)
    try:
        apply_migrations(conn)
        return undo_audit_entry(conn, audit_id.strip()), []
    finally:
        conn.close()


def _handle_core_purge(
    args: CliArgs, db_path: Path, stdin_text: str | None
) -> tuple[Any, list[str]]:
    del stdin_text
    conn = connect(db_path)
    try:
        apply_migrations(conn)
        return purge_soft_deleted(conn, confirm_token=args.confirm_token), []
    finally:
        conn.close()


def _handle_core_context_list(
    args: CliArgs, db_path: Path, stdin_text: str | None
) -> tuple[Any, list[str]]:
    del args, stdin_text
    conn = connect(db_path)
    try:
        apply_migrations(conn)
        return {"contexts": list_contexts(conn)}, []
    finally:
        conn.close()


def _handle_core_context_set(
    *,
    is_active: bool,
) -> HandlerFn:
    def _inner(args: CliArgs, db_path: Path, stdin_text: str | None) -> tuple[Any, list[str]]:
        del stdin_text
        context_id = args.payload.get("context_id")
        if not isinstance(context_id, str):
            raise PfoError("VALIDATION_ERROR", "Campo 'context_id' obrigatório ('PF' ou 'PJ').")
        conn = connect(db_path)
        try:
            apply_migrations(conn)
            return set_context_active(conn, context_id, is_active=is_active), []
        finally:
            conn.close()

    return _inner


def _reject_symlink_components(candidate: Path) -> None:
    expanded = candidate.expanduser()
    for part in (expanded, *expanded.parents):
        if part.is_symlink():
            raise PfoError(
                "SECURITY_ERROR",
                "Links simbólicos não são permitidos em caminhos de portabilidade.",
                details={"path": str(expanded)},
            )


def _portability_path(db_path: Path, value: object, *, field: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise PfoError("VALIDATION_ERROR", f"Campo '{field}' exige um caminho não vazio.")
    base = db_path.parent
    raw_candidate = base / Path(value).expanduser()
    _reject_symlink_components(raw_candidate)
    return ensure_safe_path_within(base, raw_candidate)


def _portability_candidates(db_path: Path, value: object) -> list[Path] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise PfoError("VALIDATION_ERROR", "Campo 'candidate_paths' exige uma lista de caminhos.")
    return [_portability_path(db_path, item, field="candidate_paths") for item in value]


def _handle_portability_backup_or_export(
    args: CliArgs,
    db_path: Path,
    stdin_text: str | None,
) -> tuple[Any, list[str]]:
    out_path = _portability_path(db_path, args.payload.get("output_path"), field="output_path")
    encrypt = args.payload.get("encrypt", True)
    if not isinstance(encrypt, bool):
        raise PfoError("VALIDATION_ERROR", "Campo 'encrypt' deve ser booleano.")
    unencrypted_consent = args.payload.get("unencrypted_consent", False)
    if not isinstance(unencrypted_consent, bool):
        raise PfoError("VALIDATION_ERROR", "Campo 'unencrypted_consent' deve ser booleano.")
    keep_last = args.payload.get("keep_last")
    if keep_last is not None and (type(keep_last) is not int or keep_last < 1):
        raise PfoError("VALIDATION_ERROR", "Campo 'keep_last' deve ser inteiro positivo.")
    passphrase = _read_passphrase_if_requested(args, stdin_text)

    conn = connect(db_path)
    try:
        apply_migrations(conn)
        return export_pfo_archive(
            conn,
            output_path=out_path,
            encrypt=encrypt,
            passphrase=passphrase,
            unencrypted_consent=unencrypted_consent,
            confirm_token=args.confirm_token,
            operation="portability.export"
            if args.command_path[-1] == "export"
            else "portability.backup",
            keep_last=keep_last,
        )
    finally:
        conn.close()


def _handle_portability_verify(
    args: CliArgs,
    db_path: Path,
    stdin_text: str | None,
) -> tuple[Any, list[str]]:
    input_path = _portability_path(db_path, args.payload.get("input_path"), field="input_path")
    if _portability_candidates(db_path, args.payload.get("candidate_paths")) is not None:
        raise PfoError("VALIDATION_ERROR", "Comando verify aceita apenas 'input_path'.")
    passphrase = _read_passphrase_if_requested(args, stdin_text)
    return verify_pfo_archive(input_path, passphrase=passphrase), []


def _handle_portability_restore_or_import(
    args: CliArgs,
    db_path: Path,
    stdin_text: str | None,
) -> tuple[Any, list[str]]:
    input_path_raw = args.payload.get("input_path")
    input_path = (
        _portability_path(db_path, input_path_raw, field="input_path")
        if input_path_raw is not None
        else None
    )
    candidate_paths = _portability_candidates(db_path, args.payload.get("candidate_paths"))
    passphrase = _read_passphrase_if_requested(args, stdin_text)
    return restore_pfo_archive(
        target_db_path=db_path,
        input_path=input_path,
        candidate_paths=candidate_paths,
        passphrase=passphrase,
        confirm_token=args.confirm_token,
        operation="portability.import"
        if args.command_path[-1] == "import"
        else "portability.restore",
    )


_Service = Callable[..., Any]


def _reject_json_constant(value: str) -> None:
    raise PfoError("VALIDATION_ERROR", f"Número JSON não finito: {value}.")


def _finite_float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise PfoError("VALIDATION_ERROR", "Número JSON não finito.")
    return number


def _assert_no_json_passphrase(payload: dict[str, Any]) -> None:
    # The existing portability guard handles objects; include arrays (e.g. email batches).
    pending: list[Any] = [payload]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            assert_no_passphrase_in_payload(dict.fromkeys(node))
            if any(
                "".join(char for char in key.casefold() if char.isalnum())
                in {"humanapprovalproof", "humanapprovalsecret", "pfohumanapprovalsecret"}
                for key in node
            ):
                raise PfoError("SECURITY_ERROR", "Prova de aprovação não é aceita no JSON.")
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)


def _rename_field(payload: dict[str, Any], canonical: str, internal: str) -> None:
    if canonical in payload:
        if internal in payload:
            raise PfoError(
                "VALIDATION_ERROR", f"Informe apenas um de '{canonical}' e '{internal}'."
            )
        payload[internal] = payload.pop(canonical)


def _preview_invitation_conflicts(
    conn: sqlite3.Connection, results: list[dict[str, Any]], warnings: list[str]
) -> None:
    for result in results:
        draft_id = result.get("staging_draft_id")
        if result.get("bridge_status") != "STAGED_AGENDA" or not draft_id:
            continue
        row = conn.execute(
            """
            SELECT payload_json FROM staging_drafts
            WHERE id = ? AND origin = ? AND target_domain = ? AND status = ?
              AND risk_level != ?
            """,
            (draft_id, "EMAIL", "AGENDA", "PENDENTE_CONFIRMACAO", "ALTO_GOLPE"),
        ).fetchone()
        if row is None:
            continue
        draft = json.loads(row["payload_json"])
        conflicts = agenda_events.detect_conflicts(
            conn, start_at_utc=draft["start_at"], end_at_utc=draft["end_at"]
        )
        result["agenda_conflicts"] = [
            {key: event[key] for key in ("id", "context_id", "title", "start_at", "end_at")}
            for event in conflicts
        ]
        if conflicts:
            warnings.append(
                f"SCHEDULE_CONFLICT: rascunho {draft_id} sobrepõe compromisso existente."
            )


def _service_handler(
    service: _Service,
    *,
    aliases: tuple[tuple[str, str], ...] = (),
    fixed: Mapping[str, Any] | None = None,
    private: tuple[str, ...] = (),
    idempotency_required: bool = False,
    returns_warnings: bool = False,
    data_key: str | None = None,
    output_aliases: tuple[tuple[str, str], ...] = (),
    uses_db: bool = True,
    db_path_only: bool = False,
    service_confines_file_path: bool = False,
) -> HandlerFn:
    """Expose a named SQLite service using its typed boundary, not raw JSON kwargs."""

    def handle(args: CliArgs, db_path: Path, stdin_text: str | None) -> tuple[Any, list[str]]:
        params = signature(service).parameters
        hints = get_type_hints(service)
        payload = args.payload.copy()
        for canonical, internal in aliases:
            _rename_field(payload, canonical, internal)

        reserved = {"conn", "confirm_token", "idempotency_key", "actor", *private, *(fixed or {})}
        if db_path_only:
            reserved.add("db_path")
        fields = {name: param for name, param in params.items() if name not in reserved}
        if payload.keys() - fields.keys():
            raise PfoError("VALIDATION_ERROR", "Campo JSON não aceito para este comando.")

        values: dict[str, Any] = dict(fixed or {})
        for name, param in fields.items():
            if name not in payload:
                if param.default is Parameter.empty:
                    raise PfoError("VALIDATION_ERROR", f"Campo '{name}' obrigatório.")
                continue
            value = payload[name]
            try:
                # Rates/quantities must arrive exactly as strings or integers.
                if name.endswith("_decimal") and isinstance(value, float):
                    raise ValueError
                if (
                    name in {"fx_override", "fx_overrides"}
                    and isinstance(value, dict)
                    and any(type(rate) not in (str, int) for rate in value.values())
                ):
                    raise ValueError
                if name in {"payload", "overrides"} and isinstance(value, dict):
                    for key, amount in value.items():
                        if key.endswith("_cents") and type(amount) is not int:
                            raise ValueError
                values[name] = TypeAdapter(hints[name]).validate_json(
                    json.dumps(value), strict=True
                )
            except ValueError as exc:
                raise PfoError("VALIDATION_ERROR", f"Valor inválido no campo '{name}'.") from exc

        for flag, provided in (
            ("confirm_token", args.confirm_token),
            ("idempotency_key", args.idempotency_key),
        ):
            if provided is not None:
                if flag not in params or not provided.strip():
                    raise PfoError(
                        "VALIDATION_ERROR",
                        f"Flag --{flag.replace('_', '-')} inválida para este comando.",
                    )
                values[flag] = provided
        if idempotency_required and args.idempotency_key is None:
            raise PfoError("VALIDATION_ERROR", "Comando exige --idempotency-key.")
        if service is staging.approve_staging_draft:
            proof = args.human_approval_proof
            if args.human_approval_proof_stdin:
                raw = sys.stdin.readline(67) if stdin_text is None else stdin_text
                proof = raw.removesuffix("\n").removesuffix("\r")
            values["human_approval_proof"] = proof

        if not service_confines_file_path and (path := values.get("file_path")) is not None:
            values["file_path"] = ensure_safe_path_within(db_path.parent, db_path.parent / path)
        if service is mail_bridge.triage_batch and "emails" in values:
            for item in values["emails"]:
                _rename_field(item, "from", "sender")

        if db_path_only:
            result = service(db_path=db_path, **values)
        elif uses_db:
            with closing(connect(db_path)) as conn:
                apply_migrations(conn)
                result = service(conn, **values)
                if service is mail_bridge.analyze_email:
                    _preview_invitation_conflicts(conn, [result[0]], result[1])
                elif service is mail_bridge.triage_batch:
                    _preview_invitation_conflicts(conn, result[0]["results"], result[1])
        else:
            result = service(**values)
        if returns_warnings:
            data, warnings = result
            return data, warnings
        if output_aliases:
            result = {
                **result,
                **{canonical: result[internal] for canonical, internal in output_aliases},
            }
        return (result[data_key] if data_key else result), []

    return handle


def _project_commands() -> dict[tuple[str, ...], HandlerFn]:
    expose = _service_handler
    return {
        ("accounting", "dre"): expose(accounting_reports.generate_dre),
        ("accounting", "cash-view"): expose(accounting_reports.generate_cash_view),
        ("accounting", "balance-sheet"): expose(accounting_reports.generate_balance_sheet),
        ("accounting", "fixed-asset", "create"): expose(fixed_assets.create_fixed_asset),
        ("accounting", "fixed-asset", "list"): expose(fixed_assets.list_fixed_assets),
        ("accounting", "fixed-asset", "delete"): expose(fixed_assets.delete_fixed_asset),
        ("accounting", "export-beancount"): expose(beancount_exporter.export_beancount),
        ("finance", "account", "create"): expose(
            accounts.create_account, aliases=(("type", "account_type"),)
        ),
        ("finance", "account", "list"): expose(accounts.list_accounts),
        ("finance", "account", "update"): expose(
            accounts.update_account, aliases=(("type", "account_type"),)
        ),
        ("finance", "account", "delete"): expose(accounts.delete_account),
        ("finance", "transfer", "create"): expose(
            transfers.create_transfer, idempotency_required=True
        ),
        ("finance", "transfer", "delete"): expose(transfers.reverse_transfer),
        ("finance", "bill", "create"): expose(bills.create_bill),
        ("finance", "bill", "list"): expose(bills.list_bills),
        ("finance", "bill", "update"): expose(bills.update_bill),
        ("finance", "bill", "delete"): expose(bills.delete_bill),
        ("finance", "bill", "pay"): expose(bills.pay_bill),
        ("finance", "bill", "reschedule"): expose(bills.reschedule_bill),
        ("finance", "bill", "unpay"): expose(bills.delete_bill_payment),
        ("finance", "card", "create"): expose(cards.create_card),
        ("finance", "card", "list"): expose(cards.list_cards),
        ("finance", "card", "limit-update"): expose(cards.update_card_limit),
        ("finance", "card", "limit-status"): expose(cards.get_card_limit_status),
        ("finance", "card", "delete"): expose(cards.delete_card),
        ("finance", "card", "purchase", "create"): expose(
            cards.create_purchase,
            aliases=(("installments", "installments_count"),),
            idempotency_required=True,
            output_aliases=(
                ("allocated_invoices", "installments"),
                ("new_limit_available_cents", "limit_available_cents"),
            ),
        ),
        ("finance", "card", "purchase", "list"): expose(cards.list_purchases),
        ("finance", "card", "purchase", "update"): expose(
            cards.update_purchase, aliases=(("installments", "installments_count"),)
        ),
        ("finance", "card", "purchase", "delete"): expose(cards.delete_purchase),
        ("finance", "cards", "refund"): expose(cards.record_card_refund),
        ("finance", "card", "invoice", "list"): expose(invoices.list_invoices),
        ("finance", "card", "invoice", "pay"): expose(invoices.pay_invoice),
        ("staging", "create"): expose(staging.create_categorized_staging_draft),
        ("staging", "list"): expose(staging.list_staging_drafts),
        ("staging", "approve"): expose(
            staging.approve_staging_draft,
            private=("human_approval_proof",),
            idempotency_required=True,
        ),
        ("staging", "reject"): expose(staging.reject_staging_draft),
        **{
            ("finance", "import", fmt): expose(
                staging.import_financial_file, fixed={"file_format": fmt}, returns_warnings=True
            )
            for fmt in ("ofx", "csv", "pdf")
        },
        ("finance", "forecast"): expose(forecast.compute_forecast),
        ("finance", "fx", "transfer"): expose(fx.create_fx_transfer),
        ("finance", "fx", "rate-set"): expose(fx.set_fx_rate),
        ("finance", "checkpoint", "create"): expose(checkpoints.create_checkpoint),
        ("finance", "checkpoint", "list"): expose(checkpoints.list_checkpoints),
        ("finance", "reconcile", "scan"): expose(reconcile.scan_reconciliation),
        ("finance", "reconcile", "allocate"): expose(reconcile.allocate_reconciliation),
        ("finance", "reconcile", "confirm"): expose(
            reconcile.confirm_reconciliation, private=("channel",)
        ),
        ("finance", "goal", "create"): expose(goals.create_goal),
        ("finance", "goal", "allocate"): expose(goals.allocate_goal),
        ("finance", "goal", "withdraw"): expose(goals.withdraw_goal),
        ("finance", "goal", "list"): expose(goals.list_goals),
        ("finance", "goal", "delete"): expose(goals.delete_goal),
        ("finance", "report", "summary"): expose(reports.generate_finance_summary),
        ("finance", "dti"): expose(dti.calculate_dti),
        ("finance", "what-if"): expose(what_if.run_what_if, db_path_only=True),
        ("finance", "envelope", "create"): expose(envelopes.create_envelope),
        ("finance", "envelope", "status"): expose(envelopes.get_envelope_status),
        ("finance", "envelope", "list"): expose(envelopes.list_envelopes),
        ("finance", "envelope", "delete"): expose(envelopes.delete_envelope),
        ("finance", "rules", "create"): expose(rules.create_rule),
        ("finance", "rules", "simulate"): expose(rules.simulate_rules),
        ("finance", "rules", "list"): expose(rules.list_rules),
        ("finance", "rules", "delete"): expose(rules.delete_rule),
        ("finance", "instrument", "parse-brcode"): expose(instruments.parse_brcode, uses_db=False),
        ("finance", "instrument", "parse-boleto"): expose(instruments.parse_boleto, uses_db=False),
        ("finance", "instrument", "link"): expose(
            instruments.link_instrument, aliases=(("obligation_id", "bill_id"),)
        ),
        ("finance", "pix-auto", "authorize"): expose(pix_auto.authorize_pix_auto),
        ("finance", "pix-auto", "cycle"): expose(pix_auto.cycle_command),
        ("finance", "pix-auto", "attempt"): expose(pix_auto.record_pix_auto_attempt),
        ("finance", "pix-auto", "cancel"): expose(pix_auto.cancel_pix_auto),
        ("wealth", "loan", "create"): expose(loans.create_loan),
        ("wealth", "loan", "list"): expose(loans.list_loans),
        ("wealth", "loan", "update"): expose(loans.update_loan),
        ("wealth", "loan", "delete"): expose(loans.delete_loan),
        ("wealth", "loan", "simulate-amortization"): expose(loans.simulate_amortization),
        ("wealth", "loan", "apply-amortization"): expose(loans.apply_amortization),
        ("wealth", "instrument", "create"): expose(wealth_instruments.create_instrument),
        ("wealth", "instrument", "alias-add"): expose(wealth_instruments.add_instrument_alias),
        ("wealth", "instrument", "get"): expose(wealth_instruments.get_instrument),
        ("wealth", "instrument", "resolve"): expose(
            wealth_instruments.resolve_instrument_by_ticker
        ),
        ("wealth", "instrument", "list"): expose(wealth_instruments.list_instruments),
        ("wealth", "custody", "create"): expose(wealth_instruments.create_custody_account),
        ("wealth", "custody", "list"): expose(wealth_instruments.list_custody_accounts),
        ("wealth", "custody", "delete"): expose(wealth_instruments.delete_custody_account),
        ("wealth", "ledger", "record"): expose(
            wealth_ledger.record_event, aliases=(("context", "context_id"),)
        ),
        ("wealth", "ledger", "reverse"): expose(
            wealth_ledger.reverse_event, aliases=(("context", "context_id"),)
        ),
        ("wealth", "ledger", "rebuild"): expose(
            wealth_ledger.rebuild_positions, aliases=(("context", "context_id"),)
        ),
        ("wealth", "ledger", "positions"): expose(
            wealth_ledger.get_positions, aliases=(("context", "context_id"),)
        ),
        ("wealth", "import", "b3-xlsx"): expose(
            import_b3_xlsx, aliases=(("context", "context_id"),), service_confines_file_path=True
        ),
        ("wealth", "import", "csv"): expose(
            import_wealth_csv, aliases=(("context", "context_id"),), service_confines_file_path=True
        ),
        ("wealth", "import", "cotahist"): expose(
            import_cotahist, aliases=(("context", "context_id"),), service_confines_file_path=True
        ),
        ("wealth", "import", "sinacor-pdf"): expose(
            import_sinacor_pdf,
            aliases=(("context", "context_id"),),
            service_confines_file_path=True,
        ),
        ("wealth", "tax", "rules-list"): expose(
            tax_rules.list_tax_rules, aliases=(("context", "context_id"),)
        ),
        ("wealth", "tax", "close-month"): expose(
            tax_engine.close_tax_month,
            aliases=(("context", "context_id"),),
            private=("require_evidence",),  # Retired switch; fiscal evidence cannot be optional.
        ),
        ("wealth", "tax", "scope-summary"): expose(
            fixed_income_lots.summarize_wealth_tax_scope, aliases=(("context", "context_id"),)
        ),
        ("wealth", "fixed-income", "lots"): expose(
            fixed_income_lots.evaluate_fixed_income_lots, aliases=(("context", "context_id"),)
        ),
        ("wealth", "performance", "metrics"): expose(
            performance.calculate_performance, aliases=(("context", "context_id"),)
        ),
        ("wealth", "performance", "benchmark-compare"): expose(
            performance.compare_benchmarks, aliases=(("context", "context_id"),)
        ),
        ("wealth", "fgc", "status"): expose(
            fgc.get_fgc_status, aliases=(("context", "context_id"),)
        ),
        ("wealth", "fgc", "conglomerate-upsert"): expose(fgc.upsert_conglomerate),
        ("wealth", "ips", "set"): expose(ips.set_ips_policy, aliases=(("context", "context_id"),)),
        ("wealth", "ips", "status"): expose(
            ips.get_ips_status, aliases=(("context", "context_id"),)
        ),
        ("wealth", "ips", "simulate-contribution"): expose(
            ips.simulate_contribution, aliases=(("context", "context_id"),)
        ),
        ("wealth", "fundamentals", "ingest"): expose(fundamentals_cache.ingest_fundamentals),
        ("wealth", "fundamentals", "get"): expose(fundamentals_cache.get_fundamentals),
        ("wealth", "fundamentals", "research-queries"): expose(
            fundamentals_cache.build_fundamentals_research_queries,
            aliases=(("context", "context_id"),),
        ),
        ("wealth", "lenses", "evaluate"): expose(
            lenses.evaluate_lens, aliases=(("context", "context_id"), ("as_of_date", "as_of"))
        ),
        ("wealth", "tax", "losses"): expose(
            tax_rules.manage_loss_buckets, aliases=(("context", "context_id"),)
        ),
        ("wealth", "tax", "irrf"): expose(
            tax_rules.get_irrf_credits, aliases=(("context", "context_id"),)
        ),
        ("wealth", "investment", "create"): expose(investments.create_investment),
        ("wealth", "investment", "move"): expose(investments.move_investment),
        ("wealth", "investment", "list"): expose(investments.list_investments),
        ("wealth", "investment", "update"): expose(investments.update_investment),
        ("wealth", "investment", "delete"): expose(investments.delete_investment),
        ("wealth", "investment", "summary"): expose(investments.summarize_investments),
        ("wealth", "investment", "research-payload"): expose(
            research_sanitizer.build_research_payload, data_key="assets"
        ),
        ("wealth", "market", "sync"): expose(
            market_client.sync_market_indicators,
            private=("http_client", "timeout_seconds", "max_retries"),
            returns_warnings=True,
        ),
        ("wealth", "radar", "scan"): expose(radar.scan_spending_radar),
        ("mail", "analyze"): expose(
            mail_bridge.analyze_email,
            aliases=(("from", "sender"),),
            private=("plugins",),
            returns_warnings=True,
        ),
        ("mail", "triage-batch"): expose(
            mail_bridge.triage_batch, private=("plugins",), returns_warnings=True
        ),
        ("mail", "rules", "add"): expose(rules_engine.add_rule),
        ("mail", "rules", "list"): expose(rules_engine.list_rules),
        ("mail", "rules", "delete"): expose(rules_engine.delete_rule),
        ("mail", "draft-send-preview"): expose(mail_bridge.draft_send_preview),
        ("agenda", "event", "create"): expose(
            agenda_events.create_event, private=("source_type", "source_id")
        ),
        ("agenda", "event", "list"): expose(agenda_events.list_events),
        ("agenda", "event", "update"): expose(agenda_events.update_event),
        ("agenda", "event", "delete"): expose(agenda_events.delete_event),
        ("agenda", "reconcile"): expose(reconcile_calendar),
        ("agenda", "sync-alerts"): expose(sync_financial_alerts),
        ("agenda", "briefing"): expose(generate_briefing),
        **agenda_commands(expose),
        **assistant_commands(),
    }


def _build_dispatch_table() -> dict[tuple[str, ...], HandlerFn]:
    return {
        ("core", "version"): _handle_core_version,
        ("core", "init"): _handle_core_init,
        ("core", "health"): _handle_core_health,
        ("core", "audit"): _handle_core_audit,
        ("core", "undo"): _handle_core_undo,
        ("core", "purge"): _handle_core_purge,
        ("core", "context", "list"): _handle_core_context_list,
        ("core", "context", "activate"): _handle_core_context_set(is_active=True),
        ("core", "context", "deactivate"): _handle_core_context_set(is_active=False),
        ("portability", "backup"): _handle_portability_backup_or_export,
        ("portability", "export"): _handle_portability_backup_or_export,
        ("portability", "verify"): _handle_portability_verify,
        ("portability", "restore"): _handle_portability_restore_or_import,
        ("portability", "import"): _handle_portability_restore_or_import,
        **_project_commands(),
    }


_MAIL_COMMANDS: dict[tuple[str, ...], frozenset[str]] = {
    ("ingest",): frozenset(("source", "file", "account-id", "email")),
    ("inspect",): frozenset(("message",)),
    ("unlock-pdf",): frozenset(("attachment",)),
    ("reconcile",): frozenset(
        (
            "doc",
            "bank-ref",
            "bank-beneficiary-cnpj",
            "bank-beneficiary-name",
            "bank-amount-cents",
        )
    ),
    ("suppress",): frozenset(("match", "value")),
    ("purge-expired",): frozenset(("as-of",)),
    ("send", "prepare"): frozenset(
        ("draft", "outbox", "human-approval-proof", "human-approval-proof-stdin")
    ),
    ("send", "commit"): frozenset(("outbox", "token", "draft", "reconcile-sent")),
    ("beneficiary", "add"): frozenset(
        ("name", "cnpj-cpf", "bank-code", "branch", "account-number", "pix-key")
    ),
}
_GMAIL_ACCOUNT_ENV = "PFO_MAIL_GMAIL_ACCOUNT_ID"
_GMAIL_TOKEN_ENV = "PFO_MAIL_GMAIL_ACCESS_TOKEN"
_MAIL_HUMAN_COMMANDS = frozenset(
    {("send", "prepare"), ("reconcile",), ("beneficiary", "add"), ("purge-expired",)}
)
_MAIL_PROOF_OPTIONS = frozenset(
    {"human-approval-proof", "human-approval-proof-stdin", "approval-challenge"}
)


def _mail_invalid(message: str = "Argumentos inválidos para mail-guard.") -> PfoError:
    return PfoError("VALIDATION_ERROR", message)


def _mail_required(options: Mapping[str, str], name: str) -> str:
    value = options.get(name)
    if not value:
        raise _mail_invalid(f"Informe a opção --{name}.")
    return value


def _mail_options(argv: list[str]) -> tuple[tuple[str, ...], dict[str, str]]:
    if argv[:1] == ["--db"] and len(argv) >= 3:
        argv = [*argv[2:], *argv[:2]]
    parts = tuple(argv[1:3] if argv[1:2] in (["send"], ["beneficiary"]) else argv[1:2])
    flags = _MAIL_COMMANDS.get(parts)
    if flags is None:
        raise _mail_invalid("Comando mail-guard desconhecido.")
    if parts in _MAIL_HUMAN_COMMANDS:
        flags = flags | _MAIL_PROOF_OPTIONS
    options: dict[str, str] = {}
    offset = 1 + len(parts)
    while offset < len(argv):
        flag = argv[offset].removeprefix("--")
        if flag.lower().startswith(("password", "passphrase")):
            raise PfoError(
                "SECURITY_ERROR", "Senha de PDF é aceita somente em pipe ou prompt sem eco."
            )
        if (
            not argv[offset].startswith("--")
            or flag in options
            or flag not in flags | {"profile", "db"}
        ):
            raise _mail_invalid()
        offset += 1
        if flag in ("reconcile-sent", "human-approval-proof-stdin", "approval-challenge"):
            options[flag] = "true"
            continue
        if offset >= len(argv) or argv[offset].startswith("--"):
            raise _mail_invalid()
        options[flag] = argv[offset]
        offset += 1
    if _mail_required(options, "profile") not in ("PF", "PJ"):
        raise _mail_invalid("Selecione o perfil PF ou PJ.")
    return parts, options


class _MailDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    account_id: str = Field(min_length=1, max_length=128)
    to: list[str] = Field(default_factory=list, max_length=100)
    cc: list[str] = Field(default_factory=list, max_length=100)
    bcc: list[str] = Field(default_factory=list, max_length=100)
    subject: str = Field(max_length=998)
    body: str = Field(max_length=1_048_576, repr=False)
    attachments: list[str] = Field(default_factory=list, max_length=32)


@dataclass(frozen=True)
class _MailContent:
    draft: _MailDraft
    attachments: tuple[AttachmentInput, ...]

    def fields(self) -> dict[str, Any]:
        return {
            "to": self.draft.to,
            "cc": self.draft.cc,
            "bcc": self.draft.bcc,
            "subject": self.draft.subject,
            "body": self.draft.body,
            "attachments": self.attachments,
        }


def _mail_draft(
    conn: sqlite3.Connection,
    profile: str,
    draft: _MailDraft,
    *,
    owned_refs: bool,
) -> _MailContent:
    if not owned_refs:
        return _MailContent(draft, tuple(draft.attachments))
    attachments = []
    for key in draft.attachments:
        row = conn.execute(
            "SELECT blob_rel_path FROM mail_attachments WHERE profile_id=? AND attachment_pk=?",
            (profile, key),
        ).fetchone()
        if row is None:
            raise PfoError("NOT_FOUND", "Anexo indisponível no perfil autorizado.")
        path = str(row[0])
        if not path.startswith(f"blobs/{profile}/"):
            raise PfoError("SECURITY_ERROR", "Origem de anexo incompatível com o perfil.")
        attachments.append(OutboundAttachment(path, source_profile_id=profile))
    return _MailContent(draft, tuple(attachments))


def _mail_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _mail_invalid("O rascunho JSON tem campos duplicados.")
        result[key] = value
    return result


def _mail_load_draft(path: str) -> _MailDraft:
    from pfo.mail_guard.outbound_guard import _local_stream

    try:
        candidate = Path(path).absolute()
        if ".." in candidate.parts:
            raise _mail_invalid("Caminho de rascunho inválido.")
        with _local_stream(candidate) as stream:
            raw = stream.read(2_097_153)
        if len(raw) > 2_097_152:
            raise _mail_invalid("Rascunho acima do limite de 2 MiB.")
        data = json.loads(raw, object_pairs_hook=_mail_json_pairs)
        return _MailDraft.model_validate(data)
    except (OSError, ValueError, ValidationError, RecursionError):
        raise _mail_invalid("Rascunho JSON inválido ou indisponível.") from None


@contextmanager
def _mail_connector(
    profile: str,
    account_id: str,
    trusted: Mapping[str, MailConnector] | None,
    *,
    use_local_environment: bool,
) -> Iterator[MailConnector]:
    if trusted is not None and account_id in trusted:
        yield trusted[account_id]
        return
    if (
        use_local_environment
        and os.environ.get(_GMAIL_ACCOUNT_ENV) == account_id
        and os.environ.get(_GMAIL_TOKEN_ENV)
    ):
        from pfo.mail_guard.connectors.gmail import GmailConnector
        from pfo.mail_guard.outbox import make_outbox_sent_hash_resolver

        with closing(
            GmailConnector(
                lambda: os.environ.get(_GMAIL_TOKEN_ENV, ""),
                canonical_hash_resolver=make_outbox_sent_hash_resolver(
                    profile_id=profile,
                    account_id=account_id,
                ),
            )
        ) as connector:
            yield connector
        return
    raise PfoError(
        "VALIDATION_ERROR",
        "Não há conector confiável configurado para esta conta.",
        details={"code": "MAIL_CONNECTOR_NOT_CONFIGURED"},
    )


class _NoMailTransport:
    """Only used to reach a durable, non-dispatchable Outbox state."""

    provider: Provider = "offline_eml"
    supports_sent_check = False

    @staticmethod
    def fetch_incremental(*_args: object, **_kwargs: object) -> Never:
        raise _mail_invalid("Não há transporte disponível.")

    send_raw_mime = fetch_incremental
    check_sent_message = fetch_incremental


def _mail_suppression_type(mode: str, value: str | None) -> tuple[SuppressionMatch, str]:
    types: dict[str, SuppressionMatch] = {
        "domain": "DOMAIN",
        "sender": "SENDER_EXACT",
        "list-id": "LIST_ID",
        "DOMAIN": "DOMAIN",
        "SENDER_EXACT": "SENDER_EXACT",
        "LIST_ID": "LIST_ID",
    }
    if value is None and mode not in types:
        return ("SENDER_EXACT" if "@" in mode else "DOMAIN"), mode
    if value is None or mode not in types:
        raise _mail_invalid("Informe uma regra de domínio, remetente ou List-Id.")
    return types[mode], value


def _mail_ingest(
    conn: sqlite3.Connection,
    base: Path,
    *,
    profile: str,
    account_id: str,
    source: Literal["eml", "mbox", "sync"],
    stream: BinaryIO | None = None,
    connector: MailConnector | None = None,
) -> dict[str, Any]:
    from pfo.mail_guard.connectors.sync import sync_mail_account
    from pfo.mail_guard.dte_classifier import classify_and_persist_dte_message
    from pfo.mail_guard.extractors import extract_and_persist_attachment_docs
    from pfo.mail_guard.ingestion import ingest_mbox_stream, ingest_raw_mime_stream
    from pfo.mail_guard.suppression import apply_suppression_to_message, inspect_message_unsubscribe
    from pfo.mail_guard.trust_axes import assess_message_trust

    counts = {
        "ingested": 0,
        "deduplicated_level_1": 0,
        "deduplicated_level_2": 0,
        "deduplicated_level_3": 0,
        "opened_conflicts": 0,
    }
    message_pks: list[str] = []

    def pipeline(message_pk: str) -> None:
        if len(message_pks) < 100:
            message_pks.append(message_pk)
        for (attachment_pk,) in conn.execute(
            """SELECT attachment_pk FROM mail_attachments
               WHERE profile_id=? AND message_pk=? AND parse_status='PENDING'
               ORDER BY rowid""",
            (profile, message_pk),
        ).fetchall():
            extracted = extract_and_persist_attachment_docs(
                conn,
                base,
                profile_id=profile,
                message_pk=message_pk,
                attachment_pk=attachment_pk,
            )
            counts["opened_conflicts"] += len(extracted["opened_conflict_ids"])
            counts["deduplicated_level_3"] += sum(
                bool(doc["existing_business_key_doc_ids"])
                and conn.execute(
                    """SELECT 1 FROM mail_doc_conflicts
                       WHERE profile_id=? AND incoming_doc_id=? LIMIT 1""",
                    (profile, doc["doc_id"]),
                ).fetchone()
                is None
                for doc in extracted["documents"]
            )
        classify_and_persist_dte_message(conn, profile_id=profile, message_pk=message_pk)
        assess_message_trust(conn, base, profile_id=profile, message_pk=message_pk)
        unsubscribe = inspect_message_unsubscribe(
            conn, base, profile_id=profile, message_pk=message_pk
        )
        apply_suppression_to_message(
            conn,
            profile_id=profile,
            message_pk=message_pk,
            list_id=unsubscribe["list_id"],
            base_dir=base,
        )

    if source == "sync":
        if connector is None or stream is not None:
            raise _mail_invalid()
        last = conn.execute(
            "SELECT coalesce(max(rowid), 0) FROM mail_messages WHERE profile_id=? AND account_id=?",
            (profile, account_id),
        ).fetchone()[0]
        synced = sync_mail_account(
            conn, base, profile_id=profile, account_id=account_id, connector=connector
        )
        counts["ingested"] = synced["ingested"]
        counts["deduplicated_level_1"] = synced["deduplicated_level_1"]
        counts["deduplicated_level_2"] = synced["deduplicated_level_2"]
        for (message_pk,) in conn.execute(
            """SELECT message_pk FROM mail_messages WHERE profile_id=? AND account_id=? AND rowid>?
               ORDER BY rowid""",
            (profile, account_id, last),
        ).fetchall():
            pipeline(message_pk)
        return {**counts, "message_pks": message_pks}
    if stream is None or connector is not None:
        raise _mail_invalid()
    if source == "eml":
        results = iter(
            (
                ingest_raw_mime_stream(
                    conn, base, profile_id=profile, account_id=account_id, stream=stream
                ),
            )
        )
    else:
        results = ingest_mbox_stream(
            conn, base, profile_id=profile, account_id=account_id, stream=stream
        )
    for item in results:
        level = item["deduplicated_level"]
        if level is None:
            counts["ingested"] += 1
            pipeline(item["message_pk"])
        elif level == 1:
            counts["deduplicated_level_1"] += 1
        else:
            counts["deduplicated_level_2"] += 1
    return {**counts, "message_pks": message_pks}


def _mail_reconcile(
    conn: sqlite3.Connection,
    base: Path,
    *,
    profile: str,
    doc_id: str,
    bank_ref: str,
    bank_beneficiary_cnpj: str | None = None,
    bank_beneficiary_name: str | None = None,
    bank_amount_cents: int | None = None,
    actor: str = "human",
    origin: str = "local_cli",
) -> dict[str, Any]:
    from pfo.mail_guard.reconciler import reconcile_doc_with_bank_ref
    from pfo.mail_guard.trust_axes import inspect_message_report

    result = reconcile_doc_with_bank_ref(
        conn,
        profile_id=profile,
        doc_id=doc_id,
        bank_ref=bank_ref,
        bank_beneficiary_cnpj=bank_beneficiary_cnpj,
        bank_beneficiary_name=bank_beneficiary_name,
        bank_amount_cents=bank_amount_cents,
        actor=actor,
        origin=origin,
    )
    row = conn.execute(
        "SELECT message_pk FROM mail_extracted_docs WHERE profile_id=? AND doc_id=?",
        (profile, doc_id),
    ).fetchone()
    if row is None:
        raise PfoError("NOT_FOUND", "Documento indisponível no perfil autorizado.")
    assessment = inspect_message_report(
        conn, base, profile_id=profile, message_pk=row[0], evaluate=True
    )
    return {**result, "assessment": assessment}


def _mail_commit(
    conn: sqlite3.Connection,
    base: Path,
    *,
    profile: str,
    outbox_id: str,
    connector_factory: Mapping[str, MailConnector] | None,
    content: _MailContent | None,
    token: str | None,
    use_local_environment: bool,
    reconcile_sent: bool = False,
) -> dict[str, Any]:
    from pfo.mail_guard.outbox import (
        commit_outbound_send,
        get_outbox_entry,
        reconcile_outbox_with_sent,
    )

    entry = get_outbox_entry(conn, profile_id=profile, outbox_id=outbox_id)
    # Non-dispatchable states are rejected/audited even when no connector is configured.
    # The dormant object is never consulted by a transport-capable branch.
    if not reconcile_sent and entry["state"] != "draft":
        fields = content.fields() if content else {"body": "", "subject": ""}
        return dict(
            commit_outbound_send(
                conn,
                base,
                profile_id=profile,
                outbox_id=outbox_id,
                confirm_token=token,
                connector=_NoMailTransport(),
                **fields,
            )
        )
    if not reconcile_sent and (content is None or content.draft.account_id != entry["account_id"]):
        raise _mail_invalid("O rascunho deve pertencer à conta da saída.")
    if (
        not reconcile_sent
        and conn.execute(
            "SELECT supports_sent_check FROM mail_accounts WHERE profile_id=? AND account_id=?",
            (profile, entry["account_id"]),
        ).fetchone()[0]
        == 0
    ):
        assert content is not None
        return dict(
            commit_outbound_send(
                conn,
                base,
                profile_id=profile,
                outbox_id=outbox_id,
                confirm_token=token,
                connector=_NoMailTransport(),
                **content.fields(),
            )
        )
    with _mail_connector(
        profile,
        entry["account_id"],
        connector_factory,
        use_local_environment=use_local_environment,
    ) as connector:
        if reconcile_sent:
            return dict(
                reconcile_outbox_with_sent(
                    conn,
                    profile_id=profile,
                    outbox_id=outbox_id,
                    connector=connector,
                    base_dir=base,
                )
            )
        assert content is not None
        return dict(
            commit_outbound_send(
                conn,
                base,
                profile_id=profile,
                outbox_id=outbox_id,
                confirm_token=token,
                connector=connector,
                **content.fields(),
            )
        )


def _mail_approval_challenge(
    conn: sqlite3.Connection,
    profile: str,
    outbox_id: str,
    canonical_hash: str,
) -> dict[str, Any]:
    from pfo.storage.db import get_db_revision

    return {
        "challenge_id": outbox_id,
        "context_id": profile,
        "target_id": f"mail-outbox:{outbox_id}",
        "db_revision": get_db_revision(conn),
        "params_hash": canonical_hash,
    }


def _mail_read_proof(options: Mapping[str, str], stdin_text: str | None) -> str | None:
    proof = options.get("human-approval-proof")
    if "human-approval-proof-stdin" in options:
        if proof is not None:
            raise _mail_invalid("Informe somente uma prova humana.")
        proof = (stdin_text if stdin_text is not None else sys.stdin.readline(68)).rstrip("\r\n")
    return proof


def _mail_human_action(
    conn: sqlite3.Connection,
    *,
    profile: str,
    operation: str,
    options: Mapping[str, str],
    stdin_text: str | None,
    digest: Callable[[], str],
    action: Callable[[str], Any],
) -> Any:
    from pfo.core.confirmation import require_human_approval_proof
    from pfo.core.contexts import require_active_context
    from pfo.storage.db import bump_db_revision, get_db_revision, transaction

    challenge_only = "approval-challenge" in options
    if challenge_only and (
        "human-approval-proof" in options or "human-approval-proof-stdin" in options
    ):
        raise _mail_invalid("Separe a emissão do desafio e a apresentação da prova humana.")
    proof = None if challenge_only else _mail_read_proof(options, stdin_text)
    if not challenge_only and not proof:
        raise PfoError("SECURITY_ERROR", "A operação exige prova local de autoridade humana.")
    with transaction(conn, immediate=not challenge_only):
        require_active_context(conn, profile)
        fingerprint = digest()
        challenge: dict[str, Any] = {
            "challenge_id": f"mail-cli:{operation}:{fingerprint}",
            "context_id": profile,
            "db_revision": get_db_revision(conn),
            "target_id": f"mail-cli:{operation}",
            "params_hash": fingerprint,
        }
        if challenge_only:
            return {"approval_channel": "HUMAN_CLI_REQUIRED", "approval_challenge": challenge}
        require_human_approval_proof(
            conn,
            proof=proof,
            token=challenge["challenge_id"],
            context_id=profile,
            db_revision=challenge["db_revision"],
            target_id=challenge["target_id"],
            params_hash=fingerprint,
        )
        result = action(fingerprint)
        bump_db_revision(conn)
        return result


def _mail_prepare_direct(
    conn: sqlite3.Connection,
    base: Path,
    *,
    profile: str,
    options: Mapping[str, str],
    content: _MailContent,
    stdin_text: str | None,
) -> Any:
    import hmac

    from pfo.mail_guard.outbound_guard import (
        compute_outbound_canonical_hash,
        prepare_outbound_draft,
    )

    def fingerprint() -> str:
        return compute_outbound_canonical_hash(
            base_dir=base,
            profile_id=profile,
            account_id=content.draft.account_id,
            **content.fields(),
        )

    def write(approved: str) -> Any:
        result = prepare_outbound_draft(
            conn,
            base,
            profile_id=profile,
            account_id=content.draft.account_id,
            **content.fields(),
        )
        if result["state"] != "aborted" and not hmac.compare_digest(
            result["canonical_hash"], approved
        ):
            raise PfoError(
                "SECURITY_ERROR",
                "O conteúdo difere do autorizado.",
                details={"code": "TOKEN_HASH_MISMATCH"},
            )
        return result

    return _mail_human_action(
        conn,
        profile=profile,
        operation="send-prepare",
        options=options,
        stdin_text=stdin_text,
        digest=fingerprint,
        action=write,
    )


def _mail_authorize(
    conn: sqlite3.Connection,
    base: Path,
    *,
    profile: str,
    options: dict[str, str],
    content: _MailContent,
    stdin_text: str | None,
) -> dict[str, Any]:
    import hmac

    from pfo.core.confirmation import require_human_approval_proof
    from pfo.mail_guard.blob_store import record_mail_audit
    from pfo.mail_guard.outbound_guard import compute_outbound_canonical_hash, issue_confirm_token
    from pfo.mail_guard.outbox import get_outbox_entry
    from pfo.storage.db import bump_db_revision, transaction

    outbox_id = _mail_required(options, "outbox")
    proof = _mail_read_proof(options, stdin_text)
    with transaction(conn, immediate=True):
        entry = get_outbox_entry(conn, profile_id=profile, outbox_id=outbox_id)
        challenge = _mail_approval_challenge(conn, profile, outbox_id, entry["canonical_hash"])
        require_human_approval_proof(
            conn,
            proof=proof,
            token=challenge["challenge_id"],
            context_id=profile,
            db_revision=challenge["db_revision"],
            target_id=challenge["target_id"],
            params_hash=challenge["params_hash"],
        )
        if entry["state"] != "draft" or entry["account_id"] != content.draft.account_id:
            raise PfoError("SECURITY_ERROR", "Saída indisponível para autorização.")
        current = compute_outbound_canonical_hash(
            base_dir=base,
            profile_id=profile,
            account_id=entry["account_id"],
            **content.fields(),
        )
        if not hmac.compare_digest(current, entry["canonical_hash"]):
            raise PfoError(
                "SECURITY_ERROR",
                "O conteúdo difere da saída em revisão.",
                details={"code": "TOKEN_HASH_MISMATCH"},
            )
        issued = issue_confirm_token(
            outbox_id=outbox_id, profile_id=profile, canonical_hash=current
        )
        changed = conn.execute(
            """UPDATE mail_outbox SET confirm_token_hash=?
               WHERE profile_id=? AND outbox_id=? AND state='draft' AND confirm_token_hash IS NULL
                 AND EXISTS (
                     SELECT 1 FROM mail_audit_events WHERE profile_id=? AND entity_type='mail_outbox'
                       AND entity_id=? AND action='OUTBOUND_PREPARED' AND actor='agent'
                 )""",
            (issued["confirm_token_hash"], profile, outbox_id, profile, outbox_id),
        ).rowcount
        if changed != 1:
            raise PfoError("SECURITY_ERROR", "Saída indisponível para autorização.")
        bump_db_revision(conn)
        record_mail_audit(
            conn,
            profile_id=profile,
            entity_type="mail_outbox",
            entity_id=outbox_id,
            action="OUTBOUND_HUMAN_APPROVAL_GRANTED",
            actor="human",
            details={"channel": "local_cli"},
        )
        return {**entry, "confirm_token": issued["confirm_token"]}


def _dispatch_mail_guard(
    argv: list[str],
    *,
    stdin_text: str | None,
    mail_connectors: Mapping[str, MailConnector] | None,
) -> tuple[Envelope, int]:
    from pfo.core.confirmation import compute_params_hash
    from pfo.mail_guard.ingestion import (
        _expire_mail_retention_rows,
        _sweep_mail_retention_blobs,
        ensure_mail_account,
    )
    from pfo.mail_guard.outbound_guard import _local_stream
    from pfo.mail_guard.pdf_unlock import unlock_pdf_attachment
    from pfo.mail_guard.reconciler import upsert_local_beneficiary
    from pfo.mail_guard.suppression import create_suppression_rule
    from pfo.mail_guard.trust_axes import inspect_message_report

    parts, options = _mail_options(argv)
    profile = options["profile"]
    base_path = get_db_path(db_path=Path(options["db"]) if "db" in options else None)
    if not base_path.is_file():
        raise PfoError("NOT_FOUND", "Banco local não encontrado.")
    base = base_path.parent
    data: Any
    with closing(connect(base_path)) as conn:
        if parts == ("ingest",):
            source = _mail_required(options, "source")
            if source not in ("eml", "mbox", "sync"):
                raise _mail_invalid("A fonte deve ser eml, mbox ou sync.")
            account_id = options.get("account-id")
            if source == "sync":
                if "file" in options or "email" in options:
                    raise _mail_invalid()
                account_id = _mail_required(options, "account-id")
                with _mail_connector(
                    profile, account_id, mail_connectors, use_local_environment=True
                ) as connector:
                    data = _mail_ingest(
                        conn,
                        base,
                        profile=profile,
                        account_id=account_id,
                        source="sync",
                        connector=connector,
                    )
            else:
                if not account_id:
                    account_id = ensure_mail_account(
                        conn,
                        profile_id=profile,
                        email_address=_mail_required(options, "email"),
                    )
                elif "email" in options:
                    raise _mail_invalid()
                source_path = Path(_mail_required(options, "file")).absolute()
                if ".." in source_path.parts:
                    raise _mail_invalid("Caminho de ingestão inválido.")
                try:
                    with _local_stream(source_path) as stream:
                        data = _mail_ingest(
                            conn,
                            base,
                            profile=profile,
                            account_id=account_id,
                            source=cast(Literal["eml", "mbox"], source),
                            stream=stream,
                        )
                except OSError:
                    raise _mail_invalid("Fonte de e-mail local indisponível.") from None
        elif parts == ("inspect",):
            data = inspect_message_report(
                conn, base, profile_id=profile, message_pk=_mail_required(options, "message")
            )
        elif parts == ("unlock-pdf",):
            password_stream = (
                io.BytesIO(stdin_text.encode())
                if stdin_text is not None
                else (None if sys.stdin.isatty() else sys.stdin.buffer)
            )
            data = unlock_pdf_attachment(
                conn,
                base,
                profile_id=profile,
                attachment_pk=_mail_required(options, "attachment"),
                password_stream=password_stream,
                channel="local_cli",
                actor="human",
            )
        elif parts == ("reconcile",):
            try:
                amount = (
                    int(options["bank-amount-cents"]) if "bank-amount-cents" in options else None
                )
            except ValueError:
                raise _mail_invalid("O valor bancário deve ser um inteiro em centavos.") from None
            reconciliation: dict[str, Any] = {
                "doc_id": _mail_required(options, "doc"),
                "bank_ref": _mail_required(options, "bank-ref"),
                "bank_beneficiary_cnpj": options.get("bank-beneficiary-cnpj"),
                "bank_beneficiary_name": options.get("bank-beneficiary-name"),
                "bank_amount_cents": amount,
            }
            data = _mail_human_action(
                conn,
                profile=profile,
                operation="reconcile",
                options=options,
                stdin_text=stdin_text,
                digest=lambda: compute_params_hash(reconciliation),
                action=lambda _: _mail_reconcile(conn, base, profile=profile, **reconciliation),
            )
        elif parts == ("suppress",):
            match_type, value = _mail_suppression_type(
                _mail_required(options, "match"),
                options.get("value"),
            )
            data = create_suppression_rule(
                conn,
                profile_id=profile,
                match_type=match_type,
                match_value=value,
                base_dir=base,
            )
        elif parts == ("purge-expired",):
            as_of = options.get("as-of")
            data = _mail_human_action(
                conn,
                profile=profile,
                operation="purge-expired",
                options=options,
                stdin_text=stdin_text,
                digest=lambda: compute_params_hash({"as_of_utc": as_of}),
                action=lambda _: _expire_mail_retention_rows(conn, profile, as_of),
            )
            if "approval-challenge" not in options:
                data = _sweep_mail_retention_blobs(conn, base, profile, data)
        elif parts == ("beneficiary", "add"):
            beneficiary = {
                "name": _mail_required(options, "name"),
                "cnpj_cpf": _mail_required(options, "cnpj-cpf"),
                "bank_code": options.get("bank-code"),
                "branch": options.get("branch"),
                "account_number": options.get("account-number"),
                "pix_key": options.get("pix-key"),
            }
            data = _mail_human_action(
                conn,
                profile=profile,
                operation="beneficiary-add",
                options=options,
                stdin_text=stdin_text,
                digest=lambda: compute_params_hash(beneficiary),
                action=lambda _: upsert_local_beneficiary(
                    conn,
                    profile_id=profile,
                    name=_mail_required(options, "name"),
                    cnpj_cpf=_mail_required(options, "cnpj-cpf"),
                    bank_code=beneficiary["bank_code"],
                    branch=beneficiary["branch"],
                    account_number=beneficiary["account_number"],
                    pix_key=beneficiary["pix_key"],
                ),
            )
        else:
            reconcile_sent = "reconcile-sent" in options
            authorize = parts == ("send", "prepare") and "outbox" in options
            if authorize and "approval-challenge" in options:
                raise _mail_invalid("Use o desafio original da sessão MCP.")
            if reconcile_sent and ("token" in options or "draft" in options):
                raise _mail_invalid()
            content = (
                None
                if reconcile_sent
                else _mail_draft(
                    conn,
                    profile,
                    _mail_load_draft(_mail_required(options, "draft")),
                    owned_refs=authorize,
                )
            )
            if parts == ("send", "prepare"):
                assert content is not None
                if authorize:
                    data = _mail_authorize(
                        conn,
                        base,
                        profile=profile,
                        options=options,
                        content=content,
                        stdin_text=stdin_text,
                    )
                else:
                    data = _mail_prepare_direct(
                        conn,
                        base,
                        profile=profile,
                        options=options,
                        content=content,
                        stdin_text=stdin_text,
                    )
            else:
                data = _mail_commit(
                    conn,
                    base,
                    profile=profile,
                    outbox_id=_mail_required(options, "outbox"),
                    connector_factory=mail_connectors,
                    content=content,
                    token=None if reconcile_sent else _mail_required(options, "token"),
                    use_local_environment=True,
                    reconcile_sent=reconcile_sent,
                )
    log_event("cli.ok", home_dir=base, details={"command": " ".join(("mail-guard", *parts))})
    return ok_response(data), 0


def dispatch(
    argv: list[str],
    *,
    stdin_text: str | None = None,
    mail_connectors: Mapping[str, MailConnector] | None = None,
) -> tuple[Envelope, int]:
    """Execute a canonical CLI command and return (Envelope, exit_code)."""
    try:
        if argv[:1] == ["mail-guard"] or (argv[:1] == ["--db"] and argv[2:3] == ["mail-guard"]):
            return _dispatch_mail_guard(
                argv, stdin_text=stdin_text, mail_connectors=mail_connectors
            )
        args = _parse_argv(argv)
        _assert_no_json_passphrase(args.payload)
        table = _build_dispatch_table()
        handler = table.get(args.command_path)
        if handler is None:
            cmd_str = " ".join(args.command_path) if args.command_path else "<vazio>"
            raise PfoError(
                "VALIDATION_ERROR",
                f"Comando desconhecido: 'pfo {cmd_str}'.",
                details={"command": cmd_str},
            )
        db_path = get_db_path(db_path=args.db_path)
        data, warnings = handler(args, db_path, stdin_text)
        if args.command_path not in {("finance", "what-if"), ("assistant", "briefing")}:
            log_event(
                "cli.ok",
                home_dir=db_path.parent,
                details={"command": " ".join(args.command_path)},
            )
        return ok_response(data, warnings=warnings), 0
    except PfoError as exc:
        return from_exception(exc), exc.exit_code
    except Exception:  # pragma: no cover - defensive catch-all
        return error_response("INTERNAL_ERROR", "Erro interno inesperado."), 1


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    envelope, exit_code = dispatch(effective_argv)
    is_mail_guard = effective_argv[:1] == ["mail-guard"] or (
        effective_argv[:1] == ["--db"] and effective_argv[2:3] == ["mail-guard"]
    )
    sys.stdout.write(envelope.model_dump_json(indent=None, ensure_ascii=is_mail_guard) + "\n")
    sys.stdout.flush()
    return exit_code
