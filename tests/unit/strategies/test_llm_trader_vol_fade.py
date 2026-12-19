"""Vol-fade live picker + LLM news veto. Synthetic rows and made-up symbols only."""

from __future__ import annotations

import asyncio
import json
from datetime import date

import numpy as np
import pandas as pd
import pytest
from src.strategies.llm_trader import news_veto
from src.strategies.llm_trader.vol_fade import live_row, load_model, select_shorts

MODEL = {
    "top_k": 2,
    "min_price": 50.0,
    "min_turnover_cr": 10.0,
    "event_gap_pct": 3.0,
    "event_vol0_ratio": 4.0,
    "weights": {"daily_atr_pct": -1.0, "chg_pct": -0.5},
}


def _rows(**over) -> pd.DataFrame:
    base = {
        "sym": ["AAA", "BBB", "CCC", "DDD", "EEE"],
        "close": [100.0] * 5,
        "vol_tod_ratio": [1.0] * 5,
        "turnover_cr": [50.0] * 5,
        "gap_pct": [0.5] * 5,
        "vol0": [1.0] * 5,
        "daily_atr_pct": [1.0, 5.0, 3.0, 4.0, 2.0],
        "chg_pct": [0.1, 4.0, 1.0, 3.0, 0.5],
    }
    base.update(over)
    return pd.DataFrame(base)


def test_shorts_the_most_volatile_extended_names():
    picks = select_shorts(_rows(), MODEL)
    assert list(picks["sym"]) == ["BBB", "DDD"]  # highest ATR + chg -> lowest score


@pytest.mark.parametrize(
    "over, dropped",
    [
        ({"close": [100.0, 40.0, 100.0, 100.0, 100.0]}, "BBB"),  # below min price
        ({"turnover_cr": [50.0, 5.0, 50.0, 50.0, 50.0]}, "BBB"),  # illiquid
        ({"gap_pct": [0.5, 4.0, 0.5, 0.5, 0.5], "vol0": [1.0, 6.0, 1.0, 1.0, 1.0]}, "BBB"),  # event
        ({"vol_tod_ratio": [1.0, np.nan, 1.0, 1.0, 1.0]}, "BBB"),  # no volume baseline
    ],
)
def test_filters_remove_ineligible_names(over, dropped):
    picks = select_shorts(_rows(**over), MODEL)
    assert dropped not in set(picks["sym"])
    assert len(picks) == 2


def test_big_gap_with_normal_volume_is_not_an_event():
    picks = select_shorts(_rows(gap_pct=[0.5, 4.0, 0.5, 0.5, 0.5]), MODEL)
    assert "BBB" in set(picks["sym"])


def test_nothing_eligible_returns_empty():
    assert select_shorts(_rows(close=[10.0] * 5), MODEL).empty


def test_live_row_reads_decision_bar_turnover_and_first_bar():
    days = pd.bdate_range("2024-01-01", periods=3)
    rows = []
    for d in days:
        for k in range(75):
            ts = (d + pd.Timedelta(minutes=555 + 5 * k)).tz_localize("Asia/Kolkata")
            rows.append([ts, 100.0, 101.0, 99.0, 100.0, 1000.0])
    bars = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
    r = live_row(bars, None, days[-1].date(), 130)
    assert r is not None and r["minute"] == 130
    assert r["turnover_cr"] == pytest.approx(27 * 1000 * 100.0 / 1e7)  # bars 09:15..11:25
    assert live_row(bars, None, date(2030, 1, 1), 130) is None


class _Client:
    def __init__(self, reply: str | Exception):
        self.reply = reply
        self.calls = 0

    async def complete(self, prompt, system="", temperature=0.3, max_tokens=2048):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _shared(sym: str = "AAA") -> dict:
    return {
        "news_recent": {
            sym: {
                "sentiment": "POSITIVE",
                "magnitude": "HIGH",
                "action": "WATCH",
                "headline": "Q2 profit doubles",
                "reasoning": "results beat",
            }
        }
    }


def test_no_news_passes_without_llm_call():
    c = _Client('{"material_news": true, "reason": "x"}')
    d = asyncio.run(news_veto.check("ZZZ", 3.0, _shared(), c))
    assert d.veto is False and d.reason == "no_news" and c.calls == 0


