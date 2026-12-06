-- 006_wealth_loans.sql: Loans and SAC/PRICE Amortization Schedules (FR-016..FR-018)

CREATE TABLE IF NOT EXISTS loans (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    name TEXT NOT NULL,
    principal_cents INTEGER NOT NULL CHECK (principal_cents > 0),
    rate_monthly_decimal TEXT NOT NULL,
    is_rate_estimated INTEGER NOT NULL DEFAULT 0 CHECK (is_rate_estimated IN (0, 1)),
    system TEXT NOT NULL CHECK (system IN ('SAC', 'PRICE')),
    indexer TEXT NOT NULL DEFAULT 'PREFIXADO' CHECK (indexer IN ('PREFIXADO', 'TR', 'IPCA', 'CDI')),
    term_months INTEGER NOT NULL CHECK (term_months >= 1),
    fixed_fees_cents INTEGER NOT NULL DEFAULT 0 CHECK (fixed_fees_cents >= 0),
    due_day INTEGER NOT NULL CHECK (due_day BETWEEN 1 AND 31),
    start_date TEXT NOT NULL,
    deleted_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_loans_ctx
    ON loans (context_id, deleted_at);

CREATE TABLE IF NOT EXISTS loan_installments (
    id TEXT PRIMARY KEY,
    loan_id TEXT NOT NULL REFERENCES loans(id),
    seq INTEGER NOT NULL CHECK (seq >= 1),
    due_date TEXT NOT NULL,
    amortization_cents INTEGER NOT NULL CHECK (amortization_cents >= 0),
    interest_cents INTEGER NOT NULL CHECK (interest_cents >= 0),
    fees_cents INTEGER NOT NULL DEFAULT 0 CHECK (fees_cents >= 0),
    remaining_balance_cents INTEGER NOT NULL CHECK (remaining_balance_cents >= 0),
    status TEXT NOT NULL DEFAULT 'PENDENTE' CHECK (status IN ('PENDENTE', 'PAGO', 'CANCELADO')),
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_loan_inst_due
    ON loan_installments (due_date, status);

CREATE INDEX IF NOT EXISTS idx_loan_inst_loan
    ON loan_installments (loan_id, seq);
