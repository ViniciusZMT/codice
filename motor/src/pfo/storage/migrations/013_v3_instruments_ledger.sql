-- 013: Instrument catalog, custody, investment ledger and wealth quarantine.

CREATE TABLE IF NOT EXISTS financial_conglomerates (
    id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    cnpj_root TEXT,
    fgc_limit_cents INTEGER NOT NULL DEFAULT 25000000
        CHECK (typeof(fgc_limit_cents) = 'integer' AND fgc_limit_cents > 0),
    updated_at TEXT NOT NULL
);

CREATE TABLE instruments (
    id TEXT NOT NULL PRIMARY KEY,
    asset_class TEXT NOT NULL CHECK (asset_class IN (
        'RENDA_FIXA_CDB', 'RENDA_FIXA_LCI_LCA', 'TESOURO_DIRETO', 'ACOES',
        'ETF_ACOES', 'ETF_EXTERIOR', 'FIIS', 'CRIPTO', 'EXTERIOR', 'PREVIDENCIA', 'OUTROS'
    )),
    name TEXT NOT NULL,
    issuer TEXT NOT NULL,
    conglomerate_id TEXT REFERENCES financial_conglomerates(id),
    fgc_eligible INTEGER NOT NULL DEFAULT 0 CHECK (fgc_eligible IN (0, 1)),
    currency TEXT NOT NULL DEFAULT 'BRL' CHECK (currency IN ('BRL', 'USD', 'EUR', 'GBP')),
    tax_regime TEXT NOT NULL CHECK (tax_regime IN (
        'REGRESSIVO_RF', 'ISENTO', 'RENDA_VARIAVEL', 'FII', 'ETF_ACOES', 'CRIPTO',
        'EXTERIOR', 'PGBL', 'VGBL', 'PJ'
    )),
    created_at TEXT NOT NULL
);

CREATE TABLE instrument_aliases (
    id TEXT NOT NULL PRIMARY KEY,
    instrument_id TEXT NOT NULL REFERENCES instruments(id),
    ticker TEXT NOT NULL COLLATE NOCASE,
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    CHECK (valid_to IS NULL OR valid_to >= valid_from)
);

CREATE INDEX idx_inst_alias_ticker ON instrument_aliases (ticker, valid_from);

CREATE TABLE custody_accounts (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    broker_name TEXT NOT NULL COLLATE NOCASE,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (context_id, id)
);

CREATE UNIQUE INDEX idx_custody_active_broker
    ON custody_accounts (context_id, broker_name) WHERE deleted_at IS NULL;

CREATE TABLE investment_events (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    instrument_id TEXT NOT NULL REFERENCES instruments(id),
    custody_id TEXT,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'BUY', 'SELL', 'TRANSFER_IN', 'TRANSFER_OUT', 'SPLIT', 'INPLIT', 'BONUS',
        'SUBSCRIPTION', 'RIGHTS_SELL', 'FII_AMORTIZATION', 'CORPORATE_REORG',
        'DIVIDEND', 'JCP', 'INTEREST', 'REDEMPTION', 'REVERSAL'
    )),
    trade_date TEXT NOT NULL,
    settle_date TEXT,
    qty_decimal TEXT NOT NULL,
    unit_price_decimal TEXT,
    gross_cents INTEGER NOT NULL CHECK (typeof(gross_cents) = 'integer'),
    fees_cents INTEGER NOT NULL DEFAULT 0 CHECK (typeof(fees_cents) = 'integer' AND fees_cents >= 0),
    irrf_cents INTEGER NOT NULL DEFAULT 0 CHECK (typeof(irrf_cents) = 'integer' AND irrf_cents >= 0),
    cost_status TEXT NOT NULL CHECK (cost_status IN ('KNOWN', 'COST_UNKNOWN', 'PENDING_PROOF')),
    reverses_event_id TEXT REFERENCES investment_events(id),
    evidence_ref TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (context_id, custody_id) REFERENCES custody_accounts (context_id, id)
);

CREATE INDEX idx_invev_chrono ON investment_events (context_id, instrument_id, trade_date, id);

-- Build and populate the new parent and child before replacing the old pair.
-- The child points at the new parent throughout the swap with foreign keys ON.

CREATE TABLE staging_drafts_v3 (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    origin TEXT NOT NULL CHECK (origin IN ('AUDIO', 'FOTO', 'OFX', 'CSV', 'PDF', 'EMAIL', 'MCP', 'B3_XLSX', 'B3_CSV', 'SINACOR_PDF', 'COTAHIST')),
    target_domain TEXT NOT NULL CHECK (target_domain IN ('FINANCE', 'AGENDA', 'WEALTH')),
    source_ref TEXT,
    risk_level TEXT NOT NULL DEFAULT 'BAIXO' CHECK (risk_level IN ('BAIXO', 'MEDIO', 'ALTO_GOLPE')),
    payload_json TEXT NOT NULL,
    duplicate_warning_id TEXT,
    status TEXT NOT NULL DEFAULT 'PENDENTE_CONFIRMACAO' CHECK (
        status IN ('PENDENTE_CONFIRMACAO', 'APROVADO', 'REJEITADO')
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE import_dedup_ledger_v3 (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    account_id TEXT REFERENCES accounts(id),
    source_type TEXT NOT NULL CHECK (source_type IN ('OFX', 'CSV', 'PDF', 'EMAIL', 'MANUAL')),
    batch_id TEXT NOT NULL,
    external_id TEXT,
    correct_external_id TEXT,
    correct_action TEXT CHECK (correct_action IN ('REPLACE', 'DELETE')),
    occurrence_index INTEGER NOT NULL DEFAULT 0,
    fingerprint TEXT NOT NULL,
    transaction_id TEXT REFERENCES transactions(id),
    staging_draft_id TEXT REFERENCES staging_drafts_v3(id),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'REPLACED', 'DELETED')),
    created_at TEXT NOT NULL
);

