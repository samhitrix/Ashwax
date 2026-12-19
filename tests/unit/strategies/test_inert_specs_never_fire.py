"""Listing-only specs (entry rule `inert_never_fires`) must never signal from the per-bar scan.

Regression: the SHORT-leg compiler mirrors operators, so `RSI value_above 1000` became
`RSI value_below 1000` (always true) for llm_trader_vol_fade (direction SHORT). The 5-min
scan then shorted every symbol on every bar under that strategy's name (earlier..11),
used up its daily trade cap and blocked every real 11:30 model pick.
"""

from __future__ import annotations

import json
import pathlib

import numpy as np
import pandas as pd
import pytest
from src.strategies.parsers.json_parser import JSONParser
from src.strategies.uss.compiler import CompiledStrategy
from src.strategies.uss.validator import USSValidator

_BUILTIN = pathlib.Path(__file__).resolve().parents[3] / "strategies" / "builtin"


def _inert_specs() -> list[pathlib.Path]:
    out = []
    for p in sorted(_BUILTIN.glob("*.json")):
        raw = json.loads(p.read_text())
        names = {c.get("name") for c in raw.get("entry_conditions", {}).get("conditions", [])}
        if "inert_never_fires" in names:
            out.append(p)
    return out


def _intraday_bars() -> pd.DataFrame:
    # Two sessions of 5-min bars with noise so RSI moves across its whole range.
    days = []
    for d in ("2026-12-10", "2026-12-11"):
        days.append(pd.date_range(f"{d} 09:15", f"{d} 15:25", freq="5min", tz="Asia/Kolkata"))
    idx = days[0].append(days[1])
    rng = np.random.default_rng(11)
    c = pd.Series(1000 + np.cumsum(rng.normal(0, 4, len(idx))), index=idx)
    return pd.DataFrame(
        {"open": c, "high": c + 3, "low": c - 3, "close": c, "volume": 50_000.0}, index=idx
    )


def test_inert_specs_found():
    names = {p.stem for p in _inert_specs()}
    assert {"llm_trader_vol_fade", "llm_intraday_agent", "news_catalyst_momentum"} <= names


@pytest.mark.parametrize("path", _inert_specs(), ids=lambda p: p.stem)
def test_inert_spec_never_signals_on_either_side(path: pathlib.Path):
    spec = JSONParser().parse(json.loads(path.read_text()))
    assert USSValidator().validate(spec).ok
    df = _intraday_bars()
    cs = CompiledStrategy(spec)
    fired = [i for i in range(20, len(df)) if cs.evaluate_candle(df, i) is not None]
    assert fired == [], f"{path.stem} fired on {len(fired)} bars"
