"""options_trend_call_buyer: candle handling, call choice, entry timing and exits (src/options/trend_call_buyer.py)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest
from src.options import trend_call_buyer as b

IST = ZoneInfo("Asia/Kolkata")
CFG = b.parse_cfg({"enabled": True})


def _at(hhmm: str, day: str = "2031-03-11") -> datetime:
    return datetime.fromisoformat(f"{day}T{hhmm}:00").replace(tzinfo=IST)


def _bars(closes: list[float], start: str = "2031-03-10 09:15") -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq="5min")
    c = np.array(closes, dtype=float)
    return pd.DataFrame({"open": c, "high": c + 1, "low": c - 1, "close": c}, index=idx)


def _pos(entry_bar: str, entered: str = "2031-03-11T10:01", **meta: object) -> SimpleNamespace:
    m = {
        "entry_bar": entry_bar,
        "exit_time": "15:16",
        "last_signal_bar": "15:05",
        "act_delay_seconds": 60,
    }
    m.update(meta)
    return SimpleNamespace(
        meta=m, entered_at=datetime.fromisoformat(entered).replace(tzinfo=IST), strategy_type=b.BUYER_TYPE,
        underlying="NSE:NIFTY", position_id="P1", protection_legs=[], income_legs=[],
    )  # fmt: skip


def _sig(rows: dict[str, bool]) -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp(f"2031-03-11 {k}") for k in rows])
    return pd.DataFrame({"close": 100.0, "up": list(rows.values()), "buy": False}, index=idx)


def test_parse_cfg_disabled_and_min_lots():
    assert b.parse_cfg({}) is None
    assert b.parse_cfg({"enabled": False}) is None
    with pytest.raises(ValueError):
        b.parse_cfg({"enabled": True, "lots": 1})


def test_completed_drops_the_forming_candle():
    raw = pd.DataFrame(
        {"date": pd.date_range("2031-03-11 09:15", periods=3, freq="5min", tz=IST), "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5}
    )  # fmt: skip
    got = b.completed(raw, _at("09:29"))  # 09:25 candle still forming
    assert list(got.index.strftime("%H:%M")) == ["09:15", "09:20"]
    assert got.index.tz is None


def test_signals_fire_on_a_strong_rise_and_not_on_a_flat_market():
    flat = _bars([100.0] * 150)
    assert not b.signals(flat, CFG).buy.any()
    day1 = [100.0 + np.sin(i / 3) for i in range(75)]  # previous day: range around 100
    day2 = [100.0] * 30 + [100.0 + 2 * i for i in range(1, 20)]  # breaks far above R1 and the band
    bars = pd.concat([_bars(day1), _bars(day2, "2031-03-11 09:15")])
    s = b.signals(bars, CFG)
    assert s.buy.any()
    assert not s.loc[
        :"2031-03-10 23:59"
    ].buy.any()  # day one has no previous day -> no pivot -> no signal


def _chain(rows: list[tuple[float, float, float]]) -> SimpleNamespace:
    strikes = [
        SimpleNamespace(strike=k, call=SimpleNamespace(bid=bid, ask=ask, mid=(bid + ask) / 2), call_symbol=f"NFO:N{k:g}CE")
        for k, bid, ask in rows
    ]  # fmt: skip
    return SimpleNamespace(strikes=strikes)


def test_pick_call_nearest_premium_skips_wide_and_one_sided():
    ch = _chain([(25900, 300, 302), (26000, 249, 251), (26100, 0, 200), (26050, 230, 260)])
    assert b.pick_call(ch, 250.0, 5.0).strike == 26000
    assert b.pick_call(_chain([(26000, 200, 260)]), 250.0, 5.0) is None


def test_exit_on_first_flip_after_entry_bar_one_minute_after_it_closes():
    pos = _pos("2031-03-11T10:00")
    sig = _sig({"09:55": False, "10:00": True, "10:05": True, "10:10": False, "10:15": False})
    assert (
        b.exit_reason(pos, sig, _at("10:15"), CFG) is None
    )  # 10:10 candle closed at 10:15, wait 60 s
    assert b.exit_reason(pos, sig, _at("10:16"), CFG) == "TREND_CALL_SUPERTREND_FLIP 10:10"


def test_flip_before_entry_or_after_last_signal_bar_is_ignored():
    pos = _pos("2031-03-11T15:00")
    sig = _sig({"14:55": False, "15:00": True, "15:05": True, "15:10": False})
    assert b.exit_reason(pos, sig, _at("15:15"), CFG) is None


def test_time_exit_and_stale_close_need_no_candles():
    assert (
        b.exit_reason(_pos("2031-03-11T10:00"), None, _at("15:16"), CFG)
        == "TREND_CALL_TIME_EXIT 15:16"
    )
    stale = _pos("2031-03-10T10:00", entered="2031-03-10T10:01")
    assert b.exit_reason(stale, None, _at("09:16"), CFG) == "TREND_CALL_STALE_CLOSE"
    assert b.exit_reason(_pos("2031-03-11T10:00"), None, _at("11:00"), None) is None


class _Desk:
    def __init__(self) -> None:
        self.positions: dict[str, SimpleNamespace] = {}


def _run_tick(monkeypatch, sig: pd.DataFrame, now: datetime, desk: _Desk | None = None) -> list:
    entered: list = []

    async def fake_candles(*_a, **_k):
        return sig

    async def fake_enter(_shared, _desk, _cfg, underlying, bar, close, _now, _today):
        entered.append((underlying, bar, close))

    monkeypatch.setattr(b, "_candles", fake_candles)
    monkeypatch.setattr(b, "_enter", fake_enter)
    asyncio.run(
        b._tick_underlying({}, desk or _Desk(), object(), "NIFTY", CFG, now, now.date(), None)
    )
    return entered


def _buy_at(bar: str) -> pd.DataFrame:
    s = _sig({"09:55": True, bar: True})
    s["buy"] = [False, True]
    return s


def test_entry_once_per_candle_after_the_delay(monkeypatch):
    b._last_bar.clear()
    sig = _buy_at("10:00")
    assert _run_tick(monkeypatch, sig, _at("10:05")) == []  # candle closed, 60 s not yet passed
    got = _run_tick(monkeypatch, sig, _at("10:06"))
    assert got == [("NSE:NIFTY", pd.Timestamp("2031-03-11 10:00"), 100.0)]
    assert _run_tick(monkeypatch, sig, _at("10:06")) == []  # same candle never twice


def test_no_entry_after_last_entry_bar_late_or_while_holding(monkeypatch):
    b._last_bar.clear()
    assert _run_tick(monkeypatch, _buy_at("14:25"), _at("14:31")) == []
    b._last_bar.clear()
    assert (
        _run_tick(monkeypatch, _buy_at("10:00"), _at("10:10")) == []
    )  # 5 min late: the edge is gone
    b._last_bar.clear()
    desk = _Desk()
    desk.positions["P1"] = _pos("2031-03-11T09:50")
    assert _run_tick(monkeypatch, _buy_at("10:00"), _at("10:06"), desk) == []


def test_enter_refuses_a_live_route():
    desk = SimpleNamespace(strategy_is_paper=lambda *_a: False)
    ctx = SimpleNamespace(
        segment_master_switch={}, segment_autonomy_mode={}, segment_shadow_mode={}
    )
    shared = {"crm": object(), "crm_ctx": ctx, "strategy_registry": {CFG.registry_name: object()}}
    got = asyncio.run(
        b._enter(
            shared,
            desk,
            CFG,
            "NSE:NIFTY",
            pd.Timestamp("2031-03-11 10:00"),
            100.0,
            _at("10:06"),
            _at("10:06").date(),
        )
    )
    assert got is None


def test_desk_treats_it_as_its_own_intraday_slot():
    from src.options import seller_desk as sd

    assert b.BUYER_TYPE in sd.HOSTED_STRATEGY_TYPES
    assert b.BUYER_TYPE in sd.OWN_SLOT_TYPES
    assert sd._registry_strategy_for(b.BUYER_TYPE) == b.BUYER_TYPE


def _day_sig() -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp(f"2031-03-11 {t}") for t in ("10:00", "10:05", "14:25")])
    return pd.DataFrame(
        {"close": [101.0, 103.0, 110.0], "up": [True, True, True], "buy": [False, False, True], "rsi": [60.0, 72.0, 80.0],
         "r1": [102.0, 104.0, 100.0], "band": [100.0, 102.0, 105.0]}, index=idx,
    )  # fmt: skip


def test_day_summary_names_the_closest_miss_inside_the_entry_window():
    line = b.day_summary("NIFTY", _day_sig(), CFG, datetime(2031, 3, 11).date(), 0)
    assert "candles=3 signals=0 entries=0" in line  # the 14:25 signal is after last_entry_bar 14:20
    assert "closest=10:05 met=3/4 missing=close>R1 rsi=72.0" in line


def test_day_summary_written_once_after_exit_time(monkeypatch, caplog):
    b._last_bar.clear()
    b._summarised.clear()
    caplog.set_level("INFO", logger="options.trend_call_buyer")
    _run_tick(monkeypatch, _day_sig(), _at("15:15"))
    assert "day_summary" not in caplog.text
    _run_tick(monkeypatch, _day_sig(), _at("15:16"))
    _run_tick(monkeypatch, _day_sig(), _at("15:17"))
    assert caplog.text.count("day_summary") == 1
