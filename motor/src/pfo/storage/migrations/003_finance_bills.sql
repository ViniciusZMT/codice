-- 003_finance_bills.sql: Accounts Payable/Receivable, Boletos, Recurrence, Rescheduling

CREATE TABLE IF NOT EXISTS bills (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    direction TEXT NOT NULL CHECK (direction IN ('PAYABLE', 'RECEIVABLE')),
    description TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'OUTROS',
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    paid_cents INTEGER NOT NULL DEFAULT 0 CHECK (paid_cents >= 0 AND paid_cents <= amount_cents),
    due_date TEXT NOT NULL,
    scheduled_payment_date TEXT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDENTE', 'PARCIAL', 'PAGO', 'VENCIDO', 'CANCELADO')),
    barcode TEXT NULL,
    recurrence_rule TEXT NULL CHECK (
        recurrence_rule IS NULL OR recurrence_rule IN ('WEEKLY', 'MONTHLY', 'YEARLY')
    ),
    deleted_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bills_forecast
    ON bills (context_id, status, due_date, scheduled_payment_date);

CREATE INDEX IF NOT EXISTS idx_bills_barcode
    ON bills (barcode);
