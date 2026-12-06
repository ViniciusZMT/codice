"""Local redacted JSONL logging, safe PFO_HOME resolution, and file permissions."""

from __future__ import annotations

import json
import logging
import os
import stat
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from pfo.core.clock import now_utc_iso
from pfo.core.errors import PfoError

REDACTED_KEYS: frozenset[str] = frozenset(
    {
        "passphrase",
        "password",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "body",
        "raw_body",
        "amount_cents",
        "balance_cents",
        "initial_balance_cents",
        "total_cents",
        "principal_cents",
        "cnpj",
        "cpf",
    }
)


def resolve_pfo_home(override: str | Path | None = None) -> Path:
    """Resolve ~/.pfo or PFO_HOME safely."""
    if override is not None:
        return Path(override).expanduser().resolve()
    env_home = os.environ.get("PFO_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".pfo").resolve()


def ensure_safe_path_within(base_dir: Path, target_path: Path) -> Path:
    """Prevent path traversal outside an authorized directory."""
    base_resolved = base_dir.expanduser().resolve()
    target_resolved = target_path.expanduser().resolve()
    try:
        target_resolved.relative_to(base_resolved)
    except ValueError as exc:
        raise PfoError(
            "SECURITY_ERROR",
            "Caminho fora do diretório base autorizado (path traversal bloqueado).",
            details={"base": str(base_resolved), "target": str(target_resolved)},
        ) from exc
    return target_resolved


def apply_secure_permissions(
    home_dir: Path,
    db_path: Path | None = None,
) -> dict[str, str]:
    """Enforce chmod 700 on ~/.pfo and chmod 600 on ~/.pfo/pfo.db (POSIX)."""
    home_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, str] = {"home_dir": str(home_dir), "platform": os.name}
    if os.name == "posix":
        os.chmod(home_dir, stat.S_IRWXU)  # 0700
        result["home_mode"] = oct(stat.S_IMODE(home_dir.stat().st_mode))
        if db_path is not None and db_path.exists():
            os.chmod(db_path, stat.S_IRUSR | stat.S_IWUSR)  # 0600
            result["db_mode"] = oct(stat.S_IMODE(db_path.stat().st_mode))
    else:
        # Windows uses NTFS ACLs; ensure file exists and record advisory mode.
        result["home_mode"] = "ntfs_user_profile"
        if db_path is not None and db_path.exists():
            result["db_mode"] = "ntfs_user_profile"
    return result


def redact_payload(data: Any) -> Any:
    """Recursively redact sensitive keys before writing to local JSONL logs."""
    if isinstance(data, dict):
        sanitized: dict[str, Any] = {}
        for k, v in data.items():
            key_lower = str(k).lower()
            if key_lower in REDACTED_KEYS or any(
                marker in key_lower for marker in ("passphrase", "secret", "password", "api_key")
            ):
                sanitized[str(k)] = "[REDACTED]"
            else:
                sanitized[str(k)] = redact_payload(v)
        return sanitized
    if isinstance(data, list):
        return [redact_payload(item) for item in data]
    return data


def get_jsonl_logger(home_dir: Path | None = None) -> logging.Logger:
    """Return rotating JSONL logger (5 MB, max 3 backups) at ~/.pfo/logs/pfo.jsonl."""
    base = resolve_pfo_home(home_dir)
    logs_dir = base / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / "pfo.jsonl"

    logger_name = f"pfo.jsonl.{base}"
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        handler = RotatingFileHandler(
            filename=str(log_file),
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    return logger


def log_event(
    event: str,
    *,
    home_dir: Path | None = None,
    level: str = "INFO",
    details: dict[str, Any] | None = None,
) -> None:
    """Write a redacted structured JSONL event."""
    logger = get_jsonl_logger(home_dir)
    record = {
        "ts": now_utc_iso(),
        "level": level,
        "event": event,
        "details": redact_payload(details or {}),
    }
    logger.info(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
