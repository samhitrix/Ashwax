-- Migration 102 (101 is taken by the watcher work): OPTIONS KILL SWITCH "pause new entries" becomes optional.
--
-- earlier: operator asked for a "Pause" tick box on the kill switch -- ticked = close the
-- selected positions AND pause new options entries of their mode (the old behaviour); unticked =
-- close only, strategies keep trading. A row with pause_entries = FALSE never blocks entries and
-- is never listed for RESUME. Existing rows keep pausing (DEFAULT TRUE).

ALTER TABLE options_kill_switch
    ADD COLUMN IF NOT EXISTS pause_entries BOOLEAN NOT NULL DEFAULT TRUE;
