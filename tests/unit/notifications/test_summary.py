"""Periodic position update + EOD summary tests, via fake repos/brokers/monitors."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from src.notifications.summary import (
    booked_today_items,
    build_eod_stats,
    build_options_snapshot,
    build_position_snapshot,
)


async def realized_pnl_today_by_mode(
    trade_repo: object, date_str: str, options_repo: object = None
) -> dict[bool, float]:
    """Per-mode total of everything booked that day."""
    out: dict[bool, float] = {}
    for mode in (True, False):
        items = await booked_today_items(trade_repo, date_str, options_repo, mode)
        out[mode] = sum(sum(v.values()) for v in items.values())
    return out


@dataclass
class _FakePos:
    symbol: str
    direction: str
    quantity: int
    fill_price: float
    current_sl: float
    current_target: float = 0.0
    product: str = "MIS"


class _FakeOrderMonitor:
    def __init__(self, positions: list[_FakePos]) -> None:
        self._positions = positions

    def get_monitored(self) -> list[_FakePos]:
        return self._positions


class _FakeBroker:
    def __init__(self, ltp_map: dict[str, float]) -> None:
        self._ltp_map = ltp_map

    async def get_ltp(self, symbols: list[str]) -> dict[str, float]:
        return {s: self._ltp_map.get(s, 0.0) for s in symbols}


async def test_build_position_snapshot_computes_unrealized_pnl() -> None:
    stacks = {
        "paper": {
            "order_monitor": _FakeOrderMonitor([_FakePos("RELIANCE", "BUY", 10, 2500.0, 2450.0)]),
            "broker": _FakeBroker({"RELIANCE": 2550.0}),
        },
        "live": {
            "order_monitor": _FakeOrderMonitor([]),
            "broker": _FakeBroker({}),
        },
    }
    rows = await build_position_snapshot(stacks)
    assert len(rows) == 1
    row = rows[0]
    assert row["is_paper"] is True
    assert row["symbol"] == "RELIANCE"
    assert row["unrealized_pnl"] == (2550.0 - 2500.0) * 10


async def test_build_position_snapshot_handles_short_direction() -> None:
    stacks = {
        "live": {
            "order_monitor": _FakeOrderMonitor([_FakePos("TCS", "SELL", 5, 3500.0, 3550.0)]),
            "broker": _FakeBroker({"TCS": 3400.0}),
        },
    }
    rows = await build_position_snapshot(stacks)
    assert rows[0]["unrealized_pnl"] == (3500.0 - 3400.0) * 5


async def test_build_position_snapshot_empty_when_flat() -> None:
    stacks = {"paper": {"order_monitor": _FakeOrderMonitor([]), "broker": _FakeBroker({})}}
    rows = await build_position_snapshot(stacks)
    assert rows == []


async def test_build_position_snapshot_ltp_failure_marks_price_missing() -> None:
    class _BrokenBroker:
        async def get_ltp(self, symbols: list[str]) -> dict[str, float]:
            raise ConnectionError("broker down")

    stacks = {
        "paper": {
            "order_monitor": _FakeOrderMonitor([_FakePos("X", "BUY", 1, 100.0, 90.0)]),
            "broker": _BrokenBroker(),
        },
    }
    rows = await build_position_snapshot(stacks)  # must not raise
    # Unknown, not 0: the entry-price fallback showed a fake flat ₹0 all day.
    assert rows[0]["ltp"] is None
    assert rows[0]["unrealized_pnl"] is None


class _Row(dict):
    """asyncpg.Record-like: supports both .get() and mapping-style access."""


class _FakeTradeRepo:
    def __init__(self, trades_rows: list[dict], paper_rows: list[dict]) -> None:
        self._trades_rows = trades_rows
        self._paper_rows = paper_rows

    async def closed_trades(self, limit: int = 500, is_paper: bool = False) -> list[dict]:
        return [_Row(r) for r in (self._paper_rows if is_paper else self._trades_rows)]

    async def daily_realized_pnl(self, date_str: str, is_paper: bool = False):
        from decimal import Decimal

        rows = self._paper_rows if is_paper else self._trades_rows
        total = sum(
            float(r["pnl_realized"])
            for r in rows
            if str(r.get("exit_timestamp", ""))[:10] == date_str
        )
        return Decimal(str(total))


def _mk_row(symbol: str, pnl: float, risk: float, exit_date: str):
    import datetime as _dt

    return {
        "symbol": symbol,
        "pnl_realized": pnl,
        "actual_risk_rupees": risk,
        "exit_timestamp": _dt.datetime.fromisoformat(exit_date + "T15:30:00"),
    }


async def test_build_eod_stats_splits_paper_and_live() -> None:
    live_rows = [_mk_row("RELIANCE", 500.0, 200.0, "2026-09-15")]
    paper_rows = [
        _mk_row("TCS", -100.0, 100.0, "2026-09-15"),
        _mk_row("WIPRO", 300.0, 150.0, "2026-09-15"),
        _mk_row("OLDONE", 999.0, 10.0, "2026-09-01"),  # different date, excluded
    ]
    repo = _FakeTradeRepo(live_rows, paper_rows)
    stats = await build_eod_stats(repo, "2026-09-15")
    assert stats["trade_count"] == 3
    assert stats["wins"] == 2
    assert stats["losses"] == 1
    assert stats["net_pnl"] == 500.0 - 100.0 + 300.0
    assert stats["best_symbol"] == "RELIANCE"
    assert stats["worst_symbol"] == "TCS"


async def test_build_eod_stats_empty_day() -> None:
    repo = _FakeTradeRepo([], [])
    stats = await build_eod_stats(repo, "2026-09-15")
    assert stats["trade_count"] == 0
    assert stats["net_pnl"] == 0.0
    assert stats["win_rate"] == 0.0


async def test_build_eod_stats_repo_failure_does_not_raise() -> None:
    class _BrokenRepo:
        async def closed_trades(self, limit: int = 500, is_paper: bool = False):
            raise ConnectionError("db down")

        async def daily_realized_pnl(self, date_str: str, is_paper: bool = False):
            raise ConnectionError("db down")

    stats = await build_eod_stats(_BrokenRepo(), "2026-09-15")  # must not raise
    assert stats["trade_count"] == 0


async def test_build_eod_stats_ignores_daily_realized_pnl_entirely() -> None:
    """Regression for the real bug: net_pnl must come from the same
    IST-filtered rows as trade_count/wins/losses, never from
    daily_realized_pnl()'s separate exit_timestamp::date SQL comparison,
    which is timezone-fragile (DB session timezone is never set to IST
    anywhere in this codebase) and can silently disagree with the correctly
    IST-filtered `closed` list — producing a real loss counted as "L 1" but
    displayed as a wrongly-green "Net P&L: ₹N"."""

    class _DisagreeingRepo:
        """closed_trades() correctly finds one lossy trade for today;
        daily_realized_pnl() (simulating the timezone bug) always returns 0,
        as if its date comparison missed every row."""

        async def closed_trades(self, limit: int = 500, is_paper: bool = False):
            if is_paper:
                return []
            return [_Row(_mk_row("STOCKA", -250.0, 100.0, "2026-09-15"))]

        async def daily_realized_pnl(self, date_str: str, is_paper: bool = False):
            from decimal import Decimal

            return Decimal("0")  # simulates the timezone-mismatched query

    stats = await build_eod_stats(_DisagreeingRepo(), "2026-09-15")

    assert stats["trade_count"] == 1
    assert stats["losses"] == 1
    assert stats["net_pnl"] == -250.0  # NOT 0.00 — the real bug's symptom


# ── build_options_snapshot ──────────────────────────────────────────────────


def _fake_desk(positions: list, is_paper: bool = True):  # type: ignore[no-untyped-def]
    """Minimal stand-in for SellerDesk — build_options_snapshot only reads
    .positions (dict keyed by position_id) and ._is_paper via getattr, so it
    never needs the real class's CRM/broker/repo dependencies."""

    class _Desk:
        pass

    desk = _Desk()
    desk.positions = {p.position_id: p for p in positions}  # type: ignore[attr-defined]
    desk._is_paper = is_paper  # type: ignore[attr-defined]
    return desk


