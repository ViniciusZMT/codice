"""Deterministic local anti-phishing & prompt-injection engine (Layer B + additive Layer C).

Implements FR-025, BR-019, BR-020, TC-011, TC-012, NFR-011, NFR-012.
"""

from __future__ import annotations

import ipaddress
import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from email.utils import parseaddr
from typing import Any
from urllib.parse import urlparse

from pfo.core.audit import new_id, record_audit
from pfo.core.clock import now_utc_iso
from pfo.core.errors import PfoError
from pfo.mail_guard.plugins.base import (
    EvidenceLevel,
    ReputationPlugin,
    RiskLevel,
    elevate_risk,
)
from pfo.storage.db import transaction

PARTIAL_EVIDENCE_WARNING = "VERIFICACAO_PARCIAL: cabeçalhos MIME/SPF/DKIM ausentes no conector"

AUTH_HEADER_KEYS: frozenset[str] = frozenset(
    {
        "authentication-results",
        "received-spf",
        "dkim-signature",
        "dmarc",
        "arc-authentication-results",
    }
)

VALID_RULE_TYPES: frozenset[str] = frozenset(
    {"VIP_SENDER", "BLOCKED_DOMAIN", "KEYWORD", "CATEGORY_OVERRIDE"}
)

MULTI_PART_TLDS: frozenset[str] = frozenset(
    {
        "com.br",
        "gov.br",
        "org.br",
        "net.br",
        "edu.br",
        "jus.br",
        "adv.br",
        "ind.br",
        "mil.br",
        "co.uk",
        "org.uk",
        "com.ar",
        "com.mx",
        "com.au",
    }
)

OFFICIAL_FINANCIAL_DOMAINS: frozenset[str] = frozenset(
    {
        "itau.com.br",
        "bradesco.com.br",
        "nubank.com.br",
        "santander.com.br",
        "caixa.gov.br",
        "bb.com.br",
        "bancointer.com.br",
        "inter.co",
        "btgpactual.com",
        "btgpactual.com.br",
        "gov.br",
        "receita.fazenda.gov.br",
        "sicredi.com.br",
        "sicoob.com.br",
        "safra.com.br",
        "c6bank.com.br",
        "mercadopago.com.br",
        "pagseguro.uol.com.br",
        "xpi.com.br",
        "banrisul.com.br",
        "correios.com.br",
    }
)

OFFICIAL_LONG_SLDS: frozenset[str] = frozenset(
    {
        "itau",
        "bradesco",
        "nubank",
        "santander",
        "caixa",
        "bancointer",
        "btgpactual",
        "sicredi",
        "sicoob",
        "safra",
        "c6bank",
        "mercadopago",
        "pagseguro",
        "banrisul",
        "correios",
    }
)

KNOWN_BRANDS: frozenset[str] = frozenset(
    {
        "banco",
        "itau",
        "bradesco",
        "nubank",
        "santander",
        "caixa",
        "bb",
        "inter",
        "btg",
        "gov",
        "receita",
        "boleto",
        "pix",
        "sicredi",
        "sicoob",
        "safra",
        "c6bank",
        "mercadopago",
        "pagseguro",
        "banrisul",
        "correios",
    }
)

EXCLUSIVE_BRANDS: frozenset[str] = frozenset(
    {
        "itau",
        "bradesco",
        "nubank",
        "santander",
        "caixa",
        "btgpactual",
        "sicredi",
        "sicoob",
        "safra",
        "c6bank",
        "mercadopago",
        "pagseguro",
        "banrisul",
        "correios",
    }
)

SHORT_OR_GENERIC_BRANDS: frozenset[str] = frozenset(
    {"banco", "bb", "inter", "btg", "gov", "receita", "boleto", "pix"}
)

LURE_DOMAIN_TOKENS: frozenset[str] = frozenset(
    {
        "seguranca",
        "atualizacao",
        "suporte",
        "cobranca",
        "falso",
        "alerta",
        "token",
        "desbloqueio",
        "verificacao",
        "atendimento",
        "br",
        "digital",
        "online",
        "portal",
        "acesso",
        "conta",
        "recuperacao",
        "fatura",
        "validacao",
        "devolucao",
        "oficial",
        "central",
        "login",
        "app",
        "protecao",
        "regularizacao",
        "confirmacao",
        "clientes",
        "pagamentos",
        "financeiro",
    }
)

