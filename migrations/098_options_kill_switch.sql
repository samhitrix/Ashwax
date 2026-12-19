-- Migration 098: OPTIONS KILL SWITCH (src/options/options_kill_switch.py).
--
-- earlier: operator asked for one confirmed button that closes the agent's options positions (selectable,
-- scope paper / live / all) and blocks new options entries until "Resume" or 00:00 IST. The API (separate
-- process) inserts one row per press; the orchestrator's options loop reads it, closes the selected positions
-- through SellerDesk._close_position and writes progress back. manual_order_actions is NOT reused: every equity
-- stack drains that table and would mark an options row FAILED.
--
-- Entry block for a mode is active while a row has block_day = today (IST), resumed_at IS NULL and a scope that
-- covers the mode -- the midnight auto-resume is the day comparison itself (no timer; survives restarts).

CREATE TABLE IF NOT EXISTS options_kill_switch (
    id BIGSERIAL PRIMARY KEY,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    scope TEXT NOT NULL CHECK (scope IN ('paper', 'live', 'all')),
    position_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    block_day DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'RUNNING', 'DONE')),
    result JSONB NOT NULL DEFAULT '{}'::jsonb,
    resumed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_options_kill_switch_day ON options_kill_switch (block_day);
