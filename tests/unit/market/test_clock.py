"""Header market clock: state and next event, from market_hours.json + the holiday list."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from src.market import calendar
from src.market.clock import market_clock

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture(autouse=True)
def holidays(monkeypatch):
    """One made-up weekday holiday, so the tests don't depend on the real list."""
    monkeypatch.setattr(calendar, "_cache", {datetime(2026, 12, 25).date()})


def at(day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, second, tzinfo=IST)


@pytest.mark.parametrize(
    "now, status, label, next_at, equity_open",
    [
        (at(11, 8, 40), "CLOSED", "opens", at(11, 9, 15), False),
        (at(11, 9, 0), "PRE-OPEN", "orders close", at(11, 9, 8), False),
        (at(11, 9, 8), "PRE-OPEN", "opens", at(11, 9, 15), False),
        (at(11, 9, 15), "OPEN", "equity closes", at(11, 15, 30), True),
        (at(11, 15, 29, 59), "OPEN", "equity closes", at(11, 15, 30), True),
        (at(11, 15, 30), "F&O ONLY", "F&O closes", at(11, 15, 45), False),
        (at(11, 15, 45), "CLOSED", "opens", at(14, 9, 15), False),  # Fri -> Mon
        (at(12, 11, 0), "CLOSED", "opens", at(14, 9, 15), False),  # Saturday
        (at(25, 11, 0), "HOLIDAY", "opens", at(28, 9, 15), False),
        (at(24, 18, 0), "CLOSED", "opens", at(28, 9, 15), False),  # skips holiday
    ],
)
def test_state_and_next_event(now, status, label, next_at, equity_open):
    assert market_clock(now) == {
        "status": status,
        "next_label": label,
        "next_at": next_at.isoformat(),
        "equity_open": equity_open,
    }


def test_non_ist_input_is_converted():
    utc = datetime(2026, 12, 11, 4, 0, tzinfo=ZoneInfo("UTC"))  # 09:30 IST
    assert market_clock(utc)["status"] == "OPEN"