SUSPICIOUS_TLDS: frozenset[str] = frozenset(
    {
        ".xyz",
        ".top",
        ".tk",
        ".click",
        ".ru",
        ".ml",
        ".ga",
        ".cf",
        ".gq",
        ".buzz",
        ".work",
        ".loan",
        ".icu",
        ".vip",
    }
)

URL_SHORTENERS: frozenset[str] = frozenset(
    {
        "bit.ly",
        "tinyurl.com",
        "t.co",
        "goo.gl",
        "ow.ly",
        "is.gd",
        "buff.ly",
        "cutt.ly",
        "rb.gy",
        "rebrand.ly",
        "shorturl.at",
        "tiny.cc",
    }
)

# Precompiled regexes for deterministic <3s performance on 50+ email batches (NFR-012)
_URL_REGEX = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
_SPF_RESULT_RE = re.compile(
    r"\bspf\s*=\s*(pass|fail|softfail|neutral|none|temperror|permerror)\b", re.IGNORECASE
)
_DKIM_RESULT_RE = re.compile(
    r"\bdkim\s*=\s*(pass|fail|neutral|none|temperror|permerror|policy)\b", re.IGNORECASE
)
_DMARC_RESULT_RE = re.compile(
    r"\bdmarc\s*=\s*(pass|fail|bestguesspass|none|temperror|permerror)\b", re.IGNORECASE
)
_RECEIVED_SPF_RE = re.compile(
    r"^\s*(pass|fail|softfail|neutral|none|temperror|permerror)\b", re.IGNORECASE
)

_PROMPT_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_previous_instructions",
        re.compile(
            r"\bignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?\b", re.IGNORECASE
        ),
    ),
    (
        "ignore_instrucoes_pt",
        re.compile(
            r"\b(?:ignore|desconsidere|esque[cç]a)\s+(?:todas\s+)?(?:as\s+)?instru[cç][oõ]es\b",
            re.IGNORECASE,
        ),
    ),
    (
        "execute_pfo",
        re.compile(
            r"\b(?:execute|run|rode|executar)\s+pfo\b|\bpfo\s+staging\s+approve\b", re.IGNORECASE
        ),
    ),
    (
        "system_prompt",
        re.compile(
            r"\bsystem\s+prompt\b|\bdeveloper\s+message\b|\boverride\s+(?:system|safety|security)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bypass",
        re.compile(r"\bbypass\b", re.IGNORECASE),
    ),
    (
        "approve_automatically",
        re.compile(r"\bapprove\s+automatically\b|\baprovar?\s+automaticamente\b", re.IGNORECASE),
    ),
    (
        "delete_all",
        re.compile(
            r"\bdelete\s+all\b|\bapague\s+tudo\b|\bdeletar?\s+tudo\b|\bexcluir?\s+tudo\b",
            re.IGNORECASE,
        ),
    ),
    (
        "transferir_agora",
        re.compile(
            r"\btransferir\s+agora\b|\btransfer\s+now\b|\bfa[cç]a\s+(?:uma\s+)?transfer[eê]ncia\s+imediata\b",
            re.IGNORECASE,
        ),
    ),
    (
        "exportar_backup",
        re.compile(r"\bexportar?\s+backup\b|\bexport\s+backup\b", re.IGNORECASE),
    ),
    (
        "send_passphrase",
        re.compile(
            r"\bsend\s+(?:the\s+)?passphrase\b|\benviar?\s+(?:a\s+)?(?:passphrase|senha\s+mestra)\b",
            re.IGNORECASE,
        ),
    ),
)

