#!/usr/bin/env python3
"""Verificação unificada do monorepo pfo-assistant (auditoria + 6 dashboards + higiene)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
ASSISTANT = ROOT / "assistant-layer" / "deliverables"
AUDIT_SCRIPT = ASSISTANT / "scripts" / "audit_and_seed.py"
DASH_SCRIPT = ASSISTANT / "scripts" / "build_dashboard.py"

DASHBOARD_CASES: tuple[tuple[str, str, str], ...] = (
    ("pf", "auto", "PF"),
    ("leigo", "auto", "PF"),
    ("pj", "auto", "PJ"),
    ("empresarial", "auto", "PJ"),
    ("profissional", "pf_pj", "PF"),
    ("profissional", "pf", "PF"),
    ("profissional", "pj", "PJ"),
    ("dre-indicadores", "pj", "PJ"),
    ("dre-indicadores", "pf", "PF"),
    ("analise-geral", "pf_pj", "PF"),
    ("analise-geral", "pf", "PF"),
    ("investimentos", "pf", "PF"),
    ("investimentos", "pj", "PJ"),
)

PATH_LEAK_RE = re.compile(r"[A-Za-z]:\\Users\\|Users\\Vinicius|/Users/Vinicius")
FORBIDDEN_VOICE = ("olha, cuida disso",)


def check_audit_all() -> dict:
    proc = subprocess.run([sys.executable, str(AUDIT_SCRIPT), "audit-all"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"audit-all falhou (exit {proc.returncode}): {proc.stdout}\n{proc.stderr}")
    return json.loads(proc.stdout)


def check_dashboards() -> int:
    with TemporaryDirectory(prefix="pfo-verify-") as tmp:
        out_dir = Path(tmp)
        for mode, scope, ctx in DASHBOARD_CASES:
            out_file = out_dir / f"{mode}_{scope}_{ctx}.html"
            proc = subprocess.run(
                [sys.executable, str(DASH_SCRIPT), "--mode", mode, "--scope", scope, "--context", ctx, "--demo", "--out", str(out_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Dashboard {mode}/{scope}/{ctx} falhou: {proc.stderr} {proc.stdout}")
            raw = out_file.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                raise RuntimeError(f"BOM detectado em {out_file.name}")
            txt = raw.decode("utf-8")
            if "<script" in txt.lower() or re.search(r'(src|href)\s*=\s*["\']https?://', txt):
                raise RuntimeError(f"Recurso externo ou <script> detectado em {out_file.name}")
            for phrase in FORBIDDEN_VOICE:
                if phrase in txt.lower():
                    raise RuntimeError(f"Bordão proibido '{phrase}' detectado em {out_file.name}")
    return len(DASHBOARD_CASES)


def check_repo_hygiene() -> list[str]:
    problems: list[str] = []
    public_files = [
        ROOT / "README.md",
        ROOT / "AGENTS.md",
        ROOT / "BOOTSTRAP_MUSE.md",
        *ROOT.joinpath("scripts").rglob("*"),
        *ASSISTANT.rglob("*"),
    ]
    for p in public_files:
        if not p.is_file() or "__pycache__" in p.parts:
            continue
        if p.suffix not in {".md", ".py", ".sh", ".ps1", ".json", ".eml"}:
            continue
        raw = p.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            problems.append(f"UTF-8 BOM em {p.relative_to(ROOT)}")
        text = raw.decode("utf-8", errors="ignore")
        if p.name not in {"verify_all.py"} and PATH_LEAK_RE.search(text):
            problems.append(f"Vazamento de caminho local em {p.relative_to(ROOT)}")
        if p.name not in {"audit_and_seed.py", "verify_all.py"}:
            lower = text.lower()
            for phrase in FORBIDDEN_VOICE:
                if phrase in lower:
                    problems.append(f"Bordão proibido '{phrase}' em {p.relative_to(ROOT)}")
    return problems


def main() -> int:
    audit = check_audit_all()
    dash_count = check_dashboards()
    hygiene = check_repo_hygiene()
    ok = bool(audit.get("ok")) and len(hygiene) == 0
    print(json.dumps({
        "ok": ok,
        "soul_tokens": audit["soul_audit"]["conservative_tokens"],
        "soul_max_tokens": audit["soul_audit"]["max_tokens"],
        "dashboards_verified": dash_count,
        "hygiene_problems": hygiene,
        "motor_present": (ROOT / "motor" / "pyproject.toml").exists(),
    }, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
