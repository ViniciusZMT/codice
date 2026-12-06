-- 009_agenda.sql: Calendar events and idempotent external calendar sync (FR-028, FR-029, BR-022, BR-023)

CREATE TABLE IF NOT EXISTS calendar_events (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL REFERENCES contexts(id),
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    timezone TEXT NOT NULL,
    recurrence_rule TEXT NULL,
    attendees_json TEXT NOT NULL DEFAULT '[]',
    location TEXT NOT NULL DEFAULT '',
    alert_minutes_before INTEGER NOT NULL DEFAULT 30 CHECK (alert_minutes_before >= 0),
    external_calendar_id TEXT NULL,
    external_event_id TEXT NULL,
    sync_hash TEXT NOT NULL,
    sync_status TEXT NOT NULL DEFAULT 'PENDENTE_SYNC' CHECK (sync_status IN ('PENDENTE_SYNC', 'SINCRONIZADO', 'ERRO_SYNC')),
    last_synced_at TEXT NULL,
    source_type TEXT NULL CHECK (source_type IS NULL OR source_type IN ('BILL', 'INVOICE', 'LOAN', 'DEFICIT', 'EMAIL')),
    source_id TEXT NULL,
    deleted_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_cal_external
    ON calendar_events (external_calendar_id, external_event_id)
    WHERE external_calendar_id IS NOT NULL AND external_event_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_cal_range
    ON calendar_events (start_at, end_at, deleted_at);

CREATE INDEX IF NOT EXISTS idx_cal_source
    ON calendar_events (source_type, source_id);
