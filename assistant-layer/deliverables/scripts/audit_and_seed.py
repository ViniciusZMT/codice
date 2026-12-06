#!/usr/bin/env python3
"""
Auditor local e gerador de seed sintético isolado para pfo-assistant-layer.
Alinhado aos contratos canônicos de pfo-ecosystem v5.0.0.
Usa exclusivamente Python 3.11+ stdlib (sem dependências externas).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
DELIVERABLES_DIR = WORKSPACE_ROOT / "deliverables"
DEFAULT_SOUL = DELIVERABLES_DIR / "muse" / "SOUL.md"
DEFAULT_MEMORY = DELIVERABLES_DIR / "muse" / "MEMORY_TEMPLATE.md"
DEFAULT_FIXTURE = DELIVERABLES_DIR / "fixtures" / "seed_e2e_minimal.json"

MEMORY_ALLOWLIST: set[str] = {
    "preferred_language",
    "active_profiles",
    "default_context",
    "vm_execution_mode",
    "pf_mode",
    "pf_proactivity_level",
    "pj_maturity_level",
    "timezone_iana",
    "tone_style",
    "backup_last_reminder_iso",
    "onboarding_status",
    "completed_blocks",
    "first_smoke_passed",
}

SOUL_REQUIRED_ANCHORS: tuple[str, ...] = (
    "BR-010",
    "BR-035",
    "06_assistant_ops.md",
    "06_investments_pro.md",
    "check-slot",
    "Memory",
    "🔒",
)

NEGATIVE_MEMORY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Moeda R$ detectada", re.compile(r"R\$\s*\d")),
    ("Valor monetário decimal detectado", re.compile(r"\b\d{1,3}(?:\.\d{3})*,\d{2}\b")),
    ("Padrão CPF detectado", re.compile(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b")),
    ("Padrão CNPJ detectado", re.compile(r"\b[0-9A-Za-z]{2}\.[0-9A-Za-z]{3}\.[0-9A-Za-z]{3}/[0-9A-Za-z]{4}-\d{2}\b")),
    ("Segredo ou passphrase explícita detectada", re.compile(r"(?:passphrase|PFO_PASSPHRASE|confirm_token|api_key|oauth_token)\s*[:=]\s*['\"]?[A-Za-z0-9_\-!@#$%^&*]{4,}", re.IGNORECASE)),
    ("Token Bearer detectado", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)),
    ("Linha digitável numérica longa detectada", re.compile(r"\b\d{44,48}\b")),
]

FORBIDDEN_VOICE_PHRASES: tuple[str, ...] = (
    "olha, cuida disso",
)

EXPECTED_DELIVERABLES: tuple[Path, ...] = (
    DELIVERABLES_DIR / "OPERATIONAL_CORE.md",
    DELIVERABLES_DIR / "PROFILES_PF_PJ.md",
    DELIVERABLES_DIR / "PERSONA_VOICE.md",
    DELIVERABLES_DIR / "DASHBOARDS_GUIDE.md",
    DELIVERABLES_DIR / "E2E_VALIDATION_RUNBOOK.md",
    DELIVERABLES_DIR / "muse" / "SOUL.md",
    DELIVERABLES_DIR / "muse" / "MEMORY_TEMPLATE.md",
    DELIVERABLES_DIR / "muse" / "ONBOARDING_FLOW.md",
    DELIVERABLES_DIR / "fixtures" / "seed_e2e_minimal.json",
    DELIVERABLES_DIR / "fixtures" / "phishing_boleto_sample.eml",
    DELIVERABLES_DIR / "fixtures" / "external_events_sample.json",
    DELIVERABLES_DIR / "scripts" / "audit_and_seed.py",
    DELIVERABLES_DIR / "scripts" / "build_dashboard.py",
    DELIVERABLES_DIR / "scripts" / "dashboard_data.py",
)


def has_utf8_bom(path: Path) -> bool:
    return path.read_bytes().startswith(b"\xef\xbb\xbf")


def estimate_tokens_conservative(text: str) -> dict[str, Any]:
    chars = len(text)
    words = len(re.findall(r"\S+", text))
    by_chars = math.ceil(chars / 3.5)
    by_words = math.ceil(words * 1.35)
    return {
        "chars": chars,
        "words": words,
        "tokens_by_chars": by_chars,
        "tokens_by_words": by_words,
        "conservative_tokens": max(by_chars, by_words),
    }


def audit_soul(file_path: Path, max_tokens: int) -> dict[str, Any]:
    if not file_path.exists():
        return {"ok": False, "error": f"Arquivo ausente: {file_path}"}
    text = file_path.read_text(encoding="utf-8")
    metrics = estimate_tokens_conservative(text)
    missing_anchors = [a for a in SOUL_REQUIRED_ANCHORS if a not in text]
    bom = has_utf8_bom(file_path)
    ok = (metrics["conservative_tokens"] <= max_tokens) and not missing_anchors and not bom
    return {
        "ok": ok,
        "file": str(file_path),
        "bom": bom,
        "max_tokens": max_tokens,
        "missing_anchors": missing_anchors,
        **metrics,
    }


def extract_json_blocks(text: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    stripped = text.strip()
    if stripped.startswith("{"):
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            blocks.append(parsed)
        return blocks
    for match in re.finditer(r"```json\s*(\{.*?\})\s*```", text, re.DOTALL):
        parsed = json.loads(match.group(1))
        if isinstance(parsed, dict):
            blocks.append(parsed)
    return blocks


def audit_memory_text(text: str, source_label: str, bom: bool = False) -> dict[str, Any]:
    violations: list[str] = []
    for label, pattern in NEGATIVE_MEMORY_PATTERNS:
        if pattern.search(text):
            violations.append(label)

    try:
        json_blocks = extract_json_blocks(text)
    except json.JSONDecodeError as exc:
        violations.append(f"JSON inválido na Memory: {exc}")
        json_blocks = []

    unknown_keys: list[str] = []
    for block in json_blocks:
        for key in block.keys():
            if key not in MEMORY_ALLOWLIST:
                unknown_keys.append(key)
    if unknown_keys:
        violations.append(f"Chaves fora da allowlist positiva: {sorted(set(unknown_keys))}")

    if bom:
        violations.append("Arquivo contém UTF-8 BOM")

    return {
        "ok": len(violations) == 0,
        "source": source_label,
        "bom": bom,
        "json_blocks_checked": len(json_blocks),
        "violations": violations,
    }


def audit_memory_file(file_path: Path) -> dict[str, Any]:
    if not file_path.exists():
        return {"ok": False, "source": str(file_path), "violations": [f"Arquivo ausente: {file_path}"]}
    return audit_memory_text(file_path.read_text(encoding="utf-8"), str(file_path), bom=has_utf8_bom(file_path))


def run_negative_self_test() -> dict[str, Any]:
    dirty_sample = json.dumps({
        "preferred_language": "pt-br",
        "saldo_secreto": "R$ 15.000,00",
        "cpf_terceiro": "123.456.789-00",
        "passphrase": "passphrase=SegredoProibido123",
    })
    res = audit_memory_text(dirty_sample, "autotest-negativo")
    detected = not res["ok"] and len(res["violations"]) >= 3
    return {"ok": detected, "violations_detected": res["violations"]}


def is_production_db_path(target_db: Path) -> bool:
    resolved = target_db.expanduser().resolve()
    prod_home = (Path.home() / ".pfo").resolve()
    try:
        resolved.relative_to(prod_home)
        return True
    except ValueError:
        return resolved.name.lower() == "pfo.db" and resolved.parent.name.lower() == ".pfo"


def resolve_pfo_binary(explicit_bin: str | None) -> str | None:
    if explicit_bin:
        p = Path(explicit_bin).expanduser()
        return str(p) if p.exists() else None
    found = shutil.which("pfo")
    if found:
        return found
    candidates = [
        Path.home() / "workspace" / ".venv-pfo" / "bin" / "pfo",
        Path.home() / ".pfo" / "venv" / "bin" / "pfo",
        Path.home() / "workspace" / ".venv-pfo" / "Scripts" / "pfo.exe",
        Path.home() / ".pfo" / "venv" / "Scripts" / "pfo.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


def _account_placeholder(name: str) -> str:
    return f"<ACCOUNT_ID:{name}>"


def build_seed_steps(fixture: dict[str, Any], db_path: Path, pfo_bin: str = "pfo") -> list[dict[str, Any]]:
    db_str = str(db_path)
    init_payload = fixture.get("init", {"contexts": ["PF", "PJ"], "timezone": "America/Sao_Paulo"})
    steps: list[dict[str, Any]] = [
        {
            "kind": "init",
            "cmd": [pfo_bin, "--db", db_str, "core", "init", "--json", json.dumps(init_payload)],
        }
    ]
    for acc in fixture.get("accounts", []):
        steps.append({
            "kind": "account_create",
            "account_name": acc["name"],
            "cmd": [pfo_bin, "--db", db_str, "finance", "account", "create", "--json", json.dumps(acc)],
        })
    for card in fixture.get("cards", []):
        steps.append({
            "kind": "card_create",
            "cmd": [pfo_bin, "--db", db_str, "finance", "card", "create", "--json", json.dumps(card)],
        })
    for env in fixture.get("envelopes", []):
        steps.append({
            "kind": "envelope_create",
            "cmd": [pfo_bin, "--db", db_str, "finance", "envelope", "create", "--json", json.dumps(env)],
        })
    for idx, raw_item in enumerate(fixture.get("scenarios", {}).get("scenario_full_history", {}).get("quick_batch_items", []), start=1):
        steps.append({
            "kind": "quick_batch",
            "idempotency_key": f"seed-full-{idx:03d}",
            "item": raw_item,
            "cmd": [
                pfo_bin, "--db", db_str, "finance", "quick-batch", "--json",
                json.dumps({
                    "context_id": raw_item["context_id"],
                    "idempotency_key": f"seed-full-{idx:03d}",
                    "items": [{
                        "amount_cents": raw_item["amount_cents"],
                        "date": raw_item["date"],
                        "category": raw_item["category"],
                        "payment_method": raw_item["payment_method"],
                        "description": raw_item["description"],
                        "currency": raw_item.get("currency", "BRL"),
                        "account_id": _account_placeholder(raw_item["account_name"]) if "account_name" in raw_item else None,
                    }],
                }),
            ],
        })
    for loan in fixture.get("loans", []):
        steps.append({
            "kind": "loan_create",
            "cmd": [pfo_bin, "--db", db_str, "wealth", "loan", "create", "--json", json.dumps(loan)],
        })
    if "ips_policy" in fixture:
        steps.append({
            "kind": "ips_set",
            "cmd": [pfo_bin, "--db", db_str, "wealth", "ips", "set", "--json", json.dumps(fixture["ips_policy"])],
        })
    for tr in fixture.get("transfers_pf_pj", []):
        steps.append({
            "kind": "transfer_create",
            "transfer": tr,
            "cmd": [
                pfo_bin, "--db", db_str, "finance", "transfer", "create", "--json",
                json.dumps({
                    "from_account_id": _account_placeholder(tr["from_account_name"]),
                    "to_account_id": _account_placeholder(tr["to_account_name"]),
                    "amount_cents": tr["amount_cents"],
                    "occurred_on": tr["occurred_on"],
                    "transfer_nature": tr["transfer_nature"],
                    "description": tr.get("description", ""),
                }),
                "--idempotency-key", tr["idempotency_key"],
            ],
        })
    for ev in fixture.get("agenda_events", []):
        steps.append({
            "kind": "agenda_create",
            "cmd": [pfo_bin, "--db", db_str, "agenda", "create", "--json", json.dumps(ev)],
        })
    return steps


def _resolve_step_command(step: dict[str, Any], pfo_bin: str, db_str: str, account_ids: dict[str, str]) -> list[str]:
    kind = step["kind"]
    if kind == "quick_batch":
        raw_item = step["item"]
        item_payload: dict[str, Any] = {
            "amount_cents": raw_item["amount_cents"],
            "date": raw_item["date"],
            "category": raw_item["category"],
            "payment_method": raw_item["payment_method"],
            "description": raw_item["description"],
            "currency": raw_item.get("currency", "BRL"),
        }
        acc_name = raw_item.get("account_name")
        if acc_name and acc_name in account_ids:
            item_payload["account_id"] = account_ids[acc_name]
        payload = {
            "context_id": raw_item["context_id"],
            "idempotency_key": step["idempotency_key"],
            "items": [item_payload],
        }
        return [pfo_bin, "--db", db_str, "finance", "quick-batch", "--json", json.dumps(payload)]

    if kind == "transfer_create":
        tr = step["transfer"]
        payload = {
            "from_account_id": account_ids[tr["from_account_name"]],
            "to_account_id": account_ids[tr["to_account_name"]],
            "amount_cents": tr["amount_cents"],
            "occurred_on": tr["occurred_on"],
            "transfer_nature": tr["transfer_nature"],
            "description": tr.get("description", ""),
        }
        return [
            pfo_bin, "--db", db_str, "finance", "transfer", "create",
            "--json", json.dumps(payload),
            "--idempotency-key", tr["idempotency_key"],
        ]

    return [pfo_bin if idx == 0 else part for idx, part in enumerate(step["cmd"])]


def _extract_account_id(stdout_text: str) -> str | None:
    try:
        parsed = json.loads(stdout_text)
    except json.JSONDecodeError:
        return None
    data = parsed.get("data", {}) if isinstance(parsed, dict) else {}
    if isinstance(data, dict):
        if isinstance(data.get("account"), dict):
            val = data["account"].get("id") or data["account"].get("account_id")
            if isinstance(val, str):
                return val
        val = data.get("account_id") or data.get("id")
        if isinstance(val, str):
            return val
    return None


def cmd_seed_db(args: argparse.Namespace) -> int:
    target_db = Path(args.db)
    if is_production_db_path(target_db):
        print(json.dumps({
            "ok": False,
            "error": "BLOQUEADO: O caminho --db aponta para ~/.pfo/ de produção. Informe um caminho temporário isolado.",
            "db": str(target_db),
        }, ensure_ascii=False, indent=2))
        return 2

    fixture_path = Path(args.fixture)
    if not fixture_path.exists():
        print(json.dumps({"ok": False, "error": f"Fixture não encontrada: {fixture_path}"}, ensure_ascii=False))
        return 1

    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    resolved_bin = resolve_pfo_binary(args.pfo_bin)
    steps = build_seed_steps(fixture, target_db, resolved_bin or "pfo")

    manifest_path = Path(f"{target_db}.seed-plan.json")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps({
        "synthetic_only": True,
        "contract_version": "5.0",
        "isolated_db": str(target_db),
        "pfo_bin": resolved_bin or "pfo",
        "command_count": len(steps),
        "commands": [s["cmd"] for s in steps],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.dry_run or not resolved_bin:
        status = "dry_run_manifest_written" if args.dry_run else "pfo_not_found_manifest_written"
        if args.require_pfo and not resolved_bin:
            print(json.dumps({"ok": False, "status": status, "manifest": str(manifest_path)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps({
            "ok": True,
            "status": status,
            "isolated_db": str(target_db),
            "pfo_bin": resolved_bin,
            "manifest": str(manifest_path),
            "command_count": len(steps),
        }, ensure_ascii=False, indent=2))
        return 0

    account_ids: dict[str, str] = {}
    executed = 0
    for step in steps:
        if step["kind"] == "transfer_create":
            tr = step["transfer"]
            if tr["from_account_name"] not in account_ids or tr["to_account_name"] not in account_ids:
                print(json.dumps({
                    "ok": False,
                    "error": "IDs das contas PF/PJ não foram capturados após account create.",
                    "captured_accounts": account_ids,
                }, ensure_ascii=False, indent=2))
                return 1

        cmd = _resolve_step_command(step, resolved_bin, str(target_db), account_ids)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            print(json.dumps({
                "ok": False,
                "step_kind": step["kind"],
                "failed_command": cmd,
                "returncode": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "executed_before_failure": executed,
            }, ensure_ascii=False, indent=2))
            return proc.returncode

        if step["kind"] == "account_create":
            acc_id = _extract_account_id(proc.stdout)
            if not acc_id:
                print(json.dumps({
                    "ok": False,
                    "error": f"Não foi possível extrair account_id de stdout para {step['account_name']}",
                    "stdout": proc.stdout,
                }, ensure_ascii=False, indent=2))
                return 1
            account_ids[step["account_name"]] = acc_id

        executed += 1

    print(json.dumps({
        "ok": True,
        "status": "seeded_live",
        "isolated_db": str(target_db),
        "pfo_bin": resolved_bin,
        "manifest": str(manifest_path),
        "account_ids": account_ids,
        "executed_commands": executed,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_audit_all(args: argparse.Namespace) -> int:
    soul_res = audit_soul(Path(args.soul), args.max_tokens)
    mem_res = audit_memory_file(Path(args.memory))
    neg_res = run_negative_self_test()

    files_report: list[dict[str, Any]] = []
    files_ok = True
    for p in EXPECTED_DELIVERABLES:
        exists = p.exists()
        bom = has_utf8_bom(p) if exists else False
        if not exists or bom:
            files_ok = False
        files_report.append({"file": str(p.relative_to(WORKSPACE_ROOT)), "exists": exists, "bom": bom})

    json_valid = True
    for jp in (DELIVERABLES_DIR / "fixtures" / "seed_e2e_minimal.json", DELIVERABLES_DIR / "fixtures" / "external_events_sample.json"):
        if jp.exists():
            try:
                json.loads(jp.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                json_valid = False
        else:
            json_valid = False

    voice_violations: list[dict[str, Any]] = []
    voice_targets = [p for p in EXPECTED_DELIVERABLES if p.name != "audit_and_seed.py" and p.exists()]
    readme_path = WORKSPACE_ROOT / "README.md"
    if readme_path.exists():
        voice_targets.append(readme_path)
    for target in voice_targets:
        content_lower = target.read_text(encoding="utf-8", errors="ignore").lower()
        for phrase in FORBIDDEN_VOICE_PHRASES:
            if phrase in content_lower:
                voice_violations.append({
                    "file": str(target.relative_to(WORKSPACE_ROOT)),
                    "phrase": phrase,
                })
    voice_ok = len(voice_violations) == 0

    overall_ok = bool(soul_res["ok"] and mem_res["ok"] and neg_res["ok"] and files_ok and json_valid and voice_ok)
    print(json.dumps({
        "ok": overall_ok,
        "soul_audit": soul_res,
        "memory_audit": mem_res,
        "negative_self_test": neg_res,
        "voice_hygiene": {"ok": voice_ok, "violations": voice_violations},
        "fixtures_json_valid": json_valid,
        "deliverables_bom_and_presence": files_report,
    }, ensure_ascii=False, indent=2))
    return 0 if overall_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Auditor local e gerador de seed E2E para pfo-assistant-layer.")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_soul = sub.add_parser("audit-soul", help="Audita orçamento de tokens e âncoras de SOUL.md")
    p_soul.add_argument("--file", default=str(DEFAULT_SOUL))
    p_soul.add_argument("--max-tokens", type=int, default=900)

    p_mem = sub.add_parser("audit-memory", help="Audita higiene da Memory contra allowlist e lista negativa")
    p_mem.add_argument("--file", default=str(DEFAULT_MEMORY))

    p_all = sub.add_parser("audit-all", help="Executa bateria completa de auditoria local")
    p_all.add_argument("--soul", default=str(DEFAULT_SOUL))
    p_all.add_argument("--memory", default=str(DEFAULT_MEMORY))
    p_all.add_argument("--max-tokens", type=int, default=900)

    p_seed = sub.add_parser("seed-db", help="Gera plano ou inicializa banco sintético isolado (--db obrigatório)")
    p_seed.add_argument("--db", required=True, help="Caminho isolado do banco de teste (recusa ~/.pfo/)")
    p_seed.add_argument("--fixture", default=str(DEFAULT_FIXTURE))
    p_seed.add_argument("--pfo-bin", default=None, help="Caminho opcional do executável pfo (ex.: ~/workspace/.venv-pfo/bin/pfo)")
    p_seed.add_argument("--dry-run", action="store_true")
    p_seed.add_argument("--require-pfo", action="store_true")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.subcommand == "audit-soul":
        res = audit_soul(Path(args.file), args.max_tokens)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    if args.subcommand == "audit-memory":
        res = audit_memory_file(Path(args.file))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    if args.subcommand == "audit-all":
        return cmd_audit_all(args)
    if args.subcommand == "seed-db":
        return cmd_seed_db(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