def _leg(
    symbol: str,
    direction: str,
    premium: float,
    lots: int = 1,
    lot_size: int = 25,
    strike: float = 24000.0,
    instrument_type: str = "CE",
):  # type: ignore[no-untyped-def]
    from src.options.structure_selector import OptionLeg

    return OptionLeg(
        tradingsymbol=symbol,
        instrument_type=instrument_type,
        strike=strike,
        direction=direction,
        lots=lots,
        lot_size=lot_size,
        premium=premium,
    )


def _open_position(position_id: str, underlying: str, income_legs: list, protection_legs=None):  # type: ignore[no-untyped-def]
    import datetime as _dt

    from src.options.seller_desk import OpenPosition

    return OpenPosition(
        position_id=position_id,
        underlying=underlying,
        strategy_type="iron_condor",
        direction="credit",
        protection_legs=protection_legs or [],
        income_legs=income_legs,
        entry_premium=100.0,
        entry_margin=5000.0,
        expiry=_dt.date(2026, 9, 25),
        entered_at=_dt.datetime(2026, 9, 15, 10, 0, tzinfo=_dt.UTC),
    )


async def test_build_options_snapshot_empty_when_no_positions() -> None:
    desk = _fake_desk([])
    rows = await build_options_snapshot(desk, _FakeBroker({}))
    assert rows == []


