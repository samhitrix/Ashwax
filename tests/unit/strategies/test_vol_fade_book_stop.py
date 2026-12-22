"""Vol-fade book stop (record mode): marking, crossings, and that it never trades. Made-up symbols only."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from src.strategies.llm_trader import book_stop as bs

IST = ZoneInfo("Asia/Kolkata")


def test_book_mark_is_mean_short_return_and_uses_exit_price_when_closed() -> None:
    legs = [{"fill": 100.0, "px": 103.0}, {"fill": 200.0, "px": 194.0}]  # -3% and +3%
    assert bs.book_mark_pct(legs) == 0.0
    legs = [{"fill": 100.0, "px": 105.0}, {"fill": 200.0, "px": 200.0}]
    assert round(bs.book_mark_pct(legs), 6) == -2.5


def test_new_crossings_fire_once_per_threshold() -> None:
    seen: set[float] = set()
    assert bs.new_crossings(-1.2, [1.0, 1.5, 2.0], seen) == [1.0]
    seen.add(1.0)
    assert bs.new_crossings(-1.6, [1.0, 1.5, 2.0], seen) == [1.5]
    assert bs.new_crossings(0.4, [1.0, 1.5], set()) == []


def test_stop_benefit_signs() -> None:
    assert bs.stop_benefit_pct(-1.5, -3.0) == 1.5  # stop would have saved 1.5 points
    assert bs.stop_benefit_pct(-1.5, 0.5) == -2.0  # stop would have cut a recovery


class _Repo:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    async def get_by_agent_id(self, tid: str, is_paper: bool = False) -> dict | None:
        assert is_paper
        return self.rows.get(tid)


class _Broker:
    def __init__(self, prices: dict[str, float]) -> None:
        self.prices = prices
        self.orders = 0

    async def get_ltp(self, symbols: list[str]) -> dict[str, float]:
        return {s: self.prices[s] for s in symbols}

    async def get_depth(self, sym: str):  # spread lookup -> unknown is fine
        raise RuntimeError("no depth")

    async def place_order(self, *a, **k) -> None:  # must never be called
        self.orders += 1


def _vf_journal(tmp: Path, day: str) -> Path:
    p = tmp / "vf.jsonl"
    picks = [
        {"symbol": "AAA", "result": "placed", "tid": "T1", "fill": 100.0},
        {"symbol": "BBB", "result": "placed", "tid": "T2", "fill": 200.0},
        {"symbol": "CCC", "result": "refused"},
    ]
    p.write_text(json.dumps({"day": day, "picks": picks}) + "\n", encoding="utf-8")
    return p


async def test_record_tick_journals_crossing_then_summary_and_sends_no_order(
    tmp_path: Path,
) -> None:
    broker = _Broker({"AAA": 104.0, "BBB": 202.0})  # book = (-4 + -1)/2 = -2.5%
    repo, shared = _Repo(), {}
    shared.update(trade_repo=repo, broker=broker)
    cfg = {"book_stop": {"mode": "record", "thresholds_pct": [1.0, 2.0, 3.0]}}
    out = tmp_path / "bs.jsonl"
    vf = _vf_journal(tmp_path, "2026-01-15")

    await bs.record_tick(shared, datetime(2026, 1, 15, 12, 0, tzinfo=IST), cfg, vf, out)
    await bs.record_tick(
        shared, datetime(2026, 1, 15, 12, 1, tzinfo=IST), cfg, vf, out
    )  # no repeats
    lines = [json.loads(x) for x in out.read_text().splitlines()]
    assert [(r["event"], r["threshold_pct"]) for r in lines] == [("cross", 1.0), ("cross", 2.0)]
    assert lines[0]["open_spread_pct"] == {"AAA": None, "BBB": None}

    # both legs close at the square-off: AAA at 105 (-5%), BBB at 196 (+2%) -> final -1.5%
    repo.rows["T1"] = {"exit_price": 105.0, "order_state": "CLOSED"}
    repo.rows["T2"] = {"exit_price": 196.0, "order_state": "CLOSED"}
    await bs.record_tick(shared, datetime(2026, 1, 15, 15, 12, tzinfo=IST), cfg, vf, out)
    last = json.loads(out.read_text().splitlines()[-1])
    assert last["event"] == "day_summary" and last["final_mark_pct"] == -1.5
    # both thresholds were first seen at a -2.5% book; it recovered to -1.5%, so a stop would have cost 1.0 point
    assert last["stop_benefit_pct"] == {"1.0": -1.0, "2.0": -1.0}
    assert broker.orders == 0


async def test_off_mode_and_before_entry_clock_do_nothing(tmp_path: Path) -> None:
    out = tmp_path / "bs.jsonl"
    vf = _vf_journal(tmp_path, "2026-01-15")
    shared = {"trade_repo": _Repo(), "broker": _Broker({"AAA": 150.0, "BBB": 300.0})}
    noon = datetime(2026, 1, 15, 12, 0, tzinfo=IST)
    await bs.record_tick(shared, noon, {"book_stop": {"mode": "off"}}, vf, out)
    await bs.record_tick(shared, noon, {}, vf, out)
    early = datetime(2026, 1, 15, 11, 0, tzinfo=IST)
    await bs.record_tick(shared, early, {"book_stop": {"mode": "record"}}, vf, out)
    assert not out.exists()
