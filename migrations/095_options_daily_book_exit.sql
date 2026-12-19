-- Migration 095: options daily book profit exit state + minute samples (OPTIONS ONLY).
--
-- src/options/options_daily_book_exit.py kept its per-day state (peak margin, level touches, target hit,
-- live exit/entry block) and once-a-minute book MTM samples in files under the research data folder A deleted folder
-- would lose a live "exited, block new entries today" decision and the research data, so the DB is now the
-- store (DB = source of truth for state). One row per (day, book); book = 'paper' | 'live'.

CREATE TABLE IF NOT EXISTS options_daily_book_exit (
    day DATE NOT NULL,
    book TEXT NOT NULL CHECK (book IN ('paper', 'live')),
    peak_margin NUMERIC(14, 2) NOT NULL DEFAULT 0,
    touches JSONB NOT NULL DEFAULT '{}'::jsonb,
    target_hit JSONB,
    exited BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (day, book)
);

CREATE TABLE IF NOT EXISTS options_daily_book_exit_samples (
    ts TIMESTAMPTZ NOT NULL,
    book TEXT NOT NULL CHECK (book IN ('paper', 'live')),
    mtm NUMERIC(14, 2) NOT NULL,
    margin_base NUMERIC(14, 2) NOT NULL,
    open_positions INTEGER NOT NULL,
    PRIMARY KEY (ts, book)
);
