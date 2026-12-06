-- FR-047 / BR-039 to BR-041: versioned PF rules, loss baskets and independent IRRF credits.
-- Rules are seeded before the user's PF context has necessarily been initialized.
CREATE TABLE tax_rules_effective_from (
    id TEXT PRIMARY KEY NOT NULL,
    version TEXT NOT NULL,
    asset_scope TEXT NOT NULL,
    context_id TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    trigger_event TEXT NOT NULL,
    legal_ref TEXT NOT NULL,
    regulation_status TEXT NOT NULL DEFAULT 'CONFIRMED'
        CHECK (regulation_status IN ('CONFIRMED', 'DRAFT_PENDING_REGULATION')),
    params_json TEXT NOT NULL CHECK (json_valid(params_json) AND json_type(params_json) = 'object'),
    published_at TEXT NOT NULL,
    CHECK (effective_to IS NULL OR effective_to >= effective_from),
    UNIQUE (context_id, asset_scope, trigger_event, effective_from, version)
);

CREATE INDEX idx_tax_rules_effective ON tax_rules_effective_from
    (context_id, asset_scope, trigger_event, effective_from);

CREATE TABLE loss_carryforward_buckets (
    id TEXT PRIMARY KEY NOT NULL,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    bucket_type TEXT NOT NULL CHECK (bucket_type IN ('SWING_ACTIONS', 'DAY_TRADE', 'FII')),
    month_ref TEXT NOT NULL,
    opening_cents INTEGER NOT NULL CHECK (typeof(opening_cents) = 'integer' AND opening_cents >= 0),
    delta_cents INTEGER NOT NULL CHECK (typeof(delta_cents) = 'integer'),
    closing_cents INTEGER NOT NULL CHECK (
        typeof(closing_cents) = 'integer' AND closing_cents >= 0
        AND closing_cents = opening_cents + delta_cents
    ),
    created_at TEXT NOT NULL,
    UNIQUE (context_id, bucket_type, month_ref)
);

CREATE TABLE irrf_credits_ledger (
    id TEXT PRIMARY KEY NOT NULL,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    month_ref TEXT NOT NULL,
    source_event_id TEXT REFERENCES investment_events(id),
    amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents) = 'integer' AND amount_cents >= 0),
    consumed_cents INTEGER NOT NULL DEFAULT 0 CHECK (
        typeof(consumed_cents) = 'integer' AND consumed_cents >= 0 AND consumed_cents <= amount_cents
    ),
    created_at TEXT NOT NULL
);

CREATE INDEX idx_irrf_context_month ON irrf_credits_ledger (context_id, month_ref);
CREATE UNIQUE INDEX idx_irrf_source_event ON irrf_credits_ledger (source_event_id)
    WHERE source_event_id IS NOT NULL;

CREATE TABLE tax_monthly_closings (
    id TEXT PRIMARY KEY NOT NULL,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    month_ref TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('FECHADO', 'ISENTO', 'PENDENTE')),
    tax_due_cents INTEGER CHECK (
        tax_due_cents IS NULL OR (typeof(tax_due_cents) = 'integer' AND tax_due_cents >= 0)
    ),
    darf_code TEXT,
    due_date TEXT,
    memory_json TEXT NOT NULL,
    pending_reasons_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    CHECK (status != 'PENDENTE' OR tax_due_cents IS NULL)
);

CREATE INDEX idx_tax_closings_context_month ON tax_monthly_closings
    (context_id, month_ref, created_at DESC);

INSERT OR IGNORE INTO tax_rules_effective_from (
    id, version, asset_scope, context_id, effective_from, effective_to, trigger_event, legal_ref,
    regulation_status, params_json, published_at
) VALUES
    ('tax_seed_swing', 'v3.0-br-2026.1', 'ACOES_SWING', 'PF', '2020-01-01', NULL,
     'SELL', 'Lei 11.033/2004 arts. 2 e 3', 'CONFIRMED',
     '{"rate_decimal":"0.15","exemption_sales_cents":2000000,"irrf_rate_decimal":"0.00005","darf_code":"6015","mp_1303_2025_excluded":true}',
     '2004-12-22T00:00:00Z'),
    ('tax_seed_day_trade', 'v3.0-br-2026.1', 'DAY_TRADE', 'PF', '2020-01-01', NULL,
     'SELL', 'Lei 11.033/2004 art. 2', 'CONFIRMED',
     '{"rate_decimal":"0.20","exemption_sales_cents":0,"irrf_rate_decimal":"0.01","darf_code":"6015"}',
     '2004-12-22T00:00:00Z'),
    ('tax_seed_etf', 'v3.0-br-2026.1', 'ETF_ACOES_SWING', 'PF', '2020-01-01', NULL,
     'SELL', 'Lei 11.033/2004 arts. 2 e 3', 'CONFIRMED',
     '{"rate_decimal":"0.15","exemption_sales_cents":0,"irrf_rate_decimal":"0.00005","darf_code":"6015"}',
     '2004-12-22T00:00:00Z'),
    ('tax_seed_fii', 'v3.0-br-2026.1', 'FII_DISPOSAL', 'PF', '2020-01-01', NULL,
     'SELL', 'Lei 8.668/1993 art. 18; Lei 11.033/2004 art. 2', 'CONFIRMED',
     '{"rate_decimal":"0.20","exemption_sales_cents":0,"irrf_rate_decimal":"0.00005","darf_code":"6015"}',
     '2004-12-22T00:00:00Z'),
    ('tax_seed_jcp_2025', 'v3.0-br-2026.1', 'JCP', 'PF', '2020-01-01', '2025-12-31',
     'JCP', 'Lei 9.249/1995 art. 9', 'CONFIRMED', '{"rate_decimal":"0.15"}',
     '1995-12-27T00:00:00Z'),
    ('tax_seed_jcp_2026', 'v3.0-br-2026.1', 'JCP', 'PF', '2026-01-01', NULL,
     'JCP', 'LC 224/2025', 'CONFIRMED', '{"rate_decimal":"0.175"}',
     '2025-12-26T00:00:00Z'),
    ('tax_seed_dividend_draft', 'v3.0-br-2026.1', 'DIVIDEND_HIGH_INCOME_2026', 'PF', '2026-01-01',
     NULL, 'DIVIDEND', 'Lei 15.270/2025 (regulamentação pendente)', 'DRAFT_PENDING_REGULATION',
     '{"rate_decimal":"0.10","monthly_payer_threshold_cents":5000000,"status_flag":"DRAFT_PENDING_REGULATION"}',
     '2025-11-27T00:00:00Z'),
    ('tax_seed_decripto', 'v3.0-br-2026.1', 'DECRIPTO_INFO', 'PF', '2026-07-01', NULL,
     'INFO', 'IN RFB 2.291/2025', 'CONFIRMED',
     '{"informational_only":true,"auto_tax_scope":"OUT_OF_AUTO_TAX_SCOPE"}',
     '2025-11-17T00:00:00Z'),
    ('tax_seed_vgbl', 'v3.0-br-2026.1', 'VGBL_600K_INFO', 'PF', '2026-01-01', NULL,
     'INFO', 'Decreto 12.499/2025', 'CONFIRMED',
     '{"informational_only":true,"auto_tax_scope":"OUT_OF_AUTO_TAX_SCOPE","annual_contributions_threshold_cents":60000000}',
     '2025-06-11T00:00:00Z');
