-- 002_finance_accounts.sql: Accounts and Ledger Transactions (PF/PJ isolated)

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    name TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'CORRENTE',
    initial_balance_cents INTEGER NOT NULL,
    deleted_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_accounts_ctx
    ON accounts (context_id, deleted_at);

CREATE TABLE IF NOT EXISTS transactions (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    account_id TEXT NOT NULL REFERENCES accounts(id),
    bill_id TEXT NULL,
    invoice_id TEXT NULL,
    transfer_group_id TEXT NULL,
    transfer_nature TEXT NULL CHECK (
        transfer_nature IS NULL OR transfer_nature IN (
            'PRO_LABORE',
            'DISTRIBUICAO_LUCROS',
            'APORTE',
            'REEMBOLSO',
            'INTERNA'
        )
    ),
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'OUTROS',
    amount_cents INTEGER NOT NULL,
    occurred_on TEXT NOT NULL,
    deleted_at TEXT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tx_account_date
    ON transactions (account_id, occurred_on);

CREATE INDEX IF NOT EXISTS idx_tx_transfer
    ON transactions (transfer_group_id);
