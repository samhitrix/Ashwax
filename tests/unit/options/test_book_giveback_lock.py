"""Intraday options book profit-lock SHADOW rule (src/options/book_giveback_lock.py). Made-up numbers only."""

from __future__ import annotations

from datetime import datetime

import pytest
from src.options import book_giveback_lock as lk

T = datetime(2030, 1, 7, 11, 0)
RULES = [(0.5, 30.0)]  # arm at 0.5% of margin, fire after giving back 30% of the peak


def test_parse_rules() -> None:
    raw = {"enabled": True, "arm_pct_of_margin": [0.25, 0.5], "giveback_pct_of_peak": [30]}
    assert lk.parse_rules(raw) == [(0.25, 30.0), (0.5, 30.0)]
    assert lk.parse_rules({**raw, "enabled": False}) == []
    assert lk.parse_rules({**raw, "arm_pct_of_margin": ["x"]}) == []
    assert lk.parse_rules({**raw, "giveback_pct_of_peak": [100]}) == []
    assert lk.parse_rules(None) == []


def test_does_not_arm_below_the_arm_level() -> None:
    st: dict = {}
    assert lk.step(st, 4_000, 1_000_000, 0, T, RULES) == []  # needs 5,000
    assert lk.step(st, 2_000, 1_000_000, 0, T, RULES) == []  # a giveback before arming is ignored
    assert st["armed"] == {} and st["fired"] == {}


def test_fires_once_at_the_first_giveback() -> None:
    st: dict = {}
    lk.step(st, 6_000, 1_000_000, 0, T, RULES)
    assert st["armed"] == {"0.5/30": "11:00:00"}
    assert lk.step(st, 4_300, 1_000_000, 50, T, RULES) == []  # 28% giveback
    assert lk.step(st, 4_200, 1_000_000, 50, T, RULES) == ["0.5/30"]  # 30% of 6,000
    assert st["fired"]["0.5/30"]["mtm"] == 4_200 and st["fired"]["0.5/30"]["exit_cost_est"] == 50
    assert lk.step(st, 1_000, 1_000_000, 50, T, RULES) == []  # never re-fires


def test_lock_vs_hold_subtracts_exit_cost() -> None:
    fire = {"mtm": 8_000.0, "exit_cost_est": 300.0}
    assert lk.lock_vs_hold(fire, -5_000.0) == pytest.approx(12_700.0)  # locking saved the day
    assert lk.lock_vs_hold(fire, 9_000.0) == pytest.approx(-1_300.0)  # holding was better
