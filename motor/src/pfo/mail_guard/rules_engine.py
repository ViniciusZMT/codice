"""Deterministic email triage rules engine (FR-024, BR-019, BR-020).

Provides CRUD for `email_rules` with soft delete + audit trail and deterministic
classification into the 6 standardized PFO email categories.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from email.utils import parseaddr
from typing import Any, Literal

from pfo.core.errors import PfoError
from pfo.mail_guard.phishing_detector import (
    create_email_rule,
    soft_delete_email_rule,
)

EmailCategory = Literal[
    "URGENTE_ACAO",
    "FINANCEIRO_COBRANCA",
    "COMERCIAL",
    "AGENDA_REUNIAO",
    "INFORMATIVO",
    "SPAM_GOLPE",
]

VALID_CATEGORIES: frozenset[str] = frozenset(
    {
        "URGENTE_ACAO",
        "FINANCEIRO_COBRANCA",
        "COMERCIAL",
        "AGENDA_REUNIAO",
        "INFORMATIVO",
        "SPAM_GOLPE",
    }
)

# Precompiled accent-stripped heuristic patterns (deterministic fallback order per FR-024)
_FINANCE_RE = re.compile(
    r"\b(?:"
    r"cobrancas?|boletos?|faturas?|notas?\s+fisca(?:l|is)|nf-?e|nfs-?e|"
    r"pix|vencimentos?|duplicatas?|linha\s+digitavel|codigo\s+de\s+barras|"
    r"mensalidades?|faturamento|pagamento\s+pendente"
    r")\b",
    re.IGNORECASE,
)

_AGENDA_RE = re.compile(
    r"\b(?:"
    r"reuni(?:ao|oes)|convites?|meetings?|agendas?|calls?|zoom|"
    r"google\s+meet|meet|calendarios?|agendamentos?|videoconferencias?|"
    r"videochamadas?|microsoft\s+teams|invite"
    r")\b",
    re.IGNORECASE,
)

_COMMERCIAL_RE = re.compile(
    r"\b(?:"
    r"propostas?|orcamentos?|clientes?|contratos?|vendas?|"
    r"cotac(?:ao|oes)|negociac(?:ao|oes)|comercia(?:l|is)|parcerias?"
    r")\b",
    re.IGNORECASE,
)

_URGENT_RE = re.compile(
    r"\b(?:"
    r"urgentes?|urgencia|prazo\s+hoje|acao\s+necessaria|aprovac(?:ao|oes)|"
    r"prioridade\s+(?:alta|maxima)|acao\s+imediata|resposta\s+imediata"
    r")\b",
    re.IGNORECASE,
)


def _normalize_text(text: str) -> str:
    """Lowercase and strip diacritics for deterministic accent-insensitive matching."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return stripped.lower()


def _extract_sender_parts(sender: str) -> tuple[str, str, str]:
    """Return (normalized_raw_sender, email_address, sender_domain)."""
    raw_norm = _normalize_text(sender).strip()
    _, email_addr = parseaddr(sender or "")
    candidate = (email_addr or sender or "").strip().lower()
    if "@" in candidate:
        domain = candidate.rsplit("@", 1)[-1].strip().rstrip(".")
    else:
        domain = candidate.strip().rstrip(".")
    return raw_norm, candidate, domain


def _validate_category(target_category: str) -> str:
    normalized = target_category.strip().upper() if isinstance(target_category, str) else ""
    if normalized not in VALID_CATEGORIES:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Categoria de e-mail inválida: '{target_category}'.",
            details={"target_category": target_category, "allowed": sorted(VALID_CATEGORIES)},
        )
    return normalized


def add_rule(
    conn: sqlite3.Connection,
    *,
    rule_type: str,
    pattern: str,
    target_category: str,
    priority: int = 100,
    is_active: bool = True,
    actor: str = "cli",
) -> dict[str, Any]:
    """Create a validated email triage rule with audit logging."""
    if isinstance(priority, bool) or not isinstance(priority, int) or priority < 0:
        raise PfoError(
            "VALIDATION_ERROR",
            "Prioridade da regra deve ser um inteiro >= 0.",
            details={"priority": priority},
        )
    normalized_category = _validate_category(target_category)
    return create_email_rule(
        conn,
        rule_type=rule_type,
        pattern=pattern,
        target_category=normalized_category,
        priority=priority,
        is_active=is_active,
        actor=actor,
    )