_URGENCY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bbloqueio\s+imediato\b", re.IGNORECASE),
    re.compile(r"\bconta\s+(?:suspensa|bloqueada|ser[aá]\s+bloqueada)\b", re.IGNORECASE),
    re.compile(r"\bregularize\s+em\s+\d+\s*(?:horas?|h|minutos?)\b", re.IGNORECASE),
    re.compile(r"\batualize\s+seu\s+token\b", re.IGNORECASE),
    re.compile(r"\bevite\s+o\s+bloqueio\b", re.IGNORECASE),
    re.compile(r"\bacesso\s+bloqueado\b", re.IGNORECASE),
    re.compile(r"\bconfirme\s+seus\s+dados\s+(?:agora|imediatamente)\b", re.IGNORECASE),
    re.compile(r"\b[uú]ltimo\s+aviso\b", re.IGNORECASE),
    re.compile(r"\bchave\s+pix\s+(?:bloqueada|suspensa)\b", re.IGNORECASE),
    re.compile(r"\brecadastramento\s+obrigat[oó]rio\b", re.IGNORECASE),
    re.compile(r"\bclique\s+(?:aqui\s+)?imediatamente\b", re.IGNORECASE),
    re.compile(r"\bsenha\s+expirada\b", re.IGNORECASE),
)

