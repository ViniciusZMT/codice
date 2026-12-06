-- 010: Payment instruments, Pix Auto, categorization, envelopes and refunds.

CREATE TABLE payment_instruments (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    bill_id TEXT REFERENCES bills(id),
    kind TEXT NOT NULL CHECK (kind IN (
        'BOLETO_47', 'ARRECADACAO_48', 'BARRAS_44', 'PIX_ESTATICO', 'PIX_DINAMICO', 'PIX_AUTO'
    )),
    barcode TEXT,
    br_code_raw TEXT,
    pix_txid TEXT,
    pix_location TEXT,
    pix_end_to_end_id TEXT,
    amount_cents INTEGER CHECK (amount_cents IS NULL OR typeof(amount_cents) = 'integer'),
    due_date TEXT,
    status TEXT NOT NULL CHECK (status IN ('ATIVO', 'LIQUIDADO', 'CANCELADO', 'DEVOLVIDO')),
    verified_link INTEGER NOT NULL DEFAULT 0 CHECK (verified_link IN (0, 1)),
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_inst_txid ON payment_instruments (pix_txid);
CREATE INDEX idx_inst_bill ON payment_instruments (bill_id);
CREATE INDEX idx_inst_e2e ON payment_instruments (pix_end_to_end_id);

CREATE TABLE pix_auto_authorizations (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    creditor TEXT NOT NULL,
    max_cents INTEGER CHECK (max_cents IS NULL OR (typeof(max_cents) = 'integer' AND max_cents > 0)),
    status TEXT NOT NULL CHECK (status IN ('ATIVA', 'PAUSADA', 'CANCELADA')),
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE pix_auto_cycles (
    id TEXT NOT NULL PRIMARY KEY,
    authorization_id TEXT NOT NULL REFERENCES pix_auto_authorizations(id),
    bill_id TEXT REFERENCES bills(id),
    cycle_ref TEXT NOT NULL,
    scheduled_date TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents) = 'integer' AND amount_cents > 0),
    status TEXT NOT NULL CHECK (status IN (
        'AGENDADO', 'PAGO_AUTOMATICO', 'PAGO_AVULSO', 'CANCELADO', 'FALHOU'
    )),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE pix_auto_attempts (
    id TEXT NOT NULL PRIMARY KEY,
    cycle_id TEXT NOT NULL REFERENCES pix_auto_cycles(id),
    attempt_number INTEGER NOT NULL CHECK (typeof(attempt_number) = 'integer' AND attempt_number >= 1),
    attempted_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDENTE', 'FALHA', 'LIQUIDADA', 'DEVOLVIDA')),
    end_to_end_id TEXT,
    failure_reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE categorization_rules (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    pattern TEXT NOT NULL,
    match_type TEXT NOT NULL CHECK (match_type IN ('CONTAINS', 'EXACT', 'PREFIX', 'REGEX')),
    target_category TEXT NOT NULL,
    normalized_name TEXT,
    priority INTEGER NOT NULL DEFAULT 100,
    version INTEGER NOT NULL DEFAULT 1,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_rules_context_active_priority
    ON categorization_rules (context_id, is_active, priority);

CREATE TABLE budget_envelopes (
    id TEXT NOT NULL PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    category TEXT NOT NULL,
    basis TEXT NOT NULL CHECK (basis IN ('COMPETENCIA_COMPRA', 'PARCELA', 'CAIXA')),
    currency TEXT NOT NULL DEFAULT 'BRL' CHECK (currency IN ('BRL', 'USD', 'EUR', 'GBP')),
    monthly_limit_cents INTEGER NOT NULL
        CHECK (typeof(monthly_limit_cents) = 'integer' AND monthly_limit_cents >= 0),
    rollover_mode TEXT NOT NULL DEFAULT 'NONE'
        CHECK (rollover_mode IN ('NONE', 'CARRY_POSITIVE', 'CARRY_SIGNED')),
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE card_refunds (
    id TEXT NOT NULL PRIMARY KEY,
    purchase_id TEXT NOT NULL REFERENCES card_purchases(id),
    invoice_id TEXT REFERENCES card_invoices(id),
    amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents) = 'integer' AND amount_cents > 0),
    refunded_on TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    deleted_at TEXT,
    created_at TEXT NOT NULL
);