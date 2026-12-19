"""A backtest must not fill better than the market would have.

Gapped stops fill at the open, the stop wins a bar that also reached a profit level,
and every platform backtest pays costs. Prices here are made up.
"""

from __future__ import annotations

import pandas as pd
import pytest
from src.strategies.backtest.engine import BacktestEngine, default_cost_pct
from src.strategies.uss.compiler import BacktestSignal, _BarExit, _ExitState, _smart_exit_step
from src.strategies.uss.schema import Direction


def _state(short: bool = False, partial_r: float | None = None) -> _ExitState:
    return _ExitState(
        is_short=short,
        entry=100.0,
        sl=105.0 if short else 95.0,
        target=85.0 if short else 115.0,
        initial_risk=5.0,
        partial_r=partial_r,
        be_r=None,
        trail=None,
        activation_r=1.5,
        reversal_on=False,
        time_stop_before_activation=False,
        peak=100.0,
        trough=100.0,
    )


def _step(state: _ExitState, o: float, h: float, lo: float, c: float, stop_first: bool) -> _BarExit:
    df = pd.DataFrame([{"open": o, "high": h, "low": lo, "close": c}] * 2)
    return _smart_exit_step(state, df, 1, False, 1, stop_first=stop_first)


@pytest.mark.parametrize(
    ("short", "bar", "fill"),
    [(False, (88.0, 90.0, 86.0, 89.0), 88.0), (True, (112.0, 114.0, 110.0, 111.0), 112.0)],
)
def test_gap_through_the_stop_fills_at_the_open(short: bool, bar: tuple, fill: float) -> None:
    out = _step(_state(short), *bar, stop_first=True)

    assert (out.exit, out.exit_price) == (True, fill)


@pytest.mark.parametrize(
    ("short", "bar"),
    [(False, (100.0, 106.0, 94.0, 95.0)), (True, (100.0, 106.0, 94.0, 105.0))],
)
def test_stop_wins_a_bar_that_also_reached_the_partial(short: bool, bar: tuple) -> None:
    state = _state(short, partial_r=1.0)

    out = _step(state, *bar, stop_first=True)

    assert state.partial_booked is False
    assert out.exit_price == (105.0 if short else 95.0)


def test_live_tracking_is_unchanged() -> None:
    """Live positions share the stepper; the pessimism is for backtests only."""
    state = _state(partial_r=1.0)

    out = _step(state, 100.0, 106.0, 94.0, 95.0, stop_first=False)

    assert state.partial_booked is True
    assert out.exit_price == 100.0


def _signal(legs: list[float]) -> BacktestSignal:
    return BacktestSignal(
        bar_index=0,
        date=pd.Timestamp("2020-01-01"),
        entry_price=100.0,
        sl=95.0,
        target=115.0,
        exit_price=105.0,
        exit_bar=1,
        pnl_r=sum(legs),
        direction=Direction.LONG,
        exit_reason="Target Hit",
        partial_r=None,
        leg_pnls_r=legs,
    )


@pytest.mark.parametrize("intraday", [True, False])
def test_platform_backtests_pay_costs_by_default(intraday: bool) -> None:
    free = BacktestEngine(cost_pct=0.0)._score("x", [_signal([1.0])] * 30, intraday=intraday)
    paid = BacktestEngine()._score("x", [_signal([1.0])] * 30, intraday=intraday)

    # a 5% stop, so a cost of p% of notional is p/5 R
    assert paid.expectancy_r == pytest.approx(free.expectancy_r - default_cost_pct(intraday) / 5.0)


def test_delivery_costs_more_than_intraday() -> None:
    assert default_cost_pct(False) > default_cost_pct(True) > 0.1


def test_a_partly_booked_trade_is_charged_once() -> None:
    free = BacktestEngine(cost_pct=0.0)._score("x", [_signal([0.5, 0.5])] * 30)
    paid = BacktestEngine(cost_pct=0.5)._score("x", [_signal([0.5, 0.5])] * 30)

    per_trade = (free.expectancy_r - paid.expectancy_r) * 2  # two legs per trade
    assert per_trade == pytest.approx(0.1)