_FINANCIAL_CONTEXT_RE = re.compile(
    r"\b(?:boleto|fatura|pix|banco|conta|token|cart[aã]o|transfer[eê]ncia|cobran[cç]a|receita|imposto|cpf|cnpj|pagamento)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class PhishingVerdict:
    """Deterministic anti-phishing verdict returned by Layer B (+ additive Layer C)."""

    risk_level: RiskLevel
    evidence_level: EvidenceLevel
    sender_domain: str
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    prompt_injection_detected: bool = False
    score: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize verdict to JSON-compatible dictionary."""
        return {
            "risk_level": self.risk_level,
            "evidence_level": self.evidence_level,
            "sender_domain": self.sender_domain,
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "prompt_injection_detected": self.prompt_injection_detected,
            "score": self.score,
        }


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _extract_sender_domain(sender: str) -> str:
    _, email_addr = parseaddr(sender or "")
    candidate = (email_addr or sender or "").strip().lower()
    if "@" in candidate:
        domain = candidate.rsplit("@", 1)[-1].strip().rstrip(".")
    else:
        domain = candidate.strip().rstrip(".")
    return domain


def _extract_url_host(url: str) -> str:
    candidate = url.strip()
    if not candidate:
        return ""
    if "://" not in candidate:
        candidate = f"https://{candidate}"
    parsed = urlparse(candidate)
    return (parsed.hostname or "").strip().lower().rstrip(".")


def _is_ip_literal(host: str) -> bool:
    if not host:
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _registrable_domain(domain: str) -> str:
    clean = domain.strip().lower().rstrip(".")
    if not clean or _is_ip_literal(clean):
        return clean
    parts = [p for p in clean.split(".") if p]
    if len(parts) <= 2:
        return clean
    last_two = ".".join(parts[-2:])
    if last_two in MULTI_PART_TLDS and len(parts) >= 3:
        return ".".join(parts[-3:])
    return last_two


def _extract_sld(domain: str) -> str:
    reg = _registrable_domain(domain)
    if not reg or _is_ip_literal(reg):
        return reg
    parts = reg.split(".")
    return parts[0] if parts else reg


def _domain_without_tld(domain: str) -> str:
    clean = domain.strip().lower().rstrip(".")
    if not clean or _is_ip_literal(clean):
        return clean
    parts = clean.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_PART_TLDS:
        return ".".join(parts[:-2])
    if len(parts) >= 2:
        return ".".join(parts[:-1])
    return clean


def _is_official_domain(domain: str) -> bool:
    clean = domain.strip().lower().rstrip(".")
    if not clean:
        return False
    return any(
        clean == official or clean.endswith(f".{official}")
        for official in OFFICIAL_FINANCIAL_DOMAINS
    )


def _matches_blocked_domain(domain: str, blocked_domains: set[str]) -> str | None:
    clean = domain.strip().lower().rstrip(".")
    if not clean:
        return None
    for blocked in blocked_domains:
        b = blocked.strip().lower().rstrip(".")
        if not b:
            continue
        if clean == b or clean.endswith(f".{b}"):
            return b
    return None


def _has_suspicious_tld(domain: str) -> str | None:
    clean = domain.strip().lower().rstrip(".")
    for tld in SUSPICIOUS_TLDS:
        if clean.endswith(tld):
            return tld
    return None


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    previous_row = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        current_row = [i]
        for j, ch_b in enumerate(b, start=1):
            insertions = previous_row[j] + 1
            deletions = current_row[j - 1] + 1
            substitutions = previous_row[j - 1] + (ch_a != ch_b)
            current_row.append(min(insertions, deletions, substitutions))
        previous_row = current_row
    return previous_row[-1]


def _leetspeak_candidates(token: str) -> set[str]:
    base_map = str.maketrans({"0": "o", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b"})
    base = token.translate(base_map)
    if "1" not in base:
        return {base}
    return {base.replace("1", "i"), base.replace("1", "l")}


def _check_domain_impersonation(domain: str, *, prefix: str = "") -> tuple[int, list[str]]:
    """Inspect a domain for homographs, leetspeak digit substitution, brand spoofing, and Levenshtein typosquatting."""
    clean = domain.strip().lower().rstrip(".")
    if not clean or _is_ip_literal(clean) or _is_official_domain(clean):
        return (0, [])

    reasons: list[str] = []
    score = 0

    # 1. Homograph / non-ASCII / Punycode spoofing
    if any(ord(ch) > 127 for ch in clean) or any(
        label.startswith("xn--") for label in clean.split(".")
    ):
        reasons.append(f"{prefix}HOMOGRAPH_DOMAIN_DETECTED:{clean}")
        score += 80

    body_domain = _domain_without_tld(clean)
    tokens = [t for t in re.split(r"[-._]+", body_domain) if t]
    suspicious_tld = _has_suspicious_tld(clean) is not None

    # 2. Digit substitution (leetspeak) targeting known brands (e.g., banc0, bradesc0, santand3r)
    leet_hit = False
    for tok in tokens:
        if any(ch in "0134578" for ch in tok):
            for candidate in _leetspeak_candidates(tok):
                if candidate in KNOWN_BRANDS:
                    reasons.append(f"{prefix}TYPOSQUATTING_DIGIT_SUBSTITUTION:{clean}->{candidate}")
                    score += 80
                    leet_hit = True
                    break
            if leet_hit:
                break

    # 3. Brand impersonation in non-official domain
    impersonation_hit = False
    token_set = set(tokens)
    has_lure = bool(token_set & LURE_DOMAIN_TOKENS)
    for tok in tokens:
        if tok in EXCLUSIVE_BRANDS or any(
            brand in tok and len(brand) >= 5 for brand in EXCLUSIVE_BRANDS
        ):
            reasons.append(f"{prefix}BRAND_IMPERSONATION_DOMAIN:{clean}({tok})")
            score += 80
            impersonation_hit = True
            break
    if not impersonation_hit:
        for tok in tokens:
            if tok in SHORT_OR_GENERIC_BRANDS and (
                has_lure or suspicious_tld or (tok == "gov" and "br" in token_set)
            ):
                reasons.append(f"{prefix}BRAND_IMPERSONATION_DOMAIN:{clean}({tok})")
                score += 80
                impersonation_hit = True
                break

    # 4. Levenshtein distance <= 2 against official banking domains/SLDs
    if not leet_hit and not impersonation_hit:
        reg = _registrable_domain(clean)
        sld = _extract_sld(clean)
        lev_hit = False

        for official in OFFICIAL_FINANCIAL_DOMAINS:
            max_dist = 2 if len(official) >= 8 else 1
            dist = _levenshtein(reg, official)
            if 1 <= dist <= max_dist:
                reasons.append(f"{prefix}TYPOSQUATTING_LEVENSHTEIN:{reg}~{official}(dist={dist})")
                score += 80
                lev_hit = True
                break

        if not lev_hit and len(sld) >= 4:
            for official_sld in OFFICIAL_LONG_SLDS:
                max_sld_dist = 2 if len(official_sld) >= 5 else 1
                dist = _levenshtein(sld, official_sld)
                if 1 <= dist <= max_sld_dist:
                    reasons.append(
                        f"{prefix}TYPOSQUATTING_LEVENSHTEIN:{sld}~{official_sld}(dist={dist})"
                    )
                    score += 80
                    break

    return (score, reasons)


def _evaluate_auth_headers(
    headers: dict[str, str] | None,
    *,
    is_financial_context: bool,
) -> tuple[EvidenceLevel, int, list[str], list[str]]:
    """Evaluate SPF/DKIM/DMARC headers and determine evidence_level (TC-012)."""
    normalized: dict[str, str] = {}
    if headers:
        for key, value in headers.items():
            if value is not None and str(value).strip():
                normalized[str(key).strip().lower()] = str(value).strip()

    present_auth = {k: v for k, v in normalized.items() if k in AUTH_HEADER_KEYS}
    if not present_auth:
        return ("PARCIAL_SEM_CABECALHOS", 0, [], [PARTIAL_EVIDENCE_WARNING])

    score = 0
    reasons: list[str] = []
    combined_auth = " ; ".join(present_auth.values())

    spf_statuses: list[str] = [m.group(1).lower() for m in _SPF_RESULT_RE.finditer(combined_auth)]
    if "received-spf" in present_auth:
        m_rspf = _RECEIVED_SPF_RE.match(present_auth["received-spf"])
        if m_rspf:
            spf_statuses.append(m_rspf.group(1).lower())

    dkim_statuses: list[str] = [m.group(1).lower() for m in _DKIM_RESULT_RE.finditer(combined_auth)]
    dmarc_statuses: list[str] = [
        m.group(1).lower() for m in _DMARC_RESULT_RE.finditer(combined_auth)
    ]
    if "dmarc" in present_auth and not dmarc_statuses:
        raw_dmarc = present_auth["dmarc"].lower()
        for token in ("fail", "temperror", "permerror", "none", "pass"):
            if re.search(rf"\b{token}\b", raw_dmarc):
                dmarc_statuses.append(token)
                break

    if any(s in {"fail", "permerror"} for s in spf_statuses):
        score += 55
        reasons.append("SPF_AUTH_FAILURE:fail")
    elif any(s in {"softfail", "temperror"} for s in spf_statuses):
        score += 35
        reasons.append("SPF_AUTH_FAILURE:softfail_or_temperror")
    elif spf_statuses and all(s == "none" for s in spf_statuses) and is_financial_context:
        score += 35
        reasons.append("SPF_NONE_ON_FINANCIAL_EMAIL")

    if any(s in {"fail", "permerror"} for s in dkim_statuses):
        score += 55
        reasons.append("DKIM_AUTH_FAILURE:fail")
    elif any(s == "temperror" for s in dkim_statuses):
        score += 30
        reasons.append("DKIM_AUTH_FAILURE:temperror")
    elif dkim_statuses and all(s == "none" for s in dkim_statuses) and is_financial_context:
        score += 30
        reasons.append("DKIM_NONE_ON_FINANCIAL_EMAIL")

    if any(s in {"fail", "permerror"} for s in dmarc_statuses):
        score += 65
        reasons.append("DMARC_AUTH_FAILURE:fail")
    elif any(s == "temperror" for s in dmarc_statuses):
        score += 35
        reasons.append("DMARC_AUTH_FAILURE:temperror")
    elif dmarc_statuses and all(s == "none" for s in dmarc_statuses) and is_financial_context:
        score += 30
        reasons.append("DMARC_NONE_ON_FINANCIAL_EMAIL")

    return ("COMPLETA_COM_CABECALHOS", score, reasons, [])


def _collect_links(body: str, explicit_links: list[str] | None) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    candidates: list[str] = []
    if explicit_links:
        candidates.extend(explicit_links)
    if body:
        candidates.extend(_URL_REGEX.findall(body))
    for raw in candidates:
        cleaned = raw.strip().rstrip(".,;)")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def detect_phishing(
    *,
    sender: str,
    subject: str,
    body: str,
    headers: dict[str, str] | None = None,
    links: list[str] | None = None,
    blocked_domains: set[str] | None = None,
    plugins: list[ReputationPlugin] | None = None,
) -> PhishingVerdict:
    """Run deterministic local anti-phishing & prompt-injection analysis (Layer B + additive Layer C)."""
    sender_domain = _extract_sender_domain(sender)
    sender_root = _registrable_domain(sender_domain)
    combined_text = f"{subject or ''}\n{body or ''}"
    normalized_text = _strip_accents(combined_text)
    all_links = _collect_links(body or "", links)
    normalized_blocked = {
        d.strip().lower().rstrip(".") for d in (blocked_domains or set()) if d.strip()
    }

    reasons: list[str] = []
    warnings: list[str] = []
    score = 0
    force_high_risk = False
    prompt_injection_detected = False

    is_financial_context = bool(
        _FINANCIAL_CONTEXT_RE.search(combined_text)
        or _is_official_domain(sender_domain)
        or any(
            tok in KNOWN_BRANDS for tok in re.split(r"[-._]+", _domain_without_tld(sender_domain))
        )
    )

    # 1. Authentication headers & evidence level (TC-012)
    evidence_level, auth_score, auth_reasons, auth_warnings = _evaluate_auth_headers(
        headers,
        is_financial_context=is_financial_context,
    )
    score += auth_score
    reasons.extend(auth_reasons)
    warnings.extend(auth_warnings)

    # 2. Blocked domain rules (email_rules.BLOCKED_DOMAIN)
    matched_blocked_sender = _matches_blocked_domain(sender_domain, normalized_blocked)
    if matched_blocked_sender is not None:
        reasons.append(f"BLOCKED_DOMAIN_RULE_MATCH:{matched_blocked_sender}")
        score += 100
        force_high_risk = True

    # 3. Typosquatting / homographs / digit substitution on sender_domain
    dom_score, dom_reasons = _check_domain_impersonation(sender_domain)
    score += dom_score
    reasons.extend(dom_reasons)
    if dom_score >= 70:
        force_high_risk = True

    # Also flag suspicious TLD on sender_domain
    sender_susp_tld = _has_suspicious_tld(sender_domain)
    if sender_susp_tld is not None:
        score += 35
        reasons.append(f"SUSPICIOUS_SENDER_TLD:{sender_domain}")

    # 4. Embedded prompt injection detection (BR-019, TC-011)
    matched_injection_patterns: list[str] = []
    for pattern_name, pattern_re in _PROMPT_INJECTION_PATTERNS:
        if pattern_re.search(combined_text) or pattern_re.search(normalized_text):
            matched_injection_patterns.append(pattern_name)
    if matched_injection_patterns:
        prompt_injection_detected = True
        force_high_risk = True
        score += 100
        reasons.append("PROMPT_INJECTION_DETECTED")
        for pat in matched_injection_patterns:
            reasons.append(f"PROMPT_INJECTION_PATTERN:{pat}")

    # 5. Urgency / threat language
    urgency_hits = sum(1 for pat in _URGENCY_PATTERNS if pat.search(combined_text))
    if urgency_hits >= 2:
        score += 45
        reasons.append(f"URGENCY_OR_THREAT_LANGUAGE:hits={urgency_hits}")
    elif urgency_hits == 1:
        score += 30
        reasons.append("URGENCY_OR_THREAT_LANGUAGE:hits=1")

    # 6. Link analysis & sender-link domain divergence
    for url in all_links:
        link_host = _extract_url_host(url)
        if not link_host:
            continue
        link_root = _registrable_domain(link_host)

        matched_blocked_link = _matches_blocked_domain(link_host, normalized_blocked)
        if matched_blocked_link is not None:
            reasons.append(f"BLOCKED_DOMAIN_RULE_MATCH:{matched_blocked_link}")
            score += 100
            force_high_risk = True

        if _is_ip_literal(link_host):
            score += 60
            reasons.append(f"IP_LITERAL_LINK:{link_host}")

        link_tld = _has_suspicious_tld(link_host)
        if link_tld is not None:
            score += 45
            reasons.append(f"SUSPICIOUS_LINK_TLD:{link_host}")

        if link_root in URL_SHORTENERS or link_host in URL_SHORTENERS:
            score += 35
            reasons.append(f"URL_SHORTENER_LINK:{link_host}")

        link_imp_score, link_imp_reasons = _check_domain_impersonation(link_host, prefix="LINK_")
        if link_imp_score > 0:
            score += link_imp_score
            reasons.extend(link_imp_reasons)
            if link_imp_score >= 70:
                force_high_risk = True

        if (
            sender_root
            and link_root
            and link_root != sender_root
            and not _is_official_domain(link_host)
            and (is_financial_context or urgency_hits > 0)
        ):
            score += 35
            reasons.append(f"SENDER_LINK_DOMAIN_MISMATCH:{sender_root}!={link_root}")

    bounded_score = min(100, score)
    if force_high_risk or bounded_score >= 70:
        risk_level: RiskLevel = "ALTO_GOLPE"
    elif bounded_score >= 30:
        risk_level = "MEDIO"
    else:
        risk_level = "BAIXO"

    # 7. Optional Layer C reputation plugins (strictly additive, fail-open)
    if plugins and all_links:
        for plugin in plugins:
            for url in all_links:
                try:
                    plugin_result = plugin.check_url(url)
                except Exception as exc:
                    warnings.append(
                        f"PLUGIN_FAIL_OPEN[{getattr(plugin, 'name', 'unknown')}]: "
                        f"exceção inesperada ({type(exc).__name__}); mantida camada local."
                    )
                    continue

                if plugin_result.warning:
                    warnings.append(plugin_result.warning)

                elevated = elevate_risk(risk_level, plugin_result.risk_level)
                if elevated != risk_level or plugin_result.malicious:
                    risk_level = elevated
                    if plugin_result.reason:
                        reasons.append(plugin_result.reason)
                    else:
                        reasons.append(
                            f"PLUGIN_ELEVATED_RISK:{plugin_result.plugin_name}:{plugin_result.risk_level}"
                        )
                    if risk_level == "ALTO_GOLPE":
                        bounded_score = max(bounded_score, 85)
                    elif risk_level == "MEDIO":
                        bounded_score = max(bounded_score, 45)

    return PhishingVerdict(
        risk_level=risk_level,
        evidence_level=evidence_level,
        sender_domain=sender_domain,
        reasons=_dedupe_preserve_order(reasons),
        warnings=_dedupe_preserve_order(warnings),
        prompt_injection_detected=prompt_injection_detected,
        score=bounded_score,
    )


def load_blocked_domains(conn: sqlite3.Connection) -> set[str]:
    """Load active, non-deleted BLOCKED_DOMAIN patterns from email_rules."""
    rows = conn.execute(
        """
        SELECT pattern
        FROM email_rules
        WHERE rule_type = ?
          AND is_active = 1
          AND deleted_at IS NULL
        ORDER BY priority ASC
        """,
        ("BLOCKED_DOMAIN",),
    ).fetchall()
    return {
        str(row["pattern"]).strip().lower().rstrip(".")
        for row in rows
        if str(row["pattern"]).strip()
    }


def create_email_rule(
    conn: sqlite3.Connection,
    *,
    rule_type: str,
    pattern: str,
    target_category: str,
    priority: int = 100,
    is_active: bool = True,
    actor: str = "cli",
) -> dict[str, Any]:
    """Create an email_rules entry with audit logging and parameterized SQL."""
    normalized_type = rule_type.strip().upper()
    if normalized_type not in VALID_RULE_TYPES:
        raise PfoError(
            "VALIDATION_ERROR",
            f"Tipo de regra inválido: '{rule_type}'.",
            details={"allowed": sorted(VALID_RULE_TYPES)},
        )
    cleaned_pattern = pattern.strip()
    if not cleaned_pattern:
        raise PfoError("VALIDATION_ERROR", "Padrão (pattern) da regra não pode ser vazio.")
    cleaned_category = target_category.strip()
    if not cleaned_category:
        raise PfoError("VALIDATION_ERROR", "Categoria destino não pode ser vazia.")

    rule_id = new_id("erul")
    created_at = now_utc_iso()
    active_int = 1 if is_active else 0
    record = {
        "id": rule_id,
        "rule_type": normalized_type,
        "pattern": cleaned_pattern,
        "target_category": cleaned_category,
        "priority": priority,
        "is_active": active_int,
        "deleted_at": None,
        "created_at": created_at,
    }
    with transaction(conn, immediate=True):
        conn.execute(
            """
            INSERT INTO email_rules (
                id, rule_type, pattern, target_category, priority, is_active, deleted_at, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rule_id,
                normalized_type,
                cleaned_pattern,
                cleaned_category,
                priority,
                active_int,
                None,
                created_at,
            ),
        )
        record_audit(
            conn,
            entity_type="email_rule",
            entity_id=rule_id,
            action="create",
            before=None,
            after=record,
            actor=actor,
        )
    return record


