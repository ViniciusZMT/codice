-- 011: Goals, currency-aware balances and statement checkpoints.

CREATE TABLE savings_goals (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    account_id TEXT NOT NULL REFERENCES accounts(id),
    currency TEXT NOT NULL DEFAULT 'BRL' CHECK (currency IN ('BRL', 'USD', 'EUR', 'GBP')),
    name TEXT NOT NULL,
    target_cents INTEGER NOT NULL CHECK (typeof(target_cents) = 'integer' AND target_cents >= 0),
    allocated_cents INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(allocated_cents) = 'integer' AND allocated_cents >= 0),
    target_date TEXT,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE fx_rates (
    id TEXT NOT NULL PRIMARY KEY,
    pair TEXT NOT NULL,
    rate_type TEXT NOT NULL CHECK (rate_type IN ('HISTORICAL', 'VALUATION', 'SCENARIO')),
    ref_date TEXT NOT NULL,
    rate_decimal TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'MANUAL',
    quality TEXT NOT NULL DEFAULT 'OFICIAL',
    created_at TEXT NOT NULL,
    UNIQUE (pair, rate_type, ref_date)
);

ALTER TABLE accounts ADD COLUMN currency TEXT NOT NULL DEFAULT 'BRL'
    CHECK (currency IN ('BRL', 'USD', 'EUR', 'GBP'));
ALTER TABLE accounts ADD COLUMN blocked_cents INTEGER NOT NULL DEFAULT 0
    CHECK (typeof(blocked_cents) = 'integer' AND blocked_cents >= 0);

ALTER TABLE bills ADD COLUMN currency TEXT NOT NULL DEFAULT 'BRL'
    CHECK (currency IN ('BRL', 'USD', 'EUR', 'GBP'));
ALTER TABLE bills ADD COLUMN recognition_date TEXT;

ALTER TABLE transactions ADD COLUMN currency TEXT NOT NULL DEFAULT 'BRL'
    CHECK (currency IN ('BRL', 'USD', 'EUR', 'GBP'));
ALTER TABLE transactions ADD COLUMN base_amount_cents INTEGER
    CHECK (base_amount_cents IS NULL OR typeof(base_amount_cents) = 'integer');
UPDATE transactions SET base_amount_cents = amount_cents WHERE base_amount_cents IS NULL;

ALTER TABLE transactions ADD COLUMN fx_rate_decimal TEXT;
ALTER TABLE transactions ADD COLUMN iof_cents INTEGER NOT NULL DEFAULT 0
    CHECK (typeof(iof_cents) = 'integer' AND iof_cents >= 0);
ALTER TABLE transactions ADD COLUMN fee_cents INTEGER NOT NULL DEFAULT 0
    CHECK (typeof(fee_cents) = 'integer' AND fee_cents >= 0);
ALTER TABLE transactions ADD COLUMN transit_group_id TEXT;
ALTER TABLE transactions ADD COLUMN raw_description TEXT;
ALTER TABLE transactions ADD COLUMN rule_id TEXT;
ALTER TABLE transactions ADD COLUMN rule_version INTEGER;
ALTER TABLE transactions ADD COLUMN manual_category_confirmed INTEGER NOT NULL DEFAULT 0
    CHECK (manual_category_confirmed IN (0, 1));
ALTER TABLE transactions ADD COLUMN is_recurring_income INTEGER NOT NULL DEFAULT 0
    CHECK (is_recurring_income IN (0, 1));
ALTER TABLE transactions ADD COLUMN income_nature TEXT
    CHECK (income_nature IN ('BASE_RECORRENTE', 'DECIMO_TERCEIRO', 'BONUS', 'REEMBOLSO', 'OUTRO'));
ALTER TABLE transactions ADD COLUMN fitid TEXT;
ALTER TABLE transactions ADD COLUMN end_to_end_id TEXT;
ALTER TABLE transactions ADD COLUMN is_transit INTEGER NOT NULL DEFAULT 0
    CHECK (is_transit IN (0, 1));
ALTER TABLE transactions ADD COLUMN economic_event_type TEXT CHECK (economic_event_type IN (
    'REVENUE', 'DEDUCTION', 'OPEX', 'FIN_EXPENSE', 'ASSET_ACQUISITION',
    'LOAN_PAYMENT', 'TRANSFER', 'TRANSIT', 'REFUND', 'EQUITY'
));
ALTER TABLE transactions ADD COLUMN recognition_date TEXT;
ALTER TABLE transactions ADD COLUMN principal_cents INTEGER NOT NULL DEFAULT 0
    CHECK (typeof(principal_cents) = 'integer');
ALTER TABLE transactions ADD COLUMN interest_cents INTEGER NOT NULL DEFAULT 0
    CHECK (typeof(interest_cents) = 'integer');
ALTER TABLE transactions ADD COLUMN loan_id TEXT;

ALTER TABLE investments ADD COLUMN currency TEXT NOT NULL DEFAULT 'BRL'
    CHECK (currency IN ('BRL', 'USD', 'EUR', 'GBP'));
ALTER TABLE investments ADD COLUMN fx_rate_decimal TEXT;

CREATE TABLE statement_checkpoints (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    account_id TEXT NOT NULL REFERENCES accounts(id),
    currency TEXT NOT NULL DEFAULT 'BRL' CHECK (currency IN ('BRL', 'USD', 'EUR', 'GBP')),
    statement_date TEXT NOT NULL,
    statement_balance_cents INTEGER NOT NULL CHECK (typeof(statement_balance_cents) = 'integer'),
    calculated_balance_cents INTEGER NOT NULL CHECK (typeof(calculated_balance_cents) = 'integer'),
    diff_cents INTEGER NOT NULL CHECK (typeof(diff_cents) = 'integer'),
    source_ref TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);