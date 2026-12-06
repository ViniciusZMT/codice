-- 018: mail_guard Pro v4.0 (004_mail_guard_v4.sql da especificação congelada).
-- O migrador já habilita foreign_keys; FKs compostas mantêm vínculos no mesmo perfil.

CREATE TABLE IF NOT EXISTS mail_accounts (
    account_id          TEXT PRIMARY KEY,
    profile_id          TEXT NOT NULL REFERENCES contexts(id),
    provider            TEXT NOT NULL CHECK (provider IN ('offline_eml', 'gmail', 'ms_graph')),
    email_address       TEXT NOT NULL,
    sync_cursor         TEXT,
    supports_sent_check INTEGER NOT NULL DEFAULT 0,
    retention_days      INTEGER NOT NULL DEFAULT 365 CHECK (retention_days >= 1 AND typeof(retention_days) = 'integer'),
    created_at          TEXT NOT NULL,
    UNIQUE (account_id, profile_id)
);

CREATE TABLE IF NOT EXISTS mail_messages (
    message_pk          TEXT PRIMARY KEY,
    account_id          TEXT NOT NULL REFERENCES mail_accounts(account_id),
    profile_id          TEXT NOT NULL REFERENCES contexts(id),
    provider_msg_id     TEXT,
    raw_sha256          TEXT NOT NULL,
    rfc_message_id      TEXT,
    thread_key          TEXT,
    sender_address      TEXT NOT NULL,
    received_at         TEXT NOT NULL,
    subject_sanitized   TEXT,
    blob_rel_path       TEXT NOT NULL,
    has_list_unsub      INTEGER NOT NULL DEFAULT 0,
    unsub_dkim_aligned  INTEGER NOT NULL DEFAULT 0,
    suppressed_locally  INTEGER NOT NULL DEFAULT 0,
    ingested_at         TEXT NOT NULL,
    UNIQUE (profile_id, raw_sha256),
    UNIQUE (message_pk, profile_id),
    FOREIGN KEY (account_id, profile_id) REFERENCES mail_accounts(account_id, profile_id)
);

CREATE INDEX IF NOT EXISTS idx_mail_msg_provider ON mail_messages(account_id, provider_msg_id);
CREATE INDEX IF NOT EXISTS idx_mail_msg_thread ON mail_messages(profile_id, rfc_message_id);

CREATE TABLE IF NOT EXISTS mail_attachments (
    attachment_pk       TEXT PRIMARY KEY,
    message_pk          TEXT NOT NULL REFERENCES mail_messages(message_pk),
    profile_id          TEXT NOT NULL REFERENCES contexts(id),
    filename_sanitized  TEXT NOT NULL,
    mime_type_detected  TEXT NOT NULL,
    size_bytes          INTEGER NOT NULL CHECK (size_bytes >= 0 AND typeof(size_bytes) = 'integer'),
    sha256              TEXT NOT NULL,
    blob_rel_path       TEXT NOT NULL,
    is_encrypted_pdf    INTEGER NOT NULL DEFAULT 0,
    parse_status        TEXT NOT NULL CHECK (parse_status IN (
                            'PENDING', 'PARSED', 'UNSUPPORTED', 'LOCKED', 'SANDBOX_REJECTED'
                        )),
    created_at          TEXT NOT NULL,
    UNIQUE (attachment_pk, message_pk, profile_id),
    FOREIGN KEY (message_pk, profile_id) REFERENCES mail_messages(message_pk, profile_id)
);

CREATE INDEX IF NOT EXISTS idx_mail_att_sha ON mail_attachments(profile_id, sha256);