async def test_build_options_snapshot_marks_to_market_short_leg() -> None:
    # SELL leg: profits when the current premium is BELOW the entry premium.
    pos = _open_position(
        "OPT-1", "NSE:NIFTY", income_legs=[_leg("NIFTY24000CE", "SELL", 100.0, lots=2)]
    )
    desk = _fake_desk([pos])
    broker = _FakeBroker({"NIFTY24000CE": 80.0})  # premium dropped 20 -> profit for the seller
    rows = await build_options_snapshot(desk, broker)
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "NSE:NIFTY"
    assert row["segment"] == "OPTIONS"
    assert row["structure_type"] == "iron_condor"
    assert row["position_id"] == "OPT-1"
    assert row["strike"] == 24000.0
    assert row["instrument_type"] == "CE"
    assert row["direction"] == "SELL"
    assert row["lots"] == 2
    assert row["premium"] == 100.0
    assert row["ltp"] == 80.0
    assert row["is_paper"] is True
    assert row["unrealized_pnl"] == (100.0 - 80.0) * (2 * 25)  # sign=-1 -> (80-100)*-1*qty


async def test_build_options_snapshot_returns_one_row_per_leg() -> None:
    """Regression: a real 2-leg bull_put_spread only ever
    showed as one netted row. Each leg must be its own row, sharing the same
    position_id so the formatter can group them back under one structure."""
    pos = _open_position(
        "OPT-SPREAD",
        "NSE:NIFTY",
        protection_legs=[
            _leg("NIFTY22900PE", "BUY", 33.175, lots=1, strike=22900.0, instrument_type="PE")
        ],
        income_legs=[
            _leg("NIFTY23200PE", "SELL", 78.225, lots=1, strike=23200.0, instrument_type="PE")
        ],
    )
    desk = _fake_desk([pos])
    broker = _FakeBroker({"NIFTY22900PE": 50.6, "NIFTY23200PE": 126.6})
    rows = await build_options_snapshot(desk, broker)

    assert len(rows) == 2
    assert {r["position_id"] for r in rows} == {"OPT-SPREAD"}
    by_strike = {r["strike"]: r for r in rows}
    assert set(by_strike) == {22900.0, 23200.0}
    long_leg = by_strike[22900.0]
    short_leg = by_strike[23200.0]
    assert long_leg["direction"] == "BUY"
    assert long_leg["unrealized_pnl"] == pytest.approx((50.6 - 33.175) * 25)
    assert short_leg["direction"] == "SELL"
    assert short_leg["unrealized_pnl"] == pytest.approx((78.225 - 126.6) * 25)


async def test_build_options_snapshot_ltp_failure_marks_price_missing() -> None:
    pos = _open_position(
        "OPT-2", "NSE:BANKNIFTY", income_legs=[_leg("BANKNIFTY52000PE", "SELL", 50.0)]
    )
    desk = _fake_desk([pos])

    class _BrokenBroker:
        async def get_ltp(self, symbols: list[str]) -> dict[str, float]:
            raise ConnectionError("down")

    rows = await build_options_snapshot(desk, _BrokenBroker())
    assert len(rows) == 1
    assert rows[0]["ltp"] is None  # unknown, not the entry premium
    assert rows[0]["unrealized_pnl"] is None


