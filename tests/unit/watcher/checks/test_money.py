"""Money checks: normal / breach / cannot-run per check, plus the named review-focus cases."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from src.watcher.__main__ import run_due
from src.watcher.checks import ALL_CHECKS
from src.watcher.checks import money as m
from src.watcher.config import DEFAULT_PATH, WatcherConfig
from src.watcher.runner import run_check
from src.watcher.types import CheckContext

IST = ZoneInfo("Asia/Kolkata")


def ctx(h: int, mi: int = 0, *, day: date = date(2026, 1, 5), trading=True, session=None, cfg=None):
    now = datetime(day.year, day.month, day.day, h, mi, tzinfo=IST)
    if session is None:
        session = trading and 9 * 60 + 15 <= h * 60 + mi < 15 * 60 + 30
    return CheckContext(now=now, trading_day=trading, in_session=session, cfg=cfg or {})


def utc(h: int, mi: int = 0, *, day: date = date(2026, 1, 5)) -> datetime:
    return datetime(day.year, day.month, day.day, h, mi, tzinfo=UTC)


class FakeDB:
    """Returns canned rows per table, found by name in the SQL; records SQL and args."""

    def __init__(self, **rows):
        self.rows = rows
        self.sql: list[str] = []
        self.args: list[tuple] = []

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        self.args.append(args)
        for table, rows in self.rows.items():
            if f"FROM {table}" in sql:
                return list(rows)
        return []


class BoomDB:
    async def fetch(self, sql, *args):
        raise RuntimeError("db down")


def data(paper=(), live=()):
    return {"paper_trades": list(paper), "trades": list(live)}


# ---- registration / config ------------------------------------------------------------------


def test_five_checks_registered_with_intervals():
    ids = {c.id: (c.interval_s, c.group) for c in ALL_CHECKS}
    assert ids["money.closed_missing_pnl"] == (900, "money")
    assert ids["money.pnl_mismatch"] == (900, "money")
    assert ids["money.fill_outside_bar"] == (900, "money")
    assert ids["money.loss_beyond_risk"] == (300, "money")
    assert ids["money.recon_stale_or_gaps"] == (120, "money")


def test_config_blocks_present():
    blocks = json.loads(DEFAULT_PATH.read_text(encoding="utf-8"))["checks"]
    assert blocks["money.closed_missing_pnl"] == {"lookback_days": 3}
    assert blocks["money.pnl_mismatch"]["enabled"] is True
    assert blocks["money.pnl_mismatch"]["tolerance_pct"] == 0.5
    assert blocks["money.fill_outside_bar"]["tolerance_pct"] == 0.1
    assert blocks["money.loss_beyond_risk"]["loss_risk_multiple"] == 1.5
    for cid in ("pnl_mismatch", "fill_outside_bar", "loss_beyond_risk"):
        assert blocks[f"money.{cid}"]["lookback_days"] == 3
    assert blocks["money.recon_stale_or_gaps"] == {"stale_minutes": 15}


async def test_run_due_skips_check_disabled_in_config():
    cfg = WatcherConfig(
        enabled=True,
        tick_s=30,
        check_timeout_s=5,
        clear_after_runs=2,
        heartbeat_dead_s=90,
        notify={},
        checks={"money.pnl_mismatch": {"enabled": False, "tolerance_pct": 0.5}},
        loops={},
    )
    res = await run_due(cfg, BoomDB(), [m.PnlMismatch()], {}, force=True)
    assert res == []  # not run at all: neither OK nor UNKNOWN


# ---- money.closed_missing_pnl ---------------------------------------------------------------

MISS_CFG = {"lookback_days": 3}


def done(id_=1, pnl=Decimal("10.5"), exit_price=Decimal("101"), symbol="TESTSYM"):
    return {
        "id": id_,
        "symbol": symbol,
        "exit_timestamp": utc(9, 0),
        "pnl_realized": pnl,
        "exit_price": exit_price,
    }


def test_missing_pnl_normal():
    assert m.ClosedMissingPnl().evaluate(data(paper=[done()]), ctx(11, cfg=MISS_CFG)) == []


def test_missing_pnl_breach_pnl_or_exit_price_null():
    d = data(paper=[done(1, pnl=None)], live=[done(2, exit_price=None)])
    fs = m.ClosedMissingPnl().evaluate(d, ctx(11, cfg=MISS_CFG))
    assert [(f.mode, f.severity, f.subject) for f in fs] == [
        ("paper", "P2", "paper_trades#1"),
        ("live", "P2", "trades#2"),
    ]
    assert fs[0].message.startswith("PAPER ") and fs[1].message.startswith("LIVE ")
    assert "P&L" in fs[0].message and "exit price" in fs[1].message


def test_missing_pnl_zero_pnl_is_not_missing():
    assert m.ClosedMissingPnl().evaluate(data(paper=[done(pnl=Decimal(0))]), ctx(11)) == []


async def test_missing_pnl_fetch_uses_lookback_and_closed_state():
    db = FakeDB()
    await m.ClosedMissingPnl().fetch(db, ctx(11, cfg=MISS_CFG))
    assert len(db.sql) == 2 and all("'CLOSED'" in s for s in db.sql)
    assert db.args[0][0] == datetime(2026, 1, 2, 0, 0, tzinfo=IST)  # IST midnight, 3 days back


def test_missing_pnl_closed_row_with_no_exit_time_is_found():
    row = {**done(3), "exit_timestamp": None, "updated_at": utc(9, 0)}
    fs = m.ClosedMissingPnl().evaluate(data(live=[row]), ctx(11, cfg=MISS_CFG))
    assert len(fs) == 1 and fs[0].subject == "trades#3" and "exit time" in fs[0].message


async def test_missing_pnl_fetch_bounds_null_exit_time_by_updated_at():
    db = FakeDB()
    await m.ClosedMissingPnl().fetch(db, ctx(11, cfg=MISS_CFG))
    assert all(
        "COALESCE(exit_timestamp, updated_at) >= $1" in s and "exit_timestamp IS NULL" in s
        for s in db.sql
    )


async def test_missing_pnl_cannot_run_is_unknown():
    assert (await run_check(m.ClosedMissingPnl(), BoomDB(), ctx(11, cfg=MISS_CFG), 5)).status == (
        "UNKNOWN"
    )
    # a missing config key is also UNKNOWN, never OK
    assert (await run_check(m.ClosedMissingPnl(), FakeDB(), ctx(11), 5)).status == "UNKNOWN"


# ---- money.pnl_mismatch ---------------------------------------------------------------------

MIS_CFG = {"enabled": True, "tolerance_pct": 0.5, "lookback_days": 3}


def pm(
    direction="long",
    fill=100,
    exit_=102,
    qty=10,
    oq=10,
    charges=5,
    partial=0,
    pnl=15,
    id_=1,
    pq=0,
):
    return {
        "id": id_,
        "symbol": "TESTSYM",
        "direction": direction,
        "fill_price": Decimal(fill),
        "exit_price": Decimal(exit_),
        "quantity": qty,
        "original_quantity": oq,
        "partial_qty_booked": pq,
        "charges_taxes": None if charges is None else Decimal(charges),
        "partial_pnl_booked": Decimal(partial),
        "pnl_realized": Decimal(pnl),
    }


def test_pnl_mismatch_normal_long_and_short():
    short = pm("short", fill=100, exit_=98, pnl=15)
    assert m.PnlMismatch().evaluate(data(paper=[pm(), short]), ctx(16, cfg=MIS_CFG)) == []


def partial_trade(pnl, **kw):
    """Engine bookkeeping for a partial exit (order_lifecycle book_partial + close): 100 bought
    at 100; 40 sold at 104 (gross 160, its own costs 10, so ``partial_pnl_booked`` = 150 net);
    the remaining 60 closed at 102 (gross 120, own costs 20). ``charges_taxes`` is the WHOLE
    trade's cost (30). ``pnl_realized`` = last leg net 100 + partial 150 = 250."""
    base = {"qty": 60, "oq": 100, "partial": 150, "charges": 30, "pq": 40, "pnl": pnl}
    return pm(exit_=102, **{**base, **kw})


