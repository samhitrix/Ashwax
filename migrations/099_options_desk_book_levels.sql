-- Migration 099: seller desk book level tracker (OPTIONS ONLY, display/record only -- never orders).
--
-- src/options/desk_book_levels.py: per mode, the open P&L of all the desk's multi-day (carry) positions vs levels
-- of their combined max profit (config options_trading.desk_book_levels). Records the book's peak and the time each
-- level was first reached; resets when the set of open positions changes. Read by the Options tab P&L bar.
-- One row per book; state = {ids, mtm, max_profit, peak, touches {level: iso time}, at}.

CREATE TABLE IF NOT EXISTS options_desk_book_levels (
    book TEXT PRIMARY KEY CHECK (book IN ('paper', 'live')),
    state JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