INSERT INTO staging_drafts_v3 (
    id, context_id, origin, target_domain, source_ref, risk_level, payload_json,
    duplicate_warning_id, status, created_at, updated_at
)
SELECT id, context_id, origin, target_domain, source_ref, risk_level, payload_json,
       duplicate_warning_id, status, created_at, updated_at
FROM staging_drafts;

INSERT INTO import_dedup_ledger_v3 (
    id, context_id, account_id, source_type, batch_id, external_id, correct_external_id, correct_action,
    occurrence_index, fingerprint, transaction_id, staging_draft_id, status, created_at
)
SELECT id, context_id, account_id, source_type, batch_id, external_id, correct_external_id, correct_action,
       occurrence_index, fingerprint, transaction_id, staging_draft_id, status, created_at
FROM import_dedup_ledger;

DROP TABLE import_dedup_ledger;
DROP TABLE staging_drafts;
ALTER TABLE staging_drafts_v3 RENAME TO staging_drafts;
ALTER TABLE import_dedup_ledger_v3 RENAME TO import_dedup_ledger;
CREATE INDEX idx_staging_status ON staging_drafts (status, created_at);

INSERT INTO instruments (id, asset_class, name, issuer, currency, tax_regime, created_at)
SELECT id, asset_class, ticker_or_name, issuer, currency, tax_regime, created_at
FROM investments WHERE deleted_at IS NULL;

INSERT INTO instrument_aliases (id, instrument_id, ticker, valid_from)
SELECT 'alias_legacy:' || i.id, i.id, upper(trim(i.ticker_or_name)),
       min(i.applied_on, coalesce((
           SELECT min(m.occurred_on) FROM investment_movements AS m WHERE m.investment_id = i.id
       ), i.applied_on))
FROM investments AS i WHERE i.deleted_at IS NULL;

-- Share custody within a context and institution, never across PF/PJ.
INSERT INTO custody_accounts (id, context_id, broker_name, created_at, updated_at)
SELECT 'cust_legacy:' || min(id), context_id, min(trim(issuer)), min(created_at), max(updated_at)
FROM investments WHERE deleted_at IS NULL
GROUP BY context_id, trim(issuer) COLLATE NOCASE;

INSERT INTO investment_events (
    id, context_id, instrument_id, custody_id, event_type, trade_date, qty_decimal,
    gross_cents, cost_status, evidence_ref, created_at
)
SELECT 'iev_legacy:1:' || m.created_at || ':' || m.id, i.context_id, i.id, c.id,
       CASE m.movement_type
           WHEN 'APORTE' THEN 'TRANSFER_IN'
           WHEN 'RESGATE' THEN 'REDEMPTION'
           WHEN 'PROVENTO' THEN 'DIVIDEND'
       END,
       m.occurred_on, m.quantity_decimal, m.amount_cents,
       CASE
           WHEN m.movement_type = 'RESGATE' AND NOT EXISTS (
               SELECT 1 FROM investment_movements AS a
               WHERE a.investment_id = i.id AND a.movement_type = 'APORTE'
                 AND (a.occurred_on, a.created_at, a.id) <= (m.occurred_on, m.created_at, m.id)
           ) THEN 'COST_UNKNOWN'
           ELSE 'KNOWN'
       END,
       'investment_movements:' || m.id, m.created_at
FROM investments AS i
JOIN investment_movements AS m ON m.investment_id = i.id
JOIN custody_accounts AS c ON c.context_id = i.context_id AND c.broker_name = trim(i.issuer)
WHERE i.deleted_at IS NULL;

-- The legacy record has no independent quantity for an undocumented opening.
-- Zero in the required fields is a placeholder, not evidence of units or cost.
INSERT INTO investment_events (
    id, context_id, instrument_id, custody_id, event_type, trade_date, qty_decimal,
    unit_price_decimal, gross_cents, cost_status, evidence_ref, payload_json, created_at
)
SELECT 'iev_legacy:0:' || i.id, i.context_id, i.id, c.id, 'TRANSFER_IN', a.valid_from,
       '0', NULL, 0, 'COST_UNKNOWN', 'investments:' || i.id,
       '{"source":"legacy_opening","quantity_unknown":true}', i.created_at
FROM investments AS i
JOIN instrument_aliases AS a ON a.id = 'alias_legacy:' || i.id
JOIN custody_accounts AS c ON c.context_id = i.context_id AND c.broker_name = trim(i.issuer)
WHERE i.deleted_at IS NULL AND NOT EXISTS (
    SELECT 1 FROM investment_movements AS m
    WHERE m.investment_id = i.id AND m.movement_type = 'APORTE'
);