def test_pnl_mismatch_engine_partial_bookkeeping_is_not_a_mismatch():
    # 250 = 120 gross + 150 partial - 20 (last leg's own costs only): inside [240, 270]
    assert m.PnlMismatch().evaluate(data(paper=[partial_trade(250)]), ctx(16, cfg=MIS_CFG)) == []
    # all costs on the last leg and none on it are the two edges of the engine's range
    for edge in (240, 270):
        assert (
            m.PnlMismatch().evaluate(data(paper=[partial_trade(edge)]), ctx(16, cfg=MIS_CFG)) == []
        )


def test_pnl_mismatch_partial_costs_are_not_charged_twice():
    # the old "gross + partial - charges" form is 240 and its slack is 50, so 250 passed by luck;
    # with a tight tolerance only the engine's own range accepts it
    tight = {**MIS_CFG, "tolerance_pct": 0.01}
    assert m.PnlMismatch().evaluate(data(live=[partial_trade(250)]), ctx(16, cfg=tight)) == []
    assert m.PnlMismatch().evaluate(data(live=[partial_trade(235)]), ctx(16, cfg=tight))


def test_pnl_mismatch_partial_trade_far_outside_range_is_a_finding():
    fs = m.PnlMismatch().evaluate(data(paper=[partial_trade(100, id_=4)]), ctx(16, cfg=MIS_CFG))
    assert len(fs) == 1 and fs[0].subject == "paper_trades#4"
    assert fs[0].evidence["expected_low"] == 240.0 and fs[0].evidence["expected_high"] == 270.0


