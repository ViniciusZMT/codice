"""Strict allowlist sanitizer for contextual web research on portfolio assets (FR-021, BR-017, TC-009, NFR-010)."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Any

from pfo.core.contexts import require_active_context
from pfo.wealth.investments import VALID_ASSET_CLASSES

# Strict allowlist keys: NEVER expose amounts, quantities, balances, holder names, or CPF/CNPJ
ALLOWED_RESEARCH_KEYS: frozenset[str] = frozenset(
    {"ticker_or_name", "issuer", "asset_class", "indexer"}
)
ALLOWED_INDEXERS = frozenset(
    {
        "CDI",
        "SELIC",
        "IPCA",
        "PREFIXADO",
        "IGPM",
        "IBOV",
        "IFIX",
        "BTC",
        "ETH",
        "USD",
        "TR",
        "INPC",
        "OUTRO",
    }
)

_EMAIL_RE = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)*")
_CPF_RE = re.compile(r"(?<!\d)\d{3}\.?\d{3}\.?\d{3}-?\d{2}(?!\d)")
_CNPJ_RE = re.compile(r"(?<!\d)\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}(?!\d)")
_MONEY_RE = re.compile(
    r"(?:(?:US|R)?\$|\b(?:BRL|USD)\b)\s*[+-]?\s*\d+(?:[.,]\d+)*"
    r"|\b\d+(?:[.,]\d+)*\s*(?:BRL|USD)\b"
    r"|\b\d{1,3}(?:\.\d{3})+,\d{2}\b",
    re.IGNORECASE,
)
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+\d{1,3}[ .-]?)?(?:\(\d{2,3}\)[ .-]?|\d{2,3}[ .-])?"
    r"\d{3,5}[ .-]\d{4}(?!\d)"
)
_LONG_NUMBER_RE = re.compile(r"\d{5,}")
_TOKEN_SPLIT_RE = re.compile(r"[^A-Z0-9]+")
PUBLIC_B3_TICKERS: frozenset[str] = frozenset(
    {
        # Ações e Units B3 (IBOV / IBrX)
        "ABEV3",
        "ALOS3",
        "ASAI3",
        "AZZA3",
        "B3SA3",
        "BBAS3",
        "BBDC3",
        "BBDC4",
        "BBSE3",
        "BEEF3",
        "BPAC11",
        "BRAP4",
        "BRAV3",
        "BRFS3",
        "BRKM5",
        "CCRO3",
        "CMIG4",
        "CMIN3",
        "COGN3",
        "CPFE3",
        "CPLE6",
        "CRFB3",
        "CSAN3",
        "CSNA3",
        "CVCB3",
        "CXSE3",
        "CYRE3",
        "DIRR3",
        "EGIE3",
        "ELET3",
        "ELET6",
        "EMBR3",
        "ENEV3",
        "ENGI11",
        "EQTL3",
        "FLRY3",
        "GGBR4",
        "GOAU4",
        "HAPV3",
        "HYPE3",
        "IGTI11",
        "IRBR3",
        "ISAE4",
        "ITSA4",
        "ITUB3",
        "ITUB4",
        "JBSS3",
        "KLBN11",
        "LREN3",
        "LWSA3",
        "MGLU3",
        "MRFG3",
        "MRVE3",
        "MULT3",
        "NTCO3",
        "PCAR3",
        "PETR3",
        "PETR4",
        "PETZ3",
        "POMO4",
        "PRIO3",
        "PSSA3",
        "RADL3",
        "RAIL3",
        "RAIZ4",
        "RDOR3",
        "RECV3",
        "RENT3",
        "SANB11",
        "SBSP3",
        "SLCE3",
        "SMTO3",
        "SUZB3",
        "TAEE11",
        "TIMS3",
        "TOTS3",
        "UGPA3",
        "USIM5",
        "VALE3",
        "VAMO3",
        "VBBR3",
        "VIVA3",
        "VIVT3",
        "WEGE3",
        "YDUQ3",
        # ETFs B3
        "BOVA11",
        "BOVV11",
        "DIVO11",
        "FIND11",
        "HASH11",
        "IMAB11",
        "IVVB11",
        "NASD11",
        "QBTC11",
        "SMAL11",
        "SPXI11",
        "XFIX11",
        # FIIs B3 (IFIX)
        "ALZR11",
        "BCFF11",
        "BRCO11",
        "BTLG11",
        "CPTS11",
        "GGRC11",
        "HGLG11",
        "HGRE11",
        "HGRU11",
        "HSML11",
        "IRDM11",
        "KNCR11",
        "KNHY11",
        "KNIP11",
        "KNRI11",
        "KNSC11",
        "LVBI11",
        "MALL11",
        "MXRF11",
        "PVBI11",
        "RBRR11",
        "RZTR11",
        "TRXF11",
        "VILG11",
        "VISC11",
        "XPCI11",
        "XPLG11",
        "XPML11",
        # BDRs principais
        "AAPL34",
        "AMZO34",
        "GOGL34",
        "META34",
        "MSFT34",
        "NVDC34",
        "TSLA34",
    }
)
_CRYPTO_RE = re.compile(r"\b(?:BTC|ETH|SOL|USDT|USDC|BNB|ADA|XRP|DOT)\b")
_PRODUCT_RE = re.compile(
    r"\b(?:TESOURO (?:SELIC|IPCA|PREFIXADO)|CDB|LCI|LCA|CRI|CRA|PGBL|VGBL)"
    r"(?: (?:20[0-9]{2}|CDI|SELIC|IPCA|PREFIXADO|IGPM|TR|INPC)){0,2}\b"
)


def _issuer_key(value: str) -> str:
    return "".join(
        char
        for char in unicodedata.normalize("NFKD", value.casefold())
        if not unicodedata.combining(char)
    )


_PUBLIC_ISSUERS = {
    _issuer_key(name): name
    for name in (
        "Tesouro Nacional",
        "Petrobras",
        "Vale",
        "Itaú",
        "Bradesco",
        "Banco do Brasil",
        "Santander",
        "Banco Inter",
        "Nubank",
        "BTG Pactual",
        "XP",
        "Caixa",
        "Pátria",
        "Kinea",
        "Bitcoin Network",
        "Ethereum Network",
    )
}


def sanitize_public_token(text: str) -> str:
    """Strip contact, document, account and monetary data from a public identifier."""
    cleaned = unicodedata.normalize("NFKC", text)
    for pattern in (_EMAIL_RE, _CNPJ_RE, _CPF_RE, _MONEY_RE, _PHONE_RE, _LONG_NUMBER_RE):
        cleaned = pattern.sub(" ", cleaned)
    return " ".join(cleaned.split())


def _public_asset_identifier(text: str) -> str:
    """Return only verifiable public catalog B3 tickers, public products, or major crypto symbols."""
    clean = sanitize_public_token(text).upper()
    for token in _TOKEN_SPLIT_RE.split(clean):
        if token in PUBLIC_B3_TICKERS:
            return token
    for pattern in (_PRODUCT_RE, _CRYPTO_RE):
        match = pattern.search(clean)
        if match is not None:
            return match.group()
    return ""


def build_research_payload(
    conn: sqlite3.Connection,
    *,
    context_id: str,
) -> dict[str, Any]:
    """Return strict allowlisted public metadata of portfolio assets (0% PII/balance leakage)."""
    ctx = require_active_context(conn, context_id)
    rows = conn.execute(
        """
        SELECT DISTINCT ticker_or_name, issuer, asset_class, indexer
        FROM investments
        WHERE context_id = ? AND deleted_at IS NULL
        ORDER BY asset_class ASC, ticker_or_name ASC
        """,
        (ctx,),
    ).fetchall()

    assets: list[dict[str, str]] = []
    queries: list[str] = []
    for r in rows:
        ticker = _public_asset_identifier(str(r["ticker_or_name"]))
        issuer = _PUBLIC_ISSUERS.get(_issuer_key(sanitize_public_token(str(r["issuer"]))), "")
        asset_class = str(r["asset_class"])
        if asset_class not in VALID_ASSET_CLASSES:
            asset_class = ""
        indexer = str(r["indexer"]).strip().upper()
        if indexer not in ALLOWED_INDEXERS:
            indexer = "OUTRO"
        item = {
            "ticker_or_name": ticker,
            "issuer": issuer,
            "asset_class": asset_class,
            "indexer": indexer,
        }
        assets.append(item)
        if ticker or issuer:
            terms = (
                ticker,
                issuer,
                asset_class,
                indexer,
                "fatos relevantes proventos risco credito",
            )
            queries.append(" ".join(term for term in terms if term))

    return {
        "context_id": ctx,
        "allowlist_fields": sorted(ALLOWED_RESEARCH_KEYS),
        "assets": assets,
        "suggested_queries": queries,
        "privacy_guarantee": (
            "Apenas metadados públicos (ticker, emissor, classe, indexador). "
            "Proibido incluir saldos, quantidades, nome do titular ou CPF/CNPJ (BR-017)."
        ),
    }
