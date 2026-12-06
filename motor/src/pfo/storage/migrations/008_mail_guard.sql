-- 008_mail_guard.sql: Deterministic local anti-phishing analysis and email guard rules (FR-025, BR-019, BR-020)

CREATE TABLE IF NOT EXISTS email_analysis (
    id TEXT PRIMARY KEY,
    external_msg_id TEXT UNIQUE NOT NULL,
    sender_domain TEXT NOT NULL,
    category TEXT NOT NULL,
    risk_level TEXT NOT NULL CHECK (risk_level IN ('BAIXO', 'MEDIO', 'ALTO_GOLPE')),
    evidence_level TEXT NOT NULL CHECK (evidence_level IN ('COMPLETA_COM_CABECALHOS', 'PARCIAL_SEM_CABECALHOS')),
    reasons_json TEXT NOT NULL,
    analyzed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_email_ext
    ON email_analysis (external_msg_id);

CREATE TABLE IF NOT EXISTS email_rules (
    id TEXT PRIMARY KEY,
    rule_type TEXT NOT NULL CHECK (rule_type IN ('VIP_SENDER', 'BLOCKED_DOMAIN', 'KEYWORD', 'CATEGORY_OVERRIDE')),
    pattern TEXT NOT NULL,
    target_category TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 100,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    deleted_at TEXT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_email_rules_active
    ON email_rules (is_active, priority, deleted_at);
