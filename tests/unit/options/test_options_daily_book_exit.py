"""options_daily_book_profit_exit: paper/live books, shadow vs live, off = no effect."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from src.options import options_daily_book_exit as bx

IST = ZoneInfo("Asia/Kolkata")
DAY = date(2030, 1, 7)


@dataclass
class Leg:
    tradingsymbol: str
    quantity: int = 50


@dataclass
class Pos:
    position_id: str
    strategy_type: str
    is_paper: bool
    entry_margin: float
    pnl: float  # Total MTM the fake desk reports
    income_legs: list[Leg] = field(default_factory=list)
    protection_legs: list[Leg] = field(default_factory=list)


class Repo:
    """Fake options repo: realised P&L + the migration-095 tables, in memory."""

    def __init__(self, booked: float = 0.0, store: dict | None = None) -> None:
        self.booked = booked
        self.calls = 0
        self.store: dict[tuple[date, str], dict] = store if store is not None else {}
        self.samples: list[tuple] = []

    async def book_realized_pnl_opened_closed_on(self, **_: Any) -> float:
        self.calls += 1
        return self.booked

    async def load_daily_book_exit(self, day: date) -> dict:
        self.calls += 1
        return {b: dict(v) for (d, b), v in self.store.items() if d == day}

    async def save_daily_book_exit(self, day: date, book: str, state: dict) -> None:
        self.calls += 1
        self.store[(day, book)] = json.loads(json.dumps(state))

    async def insert_daily_book_exit_sample(self, *row: Any) -> None:
        self.samples.append(row)


class Desk:
    def __init__(
        self, positions: list[Pos], booked: float = 0.0, store: dict | None = None
    ) -> None:
        self.positions = {p.position_id: p for p in positions}
        self._repo = Repo(booked, store)

    def _pos_is_paper(self, p: Pos) -> bool:
        return p.is_paper

    def _unrealized_pnl(self, p: Pos, prices: dict[str, float]) -> float:
        return p.pnl


def pos(pid: str, paper: bool, margin: float, pnl: float, stype: str = "options_intraday_x") -> Pos:
    return Pos(pid, stype, paper, margin, pnl, [Leg(f"{pid}CE"), Leg(f"{pid}PE")])


def cfg(live: dict | None = None, paper: dict | None = None) -> dict[str, Any]:
    on = {"enabled": True, "mode": "shadow", "target_pct_of_margin": 1.0}
    return {
        "live": live if live is not None else dict(on),
        "paper": paper if paper is not None else dict(on),
        "shadow_levels_pct": [0.5, 1.0, 2.0],
    }


class Harness:
    def __init__(self) -> None:
        self.ltp_calls = 0
        self.closed: list[tuple[str, str]] = []
        self.alerts: list[tuple[bool, str]] = []

    async def ltp(self, syms: list[str]) -> dict[str, float]:
        self.ltp_calls += 1
        return {s: 1.0 for s in syms}

    async def close(self, desk, p, leg, ltp, now, why) -> None:  # noqa: ANN001
        self.closed.append((leg.tradingsymbol, why))
        p.income_legs = [x for x in p.income_legs if x is not leg]

    def alert(self, is_paper: bool, reason: str) -> None:
        self.alerts.append((is_paper, reason))

    async def run(self, desk: Desk, raw: dict, hhmm: str = "11:00") -> None:
        h, m = map(int, hhmm.split(":"))
        await bx.check(
            desk,
            datetime(DAY.year, DAY.month, DAY.day, h, m, tzinfo=IST),
            book_types=["options_intraday_x"],
            is_book_position=lambda p: p.strategy_type == "options_intraday_x",
            ltp=self.ltp,
            close_leg=self.close,
            alert=self.alert,
            raw=raw,
        )


@pytest.fixture(autouse=True)
def _isolate():
    bx._STATE.clear()
    bx._loaded.clear()
    bx._booked_cache.clear()
    bx._last_sample_min.clear()


async def test_disabled_does_nothing_at_all() -> None:
    off = {"enabled": False, "mode": "live", "target_pct_of_margin": 0.5}
    desk = Desk([pos("a", True, 100_000, 50_000), pos("b", False, 100_000, 50_000)])
    h = Harness()
    await h.run(desk, cfg(live=off, paper=off))
    assert h.ltp_calls == 0 and h.closed == [] and h.alerts == [] and desk._repo.calls == 0
    assert bx.entries_blocked(True, DAY, cfg(live=off, paper=off)) is None
    assert desk._repo.store == {} and desk._repo.samples == []


async def test_shadow_records_but_never_closes_or_alerts() -> None:
    desk = Desk([pos("a", True, 1_000_000, 12_000)])  # target 1% = 10,000
    h = Harness()
    await h.run(desk, cfg())
    assert h.closed == []
    assert h.alerts == []  # Telegram carries real actions only (operator decision)
    bs = bx.load_state(DAY)["paper"]
    assert bs["target_hit"]["target"] == 10_000 and not bs["exited"]
    assert desk._repo.store[(DAY, "paper")]["target_hit"]["target"] == 10_000  # persisted in the DB
    assert desk._repo.samples and desk._repo.samples[0][1] == "paper"
    assert set(bs["touches"]) == {"0.5", "1"}  # 2% (20k) not touched
    assert bx.entries_blocked(True, DAY, cfg()) is None
    await h.run(desk, cfg(), "11:01")
    assert h.alerts == []


async def test_live_mode_closes_every_leg_and_blocks_same_day_only() -> None:
    live = {"enabled": True, "mode": "live", "target_pct_of_margin": 1.0}
    desk = Desk([pos("a", False, 500_000, 3_000), pos("b", False, 500_000, 8_000)])  # 11k >= 10k
    h = Harness()
    await h.run(desk, cfg(live=live))
    assert sorted(s for s, _ in h.closed) == ["aCE", "aPE", "bCE", "bPE"]
    assert len(h.alerts) == 1 and "EXITING ALL" in h.alerts[0][1]  # real orders are announced
    assert all(why.startswith(bx.CLOSE_REASON) for _, why in h.closed)
    assert bx.entries_blocked(False, DAY, cfg(live=live)) is not None
    assert bx.entries_blocked(True, DAY, cfg(live=live)) is None  # paper book untouched
    assert bx.entries_blocked(False, date(2030, 1, 8), cfg(live=live)) is None  # next day free
    # switch off -> unblocked immediately
    off = {"enabled": False, "mode": "live", "target_pct_of_margin": 1.0}
    assert bx.entries_blocked(False, DAY, cfg(live=off)) is None


async def test_paper_profit_never_touches_live_book() -> None:
    live = {"enabled": True, "mode": "live", "target_pct_of_margin": 1.0}
    paper = {"enabled": True, "mode": "live", "target_pct_of_margin": 1.0}
    desk = Desk([pos("p", True, 500_000, 40_000), pos("l", False, 500_000, 1_000)])
    h = Harness()
    await h.run(desk, cfg(live=live, paper=paper))
    assert {s for s, _ in h.closed} == {"pCE", "pPE"}


async def test_seller_desk_positions_are_not_in_the_book() -> None:
    desk = Desk(
        [
            pos("d", True, 1_000_000, 90_000, stype="bull_put_spread"),
            pos("a", True, 1_000_000, 1_000),
        ]
    )
    h = Harness()
    await h.run(desk, cfg())
    assert bx.load_state(DAY)["paper"]["target_hit"] is None


async def test_losers_count_and_closed_today_pnl_counts() -> None:
    # +15k and -6k open, -2k booked earlier = 7k < 10k target
    desk = Desk([pos("a", True, 500_000, 15_000), pos("b", True, 500_000, -6_000)], booked=-2_000)
    h = Harness()
    await h.run(desk, cfg())
    assert bx.load_state(DAY)["paper"]["target_hit"] is None
    desk._repo.booked = 2_000  # 11k: hit; open set unchanged so the cache keeps -2k until TTL
    bx._booked_cache.clear()
    await h.run(desk, cfg(), "11:01")
    assert bx.load_state(DAY)["paper"]["target_hit"] is not None


async def test_peak_margin_target_does_not_shrink_when_a_strategy_closes() -> None:
    desk = Desk(
        [pos("a", True, 500_000, 4_000), pos("b", True, 500_000, 1_000)]
    )  # base 10L, target 10k
    h = Harness()
    await h.run(desk, cfg())
    del desk.positions["b"]  # base would be 5L (target 5k) without the peak rule
    await h.run(desk, cfg(), "11:01")
    assert bx.load_state(DAY)["paper"]["target_hit"] is None
    assert bx.load_state(DAY)["paper"]["peak_margin"] == 1_000_000


async def test_blind_mark_never_triggers() -> None:
    desk = Desk([pos("a", True, 100_000, 50_000)])
    h = Harness()

    async def partial(syms: list[str]) -> dict[str, float]:
        return {syms[0]: 1.0}

    h.ltp = partial  # type: ignore[method-assign]
    await h.run(desk, cfg())
    assert bx.load_state(DAY)["paper"]["target_hit"] is None


async def test_live_exit_survives_restart_and_retries_open_legs() -> None:
    live = {"enabled": True, "mode": "live", "target_pct_of_margin": 1.0}
    desk = Desk([pos("a", False, 100_000, 5_000)])
    h = Harness()
    await h.run(desk, cfg(live=live))
    bx._STATE.clear()  # restart: memory gone, state comes back from the DB
    bx._loaded.clear()
    desk2 = Desk(
        [pos("z", False, 100_000, -500)], store=desk._repo.store
    )  # a leg left open after a failed close
    assert bx.entries_blocked(False, DAY, cfg(live=live)) is None  # not loaded yet
    await bx.prepare(desk2, datetime(2030, 1, 7, 9, 18, tzinfo=IST), raw=cfg(live=live))
    assert bx.entries_blocked(False, DAY, cfg(live=live)) is not None
    h2 = Harness()
    await h2.run(desk2, cfg(live=live), "11:05")
    assert {s for s, _ in h2.closed} == {"zCE", "zPE"}


def test_invalid_config_disables_the_book() -> None:
    books, levels = bx.parse_cfg(
        {"live": {"enabled": True, "mode": "liev", "target_pct_of_margin": 1}, "paper": {"enabled": True,
         "mode": "shadow", "target_pct_of_margin": 0}, "shadow_levels_pct": [1, "x", 50, 0.5]}
    )  # fmt: skip
    assert books == {} and levels == (0.5, 1.0)


def test_book_query_does_not_shadow_the_desk_daily_loss_seed() -> None:
    """Regression earlier: the book query once reused the name realized_pnl_closed_on, silently replacing the
    desk's (day, *, is_paper) method, so the desk-wide daily-loss breaker seed failed on every restart.
    """
    import inspect

    from src.db.repositories.options import OptionsRepository

    seed = inspect.signature(OptionsRepository.realized_pnl_closed_on).parameters
    assert list(seed)[:2] == ["self", "day"] and "is_paper" in seed
    assert hasattr(OptionsRepository, "book_realized_pnl_opened_closed_on")


def _lock_cfg(**book: Any) -> dict[str, Any]:
    raw = cfg(**book)
    raw["giveback_lock_shadow"] = {
        "enabled": True,
        "arm_pct_of_margin": [0.5],
        "giveback_pct_of_peak": [30],
    }
    return raw


async def test_profit_lock_shadow_records_but_never_closes_even_in_live_mode() -> None:
    live = {"enabled": True, "mode": "live", "target_pct_of_margin": 5.0}  # target far away
    a = pos("a", False, 1_000_000, 6_000)  # arms at 0.5% = 5,000
    desk = Desk([a])
    h = Harness()
    await h.run(desk, _lock_cfg(live=live), "11:00")
    a.pnl = 4_000  # gave back 33% of the 6,000 peak
    await h.run(desk, _lock_cfg(live=live), "11:01")
    assert h.closed == []
    st = desk._repo.store[(DAY, "live")]["touches"]["giveback"]
    assert st["fired"]["0.5/30"]["mtm"] == 4_000 and st["fired"]["0.5/30"]["peak"] == 6_000
    assert st["fired"]["0.5/30"]["exit_cost_est"] > 0
    assert h.alerts == []  # logged and stored, never sent
    assert bx.entries_blocked(False, DAY, _lock_cfg(live=live)) is None


async def test_profit_lock_state_survives_restart() -> None:
    a = pos("a", True, 1_000_000, 6_000)
    desk = Desk([a])
    h = Harness()
    await h.run(desk, _lock_cfg(), "11:00")
    store = desk._repo.store
    bx._STATE.clear()
    bx._loaded.clear()
    a.pnl = 4_000
    desk2 = Desk([a], store=store)
    await h.run(desk2, _lock_cfg(), "11:05")
    assert "0.5/30" in store[(DAY, "paper")]["touches"]["giveback"]["fired"]  # peak 6,000 was kept


def test_reached_levels_puts_every_level_on_one_base() -> None:
    from datetime import datetime as _datetime

    from src.options.options_daily_book_exit import reached_levels

    t = [_datetime(2026, 1, 5, 10, m) for m in range(3)]
    samples = [(t[0], 2000.0), (t[1], 6000.0), (t[2], 1000.0)]
    got = reached_levels(samples, (0.25, 0.5, 0.75), 1_000_000.0)  # Rs2500 / 5000 / 7500
    assert got == {"0.25": t[1].isoformat(), "0.5": t[1].isoformat()}
    assert reached_levels(samples, (0.25,), 0.0) == {}