async def test_build_options_snapshot_live_desk_reports_is_paper_false() -> None:
    pos = _open_position("OPT-3", "NSE:NIFTY", income_legs=[_leg("NIFTY24000CE", "SELL", 100.0)])
    desk = _fake_desk([pos], is_paper=False)
    rows = await build_options_snapshot(desk, _FakeBroker({}))
    assert rows[0]["is_paper"] is False


async def test_build_options_snapshot_uses_each_positions_own_mode() -> None:
    """Regression (real message): a LIVE SENSEX short on a paper-mode desk was
    listed under [PAPER] -- rows took the desk's mode, not the position's."""
    live_pos = _open_position(
        "OPT-L", "BSE:SENSEX", income_legs=[_leg("SENSEX74200PE", "SELL", 810.0)]
    )
    live_pos.is_paper = False
    paper_pos = _open_position(
        "OPT-P", "NSE:NIFTY", income_legs=[_leg("NIFTY24000CE", "SELL", 100.0)]
    )
    paper_pos.is_paper = True
    rows = await build_options_snapshot(
        _fake_desk([live_pos, paper_pos], is_paper=True), _FakeBroker({})
    )
    assert {r["position_id"]: r["is_paper"] for r in rows} == {"OPT-L": False, "OPT-P": True}


async def test_build_options_snapshot_short_premium_leg_levels_from_entry_meta() -> None:
    pos = _open_position(
        "OPT-SP",
        "BSE:SENSEX",
        income_legs=[_leg("SENSEX74200PE", "SELL", 800.0, instrument_type="PE")],
        protection_legs=[_leg("SENSEX73000PE", "BUY", 50.0, instrument_type="PE")],
    )
    pos.strategy_type = "options_intraday_short_premium2"
    pos.meta = {"sl_pct": {"CE": 25.0, "PE": 25.0}, "target_pct": 50.0}
    rows = await build_options_snapshot(_fake_desk([pos]), _FakeBroker({}))
    by_dir = {r["direction"]: r for r in rows}
    assert by_dir["SELL"]["leg_sl"] == pytest.approx(1000.0)  # 800 x 1.25
    assert by_dir["SELL"]["leg_target"] == pytest.approx(400.0)  # 800 x (1 - 0.50)
    assert by_dir["BUY"]["leg_sl"] is None and by_dir["BUY"]["leg_target"] is None
    assert by_dir["SELL"]["pos_target"] is None and by_dir["SELL"]["pos_stop"] is None


async def test_eod_stats_for_one_mode_only_counts_that_mode() -> None:
    repo = _FakeTradeRepo(
        [_mk_row("RELIANCE", 500.0, 200.0, "2026-09-15")],
        [_mk_row("TCS", -100.0, 100.0, "2026-09-15")],
    )
    opts = _FakeOptionsRepo(
        [{"underlying": "NIFTY", "realized_pnl": 50.0}],
        [{"underlying": "SENSEX", "realized_pnl": -70.0}],
    )
    live = await build_eod_stats(repo, "2026-09-15", opts, is_paper=False)
    paper = await build_eod_stats(repo, "2026-09-15", opts, is_paper=True)
    assert live["net_pnl"] == 430.0 and live["trade_count"] == 2
    assert paper["net_pnl"] == -50.0 and paper["trade_count"] == 2


# ── realized_pnl_today_by_mode ──────────────────────────────────────────────


async def test_realized_pnl_today_by_mode_splits_paper_and_live() -> None:
    live_rows = [_mk_row("RELIANCE", 500.0, 200.0, "2026-09-15")]
    paper_rows = [
        _mk_row("TCS", -100.0, 100.0, "2026-09-15"),
        _mk_row("OLDONE", 999.0, 10.0, "2026-09-01"),  # different date, excluded
    ]
    repo = _FakeTradeRepo(live_rows, paper_rows)
    out = await realized_pnl_today_by_mode(repo, "2026-09-15")
    assert out[False] == 500.0  # live
    assert out[True] == -100.0  # paper


async def test_realized_pnl_today_by_mode_repo_failure_returns_zeros() -> None:
    class _BrokenRepo:
        async def closed_trades(self, limit: int = 500, is_paper: bool = False):
            raise ConnectionError("db down")

    out = await realized_pnl_today_by_mode(_BrokenRepo(), "2026-09-15")  # must not raise
    assert out == {True: 0.0, False: 0.0}