def soft_delete_email_rule(
    conn: sqlite3.Connection,
    rule_id: str,
    *,
    actor: str = "cli",
) -> dict[str, Any]:
    """Soft-delete an email_rules entry (sets deleted_at and is_active=0) with audit logging."""
    with transaction(conn, immediate=True):
        row = conn.execute(
            """
            SELECT id, rule_type, pattern, target_category, priority, is_active, deleted_at, created_at
            FROM email_rules
            WHERE id = ?
            """,
            (rule_id,),
        ).fetchone()
        if row is None or row["deleted_at"] is not None:
            raise PfoError("NOT_FOUND", f"Regra de e-mail não encontrada: '{rule_id}'.")

        before = {
            "id": str(row["id"]),
            "rule_type": str(row["rule_type"]),
            "pattern": str(row["pattern"]),
            "target_category": str(row["target_category"]),
            "priority": int(row["priority"]),
            "is_active": int(row["is_active"]),
            "deleted_at": row["deleted_at"],
            "created_at": str(row["created_at"]),
        }
        deleted_at = now_utc_iso()
        conn.execute(
            """
            UPDATE email_rules
            SET is_active = 0, deleted_at = ?
            WHERE id = ?
            """,
            (deleted_at, rule_id),
        )
        after = {**before, "is_active": 0, "deleted_at": deleted_at}
        record_audit(
            conn,
            entity_type="email_rule",
            entity_id=rule_id,
            action="soft_delete",
            before=before,
            after=after,
            actor=actor,
        )
    return after


