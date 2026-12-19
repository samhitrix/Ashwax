"""NSE holiday feed -> config/holidays/nse_holidays.json (made-up holiday names)."""

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from src.market import calendar, holiday_sync

TODAY = date(2026, 12, 20)


def weekdays(year: int, count: int) -> list[date]:
    """The first `count` Mondays of the year."""
    first = date(year, 1, 1)
    first += timedelta(days=(7 - first.weekday()) % 7)
    return [first + timedelta(weeks=i) for i in range(count)]


def feed(*days: date) -> dict:
    return {
        "CM": [{"tradingDate": d.strftime("%d-%b-%Y"), "description": "Test Day"} for d in days]
    }


@pytest.fixture
def holiday_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "nse_holidays.json"
    path.write_text(
        json.dumps(
            {
                "year": 2026,
                "exchange": "NSE",
                "holidays": [{"date": d.isoformat(), "name": "Old"} for d in weekdays(2026, 10)],
                "note": "kept",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(calendar, "_HOLIDAYS_PATH", path)
    monkeypatch.setattr(calendar, "_cache", None)
    return path


def test_new_year_is_added_without_weekends(holiday_file: Path) -> None:
    cached = calendar.load_holidays()
    new = weekdays(2027, 12)
    saturday = date(2027, 1, 2)

    result = holiday_sync.apply_feed(feed(*weekdays(2026, 10), *new, saturday), TODAY)

    assert [d for d, _ in result["added"]] == new
    assert result["not_on_nse"] == []
    data = json.loads(holiday_file.read_text(encoding="utf-8"))
    assert len(data["holidays"]) == 22 and data["note"] == "kept" and data["year"] == 2027
    assert saturday.isoformat() not in {h["date"] for h in data["holidays"]}
    # The running engine sees the new dates without a restart.
    assert cached is calendar.load_holidays() and new[0] in cached


def test_same_feed_twice_changes_nothing(holiday_file: Path) -> None:
    payload = feed(*weekdays(2026, 10))
    before = holiday_file.read_bytes()
    assert holiday_sync.apply_feed(payload, TODAY) == {"added": [], "not_on_nse": []}
    assert holiday_file.read_bytes() == before


def test_date_nse_no_longer_lists_is_reported_not_removed(holiday_file: Path) -> None:
    kept = weekdays(2026, 9)
    result = holiday_sync.apply_feed(feed(*kept), TODAY)
    assert result["not_on_nse"] == [weekdays(2026, 10)[-1]]
    assert len(json.loads(holiday_file.read_text(encoding="utf-8"))["holidays"]) == 10


@pytest.mark.parametrize(
    "payload",
    [
        feed(*weekdays(2027, 3)),  # too short to be a year's list
        feed(*weekdays(2027, 30)),  # too long to be one
        feed(*weekdays(2031, 12)),  # not this year or next
        {"CM": []},
        {"CM": [{"tradingDate": "not a date"}]},
        {"message": "blocked"},
        [],
    ],
)
def test_implausible_feed_is_ignored(holiday_file: Path, payload: object) -> None:
    before = holiday_file.read_bytes()
    assert holiday_sync.apply_feed(payload, TODAY) == {"added": [], "not_on_nse": []}
    assert holiday_file.read_bytes() == before


async def test_failed_fetch_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom() -> object:
        raise OSError("blocked")

    monkeypatch.setattr(holiday_sync, "_fetch_feed", _boom)
    assert await holiday_sync.sync_holidays(TODAY) is None