def test_material_news_vetoes():
    c = _Client('```json\n{"material_news": true, "reason": "results beat"}\n```')
    d = asyncio.run(news_veto.check("AAA", 3.0, _shared(), c))
    assert d.veto is True and d.llm_called and c.calls == 1


def test_non_material_news_does_not_veto():
    c = _Client('{"material_news": false, "reason": "old news"}')
    assert asyncio.run(news_veto.check("AAA", 3.0, _shared(), c)).veto is False


@pytest.mark.parametrize("reply", ["not json", '{"material_news": "yes"}', RuntimeError("timeout")])
def test_llm_failure_fails_open_and_is_recorded(reply):
    d = asyncio.run(news_veto.check("AAA", 3.0, _shared(), _Client(reply)))
    assert d.veto is False and d.reason == "fail_open" and d.error


def test_no_client_fails_open():
    d = asyncio.run(news_veto.check("AAA", 3.0, _shared(), None))
    assert d.veto is False and d.error == "no_llm_client"


# ---------------------------------------------------------------- runner

from datetime import datetime  # noqa: E402

from src.strategies.llm_trader import vol_fade_runner as vr  # noqa: E402

CFG = {"stop_atr_mult": 1.5, "max_stop_pct": 9.0, "fallback_atr_pct": 4.0, "far_target_pct": 50.0}


def test_protective_levels_short_stop_above_target_far_below():
    stop, tgt = vr.protective_levels(100.0, 4.0, CFG)
    assert stop == pytest.approx(106.0) and tgt == pytest.approx(50.0)
    assert vr.protective_levels(100.0, 20.0, CFG)[0] == pytest.approx(109.0)  # capped
    assert vr.protective_levels(100.0, float("nan"), CFG)[0] == pytest.approx(106.0)  # fallback


def _runner_rows() -> pd.DataFrame:
    return _rows().assign(daily_atr_pct=[1.0, 5.0, 3.0, 4.0, 2.0])


def test_run_once_executes_sequentially_vetoes_news_and_journals(tmp_path):
    calls = []

    async def execute(shared, strat, sym, sig, now, ref_ltp=None):
        calls.append((strat, sym, sig))
        if sym == "DDD":
            shared.setdefault("_intraday_refusals", {})[sym] = ("crm_rejected", "G7")
            return None
        return ("T1", ref_ltp, sig[1], sig[2])

    shared = _shared("BBB")  # BBB has material news -> vetoed
    client = _Client('{"material_news": true, "reason": "results"}')
    jr = tmp_path / "j.jsonl"
    model = dict(MODEL, top_k=3)
    recs = asyncio.run(
        vr.run_once(
            shared,
            datetime(2024, 5, 2, 11, 30),
            model,
            CFG,
            _runner_rows(),
            execute,
            lambda e, s, t: (e, s, t),
            client,
            jr,
        )
    )
    by = {r["symbol"]: r for r in recs}
    assert by["BBB"]["result"] == "vetoed_news"
    assert by["DDD"]["result"] == "refused" and by["DDD"]["refusal"][0] == "crm_rejected"
    assert by["CCC"]["result"] == "placed"
    assert [c[1] for c in calls] == ["DDD", "CCC"]  # vetoed name never sent to execution
    assert all(c[0] == vr.STRATEGY for c in calls)
    assert vr.already_ran("2024-05-02", jr) and not vr.already_ran("2024-05-03", jr)


def test_run_once_survives_execution_exception(tmp_path):
    async def boom(*a, **k):
        raise RuntimeError("broker down")

    recs = asyncio.run(
        vr.run_once(
            {},
            datetime(2024, 5, 2, 11, 30),
            MODEL,
            CFG,
            _runner_rows(),
            boom,
            lambda e, s, t: (e, s, t),
            None,
            tmp_path / "j.jsonl",
        )
    )
    assert len(recs) == 2 and all(r["result"] == "refused" and "error" in r for r in recs)


def test_run_once_with_no_rows_journals_empty_day(tmp_path):
    jr = tmp_path / "j.jsonl"
    recs = asyncio.run(
        vr.run_once(
            {}, datetime(2024, 5, 2, 11, 30), MODEL, CFG, pd.DataFrame(), None, None, None, jr
        )
    )
    assert recs == [] and vr.already_ran("2024-05-02", jr)


