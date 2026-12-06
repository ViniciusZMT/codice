-- 007_wealth_investments.sql: Investments (6 classes, tax_regime), Movements, and Market Cache

CREATE TABLE IF NOT EXISTS investments (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    asset_class TEXT NOT NULL CHECK (
        asset_class IN (
            'RENDA_FIXA_CDB',
            'TESOURO_DIRETO',
            'ACOES',
            'FIIS',
            'CRIPTO',
            'PREVIDENCIA'
        )
    ),
    tax_regime TEXT NOT NULL CHECK (
        tax_regime IN (
            'REGRESSIVO_RF',
            'ISENTO',
            'RENDA_VARIAVEL',
            'CRIPTO',
            'PGBL',
            'VGBL'
        )
    ),
    ticker_or_name TEXT NOT NULL,
    issuer TEXT NOT NULL,
    indexer TEXT NOT NULL DEFAULT 'CDI',
    rate_decimal TEXT NOT NULL DEFAULT '0',
    liquidity TEXT NOT NULL CHECK (liquidity IN ('D+0', 'D+1', 'D+N', 'VENCIMENTO')),
    maturity_date TEXT NULL,
    applied_on TEXT NOT NULL,
    last_market_value_cents INTEGER NULL CHECK (last_market_value_cents IS NULL OR last_market_value_cents >= 0),
    last_market_at TEXT NULL,
    deleted_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inv_liquidity
    ON investments (context_id, liquidity, deleted_at);

CREATE TABLE IF NOT EXISTS investment_movements (
    id TEXT PRIMARY KEY,
    investment_id TEXT NOT NULL REFERENCES investments(id),
    movement_type TEXT NOT NULL CHECK (movement_type IN ('APORTE', 'RESGATE', 'PROVENTO')),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    quantity_decimal TEXT NOT NULL DEFAULT '1',
    occurred_on TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inv_mov_inv
    ON investment_movements (investment_id, occurred_on);

CREATE TABLE IF NOT EXISTS market_cache (
    indicator TEXT PRIMARY KEY,
    value_decimal TEXT NOT NULL,
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