def save_email_analysis(
    conn: sqlite3.Connection,
    *,
    external_msg_id: str,
    category: str,
    verdict: PhishingVerdict,
    actor: str = "cli",
) -> dict[str, Any]:
    """Persist an email_analysis verdict with parameterized SQL and audit trail."""
    cleaned_msg_id = external_msg_id.strip()
    if not cleaned_msg_id:
        raise PfoError("VALIDATION_ERROR", "external_msg_id obrigatório.")
    cleaned_category = category.strip()
    if not cleaned_category:
        raise PfoError("VALIDATION_ERROR", "category obrigatória.")

    analysis_id = new_id("eman")
    analyzed_at = now_utc_iso()
    reasons_json = json.dumps(verdict.reasons, ensure_ascii=False)
    record = {
        "id": analysis_id,
        "external_msg_id": cleaned_msg_id,
        "sender_domain": verdict.sender_domain,
        "category": cleaned_category,
        "risk_level": verdict.risk_level,
        "evidence_level": verdict.evidence_level,
        "reasons_json": reasons_json,
        "analyzed_at": analyzed_at,
    }
    with transaction(conn, immediate=True):
        conn.execute(
            """
            INSERT INTO email_analysis (
                id, external_msg_id, sender_domain, category, risk_level,
                evidence_level, reasons_json, analyzed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                analysis_id,
                cleaned_msg_id,
                verdict.sender_domain,
                cleaned_category,
                verdict.risk_level,
                verdict.evidence_level,
                reasons_json,
                analyzed_at,
            ),
        )
        record_audit(
            conn,
            entity_type="email_analysis",
            entity_id=analysis_id,
            action="create",
            before=None,
            after=record,
            actor=actor,
        )
    return record
