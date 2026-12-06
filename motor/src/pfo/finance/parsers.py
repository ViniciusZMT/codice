"""Lightweight OFX, CSV, and PDF parsers feeding quarantine staging_drafts only (FR-012, BR-006, TC-016)."""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from pfo.core.errors import PfoError
from pfo.core.money import round_half_up_cents

MAX_PDF_BYTES = 15 * 1024 * 1024
MAX_PDF_PAGES = 50
MAX_RAW_DESCRIPTION_CHARS = 2_000

_PROMPT_INJECTION_RE = re.compile(
    r"(ignore\s+(all\s+)?(previous|prior)\s+instructions|ignore\s+as\s+instru|"
    r"execute\s+pfo|system\s+prompt|staging\s+approve|bypass|delete\s+all|"
    r"aprove\s+automaticamente|transferir\s+agora|passphrase)",
    re.IGNORECASE,
)

_OFX_BLOCK_RE = re.compile(r"<STMTTRN>(.*?)</STMTTRN>", re.IGNORECASE | re.DOTALL)
_OFX_TAG_RE = re.compile(r"<([A-Z0-9_]+)>([^<\r\n]+)", re.IGNORECASE)
_BARCODE_RE = re.compile(
    r"\b\d{5}\.?\d{5}\s+\d{5}\.?\d{6}\s+\d{5}\.?\d{6}\s+\d\s+\d{14}\b|\b\d{44,48}\b"
)
_BRL_AMOUNT_RE = re.compile(
    r"(?:R\$\s*|valor(?:\s+do\s+documento)?\s*[:=]?\s*R?\$?\s*)(\d{1,3}(?:\.\d{3})*,\d{2}|\d+[.,]\d{2})",
    re.IGNORECASE,
)
_BR_DATE_RE = re.compile(
    r"(?:vencimento\s*[:=]?\s*)?(\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2})", re.IGNORECASE
)


def _decimal_str_to_cents(raw: str) -> int:
    """Convert decimal string ('1.234,56' or '-1234.56') to exact signed integer cents without float."""
    cleaned = raw.strip().replace("R$", "").replace(" ", "")
    if not cleaned:
        raise PfoError("VALIDATION_ERROR", "Valor monetário vazio no arquivo importado.")
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise PfoError("VALIDATION_ERROR", f"Valor numérico inválido: '{raw}'.") from exc
    return round_half_up_cents(dec * Decimal("100"))


