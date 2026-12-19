"""Seller desk BOOK level tracker (record only, never orders) -- config options_trading.desk_book_levels.

Per mode, the desk's multi-day (carry) positions are one book: open P&L now vs levels (% of their combined max
profit, |entry_premium|, the yardstick of credit_profit_target_pct). Records the book's peak and the time each
level is first reached, for the Options tab P&L bar (same reading as the intraday book's levels). The state belongs
to one SET of open positions: when a position opens or closes, the levels are measured against a different max
profit, so the state starts over. Stored in DB table options_desk_book_levels (migration 099).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any


def parse_levels(raw: dict[str, Any] | None) -> list[float]:
    """Levels in % of max profit, ascending; [] when disabled or invalid (a typo never becomes behaviour)."""
    if not raw or not raw.get("enabled", False):
        return []
    try:
        levels = sorted({float(x) for x in raw.get("levels_pct_of_max_profit") or []})
    except (TypeError, ValueError):
        return []
    return [x for x in levels if 0 < x <= 100]


def level_key(level: float) -> str:
    return f"{level:g}"


def step(
    state: dict[str, Any],
    ids: list[str],
    mtm: float,
    max_profit: float,
    now: datetime,
    levels: list[float],
) -> bool:
    """Advance one book's state with this sweep's open P&L. Pure: no IO, no orders.

    Args:
        state: the book's state dict (mutated): ids, mtm, max_profit, peak, touches {level: iso time}, at.
        ids: ids of the book's open positions now.
        mtm: their open P&L now (rupees).
        max_profit: their combined max profit (rupees).
        now: sweep time.
        levels: from parse_levels.

    Returns:
        True when a level was reached for the first time, or the position set changed.
    """
    key = sorted(ids)
    changed = state.get("ids") != key
    if changed:
        state.clear()
        state.update(ids=key, peak=mtm, touches={})
    state.update(mtm=round(mtm, 2), max_profit=round(max_profit, 2), at=now.isoformat())
    state["peak"] = round(max(float(state.get("peak", mtm)), mtm), 2)
    touches: dict[str, str] = state.setdefault("touches", {})
    for lvl in levels:
        k = level_key(lvl)
        if k not in touches and max_profit > 0 and state["peak"] >= lvl / 100.0 * max_profit:
            touches[k] = now.isoformat()
            changed = True
    return changed