def test_pnl_mismatch_same_day_sweep_form_is_accepted():
    # closed_fill_sweep rewrites the row as ONE leg over the full quantity (60 + 40 booked):
    # (102 - 100) x 100 - 30 = 170, below the engine range [240, 270] by more than tolerance
    row = partial_trade(170, id_=5)
    assert m.PnlMismatch().evaluate(data(live=[row]), ctx(16, cfg=MIS_CFG)) == []
    # without the sweep's partial quantity the same number is a real mismatch
    stray = partial_trade(170, id_=6, pq=0)
    assert len(m.PnlMismatch().evaluate(data(live=[stray]), ctx(16, cfg=MIS_CFG))) == 1


def test_pnl_mismatch_breach_outside_tolerance_of_notional():
    # range 15..20, stored -40: 55 below the low on notional 1000 = 5.5% > 0.5%
    fs = m.PnlMismatch().evaluate(data(live=[pm(pnl=-40, id_=9)]), ctx(16, cfg=MIS_CFG))
    assert len(fs) == 1 and fs[0].severity == "P2" and fs[0].mode == "live"
    assert fs[0].subject == "trades#9" and fs[0].message.startswith("LIVE ")
    assert fs[0].evidence["expected_low"] == 15.0 and fs[0].evidence["pnl_realized"] == -40.0


def test_pnl_mismatch_small_gap_within_tolerance_is_fine():
    # range 15..20: 4 above the top is 0.4% of notional 1000 (< 0.5%), 6 above is 0.6%
    assert m.PnlMismatch().evaluate(data(paper=[pm(pnl=24)]), ctx(16, cfg=MIS_CFG)) == []
    assert len(m.PnlMismatch().evaluate(data(paper=[pm(pnl=26)]), ctx(16, cfg=MIS_CFG))) == 1


async def test_pnl_mismatch_fetch_window_and_yesterdays_fault_still_found():
    db = FakeDB()
    await m.PnlMismatch().fetch(db, ctx(11, cfg=MIS_CFG))
    assert db.args[0][0] <= datetime(2026, 1, 4, 0, 0, tzinfo=IST)  # covers yesterday
    yesterday_fault = pm(pnl=-40, id_=11)
    assert len(m.PnlMismatch().evaluate(data(paper=[yesterday_fault]), ctx(11, cfg=MIS_CFG))) == 1


def test_pnl_mismatch_null_charges_count_as_zero_and_null_pnl_skipped():
    assert (
        m.PnlMismatch().evaluate(data(paper=[pm(charges=None, pnl=22)]), ctx(16, cfg=MIS_CFG)) == []
    )
    row = pm()
    row["pnl_realized"] = None  # that is closed_missing_pnl's business
    assert m.PnlMismatch().evaluate(data(paper=[row]), ctx(16, cfg=MIS_CFG)) == []


def test_pnl_mismatch_unknown_direction_cannot_run():
    with pytest.raises(ValueError, match="direction"):
        m.PnlMismatch().evaluate(data(paper=[pm("sideways")]), ctx(16, cfg=MIS_CFG))


async def test_pnl_mismatch_cannot_run_is_unknown():
    assert (await run_check(m.PnlMismatch(), BoomDB(), ctx(16, cfg=MIS_CFG), 5)).status == "UNKNOWN"


# ---- money.fill_outside_bar -----------------------------------------------------------------