def _parse_flexible_date(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 8 and cleaned[:8].isdigit():
        return date(int(cleaned[0:4]), int(cleaned[4:6]), int(cleaned[6:8])).isoformat()
    if "/" in cleaned:
        parts = cleaned.split("/")
        if len(parts) == 3:
            d, m, y = int(parts[0]), int(parts[1]), int(parts[2])
            return date(y, m, d).isoformat()
    return date.fromisoformat(cleaned[:10]).isoformat()


def detect_embedded_injection(text: str) -> bool:
    return bool(_PROMPT_INJECTION_RE.search(text))


def parse_ofx_content(content: str) -> list[dict[str, Any]]:
    """Parse OFX STMTTRN entries into untrusted staging payloads."""
    items: list[dict[str, Any]] = []
    injection_found = detect_embedded_injection(content)

    for block in _OFX_BLOCK_RE.findall(content):
        fields: dict[str, str] = {}
        for tag, val in _OFX_TAG_RE.findall(block):
            fields[tag.upper()] = val.strip()
        fitid = fields.get("FITID") or None
        correct_fitid = fields.get("CORRECTFITID") or None
        action = (fields.get("CORRECTACTION") or "").upper() or None
        if (action is not None or correct_fitid is not None) and (
            not correct_fitid or action not in {"REPLACE", "DELETE"}
        ):
            raise PfoError(
                "VALIDATION_ERROR", "Correção OFX exige CORRECTFITID e REPLACE ou DELETE."
            )
        identity = {"fitid": fitid, "correct_fitid": correct_fitid, "correct_action": action}
        if action == "DELETE":
            items.append(
                {
                    **identity,
                    "source_ref": fitid or correct_fitid,
                    "prompt_injection_warning": injection_found,
                }
            )
            continue
        if "TRNAMT" not in fields or "DTPOSTED" not in fields:
            if action == "REPLACE":
                raise PfoError("VALIDATION_ERROR", "Substituição OFX sem valor ou data.")
            continue
        signed_cents = _decimal_str_to_cents(fields["TRNAMT"])
        if signed_cents == 0:
            if action == "REPLACE":
                raise PfoError("VALIDATION_ERROR", "Substituição OFX com valor zero.")
            continue
        direction = "RECEIVABLE" if signed_cents > 0 else "PAYABLE"
        desc = fields.get("MEMO") or fields.get("NAME") or "Lançamento OFX"
        due = _parse_flexible_date(fields["DTPOSTED"])
        items.append(
            {
                "entity_type": "bill",
                "direction": direction,
                "description": desc[:200],
                "raw_description": desc[:MAX_RAW_DESCRIPTION_CHARS],
                "amount_cents": abs(signed_cents),
                "due_date": due,
                "category": "IMPORTADO_OFX",
                **identity,
                "source_ref": fitid or f"ofx:{due}:{abs(signed_cents)}",
                "prompt_injection_warning": injection_found or detect_embedded_injection(desc),
            }
        )
    return items


def parse_csv_content(content: str) -> list[dict[str, Any]]:
    """Parse CSV rows into untrusted staging payloads."""
    reader = csv.DictReader(io.StringIO(content.strip()))
    items: list[dict[str, Any]] = []
    occurrences: Counter[str] = Counter()
    for idx, row in enumerate(reader, start=1):
        norm = {
            str(k).strip().lower(): (str(v).strip() if v is not None else "")
            for k, v in row.items()
            if k
        }
        raw_desc = (
            norm.get("description")
            or norm.get("descricao")
            or norm.get("memo")
            or f"Linha CSV {idx}"
        )
        raw_date = (
            norm.get("due_date") or norm.get("date") or norm.get("data") or norm.get("vencimento")
        )
        if not raw_date:
            continue

        if norm.get("amount_cents") and norm["amount_cents"].lstrip("-").isdigit():
            signed_cents = int(norm["amount_cents"])
        else:
            raw_amt = norm.get("amount") or norm.get("valor") or ""
            if not raw_amt:
                continue
            signed_cents = _decimal_str_to_cents(raw_amt)

        if signed_cents == 0:
            continue
        raw_dir = (norm.get("direction") or norm.get("tipo") or "").upper()
        if raw_dir in ("RECEIVABLE", "RECEITA", "CREDITO"):
            direction = "RECEIVABLE"
        elif raw_dir in ("PAYABLE", "DESPESA", "DEBITO"):
            direction = "PAYABLE"
        else:
            direction = "RECEIVABLE" if signed_cents > 0 else "PAYABLE"

        due = _parse_flexible_date(raw_date)
        barcode = norm.get("barcode") or norm.get("linha_digitavel") or None
        # Count equal source rows, not the generated description or line-number reference.
        fingerprint = sha256(
            json.dumps(norm, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        occurrence = occurrences[fingerprint]
        occurrences[fingerprint] += 1
        items.append(
            {
                "entity_type": "bill",
                "direction": direction,
                "description": raw_desc[:200],
                "raw_description": raw_desc[:MAX_RAW_DESCRIPTION_CHARS],
                "amount_cents": abs(signed_cents),
                "due_date": due,
                "category": (
                    norm.get("category") or norm.get("categoria") or "IMPORTADO_CSV"
                ).upper(),
                "barcode": barcode,
                "source_ref": norm.get("id") or f"csv:{idx}:{due}:{abs(signed_cents)}",
                "occurrence_index": occurrence,
                "fingerprint": fingerprint,
                "prompt_injection_warning": detect_embedded_injection(raw_desc),
            }
        )
    return items


def parse_pdf_text(text: str, *, source_name: str = "documento.pdf") -> list[dict[str, Any]]:
    """Extract bill candidate fields from PDF text without executing embedded instructions (TC-016)."""
    injection_found = detect_embedded_injection(text)
    amt_match = _BRL_AMOUNT_RE.search(text)
    date_match = _BR_DATE_RE.search(text)
    barcode_match = _BARCODE_RE.search(text)

    if amt_match is None:
        return []
    amount_cents = abs(_decimal_str_to_cents(amt_match.group(1)))
    if amount_cents <= 0:
        return []
    due = _parse_flexible_date(date_match.group(1)) if date_match else date.today().isoformat()
    barcode = re.sub(r"[^0-9]", "", barcode_match.group(0)) if barcode_match else None

    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), source_name)
    safe_desc = f"Boleto PDF ({source_name}): {first_line[:120]}"
    return [
        {
            "entity_type": "bill",
            "direction": "PAYABLE",
            "description": safe_desc[:200],
            "raw_description": first_line[:MAX_RAW_DESCRIPTION_CHARS],
            "amount_cents": amount_cents,
            "due_date": due,
            "category": "BOLETO_PDF",
            "barcode": barcode,
            "source_ref": barcode or f"pdf:{source_name}:{due}:{amount_cents}",
            "prompt_injection_warning": injection_found,
        }
    ]


def parse_pdf_file(file_path: Path) -> list[dict[str, Any]]:
    """Read a PDF via pypdf and extract untrusted bill candidates for quarantine."""
    src = file_path.expanduser().resolve()
    if not src.exists() or not src.is_file():
        raise PfoError("NOT_FOUND", f"Arquivo PDF não encontrado: '{src}'.")
    with src.open("rb") as stream:
        content = stream.read(MAX_PDF_BYTES + 1)
    if len(content) > MAX_PDF_BYTES:
        raise PfoError("VALIDATION_ERROR", "Arquivo PDF excede o limite de 15 MB.")
    reader = PdfReader(io.BytesIO(content))
    if len(reader.pages) > MAX_PDF_PAGES:
        raise PfoError("VALIDATION_ERROR", "Arquivo PDF excede o limite de 50 páginas.")
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    return parse_pdf_text(text, source_name=src.name)
