-- FR-051/052: exact public prices, benchmark levels and bank-to-conglomerate links.
CREATE TABLE IF NOT EXISTS financial_conglomerates (
    id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    cnpj_root TEXT,
    fgc_limit_cents INTEGER NOT NULL DEFAULT 25000000
        CHECK (typeof(fgc_limit_cents) = 'integer' AND fgc_limit_cents > 0),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS market_prices_history (
    instrument_id TEXT NOT NULL REFERENCES instruments(id),
    price_date TEXT NOT NULL,
    close_decimal TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (instrument_id, price_date)
);
CREATE INDEX IF NOT EXISTS idx_prices_inst_date ON market_prices_history (instrument_id, price_date DESC);

CREATE TABLE IF NOT EXISTS benchmark_series (
    code TEXT NOT NULL CHECK (code IN ('CDI', 'IPCA', 'IPCA_PLUS', 'IMA_B', 'IBOV', 'IFIX')),
    ref_date TEXT NOT NULL,
    value_decimal TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (code, ref_date)
);

CREATE TABLE IF NOT EXISTS ips_policies (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    name TEXT NOT NULL,
    rules_json TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    updated_at TEXT NOT NULL
);

ALTER TABLE accounts ADD COLUMN conglomerate_id TEXT NULL REFERENCES financial_conglomerates(id);
ALTER TABLE accounts ADD COLUMN fgc_eligible INTEGER NOT NULL DEFAULT 0 CHECK (fgc_eligible IN (0, 1));
