"""Swing own-book picking (free slots, momentum order, one-symbol rule) and the paper
next-open exit queue for exits decided after the close."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from src.orchestrator import (
    _paper_exit_must_wait_for_open,
    _process_next_open_exits,
    _queue_next_open_exit,
    _select_own_book_candidates,
)

_IST = ZoneInfo("Asia/Kolkata")
OWN = "band_book"


class _DB:
    def __init__(self, rows: list[dict[str, Any]] | None = None, fail: bool = False) -> None:
        self.rows, self.fail = rows or [], fail

    async def fetch(self, *_a: Any) -> list[dict[str, Any]]:
        if self.fail:
            raise RuntimeError("db down")
        return self.rows


def _shared(db: _DB, slots: int = 3) -> dict[str, Any]:
    return {"db_pool": db, "crm_ctx": SimpleNamespace(swing_own_book_slots={OWN: slots})}


def _c(sym: str, mom: float | None, strat: str = OWN) -> dict[str, Any]:
    return {"bare_sym": sym, "strategy_name": strat, "momentum": mom}


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_fills_free_slots_by_momentum_then_symbol() -> None:
    db = _DB([{"symbol": "HELD1", "strategy_name": OWN}])  # 1 of 3 slots used
    pool = [_c("BBB", 0.1), _c("AAA", 0.1), _c("CCC", 0.4), _c("DDD", None)]
    out = _run(_select_own_book_candidates(_shared(db), pool, {OWN}, 9, {}))
    assert [c["bare_sym"] for c in out] == ["CCC", "AAA"]


def test_symbol_held_by_any_strategy_is_skipped() -> None:
    db = _DB([{"symbol": "NSE:CCC", "strategy_name": "other_strategy"}])
    pool = [_c("CCC", 0.9), _c("AAA", 0.1)]
    out = _run(_select_own_book_candidates(_shared(db), pool, {OWN}, 9, {}))
    assert [c["bare_sym"] for c in out] == ["AAA"]


def test_full_book_picks_nothing() -> None:
    db = _DB([{"symbol": s, "strategy_name": OWN} for s in ("X", "Y", "Z")])
    assert _run(_select_own_book_candidates(_shared(db), [_c("AAA", 0.5)], {OWN}, 9, {})) == []


def test_db_down_fails_closed() -> None:
    assert (
        _run(_select_own_book_candidates(_shared(_DB(fail=True)), [_c("A", 1.0)], {OWN}, 9, {}))
        == []
    )


def test_day_limit_takes_only_the_strongest() -> None:
    pool = [_c(s, m) for s, m in (("A", 0.1), ("B", 0.4), ("C", 0.3), ("D", -0.2))]
    out = _run(_select_own_book_candidates(_shared(_DB(), 20), pool, {OWN}, 2, {}))
    assert [c["bare_sym"] for c in out] == ["B", "C"]
    out = _run(_select_own_book_candidates(_shared(_DB(), 20), pool, {OWN}, 2, {OWN: 2}))
    assert out == []  # a rescan on the same day adds nothing


# --- next-open exits ---------------------------------------------------------------------


def test_only_paper_after_close_waits() -> None:
    paper, live = SimpleNamespace(_is_paper=True), SimpleNamespace(_is_paper=False)
    evening = datetime(2026, 12, 14, 20, 30, tzinfo=_IST)  # a Monday
    midday = datetime(2026, 12, 14, 11, 0, tzinfo=_IST)
    assert _paper_exit_must_wait_for_open(paper, evening)
    assert not _paper_exit_must_wait_for_open(paper, midday)
    assert not _paper_exit_must_wait_for_open(live, evening)


class _Mon:
    def __init__(self, tids: set[str], ltp: float) -> None:
        self.tids, self.exits = tids, []
        self._broker = SimpleNamespace(get_ltp=self._ltp)
        self._px = ltp

    async def _ltp(self, syms: list[str]) -> dict[str, float]:
        return {s: self._px for s in syms}

    def get(self, tid: str) -> Any:
        return object() if tid in self.tids else None

    async def force_exit(self, tid: str, px: float, reason: str) -> None:
        self.exits.append((tid, px, reason))
        self.tids.discard(tid)


def test_queue_waits_for_open_then_sells(tmp_path: Any) -> None:
    path = tmp_path / "q.json"
    _queue_next_open_exit(path, "T1", "NSE:AAA", "Band Exit", "2026-12-14")
    _queue_next_open_exit(path, "T2", "NSE:BBB", "Band Exit", "2026-12-14")
    mon = _Mon({"T1"}, 101.5)  # T2's stop already filled at the open
    shared = {"stacks": {"paper": {"order_monitor": mon}}}
    _run(_process_next_open_exits(shared, path, datetime(2026, 12, 14, 21, 0, tzinfo=_IST)))
    assert mon.exits == [] and len(json.loads(path.read_text())) == 2  # market shut
    _run(_process_next_open_exits(shared, path, datetime(2026, 12, 15, 9, 16, tzinfo=_IST)))
    assert mon.exits == [("T1", 101.5, "Band Exit")]
    assert json.loads(path.read_text()) == []


def test_no_price_keeps_the_row(tmp_path: Any) -> None:
    path = tmp_path / "q.json"
    _queue_next_open_exit(path, "T1", "NSE:AAA", "Band Exit", "2026-12-14")
    mon = _Mon({"T1"}, 0.0)
    shared = {"stacks": {"paper": {"order_monitor": mon}}}
    _run(_process_next_open_exits(shared, path, datetime(2026, 12, 15, 9, 16, tzinfo=_IST)))
    assert mon.exits == [] and len(json.loads(path.read_text())) == 1


@pytest.mark.parametrize("dup", [1, 2])
def test_requeue_same_trade_keeps_one_row(tmp_path: Any, dup: int) -> None:
    path = tmp_path / "q.json"
    for _ in range(dup):
        _queue_next_open_exit(path, "T1", "NSE:AAA", "Band Exit", "2026-12-14")
    assert len(json.loads(path.read_text())) == 1
