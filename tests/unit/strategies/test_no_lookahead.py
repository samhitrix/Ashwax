"""No rule-based strategy may see the future.

Cutting the candles off at bar k must not change anything already decided before k.
Every spec with real entry rules is checked, so a new one is covered automatically.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from src.strategies.parsers.json_parser import JSONParser
from src.strategies.uss.compiler import CompiledStrategy, ConditionCompiler, USSCompiler

_SPEC_DIR = Path(__file__).resolve().parents[3] / "strategies" / "builtin"
_CUTS = (320, 450, 540, 599)


def _rule_specs() -> list[Path]:
    """Specs with more than one entry condition (LLM and options specs carry a stub)."""
    found = []
    for path in sorted(_SPEC_DIR.glob("*.json")):
        spec = JSONParser().parse(json.loads(path.read_text(encoding="utf-8")))
        if sum(c.enabled for c in spec.entry_conditions.conditions) > 1:
            found.append(path)
    return found


def _compiled(path: Path) -> CompiledStrategy:
    spec = JSONParser().parse(json.loads(path.read_text(encoding="utf-8")))
    return USSCompiler().compile(spec)


def _candles(seed: int, n: int = 600) -> pd.DataFrame:
    """Made-up daily candles with trends, quiet spells and volume bursts."""
    rng = np.random.default_rng(seed)
    drift = np.repeat(rng.choice([0.006, 0.002, -0.003], size=n // 50), 50)
    vol = np.repeat(rng.choice([0.006, 0.015, 0.03], size=n // 25), 25)
    close = 100 * np.exp(np.cumsum(drift + vol * rng.standard_normal(n)))
    open_ = np.r_[close[0], close[:-1]] * (1 + 0.3 * vol * rng.standard_normal(n))
    high = np.maximum(open_, close) * (1 + vol * rng.random(n))
    low = np.minimum(open_, close) * (1 - vol * rng.random(n))
    volume = rng.lognormal(12, 0.8, n)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=pd.date_range("2020-01-01", periods=n, freq="B", tz="UTC"),
    )


def _rule_series(strategy: CompiledStrategy, df: pd.DataFrame) -> list[np.ndarray]:
    strategy.set_market_context(df[["open", "high", "low", "close", "volume"]])
    mask = strategy._long_mask(df)
    return [np.asarray(s, dtype=bool) for s in [*strategy._long_series, mask]]


def _closed_before(strategy: CompiledStrategy, df: pd.DataFrame, k: int) -> list[tuple]:
    strategy.set_market_context(df)
    return [
        (s.bar_index, round(s.entry_price, 6), round(s.sl, 6), s.exit_bar, round(s.exit_price, 6))
        for s in strategy.generate_backtest_signals(df)
        if s.exit_bar < k
    ]


def test_there_are_rule_strategies_to_check() -> None:
    assert len(_rule_specs()) >= 4


@pytest.mark.parametrize("path", _rule_specs(), ids=lambda p: p.stem)
def test_entry_rules_ignore_future_candles(path: Path) -> None:
    fired = 0
    for seed in range(3):
        df = _candles(seed)
        full = _rule_series(_compiled(path), df)
        fired += sum(int(s.sum()) for s in full)
        for k in _CUTS:
            cut = _rule_series(_compiled(path), df.iloc[:k])
            for i, (whole, part) in enumerate(zip(full, cut, strict=True)):
                np.testing.assert_array_equal(whole[:k], part, f"rule {i}, seed {seed}, cut {k}")
    assert fired > 0, "no rule ever fired, so nothing was checked"


@pytest.mark.parametrize("path", _rule_specs(), ids=lambda p: p.stem)
def test_closed_trades_ignore_future_candles(path: Path) -> None:
    for seed in range(3):
        df = _candles(seed)
        for k in _CUTS:
            assert _closed_before(_compiled(path), df, k) == _closed_before(
                _compiled(path), df.iloc[:k], k
            )


def test_the_check_catches_a_rule_that_peeks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard against a vacuous test: a rule reading tomorrow's candle must be caught."""
    honest = ConditionCompiler.compile_series

    def peeks(self, cond, df, short=False):  # type: ignore[no-untyped-def]
        return honest(self, cond, df, short=short).shift(-1, fill_value=False)

    monkeypatch.setattr(ConditionCompiler, "compile_series", peeks)

    with pytest.raises(AssertionError):
        test_entry_rules_ignore_future_candles(_rule_specs()[0])