def test_run_once_journals_breadth_at_decision(tmp_path):
    """Y5 follow-up: % of universe up at the decision bar is journalled for forward testing."""
    jr = tmp_path / "j.jsonl"
    rows = _rows(chg_pct=[-1.0, 4.0, 1.0, 3.0, -0.5])  # 3 of 5 up
    asyncio.run(
        vr.run_once(
            {},
            datetime(2024, 5, 2, 11, 30),
            MODEL,
            CFG,
            rows,
            lambda *a, **k: asyncio.sleep(0),
            lambda e, s, t: (e, s, t),
            None,
            jr,
        )
    )
    assert json.loads(jr.read_text().splitlines()[0])["breadth_up_pct"] == 60.0
    asyncio.run(
        vr.run_once(
            {}, datetime(2024, 5, 3, 11, 30), MODEL, CFG, pd.DataFrame(), None, None, None, jr
        )
    )
    assert json.loads(jr.read_text().splitlines()[1])["breadth_up_pct"] is None


def test_build_rows_subprocess_raises_on_child_failure(tmp_path, monkeypatch):
    class _Proc:
        returncode = 1

        async def communicate(self):
            return b"", b"boom: no DB_URL"

        def kill(self):
            pass

    async def fake_exec(*a, **k):
        return _Proc()

    monkeypatch.setattr(vr.asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(RuntimeError, match="exit 1"):
        asyncio.run(vr.build_rows_subprocess(["AAA"], "2024-05-02", 130, 5000, 5.0, tmp_path))


def test_build_rows_subprocess_reads_child_output(tmp_path, monkeypatch):
    expected = pd.DataFrame({"sym": ["AAA"], "close": [100.0]})

    class _Proc:
        returncode = 0

        async def communicate(self):
            expected.to_parquet(tmp_path / "vol_fade_rows_2024-05-02.parquet", index=False)
            return b'{"rows": 1}', b""

    async def fake_exec(*a, **k):
        assert "src.strategies.llm_trader.vol_fade_build" in a
        return _Proc()

    monkeypatch.setattr(vr.asyncio, "create_subprocess_exec", fake_exec)
    got = asyncio.run(vr.build_rows_subprocess(["AAA"], "2024-05-02", 130, 5000, 5.0, tmp_path))
    pd.testing.assert_frame_equal(got, expected)


class _DepthBroker:
    def __init__(self, bid: float | None, ask: float | None, err: Exception | None = None) -> None:
        self.bid, self.ask, self.err, self.asked = bid, ask, err, []

    async def get_depth(self, symbol: str):
        from types import SimpleNamespace as NS

        self.asked.append(symbol)
        if self.err:
            raise self.err
        return NS(
            bids=[NS(price=self.bid)] if self.bid is not None else [],
            asks=[NS(price=self.ask)] if self.ask is not None else [],
        )


def _spread_run(broker, tmp_path) -> dict:
    async def execute(shared, strat, sym, sig, now, ref_ltp=None):
        return ("T1", ref_ltp)

    recs = asyncio.run(
        vr.run_once(
            {"broker": broker},
            datetime(2024, 5, 2, 11, 30),
            dict(MODEL, top_k=1),
            CFG,
            _runner_rows(),
            execute,
            lambda e, s, t: (e, s, t),
            None,
            tmp_path / "j.jsonl",
        )
    )
    assert recs[0]["result"] == "placed"  # recording the spread never blocks the trade
    return recs[0]


def test_run_once_journals_bid_ask_spread(tmp_path):
    broker = _DepthBroker(99.9, 100.1)
    rec = _spread_run(broker, tmp_path)
    assert (rec["bid"], rec["ask"], rec["spread_pct"]) == (99.9, 100.1, 0.2)
    assert broker.asked == [f"NSE:{rec['symbol']}"]  # Kite quote() needs the exchange prefix


@pytest.mark.parametrize(
    "broker",
    [
        _DepthBroker(None, None),
        _DepthBroker(0.0, 0.0),
        _DepthBroker(1, 1, RuntimeError("down")),
        None,
    ],
)
def test_unknown_spread_is_recorded_as_none_and_trade_still_placed(tmp_path, broker):
    assert _spread_run(broker, tmp_path)["spread_pct"] is None
