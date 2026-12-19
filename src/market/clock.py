"""
src/market/clock.py — what the dashboard header clock shows right now.

Exchange facts only (pre-open, equity session, F&O session, holidays), taken from
config/market_hours.json and the holiday list. Engine cutoffs (last entry, MIS
square-off) are deliberately not here (operator decision).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from src.market import calendar, sessions

_IST = ZoneInfo("Asia/Kolkata")


def _next_trading_day(after: date) -> date:
    day = after + timedelta(days=1)
    while not calendar.is_trading_day(day):
        day += timedelta(days=1)
    return day


def market_clock(now: datetime) -> dict[str, Any]:
    """Market state and the next exchange event.

    Args:
        now: Timezone-aware moment (any zone; converted to IST).

    Returns:
        ``status`` (PRE-OPEN | OPEN | F&O ONLY | CLOSED | HOLIDAY), ``next_label``,
        ``next_at`` (ISO, IST) and ``equity_open``.
    """
    now = now.astimezone(_IST)
    today, clock = now.date(), now.time()

    def state(status: str, label: str, at: time, day: date = today) -> dict[str, Any]:
        return {
            "status": status,
            "next_label": label,
            "next_at": datetime.combine(day, at, _IST).isoformat(),
            "equity_open": status == "OPEN",
        }

    equity_open = sessions.regular_open("nse_equity")
    if calendar.is_trading_day(today):
        start, order_close = sessions.pre_open("nse_equity")
        equity_close = sessions.regular_close("nse_equity")
        fo_close = sessions.regular_close("nse_fo")
        if clock < start:
            return state("CLOSED", "opens", equity_open)
        if clock < order_close:
            return state("PRE-OPEN", "orders close", order_close)
        if clock < equity_open:
            return state("PRE-OPEN", "opens", equity_open)
        if clock < equity_close:
            return state("OPEN", "equity closes", equity_close)
        if clock < fo_close:
            return state("F&O ONLY", "F&O closes", fo_close)

    status = "HOLIDAY" if calendar.is_holiday(today) else "CLOSED"
    return state(status, "opens", equity_open, _next_trading_day(today))