CREATE TABLE IF NOT EXISTS mail_trust_assessments (
    assessment_id         TEXT PRIMARY KEY,
    message_pk            TEXT NOT NULL REFERENCES mail_messages(message_pk),
    domain_auth           TEXT NOT NULL CHECK (domain_auth IN (
                              'VERIFIED_PASS', 'CLAIM_UNVERIFIED', 'SOFT_FAIL', 'HARD_FAIL', 'IDN_CONFUSABLE'
                          )),
    doc_integrity         TEXT NOT NULL CHECK (doc_integrity IN (
                              'HOMOLOGATED_OK', 'CONFLICT_DETECTED', 'UNSUPPORTED_LAYOUT', 'ENCRYPTED_LOCKED', 'MALFORMED'
                          )),
    external_confirmation TEXT NOT NULL CHECK (external_confirmation IN (
                              'BANK_CONFIRMED', 'BENEFICIARY_UNVERIFIED', 'BENEFICIARY_MISMATCH',
                              'PORTAL_VERIFY_REQUIRED', 'NOT_APPLICABLE'
                          )),
    human_authorization   TEXT NOT NULL CHECK (human_authorization IN (
                              'PENDING', 'APPROVED_BOUND', 'REJECTED', 'EXPIRED'
                          )),
    evidence_json         TEXT NOT NULL,
    assessed_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mail_extracted_docs (
    doc_id              TEXT PRIMARY KEY,
    profile_id          TEXT NOT NULL REFERENCES contexts(id),
    message_pk          TEXT NOT NULL REFERENCES mail_messages(message_pk),
    attachment_pk       TEXT REFERENCES mail_attachments(attachment_pk),
    doc_type            TEXT NOT NULL CHECK (doc_type IN (
                            'NFE_XML', 'NFCE_XML', 'BOLETO', 'PIX_BRCODE', 'SINACOR', 'DTE_NOTICE', 'TRIAGE_MANUAL'
                        )),
    business_key        TEXT,
    issuer_cnpj         TEXT,
    beneficiary_cnpj    TEXT,
    amount_cents        INTEGER CHECK (amount_cents IS NULL OR typeof(amount_cents) = 'integer'),
    due_date            TEXT,
    recommended_action  TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    UNIQUE (doc_id, profile_id),
    FOREIGN KEY (message_pk, profile_id) REFERENCES mail_messages(message_pk, profile_id),
    FOREIGN KEY (attachment_pk, message_pk, profile_id) REFERENCES mail_attachments(attachment_pk, message_pk, profile_id)
);

CREATE INDEX IF NOT EXISTS idx_extracted_bkey ON mail_extracted_docs(profile_id, business_key);

CREATE TABLE IF NOT EXISTS mail_doc_conflicts (
    conflict_id         TEXT PRIMARY KEY,
    profile_id          TEXT NOT NULL REFERENCES contexts(id),
    business_key        TEXT NOT NULL,
    existing_doc_id     TEXT NOT NULL REFERENCES mail_extracted_docs(doc_id),
    incoming_doc_id     TEXT NOT NULL REFERENCES mail_extracted_docs(doc_id),
    diff_summary_json   TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('OPEN', 'RESOLVED_KEEP_EXISTING', 'RESOLVED_KEEP_INCOMING', 'DISMISSED')),
    resolved_by         TEXT,
    created_at          TEXT NOT NULL,
    resolved_at         TEXT,
    FOREIGN KEY (existing_doc_id, profile_id) REFERENCES mail_extracted_docs(doc_id, profile_id),
    FOREIGN KEY (incoming_doc_id, profile_id) REFERENCES mail_extracted_docs(doc_id, profile_id)
);

CREATE TABLE IF NOT EXISTS mail_suppression_rules (
    rule_id             TEXT PRIMARY KEY,
    profile_id          TEXT NOT NULL REFERENCES contexts(id),
    match_type          TEXT NOT NULL CHECK (match_type IN ('SENDER_EXACT', 'DOMAIN', 'LIST_ID')),
    match_value         TEXT NOT NULL,
    reason              TEXT,
    created_at          TEXT NOT NULL,
    UNIQUE (profile_id, match_type, match_value)
);

CREATE TABLE IF NOT EXISTS mail_outbox (
    outbox_id           TEXT PRIMARY KEY,
    account_id          TEXT NOT NULL REFERENCES mail_accounts(account_id),
    profile_id          TEXT NOT NULL REFERENCES contexts(id),
    recipients_json     TEXT NOT NULL,
    subject             TEXT NOT NULL,
    body_sha256         TEXT NOT NULL,
    attachments_json    TEXT NOT NULL,
    canonical_hash      TEXT NOT NULL,
    confirm_token_hash  TEXT,
    dlp_status          TEXT NOT NULL CHECK (dlp_status IN ('PASS', 'BLOCKED_PROFILE_BOUNDARY', 'BLOCKED_SENSITIVE')),
    state               TEXT NOT NULL CHECK (state IN (
                            'draft', 'manual_only', 'dispatching', 'accepted', 'confirmed-in-sent', 'outcome-unknown', 'aborted'
                        )),
    provider_send_id    TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    FOREIGN KEY (account_id, profile_id) REFERENCES mail_accounts(account_id, profile_id)
);

CREATE TABLE IF NOT EXISTS mail_audit_events (
    audit_id      TEXT PRIMARY KEY,
    profile_id    TEXT NOT NULL REFERENCES contexts(id),
    entity_type   TEXT NOT NULL,
    entity_id     TEXT NOT NULL,
    action        TEXT NOT NULL,
    actor         TEXT NOT NULL CHECK (actor IN ('system', 'human', 'agent')),
    details_json  TEXT NOT NULL,
    occurred_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mail_audit_entity ON mail_audit_events(profile_id, entity_type, entity_id, occurred_at);

CREATE TABLE IF NOT EXISTS mail_beneficiaries (
    beneficiary_id TEXT PRIMARY KEY,
    profile_id     TEXT NOT NULL REFERENCES contexts(id),
    name           TEXT NOT NULL,
    cnpj_cpf       TEXT NOT NULL,
    bank_code      TEXT,
    branch         TEXT,
    account_number TEXT,
    pix_key        TEXT,
    updated_by     TEXT NOT NULL DEFAULT 'human',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    UNIQUE (profile_id, cnpj_cpf)
);

CREATE TABLE IF NOT EXISTS mail_external_bank_refs (
    bank_ref_id           TEXT PRIMARY KEY,
    profile_id            TEXT NOT NULL REFERENCES contexts(id),
    doc_id                TEXT NOT NULL REFERENCES mail_extracted_docs(doc_id),
    bank_ref              TEXT NOT NULL,
    bank_beneficiary_cnpj TEXT,
    bank_beneficiary_name TEXT,
    bank_amount_cents     INTEGER CHECK (bank_amount_cents IS NULL OR typeof(bank_amount_cents) = 'integer'),
    verified_at           TEXT NOT NULL,
    FOREIGN KEY (doc_id, profile_id) REFERENCES mail_extracted_docs(doc_id, profile_id)
);
