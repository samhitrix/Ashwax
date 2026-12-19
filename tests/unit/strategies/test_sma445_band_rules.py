"""Hypothesis AC's band rules in the USS engine: entry cross, bad-print guard, band stop,
whole-candle band exit. Each is opt-in; defaults leave every other strategy unchanged."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from src.strategies.uss.compiler import (
    ConditionCompiler,
    SmartExitTracker,
    USSCompiler,
    _compute_sl_value,
    _compute_trail_value,
)
from src.strategies.uss.schema import (
    Direction,
    StopLoss,
    TrailingStop,
    TrailMethod,
    USSSpec,
)
from src.strategies.uss.validator import USSValidator

ROOT = Path(__file__).resolve().parents[3]


def _df(high: list[float], low: list[float], close: list[float] | None = None) -> pd.DataFrame:
    close = close or [(h + lo) / 2 for h, lo in zip(high, low, strict=True)]
    return pd.DataFrame(
        {"open": close, "high": high, "low": low, "close": close, "volume": 1e5},
        index=pd.date_range("2026-01-01", periods=len(high), freq="D"),
    )


def _pattern(df: pd.DataFrame, **p) -> list[bool]:
    return [bool(x) for x in ConditionCompiler()._pattern_series(p, df)]


def test_low_cross_fires_only_on_fresh_whole_candle_cross() -> None:
    # Bar 3: SMA3(high) = 10.67 < low 11, bar 2 low 9 <= its band 10 -> fires.
    df = _df([10, 10, 10, 12, 14], [9, 9, 9, 11, 12.5])
    out = _pattern(df, pattern="sma_band_low_cross", period=3)
    assert out == [False, False, False, True, False]  # bar 4 stays above: not fresh


def test_close_above_but_low_below_band_does_not_fire() -> None:
    df = _df([10, 10, 10, 13], [9, 9, 9, 9.5], close=[9.5, 9.5, 9.5, 12.5])
    assert not any(_pattern(df, pattern="sma_band_low_cross", period=3))


def test_no_big_move_guard() -> None:
    df = _df([10] * 6, [9] * 6, close=[10, 10, 14, 14, 14, 14])  # +40% on bar 2
    assert _pattern(df, pattern="no_big_move", lookback=3, max_move_pct=35) == [
        True,
        True,
        False,
        False,
        False,
        True,  # bar 2 has left the 3-bar window
    ]


def test_band_stop_is_buffer_below_sma_low_and_not_capped() -> None:
    df = _df([110] * 5, [100] * 5)
    sl = StopLoss(method="sma_band", period=3, buffer_pct=20.0, max_sl_pct=8.0)
    assert _compute_sl_value(sl, 140.0, df, 4, Direction.LONG) == pytest.approx(80.0)


def test_sma_band_trail_buffer_default_unchanged() -> None:
    df = _df([110] * 5, [100] * 5)
    plain = TrailingStop(method=TrailMethod.SMA_BAND, period=3)
    assert _compute_trail_value(plain, 50.0, 120.0, df, 4) == pytest.approx(100.0)
    buf = TrailingStop(method=TrailMethod.SMA_BAND, period=3, buffer_pct=20.0)
    assert _compute_trail_value(buf, 50.0, 120.0, df, 4) == pytest.approx(80.0)
    assert _compute_trail_value(buf, 90.0, 120.0, df, 4) == pytest.approx(90.0)  # ratchet only


def _spec(**exit_kw) -> USSSpec:
    data = json.loads((ROOT / "strategies/builtin/sma445_band_portfolio.json").read_text())
    data["stop_loss"]["period"] = 3
    # A far trail stops the global exit_defaults profile from stepping in.
    far = {"method": "sma_band", "period": 3, "buffer_pct": 90.0}
    data["exit_conditions"] = {"trail_activation_r": 0.0, "trailing_stop": far, **exit_kw}
    return USSSpec(**data)


def test_whole_candle_below_band_exits_at_close() -> None:
    t = SmartExitTracker(_spec(band_exit_period=3), 120.0, 10.0, 1e9, Direction.LONG)
    # band = SMA3(low) of the last 3 bars = (100+100+80)/3 = 93.3; high 92 < band -> exit
    ex = t.step(_df([110, 110, 92], [100, 100, 80], close=[105, 105, 85]))
    assert ex.exit and ex.reason == "Band Exit" and ex.exit_price == 85


def test_low_below_band_but_high_above_holds() -> None:
    t = SmartExitTracker(_spec(band_exit_period=3), 120.0, 10.0, 1e9, Direction.LONG)
    assert not t.step(_df([110, 110, 99], [100, 100, 80])).exit


def test_band_exit_off_by_default() -> None:
    t = SmartExitTracker(_spec(), 120.0, 10.0, 1e9, Direction.LONG)
    assert not t.step(_df([110, 110, 92], [100, 100, 80])).exit


def test_every_rule_survives_the_production_loader() -> None:
    """The service loads specs through JSONParser, which maps fields by hand: one it does not
    know is dropped silently (earlier: the band exit and the stop buffer were lost)."""
    from src.strategies.parsers.json_parser import JSONParser

    data = json.loads((ROOT / "strategies/builtin/sma445_band_portfolio.json").read_text())
    spec = JSONParser().parse(data)
    assert spec.exit_conditions.band_exit_period == 445
    assert spec.exit_conditions.trailing_stop.buffer_pct == 20.0
    assert (spec.stop_loss.period, spec.stop_loss.buffer_pct) == (445, 20.0)
    assert spec.exit_conditions == USSSpec(**data).exit_conditions
    assert spec.stop_loss == USSSpec(**data).stop_loss


@pytest.mark.parametrize("path", sorted((ROOT / "strategies/builtin").glob("*.json")), ids=str)
def test_loader_drops_no_stop_or_exit_field(path: Path) -> None:
    """Every stop/exit key written in a builtin spec must reach the loaded strategy."""
    from src.strategies.parsers.json_parser import JSONParser

    data = json.loads(path.read_text(encoding="utf-8"))
    if "stop_loss" not in data:
        pytest.skip("not a USS spec")
    spec = JSONParser().parse(data)
    exits = data.get("exit_conditions") or {}
    for raw, model in (
        (data["stop_loss"], spec.stop_loss),
        (exits, spec.exit_conditions),
        (exits.get("trailing_stop") or {}, spec.exit_conditions.trailing_stop),
    ):
        for key, val in raw.items():
            if key.startswith("_") or isinstance(val, dict | list):
                continue
            assert getattr(model, key) == val, f"{path.name}: {key}"
