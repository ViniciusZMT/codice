-- 017: Scope new private presets; retain legacy rows without inferring ownership.
ALTER TABLE lens_presets ADD COLUMN context_id TEXT REFERENCES contexts(id);

CREATE INDEX IF NOT EXISTS idx_lens_presets_context ON lens_presets (context_id, is_custom);
