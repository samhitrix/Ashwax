-- Migration 100: stale-SUBMITTED sweep skips EVERY paper CNC (swing) entry, not just
-- flat_resistance_breakout (migration 094).
--
-- Swing entries rest SUBMITTED overnight (16:15 AMO) or from pre-market until the open.
-- 094 exempted one strategy only, so the 15-minute startup sweep still killed the
-- others on any evening restart (llm_swing_agent lost 4 entries, earlier / 12-04).
-- Paper CNC rows are now expired by the orchestrator instead, at the close of the
-- session the order was valid for (_reseed_pending_entries). Intraday (MIS) rows are
-- swept exactly as before.

CREATE OR REPLACE FUNCTION cleanup_stale_submitted_paper_trades(
    stale_after_minutes INT DEFAULT 15
)
RETURNS INT
LANGUAGE plpgsql
AS $$
DECLARE
    _count INT;
BEGIN
    UPDATE paper_trades
       SET order_state  = 'TIMED_OUT',
           exit_reason  = 'STALE_SUBMITTED',
           updated_at   = NOW()
     WHERE order_state  = 'SUBMITTED'
       AND entry_timestamp < NOW() - (stale_after_minutes || ' minutes')::INTERVAL
       AND UPPER(COALESCE(product, '')) NOT IN ('CNC', 'DELIVERY');

    GET DIAGNOSTICS _count = ROW_COUNT;

    IF _count > 0 THEN
        RAISE NOTICE 'cleanup_stale_submitted: marked % rows TIMED_OUT', _count;
    END IF;

    RETURN _count;
END;
$$;
