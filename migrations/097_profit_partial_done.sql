-- Migration 097: separate "profit-taking partial taken" from "some partial was sold".
--
-- The swing/intraday exit tracker is rebuilt on restart and used partial_pnl_booked != 0 to mean the
-- strategy's R-based profit partial already fired. A Friday / pre-holiday gap-risk trim also sells part of
-- a position through book_partial(), so after any restart the profit partial read ALREADY_DONE and never
-- fired. Only the profit path sets this flag now; risk trims leave it FALSE.
--
-- Default FALSE for existing rows: open positions whose only partials were gap-risk trims get their
-- profit partial re-armed (the intended behaviour).

ALTER TABLE trades       ADD COLUMN IF NOT EXISTS profit_partial_done BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS profit_partial_done BOOLEAN NOT NULL DEFAULT FALSE;
