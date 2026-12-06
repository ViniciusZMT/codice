-- 004_finance_cards.sql: Credit cards, invoices, purchases, and installments (FR-009, FR-010, FR-011)

CREATE TABLE IF NOT EXISTS credit_cards (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    name TEXT NOT NULL,
    limit_total_cents INTEGER NOT NULL CHECK (limit_total_cents >= 0),
    closing_day INTEGER NOT NULL CHECK (closing_day BETWEEN 1 AND 31),
    due_day INTEGER NOT NULL CHECK (due_day BETWEEN 1 AND 31),
    deleted_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cards_ctx
    ON credit_cards (context_id, deleted_at);

CREATE TABLE IF NOT EXISTS card_invoices (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES credit_cards(id),
    reference_month TEXT NOT NULL,
    closing_date TEXT NOT NULL,
    due_date TEXT NOT NULL,
    paid_cents INTEGER NOT NULL DEFAULT 0 CHECK (paid_cents >= 0),
    status TEXT NOT NULL CHECK (status IN ('ABERTA', 'FECHADA', 'PAGA', 'VENCIDA')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (card_id, reference_month)
);

CREATE INDEX IF NOT EXISTS idx_invoices_due
    ON card_invoices (due_date, status);

CREATE TABLE IF NOT EXISTS card_purchases (
    id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES credit_cards(id),
    description TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'OUTROS',
    total_cents INTEGER NOT NULL CHECK (total_cents > 0),
    installments_count INTEGER NOT NULL CHECK (installments_count >= 1),
    purchase_date TEXT NOT NULL,
    deleted_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_purchases_card
    ON card_purchases (card_id, deleted_at);

CREATE TABLE IF NOT EXISTS card_installments (
    id TEXT PRIMARY KEY,
    purchase_id TEXT NOT NULL REFERENCES card_purchases(id),
    invoice_id TEXT NOT NULL REFERENCES card_invoices(id),
    installment_number INTEGER NOT NULL CHECK (installment_number >= 1),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    deleted_at TEXT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inst_invoice
    ON card_installments (invoice_id, deleted_at);

CREATE INDEX IF NOT EXISTS idx_inst_purchase
    ON card_installments (purchase_id, deleted_at);
