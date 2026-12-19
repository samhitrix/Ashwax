-- Migration 103: watcher fix requests (the queue between the watcher or dashboard and the engine)
-- Additive and idempotent: every statement uses IF NOT EXISTS, no existing row is touched.

-- incident_id is runtime_incidents.id (BIGSERIAL, so BIGINT). No foreign key: a request is
-- history and must survive whatever happens to its incident row.
CREATE TABLE IF NOT EXISTS watcher_fix_requests (
    id                  BIGSERIAL   PRIMARY KEY,
    incident_id         BIGINT      NOT NULL,
    action              TEXT        NOT NULL,
    requested_by        TEXT        NOT NULL CHECK (requested_by IN ('watcher', 'dashboard')),
    status              TEXT        NOT NULL DEFAULT 'PENDING'
                        CHECK (status IN ('PENDING', 'RUNNING', 'DONE', 'FAILED', 'REFUSED')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at         TIMESTAMPTZ,
    result              TEXT,
    outcome_notified_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_watcher_fix_requests_status
    ON watcher_fix_requests (status, created_at);
