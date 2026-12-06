-- 019_assistant_v5.sql: context-scoped agenda and assistant preferences (T-058).

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS agenda_events (
    id                TEXT PRIMARY KEY,
    context_id        TEXT NOT NULL REFERENCES contexts(id),
    title             TEXT NOT NULL,
    start_at          TEXT NOT NULL, -- ISO-8601 with offset
    end_at            TEXT NOT NULL, -- ISO-8601 with offset
    location_type     TEXT NOT NULL CHECK (location_type IN ('ONLINE', 'PRESENCIAL', 'INDETERMINADO')),
    buffer_before_min INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(buffer_before_min) = 'integer' AND buffer_before_min >= 0),
    buffer_after_min  INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(buffer_after_min) = 'integer' AND buffer_after_min >= 0),
    status            TEXT NOT NULL CHECK (status IN ('CONFIRMED', 'TENTATIVE', 'CANCELLED')),
    source            TEXT NOT NULL CHECK (source IN ('LOCAL', 'EXTERNAL_SHADOW')),
    external_ref      TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agenda_ctx_window
    ON agenda_events (context_id, status, start_at, end_at);

CREATE TABLE IF NOT EXISTS assistant_preferences (
    context_id             TEXT PRIMARY KEY REFERENCES contexts(id),
    default_duration_min   INTEGER NOT NULL DEFAULT 60
        CHECK (typeof(default_duration_min) = 'integer' AND default_duration_min > 0),
    buffer_online_min      INTEGER NOT NULL DEFAULT 15
        CHECK (typeof(buffer_online_min) = 'integer' AND buffer_online_min >= 0),
    buffer_presencial_min  INTEGER NOT NULL DEFAULT 45
        CHECK (typeof(buffer_presencial_min) = 'integer' AND buffer_presencial_min >= 0),
    workday_start          TEXT NOT NULL DEFAULT '08:00',
    workday_end            TEXT NOT NULL DEFAULT '19:00',
    briefing_horizon_days  INTEGER NOT NULL DEFAULT 1
        CHECK (typeof(briefing_horizon_days) = 'integer' AND briefing_horizon_days >= 1),
    updated_at             TEXT NOT NULL
);