FOB_CFG = {"tolerance_pct": 0.1, "paper_tolerance_pct": 0.4, "lookback_days": 3}


def fb(fill=100.0, low=99.0, high=101.0, id_=1):
    return {
        "id": id_,
        "symbol": "TESTSYM",
        "fill_price": Decimal(str(fill)),
        "fill_timestamp": utc(5, 2),
        "low": None if low is None else Decimal(str(low)),
        "high": None if high is None else Decimal(str(high)),
    }


def test_fill_outside_bar_normal_inside_and_edge_tolerance():
    d = data(live=[fb(100), fb(99.0), fb(101.1, id_=2)])  # 101.1 is within 101 * 1.001
    assert m.FillOutsideBar().evaluate(d, ctx(11, cfg=FOB_CFG)) == []


def test_fill_outside_bar_breach_below_low_and_above_high():
    d = data(live=[fb(98.8, id_=3), fb(101.2, id_=4)])
    fs = m.FillOutsideBar().evaluate(d, ctx(11, cfg=FOB_CFG))
    assert [(f.mode, f.severity, f.subject) for f in fs] == [
        ("live", "P2", "trades#3"),
        ("live", "P2", "trades#4"),
    ]
    assert fs[0].message.startswith("LIVE ") and "below" in fs[0].message
    assert "above" in fs[1].message


def test_fill_outside_bar_no_candle_is_not_finding():
    d = data(paper=[fb(500, low=None, high=None)], live=[fb(500, low=None, high=None)])
    assert m.FillOutsideBar().evaluate(d, ctx(11, cfg=FOB_CFG)) == []


def test_fill_outside_bar_paper_gets_the_simulated_slippage_allowance():
    # paper MARKET fills move up to 0.3% against the bar; 0.2% below the low is by design
    row = fb(98.8)  # 0.2% below the 99 low
    assert m.FillOutsideBar().evaluate(data(paper=[row]), ctx(11, cfg=FOB_CFG)) == []
    assert len(m.FillOutsideBar().evaluate(data(live=[row]), ctx(11, cfg=FOB_CFG))) == 1
    far = fb(98.0)  # 1% below the low: past any slippage
    assert len(m.FillOutsideBar().evaluate(data(paper=[far]), ctx(11, cfg=FOB_CFG))) == 1


async def test_fill_outside_bar_fetch_joins_closed_5m_bar_of_todays_fills():
    db = FakeDB()
    await m.FillOutsideBar().fetch(db, ctx(11, cfg=FOB_CFG))
    assert len(db.sql) == 2
    for s, a in zip(db.sql, db.args, strict=True):
        assert "ohlcv_candles" in s and "'5m'" in s and "LEFT JOIN" in s
        assert a[0] == datetime(2026, 1, 2, 0, 0, tzinfo=IST)  # fills in the 3-day window
        assert a[1] == datetime(2026, 1, 5, 11, 0, tzinfo=IST)  # bar must be complete by now


def test_fill_outside_bar_yesterdays_fault_is_still_found_today():
    row = {**fb(98.0, id_=8), "fill_timestamp": utc(5, 2, day=date(2026, 1, 2))}
    fs = m.FillOutsideBar().evaluate(data(live=[row]), ctx(11, cfg=FOB_CFG))
    assert len(fs) == 1 and fs[0].subject == "trades#8"


async def test_fill_outside_bar_cannot_run_is_unknown():
    assert (await run_check(m.FillOutsideBar(), BoomDB(), ctx(11, cfg=FOB_CFG), 5)).status == (
        "UNKNOWN"
    )


# ---- money.loss_beyond_risk -----------------------------------------------------------------

LBR_CFG = {"loss_risk_multiple": 1.5, "lookback_days": 3}


def lr(pnl=-100, risk=100, fill=100, sl=99, oq=100, id_=1, intended=None):
    return {
        "id": id_,
        "symbol": "TESTSYM",
        "pnl_realized": Decimal(pnl),
        "actual_risk_rupees": None if risk is None else Decimal(risk),
        "fill_price": Decimal(fill),
        "intended_price": None if intended is None else Decimal(intended),
        "initial_sl": None if sl is None else Decimal(sl),
        "original_quantity": oq,
    }


def test_loss_beyond_risk_normal_loss_within_multiple():
    assert m.LossBeyondRisk().evaluate(data(paper=[lr(pnl=-150)]), ctx(16, cfg=LBR_CFG)) == []


