-- Migration 096: seller desk "why no trade" status per day / underlying / book (NRML desk only).
--
-- earlier: the desk refused NIFTY 66 cycles in a row (sizing) and the reason lived only in the log file,
-- so the operator saw nothing. The orchestrator's SellerDesk upserts one row per cycle outcome; the API
-- (separate process) reads it for the Options tab. One row per (day, underlying, book).

CREATE TABLE IF NOT EXISTS options_desk_status (
    day DATE NOT NULL,
    underlying TEXT NOT NULL,
    book TEXT NOT NULL CHECK (book IN ('paper', 'live')),
    refused_cycles INTEGER NOT NULL DEFAULT 0,
    first_refused_at TIMESTAMPTZ,
    last_reason TEXT,
    last_at TIMESTAMPTZ,
    last_entry_at TIMESTAMPTZ,
    alerted BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (day, underlying, book)
);
