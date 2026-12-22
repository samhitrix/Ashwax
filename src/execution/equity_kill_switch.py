"""EQUITY KILL SWITCH -- operator-pressed market exit of ticked open intraday + swing positions (paper and live).

The dashboard posts the ticked trade ids; each becomes a ``manual_order_actions`` MARKET_EXIT row, the same
command channel as the per-order Market Exit button. The orchestrator's monitor loop (``_process_manual_order_actions``)
executes it through ``OrderMonitor.force_exit`` -- for a live position that cancels the resting stop/target and proves
it before sending the exit order. Close only: it never pauses entries (operator decision).

Only OPEN trades the agent itself opened can be closed; anything else (a broker position the agent did not open, an
already closed trade) is refused, so the button can never touch the operator's own positions.
"""

from __future__ import annotations

from typing import Any

CONFIRM_TEXT = "EXIT"


def validate_request(
    trade_ids: Any, confirm: Any, open_ids: set[str], *, in_session: bool
) -> list[str]:
    """Return the de-duplicated ids to close, or raise ValueError with the reason shown to the operator.

    ``open_ids`` = every open agent trade id (``trades`` + ``paper_trades``). ``in_session`` = the equity market is
    in its regular session; outside it a market exit cannot fill, so the press is refused instead of left to fail.
    """
    if confirm != CONFIRM_TEXT:
        raise ValueError(f'confirmation text must be exactly "{CONFIRM_TEXT}"')
    if not isinstance(trade_ids, list) or not all(isinstance(t, str) and t for t in trade_ids):
        raise ValueError("tradeIds must be a list of trade ids")
    ids = list(dict.fromkeys(trade_ids))
    if not ids:
        raise ValueError("nothing ticked: tick at least one position")
    bad = [t for t in ids if t not in open_ids]
    if bad:
        raise ValueError(f"not an open agent position: {', '.join(bad)}")
    if not in_session:
        raise ValueError("equity market is closed: a market exit cannot fill now")
    return ids