def test_loss_beyond_risk_breach_on_actual_risk_rupees():
    fs = m.LossBeyondRisk().evaluate(data(live=[lr(pnl=-151, id_=5)]), ctx(16, cfg=LBR_CFG))
    assert len(fs) == 1 and fs[0].severity == "P1" and fs[0].mode == "live"
    assert fs[0].subject == "trades#5" and fs[0].message.startswith("LIVE ")
    assert fs[0].evidence["risk_source"] == "actual_risk_rupees"


def test_loss_beyond_risk_falls_back_to_initial_sl_when_actual_risk_never_written():
    # the engine never writes actual_risk_rupees on closed rows: planned risk = |fill - sl| x qty
    row = lr(pnl=-400, risk=None, fill=100, sl=98, oq=100)  # planned 200, 2R loss
    fs = m.LossBeyondRisk().evaluate(data(paper=[row]), ctx(16, cfg=LBR_CFG))
    assert len(fs) == 1 and fs[0].evidence["risk_source"] == "initial_sl"
    ok = lr(pnl=-250, risk=None, fill=100, sl=98, oq=100)  # 1.25R
    assert m.LossBeyondRisk().evaluate(data(paper=[ok]), ctx(16, cfg=LBR_CFG)) == []


def test_loss_beyond_risk_favourable_fill_plain_1r_stop_out_raises_nothing():
    # signal price 100, stop 98 (risk 2). Filled at 99: the engine re-anchors the stop to
    # 97 (fill - signal risk), so a plain stop-out loses 2 x 100 = 200 = exactly 1R of the
    # signal risk. |fill - initial_sl| alone is 1 -> 100 -> would read 2R.
    row = lr(pnl=-200, risk=None, fill=99, sl=98, oq=100, intended=100)
    assert m.LossBeyondRisk().evaluate(data(paper=[row]), ctx(16, cfg=LBR_CFG)) == []
    # and a real 2R loss on the same trade still fires
    bad = lr(pnl=-400, risk=None, fill=99, sl=98, oq=100, intended=100, id_=2)
    assert len(m.LossBeyondRisk().evaluate(data(paper=[bad]), ctx(16, cfg=LBR_CFG))) == 1


def test_loss_beyond_risk_adverse_fill_uses_the_fill_distance():
    # filled at 101 against a 100 signal: the stop distance from the fill is 3
    row = lr(pnl=-500, risk=None, fill=101, sl=98, oq=100, intended=100)
    fs = m.LossBeyondRisk().evaluate(data(paper=[row]), ctx(16, cfg=LBR_CFG))
    assert len(fs) == 1 and fs[0].evidence["risk_rupees"] == 300.0


def test_loss_beyond_risk_no_planned_risk_recorded_is_p2():
    for sl in (None, 0):
        row = lr(pnl=-9999, risk=0, fill=100, sl=sl, intended=100)
        fs = m.LossBeyondRisk().evaluate(data(live=[row]), ctx(16, cfg=LBR_CFG))
        assert len(fs) == 1 and fs[0].severity == "P2" and fs[0].mode == "live"
        assert "no planned risk recorded" in fs[0].message and fs[0].message.startswith("LIVE ")


def test_loss_beyond_risk_zero_width_stop_counts_as_no_planned_risk():
    row = lr(pnl=-50, risk=None, fill=100, sl=100, intended=100)
    fs = m.LossBeyondRisk().evaluate(data(paper=[row]), ctx(16, cfg=LBR_CFG))
    assert len(fs) == 1 and fs[0].severity == "P2"


def test_loss_beyond_risk_profit_is_never_a_finding():
    assert m.LossBeyondRisk().evaluate(data(paper=[lr(pnl=500)]), ctx(16, cfg=LBR_CFG)) == []


async def test_loss_beyond_risk_fetch_asks_for_closed_losses_in_the_window():
    db = FakeDB()
    await m.LossBeyondRisk().fetch(db, ctx(16, cfg=LBR_CFG))
    assert all("'CLOSED'" in s and "intended_price" in s for s in db.sql)
    assert db.args[0][0] == datetime(2026, 1, 2, 0, 0, tzinfo=IST)


def test_loss_beyond_risk_yesterdays_fault_is_still_found_today():
    # evaluate does not filter by day: the SQL window (3 days) decides what is looked at
    assert (
        len(m.LossBeyondRisk().evaluate(data(live=[lr(pnl=-400, id_=12)]), ctx(11, cfg=LBR_CFG)))
        == 1
    )