def list_rules(
    conn: sqlite3.Connection,
    *,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    """List non-deleted email triage rules ordered by priority ASC."""
    if include_inactive:
        rows = conn.execute(
            """
            SELECT id, rule_type, pattern, target_category, priority, is_active, deleted_at, created_at
            FROM email_rules
            WHERE deleted_at IS NULL
            ORDER BY priority ASC, created_at ASC, id ASC
            """
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT id, rule_type, pattern, target_category, priority, is_active, deleted_at, created_at
            FROM email_rules
            WHERE is_active = ? AND deleted_at IS NULL
            ORDER BY priority ASC, created_at ASC, id ASC
            """,
            (1,),
        ).fetchall()

    return [
        {
            "id": str(row["id"]),
            "rule_type": str(row["rule_type"]),
            "pattern": str(row["pattern"]),
            "target_category": str(row["target_category"]),
            "priority": int(row["priority"]),
            "is_active": int(row["is_active"]),
            "deleted_at": str(row["deleted_at"]) if row["deleted_at"] is not None else None,
            "created_at": str(row["created_at"]),
        }
        for row in rows
    ]


def delete_rule(
    conn: sqlite3.Connection,
    *,
    rule_id: str,
    actor: str = "cli",
) -> dict[str, Any]:
    """Soft-delete an email triage rule and record an audit trail entry."""
    clean_id = rule_id.strip() if isinstance(rule_id, str) else ""
    if not clean_id:
        raise PfoError("VALIDATION_ERROR", "Campo 'rule_id' obrigatório.")
    return soft_delete_email_rule(conn, clean_id, actor=actor)


def _domain_matches(domain: str, pattern: str) -> bool:
    clean_pat = pattern.strip().lower().lstrip("@").lstrip(".").rstrip(".")
    if not domain or not clean_pat:
        return False
    return domain == clean_pat or domain.endswith(f".{clean_pat}")


def _rule_matches(
    rule: dict[str, Any],
    *,
    sender_norm: str,
    sender_email: str,
    sender_domain: str,
    combined_norm: str,
) -> bool:
    rule_type = str(rule["rule_type"]).strip().upper()
    raw_pattern = str(rule["pattern"]).strip()
    if not raw_pattern:
        return False
    pat_lower = raw_pattern.lower()
    pat_norm = _normalize_text(raw_pattern)

    if rule_type == "BLOCKED_DOMAIN":
        return _domain_matches(sender_domain, pat_lower)

    if rule_type == "VIP_SENDER":
        if "@" in pat_lower:
            if pat_lower.startswith("@"):
                return _domain_matches(sender_domain, pat_lower)
            return sender_email == pat_lower
        if "." in pat_lower and " " not in pat_lower:
            return _domain_matches(sender_domain, pat_lower) or pat_norm in sender_norm
        return pat_norm in sender_norm

    if rule_type == "KEYWORD":
        return pat_norm in combined_norm

    if rule_type == "CATEGORY_OVERRIDE":
        if pat_lower == "*":
            return True
        if "@" in pat_lower and " " not in pat_lower:
            if pat_lower.startswith("@"):
                return _domain_matches(sender_domain, pat_lower)
            return sender_email == pat_lower
        if "." in pat_lower and " " not in pat_lower and _domain_matches(sender_domain, pat_lower):
            return True
        return pat_norm in sender_norm or pat_norm in combined_norm

    return False


def classify_email(
    conn: sqlite3.Connection,
    *,
    sender: str,
    subject: str,
    body: str,
    risk_level: str,
) -> str:
    """Deterministically classify an email into one of the 6 standardized categories (FR-024)."""
    normalized_risk = risk_level.strip().upper() if isinstance(risk_level, str) else ""
    if normalized_risk == "ALTO_GOLPE":
        return "SPAM_GOLPE"

    sender_norm, sender_email, sender_domain = _extract_sender_parts(sender)
    combined_norm = _normalize_text(f"{subject or ''}\n{body or ''}")

    # Apply active user rules ordered by priority ASC
    for rule in list_rules(conn, include_inactive=False):
        if _rule_matches(
            rule,
            sender_norm=sender_norm,
            sender_email=sender_email,
            sender_domain=sender_domain,
            combined_norm=combined_norm,
        ):
            candidate = str(rule["target_category"]).strip().upper()
            if candidate in VALID_CATEGORIES:
                return candidate

    # Deterministic heuristic fallback
    if _FINANCE_RE.search(combined_norm):
        return "FINANCEIRO_COBRANCA"
    if _AGENDA_RE.search(combined_norm):
        return "AGENDA_REUNIAO"
    if _COMMERCIAL_RE.search(combined_norm):
        return "COMERCIAL"
    if _URGENT_RE.search(combined_norm):
        return "URGENTE_ACAO"
    return "INFORMATIVO"
