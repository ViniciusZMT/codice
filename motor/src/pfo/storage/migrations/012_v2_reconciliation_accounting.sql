-- 012: Reconciliation, accounting and confirmation metadata.
-- Through 011, staging_drafts has no inbound foreign keys. Copy with
-- foreign_keys enabled and create the new inbound reference after the swap.

CREATE TABLE staging_drafts_v2 (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    origin TEXT NOT NULL CHECK (origin IN ('AUDIO', 'FOTO', 'OFX', 'CSV', 'PDF', 'EMAIL', 'MCP')),
    target_domain TEXT NOT NULL CHECK (target_domain IN ('FINANCE', 'AGENDA')),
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

INSERT INTO staging_drafts_v2 (
    id, context_id, origin, target_domain, source_ref, risk_level, payload_json,
    duplicate_warning_id, status, created_at, updated_at
)
SELECT id, context_id, origin, target_domain, source_ref, risk_level, payload_json,
       duplicate_warning_id, status, created_at, updated_at
FROM staging_drafts;

DROP TABLE staging_drafts;
ALTER TABLE staging_drafts_v2 RENAME TO staging_drafts;
CREATE INDEX idx_staging_status ON staging_drafts (status, created_at);

CREATE TABLE import_dedup_ledger (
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
    staging_draft_id TEXT REFERENCES staging_drafts(id),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'REPLACED', 'DELETED')),
    created_at TEXT NOT NULL
);

CREATE TABLE reconciliation_allocations (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    movement_id TEXT NOT NULL REFERENCES transactions(id),
    target_type TEXT NOT NULL CHECK (target_type IN (
        'BILL', 'INVOICE', 'INSTALLMENT', 'LOAN_INSTALLMENT', 'TRANSIT', 'TRANSACTION', 'PURCHASE'
    )),
    target_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents) = 'integer'),
    component_type TEXT NOT NULL DEFAULT 'PRINCIPAL' CHECK (component_type IN (
        'PRINCIPAL', 'INTEREST', 'FINE', 'DISCOUNT', 'IOF', 'FEE',
        'TRANSIT_EXCESS', 'TRANSIT_REFUND', 'REFUND'
    )),
    status TEXT NOT NULL DEFAULT 'PROPOSED'
        CHECK (status IN ('PROPOSED', 'CONFIRMED', 'REJECTED', 'AMBIGUOUS')),
    confirmed_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE fixed_assets (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    name TEXT NOT NULL,
    acquisition_date TEXT NOT NULL,
    in_service_date TEXT NOT NULL,
    cost_cents INTEGER NOT NULL CHECK (typeof(cost_cents) = 'integer' AND cost_cents > 0),
    useful_life_months INTEGER NOT NULL
        CHECK (typeof(useful_life_months) = 'integer' AND useful_life_months >= 1),
    monthly_depreciation_cents INTEGER NOT NULL
        CHECK (typeof(monthly_depreciation_cents) = 'integer' AND monthly_depreciation_cents >= 0),
    loan_id TEXT REFERENCES loans(id),
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE accounting_category_map (
    category TEXT NOT NULL PRIMARY KEY,
    accounting_type TEXT NOT NULL CHECK (accounting_type IN (
        'REVENUE', 'DEDUCTION', 'OPEX', 'FIN_EXPENSE', 'ASSET', 'LIABILITY', 'EQUITY', 'TRANSIT'
    ))
);

ALTER TABLE confirmation_tokens ADD COLUMN context_id TEXT REFERENCES contexts(id);
ALTER TABLE confirmation_tokens ADD COLUMN db_revision INTEGER
    CHECK (db_revision IS NULL OR (typeof(db_revision) = 'integer' AND db_revision >= 1));
ALTER TABLE confirmation_tokens ADD COLUMN channel TEXT NOT NULL DEFAULT 'CLI';

INSERT OR IGNORE INTO system_config (key, value, updated_at)
VALUES ('db_revision', '1', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));