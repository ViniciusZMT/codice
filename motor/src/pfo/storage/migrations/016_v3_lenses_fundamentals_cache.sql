-- 016: public fundamentals metadata and opt-in analytical reference parameters.
CREATE TABLE IF NOT EXISTS asset_fundamentals_cache (
    instrument_id TEXT NOT NULL REFERENCES instruments(id),
    metrics_json TEXT NOT NULL,
    source_name TEXT NOT NULL CHECK (TRIM(source_name) != ''),
    source_url TEXT NOT NULL CHECK (TRIM(source_url) != ''),
    fetched_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    anomaly_status TEXT NOT NULL CHECK (anomaly_status IN ('OK', 'ANOMALY_CHECK_REQUIRED')),
    PRIMARY KEY (instrument_id, fetched_at)
);

CREATE TABLE IF NOT EXISTS lens_presets (
    id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    methodology_type TEXT NOT NULL CHECK (methodology_type IN ('BAZIN', 'ARCA', 'GRAHAM', 'BOGLE', 'DALIO', 'CUSTOM')),
    params_json TEXT NOT NULL,
    is_custom INTEGER NOT NULL DEFAULT 0 CHECK (is_custom IN (0, 1)),
    updated_at TEXT NOT NULL
);

INSERT OR IGNORE INTO lens_presets (id, name, methodology_type, params_json, is_custom, updated_at) VALUES
    ('bazin', 'Bazin/Barsi', 'BAZIN', '{"target_yield_decimal":"0.06"}', 0, '2026-12-03T00:00:00Z'),
    ('arca', 'ARCA', 'ARCA', '{"reference_weights_pct":{"ACOES_BR":"25","REAL_ESTATE":"25","CAIXA_RF":"25","INTERNACIONAL":"25"}}', 0, '2026-12-03T00:00:00Z'),
    ('graham', 'Graham', 'GRAHAM', '{}', 0, '2026-12-03T00:00:00Z'),
    ('bogle', 'Bogleheads', 'BOGLE', '{}', 0, '2026-12-03T00:00:00Z'),
    ('dalio', 'Exposição macro (Dalio)', 'DALIO', '{"reference_weights_pct":{"CRESCIMENTO_ALTA_INFLACAO_ALTA":"25","CRESCIMENTO_ALTA_INFLACAO_BAIXA":"25","CRESCIMENTO_BAIXA_INFLACAO_ALTA":"25","CRESCIMENTO_BAIXA_INFLACAO_BAIXA":"25"}}', 0, '2026-12-03T00:00:00Z');
