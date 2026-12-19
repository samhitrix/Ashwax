"""Live losing-run halt (risk.json live_loss_halt) and the paper losing-week warning.

The halt judges LIVE money only. Paper P&L is evidence, not capital, so it only
raises a dashboard warning -- halting paper would stop the data that tells us
whether a losing run is real.
"""

from __future__ import annotations

from datetime import date
from typing import Any


def live_loss_halted(enabled: bool, live_pnl: float, equity: float, max_loss_pct: float) -> bool:
    """True when new live entries must be refused.

    Args:
        enabled: risk.json live_loss_halt.enabled (the master switch).
        live_pnl: net realized P&L of closed live trades in the lookback window.
        equity: current account equity in rupees.
        max_loss_pct: loss limit as % of equity.

    Returns:
        False when switched off; True (fail closed) when equity is unknown.
    """
    if not enabled:
        return False
    if equity <= 0:
        return True
    return live_pnl <= -equity * max_loss_pct / 100.0


def weekly_streak(trades: list[dict[str, Any]]) -> tuple[dict[str, float], int]:
    """Net P&L per ISO week and the count of consecutive losing weeks, newest first.

    Weeks with no closed trade are absent, not counted as flat.
    """
    weekly: dict[str, float] = {}
    for t in trades:
        try:
            d = date.fromisoformat(str(t.get("exit_ts", ""))[:10]).isocalendar()
        except ValueError:
            continue
        key = f"{d.year}-W{d.week:02d}"
        weekly[key] = weekly.get(key, 0.0) + float(t.get("net_pnl") or 0.0)
    streak = 0
    for wk in sorted(weekly, reverse=True):
        if weekly[wk] >= 0:
            break
        streak += 1
    return weekly, streak