async def test_loss_beyond_risk_cannot_run_is_unknown():
    assert (await run_check(m.LossBeyondRisk(), BoomDB(), ctx(16, cfg=LBR_CFG), 5)).status == (
        "UNKNOWN"
    )


# ---- money.recon_stale_or_gaps --------------------------------------------------------------

REC_CFG = {"stale_minutes": 15}


def rec(ran_at, gaps="[]", id_=1):
    return {"id": id_, "ran_at": ran_at, "gaps": gaps}


def rdata(*rows):
    return {"reconciliation_log": list(rows)}


def test_recon_normal_fresh_and_clean():
    d = rdata(rec(utc(5, 28)))  # 10:58 IST, now 11:00
    assert m.ReconStaleOrGaps().evaluate(d, ctx(11, cfg=REC_CFG)) == []


def test_recon_stale_in_session_breach():
    fs = m.ReconStaleOrGaps().evaluate(rdata(rec(utc(5, 0))), ctx(11, cfg=REC_CFG))  # 30 min old
    assert len(fs) == 1 and fs[0].severity == "P1" and fs[0].mode == "system"
    assert fs[0].message.startswith("SYSTEM ") and "30 min" in fs[0].message
    assert fs[0].subject == "reconciliation:stale"


def test_recon_stale_ignored_out_of_session():
    d = rdata(rec(utc(5, 0)))
    assert m.ReconStaleOrGaps().evaluate(d, ctx(20, cfg=REC_CFG)) == []
    assert m.ReconStaleOrGaps().evaluate(d, ctx(11, trading=False, cfg=REC_CFG)) == []


def test_recon_gaps_array_breach_one_finding_per_gap():
    gaps = json.dumps(
        [
            {"kind": "GHOST_DB_TRADE", "symbol": "TESTSYM", "broker_qty": 0, "db_qty": 10},
            {"kind": "UNTRACKED", "symbol": "FAKECO", "broker_qty": 5, "db_qty": 0},
        ]
    )
    fs = m.ReconStaleOrGaps().evaluate(rdata(rec(utc(5, 28), gaps)), ctx(11, cfg=REC_CFG))
    assert len(fs) == 2 and {f.severity for f in fs} == {"P1"} and {f.mode for f in fs} == {"live"}
    assert fs[0].message.startswith("LIVE ") and "GHOST_DB_TRADE" in fs[0].message
    assert len({f.subject for f in fs}) == 2


def test_recon_gaps_accepts_decoded_list_and_object():
    gap = {"kind": "GHOST_DB_TRADE", "symbol": "TESTSYM", "broker_qty": 0, "db_qty": 10}
    assert (
        len(m.ReconStaleOrGaps().evaluate(rdata(rec(utc(5, 28), [gap])), ctx(11, cfg=REC_CFG))) == 1
    )
    fs = m.ReconStaleOrGaps().evaluate(rdata(rec(utc(5, 28), {"x": [gap]})), ctx(11, cfg=REC_CFG))
    assert len(fs) == 1 and fs[0].subject == "reconciliation_log#1"


def test_recon_clean_shapes_are_not_findings():
    for clean in ("[]", "{}", "null", None, [], {}):
        assert (
            m.ReconStaleOrGaps().evaluate(rdata(rec(utc(5, 28), clean)), ctx(11, cfg=REC_CFG)) == []
        )


def kind_gap(kind, symbol="TESTSYM", **kw):
    return {"kind": kind, "symbol": symbol, "broker_qty": 1, "db_qty": 0, **kw}


def test_recon_ghost_and_qty_mismatch_are_p1_at_any_time():
    gaps = json.dumps([kind_gap("GHOST_DB_TRADE"), kind_gap("QTY_MISMATCH", "FAKECO")])
    for c in (ctx(11, cfg=REC_CFG), ctx(20, cfg=REC_CFG), ctx(11, trading=False, cfg=REC_CFG)):
        fs = m.ReconStaleOrGaps().evaluate(rdata(rec(utc(5, 28), gaps)), c)
        assert [f.severity for f in fs] == ["P1", "P1"]


