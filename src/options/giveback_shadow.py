"""Multi-day giveback SHADOW (log only, never orders) -- config options_trading.giveback_shadow_multiday.

Question it answers with real data: on the seller desk's multi-day positions (spreads / condors, NOT the intraday
short-premium book), would "exit once the open profit gives back X% of its peak" have beaten holding to the
desk's normal exit, after exit cost?

Rule (arm, giveback): armed once the position's peak open profit >= arm% of its max potential profit (the same
yardstick as the desk's credit_profit_target_pct: |entry_premium|); fires the FIRST time open P&L <= peak x
(1 - giveback%). A fire is only recorded -- {at, peak, pnl, exit_cost_est} -- in the position's legs meta under
"giveback_shadow" by the caller. exit_cost_est prices closing every open leg as a stop fill with the paper model
(src/options/paper_slippage.py, stop=True), so the comparison is not flattered by a free exit. Evaluated on the
desk's 5-minute sweep, so touches are 5-minute granular.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from src.options.paper_slippage import adverse_slippage

META_KEY = "giveback_shadow"


def parse_rules(raw: dict[str, Any] | None) -> list[tuple[float, float]]:
    """(arm %, giveback %) pairs; [] when disabled or invalid (a typo must never become behaviour)."""
    if not raw or not raw.get("enabled", False):
        return []
    try:
        arms = [float(a) for a in raw.get("arm_pct_of_max_profit") or []]
        gbs = [float(g) for g in raw.get("giveback_pct_of_peak") or []]
    except (TypeError, ValueError):
        return []
    return [(a, g) for a in arms for g in gbs if 0 < a <= 100 and 0 < g < 100]


def rule_key(arm: float, gb: float) -> str:
    return f"{arm:g}/{gb:g}"


def evaluate(
    pos: Any,
    unrealized: float,
    prices: dict[str, float],
    now: datetime,
    rules: list[tuple[float, float]],
) -> dict[str, dict[str, Any]]:
    """New rule touches for this position (rules already recorded are skipped). Pure: no IO, no orders."""
    peak = pos.peak_unrealized_pnl
    max_potential = abs(float(pos.entry_premium or 0.0))
    if not rules or peak is None or peak <= 0 or max_potential <= 0:
        return {}
    done = (pos.meta or {}).get(META_KEY) or {}
    legs = pos.protection_legs + pos.income_legs
    out: dict[str, dict[str, Any]] = {}
    for arm, gb in rules:
        key = rule_key(arm, gb)
        if key in done:
            continue
        if peak >= arm / 100.0 * max_potential and unrealized <= peak * (1.0 - gb / 100.0):
            cost = sum(
                adverse_slippage(prices.get(leg.tradingsymbol, 0.0), stop=True) * leg.quantity
                for leg in legs
            )
            out[key] = {
                "at": now.isoformat(timespec="minutes"),
                "peak": round(float(peak), 2),
                "pnl": round(float(unrealized), 2),
                "exit_cost_est": round(cost, 2),
            }
    return out
