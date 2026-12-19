"""Multi-day giveback SHADOW (src/options/giveback_shadow.py): arming, firing once, exit cost, config."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from src.options import giveback_shadow as gs
from src.options.paper_slippage import adverse_slippage

NOW = datetime(2030, 1, 7, 11, 5)
RULES = [(25.0, 40.0)]


def _pos(peak: float | None, credit: float = 10_000.0, meta: dict | None = None) -> SimpleNamespace:
    leg = SimpleNamespace(tradingsymbol="NFO:TESTX30JAN100CE", quantity=150)
    return SimpleNamespace(
        peak_unrealized_pnl=peak,
        entry_premium=credit,
        meta=meta or {},
        protection_legs=[],
        income_legs=[leg],
    )


def test_not_armed_below_arm_level() -> None:
    # peak 2,000 < 25% of 10,000 credit -> never armed even after a full giveback
    assert gs.evaluate(_pos(2_000), -500, {"NFO:TESTX30JAN100CE": 20.0}, NOW, RULES) == {}


def test_fires_after_arm_and_giveback_with_exit_cost() -> None:
    out = gs.evaluate(_pos(3_000), 1_700, {"NFO:TESTX30JAN100CE": 20.0}, NOW, RULES)
    t = out["25/40"]
    assert t["peak"] == 3_000 and t["pnl"] == 1_700
    assert t["exit_cost_est"] == round(adverse_slippage(20.0, stop=True) * 150, 2)


def test_not_fired_before_giveback_reached() -> None:
    assert gs.evaluate(_pos(3_000), 1_900, {"NFO:TESTX30JAN100CE": 20.0}, NOW, RULES) == {}


def test_fires_once_per_rule() -> None:
    meta = {gs.META_KEY: {"25/40": {"at": "x"}}}
    assert (
        gs.evaluate(_pos(3_000, meta=meta), 1_000, {"NFO:TESTX30JAN100CE": 20.0}, NOW, RULES) == {}
    )


def test_parse_rules() -> None:
    assert (
        gs.parse_rules(
            {"enabled": False, "arm_pct_of_max_profit": [25], "giveback_pct_of_peak": [40]}
        )
        == []
    )
    assert gs.parse_rules(None) == []
    assert (
        gs.parse_rules(
            {"enabled": True, "arm_pct_of_max_profit": ["x"], "giveback_pct_of_peak": [40]}
        )
        == []
    )
    assert gs.parse_rules(
        {"enabled": True, "arm_pct_of_max_profit": [25, 35], "giveback_pct_of_peak": [40, 120]}
    ) == [(25.0, 40.0), (35.0, 40.0)]
