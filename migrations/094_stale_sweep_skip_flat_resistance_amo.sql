-- Migration 094: stale-SUBMITTED sweep skips flat_resistance_breakout overnight AMOs
--
-- flat_resistance_breakout (paper) places CNC entries as AMOs at the 16:00 scan; they
-- legitimately rest SUBMITTED until the next session's open. The 15-minute sweep from
-- migration 048 runs at every startup, so any evening/weekend restart marked them
-- TIMED_OUT before the market ever opened (both of its approved orders died this way,
-- 2026-11). Those rows are now expired by the orchestrator instead, at the close of the
-- session the AMO was valid for (_reseed_pending_entries). Every other row is swept
-- exactly as before.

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
       AND NOT (
            strategy_name = 'flat_resistance_breakout'
            AND UPPER(COALESCE(product, '')) IN ('CNC', 'DELIVERY')
       );

    GET DIAGNOSTICS _count = ROW_COUNT;

    IF _count > 0 THEN
        RAISE NOTICE 'cleanup_stale_submitted: marked % rows TIMED_OUT', _count;
    END IF;

    RETURN _count;
END;
$$;
