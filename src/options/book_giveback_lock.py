"""Intraday options book PROFIT-LOCK SHADOW (log only, never orders) -- config
options_trading.options_daily_book_profit_exit.giveback_lock_shadow.

Question it answers with real data (operator: the book can reach a good MTM in a day and give it
back): would "lock the day once the book has given back X% of its peak" have beaten holding, after exit cost?

Rule (arm, giveback): armed once the day's peak book MTM >= arm% of the book's peak margin so far (the same
base as the daily profit-exit target); fires the FIRST time book MTM <= peak x (1 - giveback%). A fire is only
recorded -- {armed_at, at, peak, mtm, exit_cost_est} -- inside the book's options_daily_book_exit.touches under
"giveback"; options_daily_book_exit.check() calls step() each tick. exit_cost_est prices closing every open leg
as a stop fill with the paper model, so the comparison is not flattered by a free exit. A real lock would also
stop new entries for the day, so the result is compared with the whole day's book P&L.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

STATE_KEY = "giveback"


def parse_rules(raw: dict[str, Any] | None) -> list[tuple[float, float]]:
    """(arm % of margin, giveback % of peak) pairs; [] when disabled or invalid (a typo never becomes behaviour)."""
    if not raw or not raw.get("enabled", False):
        return []
    try:
        arms = [float(a) for a in raw.get("arm_pct_of_margin") or []]
        gbs = [float(g) for g in raw.get("giveback_pct_of_peak") or []]
    except (TypeError, ValueError):
        return []
    return [(a, g) for a in arms for g in gbs if 0 < a <= 10 and 0 < g < 100]


def rule_key(arm: float, gb: float) -> str:
    return f"{arm:g}/{gb:g}"


def step(
    state: dict[str, Any],
    mtm: float,
    base: float,
    exit_cost: float,
    now: datetime,
    rules: list[tuple[float, float]],
) -> list[str]:
    """Advance one book's lock state with this tick's book MTM. Pure: no IO, no orders.

    Args:
        state: the book's ``touches[STATE_KEY]`` dict (mutated): peak, armed {rule: at}, fired {rule: {...}}.
        mtm: book MTM now (open + booked today).
        base: the book's peak margin so far.
        exit_cost: estimated cost of closing every open leg now (stop-fill model).
        now: tick time.
        rules: from parse_rules.

    Returns:
        Keys of the rules that fired on this tick.
    """
    if not rules or base <= 0:
        return []
    state["peak"] = max(float(state.get("peak", mtm)), mtm)
    peak = state["peak"]
    armed: dict[str, str] = state.setdefault("armed", {})
    fired: dict[str, dict[str, Any]] = state.setdefault("fired", {})
    hhmmss = f"{now:%H:%M:%S}"
    new: list[str] = []
    for arm, gb in rules:
        key = rule_key(arm, gb)
        if key in fired:
            continue
        if key not in armed:
            if peak < arm / 100.0 * base:
                continue
            armed[key] = hhmmss
        if mtm <= peak * (1.0 - gb / 100.0):
            fired[key] = {
                "armed_at": armed[key],
                "at": hhmmss,
                "peak": round(peak, 2),
                "mtm": round(mtm, 2),
                "exit_cost_est": round(exit_cost, 2),
            }
            new.append(key)
    return new


def lock_vs_hold(fire: dict[str, Any], day_pnl: float) -> float:
    """Rupees the lock would have kept over holding the day: (MTM at fire - exit cost) - actual day P&L."""
    return float(fire["mtm"]) - float(fire.get("exit_cost_est") or 0.0) - day_pnl
