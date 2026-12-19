"""Vol-fade tick: when the once-a-day build may start. Made-up symbols only."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from src import orchestrator as orch
from src.strategies.llm_trader import vol_fade_runner as vfr

IST = ZoneInfo("Asia/Kolkata")
UNIVERSE = [f"SYM{i:02d}" for i in range(10)]
CFG = {"start_after": "11:30:15", "deadline": "11:36:00", "min_ready_share": 0.8}


class _Repo:
    """Candle store where only `ready` symbols have today's 11:25 bar."""

    def __init__(self, ready: list[str]) -> None:
        self.ready = set(ready)

    async def symbols_with_bar(self, symbols: list[str], timeframe: str, ts: datetime) -> set[str]:
        assert (timeframe, ts.strftime("%H:%M")) == ("5m", "11:25")
        return self.ready & set(symbols)

    async def fetch_dataframe(self, symbol: str, timeframe: str, limit: int = 400) -> pd.DataFrame:
        if symbol not in self.ready:
            return pd.DataFrame()
        ts = pd.DatetimeIndex([datetime(2026, 1, 15, 11, 25, tzinfo=IST)])
        return pd.DataFrame({"close": [100.0]}, index=ts)


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    started: list[str] = []

    async def build(universe, day, *a, **k):
        started.append(day)
        return pd.DataFrame({"sym": universe})

    async def run_once(*a, **k):
        return []

    monkeypatch.setattr(vfr, "build_rows_subprocess", build)
    monkeypatch.setattr(vfr, "run_once", run_once)
    monkeypatch.setattr(vfr, "already_ran", lambda day: False)
    monkeypatch.setattr("src.llm.providers.make_background_llm_client", lambda purpose: None)
    return started


def _tick(shared: dict, hh: int, mm: int, ss: int) -> None:
    now = datetime(2026, 1, 15, hh, mm, ss, tzinfo=IST)
    asyncio.run(orch._vol_fade_tick(shared, CFG, now, logging.getLogger("test")))


def _shared(ready: list[str]) -> dict:
    return {"watchlist": UNIVERSE, "ohlcv_repo": _Repo(ready)}


def test_day_is_skipped_after_the_deadline(builds: list[str]) -> None:
    shared = _shared(["NIFTY 50", *UNIVERSE])
    _tick(shared, 11, 36, 1)
    assert builds == [] and shared["_vol_fade_done"] == "2026-01-15"


@pytest.mark.parametrize("path", ["config/global.json", "config/examples/global.json"])
def test_shipped_deadline_is_1136(path: str) -> None:
    root = Path(__file__).resolve().parents[3]
    cfg = json.loads((root / path).read_text(encoding="utf-8"))["llm_trader_vol_fade"]
    assert cfg["deadline"] == "11:36:00"