async def test_a_leg_closed_inside_a_still_open_position_is_booked_realised_pnl() -> None:
    """The 15-min Position update showed 'Booked (realized): 0' and a total that ignored a stopped-out leg:
    the realised figure only counted positions that had fully CLOSED. Legs closed inside an open position
    are booked money too -- read from the saved legs, so every strategy feeds it with no special code.
    """

    class _OptionsRepo:
        async def closed_positions_on(self, day, *, is_paper):  # type: ignore[no-untyped-def]
            return [{"underlying": "NIFTY", "realized_pnl": 500.0}] if is_paper else []

        async def closed_legs_pnl_by_strategy_on(self, day, *, is_paper):  # type: ignore[no-untyped-def]
            return {"sp": -1560.0} if is_paper else {}

    repo = _FakeTradeRepo([], [_mk_row("TCS", 100.0, 100.0, "2026-09-15")])
    out = await realized_pnl_today_by_mode(repo, "2026-09-15", _OptionsRepo())
    assert out[True] == 100.0 + 500.0 - 1560.0  # equity + fully-closed options + the closed leg
    assert out[False] == 0.0


async def test_open_legs_booked_failure_never_breaks_the_update() -> None:
    class _BrokenOptionsRepo:
        async def closed_positions_on(self, day, *, is_paper):  # type: ignore[no-untyped-def]
            return []

        async def closed_legs_pnl_by_strategy_on(self, day, *, is_paper):  # type: ignore[no-untyped-def]
            raise ConnectionError("db down")

    out = await realized_pnl_today_by_mode(
        _FakeTradeRepo([], []), "2026-09-15", _BrokenOptionsRepo()
    )
    assert out == {True: 0.0, False: 0.0}


# ── market_holiday_loop: the one message on a weekday NSE holiday ──────────────
def _run_holiday_loop(
    monkeypatch: pytest.MonkeyPatch,
    when: datetime,
    already: bool = False,
    changes: dict[str, list[object]] | None = None,
) -> list[dict[str, object]]:
    import asyncio

    from src.notifications import notifier as notifier_mod
    from src.notifications import summary

    sent: list[dict[str, object]] = []

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def]
            return when

    async def _already(key: str) -> bool:
        return already

    async def _sync(today: date) -> dict[str, list[object]] | None:
        return changes

    monkeypatch.setattr(summary, "datetime", _Clock)
    monkeypatch.setattr(summary, "sync_holidays", _sync)
    monkeypatch.setattr(summary, "get_notifier", lambda: object())
    monkeypatch.setattr(summary, "already_sent", _already)
    monkeypatch.setattr(
        notifier_mod, "notify", lambda kind, **kw: sent.append({"kind": kind, **kw})
    )

    async def _go() -> None:
        stop = asyncio.Event()
        orig = asyncio.wait_for
        calls = {"n": 0}

        async def _fast(aw, timeout):  # type: ignore[no-untyped-def]  # noqa: ASYNC109
            calls["n"] += 1
            if calls["n"] == 1:  # startup quiet-window wait elapses
                aw.close()
                raise TimeoutError
            stop.set()
            return await orig(aw, 0.01)

        monkeypatch.setattr(asyncio, "wait_for", _fast)
        await summary.market_holiday_loop(stop)

    asyncio.run(_go())
    return sent


_IST_TZ = ZoneInfo("Asia/Kolkata")


