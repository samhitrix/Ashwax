-- Migration 104: EXIT WHAT-IF RECORDER (src/analytics/exit_counterfactual.py).
--
-- operator asked to record, for every early exit, what the same legs / shares would have made had the
-- exit not fired, so exit rules can be judged on data later. One row per EXIT EVENT (a leg stop, a whole-structure
-- close, an equity exit). A tracker marks the held legs with one batched LTP call every ~5 min in the first
-- session and once a day after, until horizon_end, then fills the verdict. Record only: nothing here ever places an
-- order or changes an exit.

CREATE TABLE IF NOT EXISTS exit_counterfactuals (
    event_id      TEXT PRIMARY KEY,
    kind          TEXT NOT NULL CHECK (kind IN ('OPTIONS', 'EQUITY')),
    position_id   TEXT NOT NULL,
    strategy      TEXT NOT NULL DEFAULT '',
    is_paper      BOOLEAN NOT NULL,
    reason        TEXT NOT NULL,
    exited_at     TIMESTAMPTZ NOT NULL,
    horizon_end   TIMESTAMPTZ NOT NULL,
    legs          JSONB NOT NULL,
    exit_pnl      NUMERIC NOT NULL,
    context       JSONB NOT NULL DEFAULT '{}'::jsonb,
    series        JSONB NOT NULL DEFAULT '[]'::jsonb,
    status        TEXT NOT NULL DEFAULT 'TRACKING' CHECK (status IN ('TRACKING', 'DONE')),
    hold_pnl_end  NUMERIC,
    hold_best     NUMERIC,
    hold_worst    NUMERIC,
    delta_vs_exit NUMERIC,
    verdict       TEXT CHECK (verdict IN ('SAVED', 'COST', 'NEUTRAL', 'NO_DATA')),
    finalized_at  TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_exit_counterfactuals_status ON exit_counterfactuals (status);
CREATE INDEX IF NOT EXISTS idx_exit_counterfactuals_exited ON exit_counterfactuals (exited_at);