def test_recon_orphaned_broker_position_is_p2_and_only_in_session():
    gaps = json.dumps([kind_gap("ORPHANED_BROKER_POSITION")])
    fs = m.ReconStaleOrGaps().evaluate(rdata(rec(utc(5, 28), gaps)), ctx(11, cfg=REC_CFG))
    assert len(fs) == 1 and fs[0].severity == "P2" and fs[0].message.startswith("LIVE ")
    assert m.ReconStaleOrGaps().evaluate(rdata(rec(utc(5, 28), gaps)), ctx(20, cfg=REC_CFG)) == []


def test_recon_unknown_gap_kind_is_p1():
    gaps = json.dumps([kind_gap("SOMETHING_NEW")])
    fs = m.ReconStaleOrGaps().evaluate(rdata(rec(utc(5, 28), gaps)), ctx(20, cfg=REC_CFG))
    assert [f.severity for f in fs] == ["P1"]


def test_recon_same_gap_on_two_brokers_gets_two_subjects():
    gaps = json.dumps([kind_gap("GHOST_DB_TRADE"), kind_gap("GHOST_DB_TRADE", broker="fakebroker")])
    fs = m.ReconStaleOrGaps().evaluate(rdata(rec(utc(5, 28), gaps)), ctx(11, cfg=REC_CFG))
    assert {f.subject for f in fs} == {
        "reconciliation:primary:GHOST_DB_TRADE:TESTSYM",
        "reconciliation:fakebroker:GHOST_DB_TRADE:TESTSYM",
    }


def test_recon_gaps_reported_even_out_of_session():
    gaps = json.dumps([{"kind": "GHOST_DB_TRADE", "symbol": "TESTSYM"}])
    d = rdata(rec(utc(5, 0), gaps))
    assert len(m.ReconStaleOrGaps().evaluate(d, ctx(20, cfg=REC_CFG))) == 1


def test_recon_no_row_cannot_run():
    with pytest.raises(ValueError, match="reconciliation_log"):
        m.ReconStaleOrGaps().evaluate(rdata(), ctx(11, cfg=REC_CFG))


async def test_recon_fetch_takes_latest_row():
    db = FakeDB()
    await m.ReconStaleOrGaps().fetch(db, ctx(11, cfg=REC_CFG))
    assert "ORDER BY ran_at DESC LIMIT 1" in db.sql[0]


async def test_recon_cannot_run_is_unknown():
    assert (await run_check(m.ReconStaleOrGaps(), BoomDB(), ctx(11, cfg=REC_CFG), 5)).status == (
        "UNKNOWN"
    )
    assert (await run_check(m.ReconStaleOrGaps(), FakeDB(), ctx(11, cfg=REC_CFG), 5)).status == (
        "UNKNOWN"
    )


def test_recon_stale_boundary_uses_config():
    d = rdata(rec(utc(4, 35)))  # 10:05 IST: 55 min old
    assert m.ReconStaleOrGaps().evaluate(d, ctx(11, cfg={"stale_minutes": 60})) == []
    assert len(m.ReconStaleOrGaps().evaluate(d, ctx(11, cfg={"stale_minutes": 15}))) == 1


# ---- segment on findings ----------------------------------------------------------------------


def test_money_findings_carry_segment_from_product():
    row = {**done(1, pnl=None), "product": "MIS"}
    fs = m.ClosedMissingPnl().evaluate(data(paper=[row]), ctx(11, cfg=MISS_CFG))
    assert fs[0].evidence["segment"] == "Intraday"
    row = {**fb(fill=120.0), "product": "CNC"}
    fs = m.FillOutsideBar().evaluate(data(live=[row]), ctx(11, cfg=FOB_CFG))
    assert fs[0].evidence["segment"] == "Swing"
    # no product on the row: the segment stays unset and the fallback applies
    fs = m.FillOutsideBar().evaluate(data(live=[fb(fill=120.0)]), ctx(11, cfg=FOB_CFG))
    assert "segment" not in fs[0].evidence


async def test_money_trade_checks_select_product():
    for check, cfg in (
        (m.ClosedMissingPnl(), MISS_CFG),
        (m.PnlMismatch(), {"tolerance_pct": 0.5, "lookback_days": 3}),
        (m.LossBeyondRisk(), {"loss_risk_multiple": 1.5, "lookback_days": 3}),
        (m.FillOutsideBar(), FOB_CFG),
    ):
        db = FakeDB()
        await check.fetch(db, ctx(11, cfg=cfg))
        assert all("product" in s.split(" FROM ")[0] for s in db.sql), check.id