def test_weekday_holiday_sends_one_holiday_message(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _run_holiday_loop(
        monkeypatch, datetime(2026, 10, 2, 8, 5, tzinfo=_IST_TZ)
    )  # Gandhi Jayanti
    assert len(sent) == 1
    assert sent[0]["name"] == "Mahatma Gandhi Jayanti"
    assert sent[0]["dedupe_key"] == "holiday:2026-10-02"


def test_holiday_message_waits_for_the_notice_time(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run_holiday_loop(monkeypatch, datetime(2026, 10, 2, 6, 0, tzinfo=_IST_TZ)) == []


def test_holiday_message_not_repeated_after_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (
        _run_holiday_loop(monkeypatch, datetime(2026, 10, 2, 9, 0, tzinfo=_IST_TZ), already=True)
        == []
    )


def test_weekend_and_normal_trading_day_send_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run_holiday_loop(monkeypatch, datetime(2026, 10, 3, 9, 0, tzinfo=_IST_TZ)) == []  # Sat
    assert _run_holiday_loop(monkeypatch, datetime(2026, 10, 1, 9, 0, tzinfo=_IST_TZ)) == []  # Thu


class _FakeOptionsRepo:
    def __init__(self, paper: list[dict], live: list[dict] | None = None) -> None:
        self._paper = paper
        self._live = live or []

    async def closed_positions_on(self, day, *, is_paper: bool) -> list[dict]:
        return self._paper if is_paper else self._live


async def test_options_only_day_is_counted_in_eod_and_realized() -> None:
    """earlier: +1995.50 options profit, zero equity closes, was reported as 0."""
    opts = _FakeOptionsRepo([{"underlying": "NSE:NIFTY", "realized_pnl": 1995.5}])
    stats = await build_eod_stats(_FakeTradeRepo([], []), "2026-10-05", opts)
    assert stats["trade_count"] == 1 and stats["wins"] == 1
    assert stats["net_pnl"] == 1995.5 and stats["booked_options"] == 1995.5
    assert stats["booked_equity"] == 0.0
    realized = await realized_pnl_today_by_mode(_FakeTradeRepo([], []), "2026-10-05", opts)
    assert realized == {True: 1995.5, False: 0.0}


async def test_options_incomplete_close_is_flagged_not_invented() -> None:
    opts = _FakeOptionsRepo([{"underlying": "NSE:NIFTY", "realized_pnl": None}])
    stats = await build_eod_stats(_FakeTradeRepo([], []), "2026-10-05", opts)
    assert stats["trade_count"] == 1 and stats["options_incomplete"] == 1
    assert stats["net_pnl"] == 0.0


async def test_build_position_snapshot_labels_the_broker_of_each_live_stack() -> None:
    stacks = {
        "paper": {
            "order_monitor": _FakeOrderMonitor([_FakePos("AAA", "BUY", 1, 10.0, 9.0)]),
            "broker": _FakeBroker({}),
        },
        "live:kite": {
            "order_monitor": _FakeOrderMonitor([_FakePos("BBB", "BUY", 1, 10.0, 9.0)]),
            "broker": _FakeBroker({}),
        },
        "live:angel_one": {
            "order_monitor": _FakeOrderMonitor([_FakePos("CCC", "BUY", 1, 10.0, 9.0)]),
            "broker": _FakeBroker({}),
        },
        "live": {  # legacy bare key: single live stack, broker unknown
            "order_monitor": _FakeOrderMonitor([_FakePos("DDD", "BUY", 1, 10.0, 9.0)]),
            "broker": _FakeBroker({}),
        },
    }
    rows = {r["symbol"]: r for r in await build_position_snapshot(stacks)}
    assert rows["AAA"]["broker"] is None
    assert rows["BBB"]["broker"] == "kite"
    assert rows["CCC"]["broker"] == "angel_one"
    assert rows["DDD"]["broker"] is None


async def test_eod_options_pnl_is_split_by_strategy_and_adds_up() -> None:
    """User request earlier: the EOD options figure broken down per strategy,
    including legs booked inside still-open positions (per-leg stops)."""

    class _Repo:
        async def closed_positions_on(self, day, *, is_paper):  # type: ignore[no-untyped-def]
            return [
                {"underlying": "NIFTY", "strategy_type": "iron_condor", "realized_pnl": 900.0},
                {"underlying": "NIFTY", "strategy_type": "iron_condor", "realized_pnl": -100.0},
                {"underlying": "SENSEX", "strategy_type": "sp2", "realized_pnl": -300.0},
            ]

        async def closed_legs_pnl_by_strategy_on(self, day, *, is_paper):  # type: ignore[no-untyped-def]
            return {"sp2": -1200.0, "sp1": 450.0}

    stats = await build_eod_stats(_FakeTradeRepo([], []), "2026-10-30", _Repo(), is_paper=False)
    assert stats["options_by_strategy"] == {"iron_condor": 800.0, "sp2": -1500.0, "sp1": 450.0}
    assert stats["booked_options"] == pytest.approx(sum(stats["options_by_strategy"].values()))


async def test_position_update_includes_a_live_mis_position() -> None:
    """A filled live MIS trade reaches the 15-minute Telegram update once it is tracked."""
    from unittest.mock import AsyncMock, MagicMock

    from src.execution.order_lifecycle import MonitoredPosition
    from src.notifications.summary import build_position_snapshot

    pos = MonitoredPosition(
        agent_trade_id="T1",
        symbol="ABCSTOCK",
        direction="BUY",
        quantity=10,
        fill_price=500.0,
        initial_sl=490.0,
        current_sl=490.0,
        initial_target=520.0,
        current_target=520.0,
        product="MIS",
    )
    monitor = MagicMock()
    monitor.get_monitored.return_value = [pos]
    broker = MagicMock()
    broker.get_ltp = AsyncMock(return_value={"ABCSTOCK": 505.0})
    rows = await build_position_snapshot({"live": {"order_monitor": monitor, "broker": broker}})
    assert rows[0]["symbol"] == "ABCSTOCK"
    assert rows[0]["is_paper"] is False
    assert rows[0]["current_sl"] == 490.0


async def test_booked_today_counts_only_what_was_sold_today() -> None:
    day = date(2026, 9, 15)

    class _Repo(_FakeTradeRepo):
        async def partial_exits(self, trade_ids, on, *, is_paper):  # type: ignore[no-untyped-def]
            def part(tid, symbol, pnl, when):  # type: ignore[no-untyped-def]
                return {
                    "trade_id": tid,
                    "symbol": symbol,
                    "segment": "SWING",
                    "pnl": pnl,
                    "day": when,
                }

            return [
                part("T1", "AAA", 500.0, date(2026, 9, 10)),  # earlier part of a trade closed today
                part("T1", "AAA", 100.0, day),  # already inside T1's whole-trade P&L
                part("T9", "NSE:OPEN", 70.0, day),  # part-sale on a still-open trade
            ]

    rows = [
        {
            **_mk_row("NSE:AAA", 800.0, 100.0, "2026-09-15"),
            "product": "CNC",
            "agent_trade_id": "T1",
        },
        {**_mk_row("BBB", -150.0, 100.0, "2026-09-15"), "product": "MIS", "agent_trade_id": "T2"},
    ]
    opts = _FakeOptionsRepo(
        [{"strategy_type": "condor", "realized_pnl": -400.0, "earlier_legs_pnl": -100.0}]
    )
    repo = _Repo([], rows)

    items = await booked_today_items(repo, "2026-09-15", opts, True)
    stats = await build_eod_stats(repo, "2026-09-15", opts, is_paper=True)

    assert items == {
        "SWING": {"OPEN": 70.0, "AAA": 300.0},
        "INTRADAY": {"BBB": -150.0},
        "OPTIONS": {"condor": -300.0},
    }
    assert stats["booked_items"] == items
    assert stats["net_pnl"] == -80.0


# ── same loop: warn while next year's holiday list is missing ─────────────────
def _only_2026_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.market import calendar

    monkeypatch.setattr(calendar, "_cache", {date(2026, 1, 26)})


def test_missing_next_year_holiday_list_warns_on_a_trading_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.notifications.events import EventKind

    _only_2026_listed(monkeypatch)
    sent = _run_holiday_loop(monkeypatch, datetime(2026, 12, 15, 8, 5, tzinfo=_IST_TZ))
    assert [(m["kind"], m["year"], m["dedupe_key"]) for m in sent] == [
        (EventKind.HOLIDAY_LIST_MISSING, 2027, "holiday_list:2026-12-15")
    ]


def test_holiday_list_warning_is_quiet_on_weekends_and_before_notice_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _only_2026_listed(monkeypatch)
    assert _run_holiday_loop(monkeypatch, datetime(2026, 12, 19, 9, 0, tzinfo=_IST_TZ)) == []  # Sat
    assert _run_holiday_loop(monkeypatch, datetime(2026, 12, 15, 6, 0, tzinfo=_IST_TZ)) == []


def test_holidays_added_from_nse_are_announced(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.notifications.events import EventKind, NotificationEvent
    from src.notifications.formatter import format_event

    changes = {"added": [(date(2027, 1, 26), "Test Day")], "not_on_nse": []}
    sent = _run_holiday_loop(
        monkeypatch, datetime(2026, 10, 1, 8, 5, tzinfo=_IST_TZ), changes=changes
    )
    assert [m["kind"] for m in sent] == [EventKind.HOLIDAY_LIST_UPDATED]
    text = format_event(
        NotificationEvent(
            kind=EventKind.HOLIDAY_LIST_UPDATED, is_paper=True, payload={"added": sent[0]["added"]}
        )
    )
    assert "Tue 26 Jan 2027" in text and "Test Day" in text
