"""Seller desk book level tracker (src/options/desk_book_levels.py): record only, pure."""

from __future__ import annotations

from datetime import datetime, timedelta

from src.options import desk_book_levels as dl

T0 = datetime(2026, 1, 5, 10, 0)
LEVELS = [25.0, 50.0, 75.0]


def test_parse_levels_disabled_or_invalid_is_empty() -> None:
    assert dl.parse_levels(None) == []
    assert dl.parse_levels({"enabled": False, "levels_pct_of_max_profit": [25]}) == []
    assert dl.parse_levels({"enabled": True, "levels_pct_of_max_profit": ["x"]}) == []
    assert dl.parse_levels({"enabled": True, "levels_pct_of_max_profit": [75, 25, 0, 150, 25]}) == [
        25.0,
        75.0,
    ]


def test_level_recorded_once_at_first_touch_and_peak_kept() -> None:
    st: dict = {}
    assert dl.step(st, ["A"], 100.0, 1000.0, T0, LEVELS)  # new set of positions
    assert not dl.step(st, ["A"], 200.0, 1000.0, T0 + timedelta(minutes=5), LEVELS)
    assert dl.step(st, ["A"], 260.0, 1000.0, T0 + timedelta(minutes=10), LEVELS)
    first = st["touches"]["25"]
    # falls back below 25%: the touch stays, the peak stays, nothing new recorded
    assert not dl.step(st, ["A"], 120.0, 1000.0, T0 + timedelta(minutes=15), LEVELS)
    assert st["touches"] == {"25": first} and st["peak"] == 260.0 and st["mtm"] == 120.0


def test_new_or_closed_position_starts_over() -> None:
    st: dict = {}
    dl.step(st, ["A"], 600.0, 1000.0, T0, LEVELS)
    assert set(st["touches"]) == {"25", "50"}
    assert dl.step(st, ["A", "B"], 300.0, 2000.0, T0 + timedelta(minutes=5), LEVELS)
    assert st["touches"] == {} and st["peak"] == 300.0 and st["ids"] == ["A", "B"]


def test_loss_never_touches_a_level() -> None:
    st: dict = {}
    dl.step(st, ["A"], -400.0, 1000.0, T0, LEVELS)
    assert st["touches"] == {} and st["peak"] == -400.0
