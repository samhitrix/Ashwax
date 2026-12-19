-- Migration 101: watcher schema (incident columns, loop_status, check runs, watcher state)
-- Additive and idempotent: every statement uses IF NOT EXISTS, no existing row is touched.

-- runtime_incidents lifecycle values are now OPEN | RESOLVED | NOT_A_BUG (no CHECK, as in 013).
ALTER TABLE runtime_incidents
    ADD COLUMN IF NOT EXISTS source          TEXT        NOT NULL DEFAULT 'engine',
    ADD COLUMN IF NOT EXISTS mode            TEXT,
    ADD COLUMN IF NOT EXISTS last_seen       TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS occurrences     INT         NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS evidence        JSONB,
    ADD COLUMN IF NOT EXISTS investigation   JSONB,
    ADD COLUMN IF NOT EXISTS absent_runs     INT         NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS notified_at     TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS acknowledged_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS mute_reason     TEXT,
    ADD COLUMN IF NOT EXISTS muted_until     TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_incidents_source_open
    ON runtime_incidents (source, invariant_id)
    WHERE lifecycle = 'OPEN';

-- One row per engine loop; state is RUNNING | EXITED | CRASHED.
CREATE TABLE IF NOT EXISTS loop_status (
    loop_name       TEXT        PRIMARY KEY,
    state           TEXT        NOT NULL,
    started_at      TIMESTAMPTZ,
    last_tick       TIMESTAMPTZ,
    ticks           BIGINT      NOT NULL DEFAULT 0,
    last_error      TEXT,
    last_error_at   TIMESTAMPTZ,
    exited_at       TIMESTAMPTZ,
    pid             INT,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One row per watcher check; status is OK | FINDING | UNKNOWN.
CREATE TABLE IF NOT EXISTS watcher_check_runs (
    check_id    TEXT        PRIMARY KEY,
    grp         TEXT        NOT NULL,
    status      TEXT        NOT NULL,
    last_run    TIMESTAMPTZ NOT NULL,
    duration_ms INT,
    findings    INT         NOT NULL DEFAULT 0,
    detail      TEXT
);

-- Small key/value store for watcher bookkeeping (digest dates, cursors).
CREATE TABLE IF NOT EXISTS watcher_state (
    key         TEXT        PRIMARY KEY,
    value       TEXT        NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
