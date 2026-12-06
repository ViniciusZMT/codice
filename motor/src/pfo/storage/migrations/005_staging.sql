-- 005_staging.sql: Mandatory quarantine table for external inputs (ADR-003, BR-006, BR-021, BR-026)

CREATE TABLE IF NOT EXISTS staging_drafts (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    origin TEXT NOT NULL CHECK (origin IN ('AUDIO', 'FOTO', 'OFX', 'CSV', 'PDF', 'EMAIL')),
    target_domain TEXT NOT NULL CHECK (target_domain IN ('FINANCE', 'AGENDA')),
    source_ref TEXT NULL,
    risk_level TEXT NOT NULL DEFAULT 'BAIXO' CHECK (risk_level IN ('BAIXO', 'MEDIO', 'ALTO_GOLPE')),
    payload_json TEXT NOT NULL,
    duplicate_warning_id TEXT NULL,
    status TEXT NOT NULL DEFAULT 'PENDENTE_CONFIRMACAO' CHECK (
        status IN ('PENDENTE_CONFIRMACAO', 'APROVADO', 'REJEITADO')
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_staging_status
    ON staging_drafts (status, created_at);
