"""
src/market/holiday_sync.py — add NSE's published holidays to the holiday file.

NSE's feed is undocumented and carries the year NSE is currently showing, so it is
treated as untrusted: only this year or next, only a plausible number of weekday
dates, and dates are only ever added. Anything NSE no longer lists is reported for
the operator to check, never removed.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import httpx

from src.infrastructure.logger import get_logger
from src.market import calendar

_LOG = get_logger("holiday_sync")
_URL = "https://www.nseindia.com/api/holiday-master?type=trading"
_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
    "Referer": "https://www.nseindia.com/",
}
_PER_YEAR = range(8, 26)  # weekday holidays; NSE has listed 14-16 in recent years


def _parse(payload: Any) -> dict[int, dict[date, str]]:
    """Weekday holidays of the equity segment ("CM"), by year."""
    years: dict[int, dict[date, str]] = {}
    for row in payload["CM"]:
        day = datetime.strptime(row["tradingDate"], "%d-%b-%Y").date()
        if day.weekday() < 5:
            years.setdefault(day.year, {})[day] = str(row.get("description", "")).strip()
    return years


def apply_feed(payload: Any, today: date) -> dict[str, list[Any]]:
    """Merge one feed response into the holiday file.

    Returns:
        ``added`` [(date, name)] and ``not_on_nse`` [date] for the accepted years.
    """
    result: dict[str, list[Any]] = {"added": [], "not_on_nse": []}
    try:
        years = _parse(payload)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        _LOG.warning("holiday_feed_unreadable err=%r", exc)
        return result

    listed = calendar.load_holidays()
    for year, days in sorted(years.items()):
        if year not in (today.year, today.year + 1) or len(days) not in _PER_YEAR:
            _LOG.warning("holiday_feed_year_rejected year=%d count=%d", year, len(days))
            continue
        result["added"] += sorted((d, n) for d, n in days.items() if d not in listed)
        result["not_on_nse"] += sorted(d for d in listed if d.year == year and d not in days)

    if result["added"]:
        calendar.add_holidays(result["added"])
    return result


async def _fetch_feed() -> Any:
    async with httpx.AsyncClient(headers=_HEADERS, timeout=20, follow_redirects=True) as client:
        response = await client.get(_URL)
        response.raise_for_status()
        return response.json()


async def sync_holidays(today: date) -> dict[str, list[Any]] | None:
    """Fetch and merge. None when NSE could not be read or the file not written."""
    try:
        return apply_feed(await _fetch_feed(), today)
    except (httpx.HTTPError, OSError, ValueError) as exc:
        _LOG.warning("holiday_sync_failed err=%r", exc)
        return None
