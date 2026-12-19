"""Orders checks: normal / breach / cannot-run per check, plus the named review-focus cases."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from src.watcher.checks import ALL_CHECKS
from src.watcher.checks import orders as o
from src.watcher.runner import run_check
from src.watcher.types import CheckContext

IST = ZoneInfo("Asia/Kolkata")


def ctx(h: int, m: int = 0, *, day: date = date(2026, 1, 5), trading=True, session=None, cfg=None):
    now = datetime(day.year, day.month, day.day, h, m, tzinfo=IST)
    if session is None:
        session = trading and 9 * 60 + 15 <= h * 60 + m < 15 * 60 + 30
    return CheckContext(now=now, trading_day=trading, in_session=session, cfg=cfg or {})


def utc(h: int, m: int = 0, *, day: date = date(2026, 1, 5)) -> datetime:
    return datetime(day.year, day.month, day.day, h, m, tzinfo=UTC)


class FakeDB:
    """Returns canned rows per table, found by name in the SQL; records the SQL."""

    def __init__(self, **rows):
        self.rows = rows
        self.sql: list[str] = []

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        for table, rows in self.rows.items():
            if f"FROM {table}" in sql:
                return list(rows)
        return []


class BoomDB:
    async def fetch(self, sql, *args):
        raise RuntimeError("db down")


def data(paper=(), live=()):
    return {"paper_trades": list(paper), "trades": list(live)}


# ---- registration ---------------------------------------------------------------------------


def test_six_checks_registered_with_intervals_and_no_repeat_failure():
    ids = {c.id: c.interval_s for c in ALL_CHECKS}
    assert ids["orders.unfilled"] == 60
    assert ids["orders.no_stop"] == 60
    assert ids["orders.mis_past_flat_by"] == 60
    assert ids["orders.duplicate_symbol"] == 60
    assert ids["orders.options_past_expiry"] == 300
    assert ids["orders.outside_window"] == 300
    assert "orders.repeat_failure" not in ids


def test_config_blocks_present():
    import json

    from src.watcher.config import DEFAULT_PATH

    blocks = json.loads(DEFAULT_PATH.read_text(encoding="utf-8"))["checks"]
    assert blocks["orders.unfilled"] == {"mis_minutes": 20, "cnc_grace_minutes": 30}
    assert blocks["orders.mis_past_flat_by"] == {"grace_minutes": 5}
    assert blocks["orders.options_past_expiry"] == {"grace_minutes": 10}
    assert "orders.repeat_failure" not in blocks
    for cid in ("orders.no_stop", "orders.duplicate_symbol", "orders.outside_window"):
        assert blocks[cid] == {}


# ---- orders.unfilled ------------------------------------------------------------------------

UNF_CFG = {"mis_minutes": 20, "cnc_grace_minutes": 30}


def sub(product="MIS", entry=None, id_=1, symbol="TESTSYM"):
    return {"id": id_, "symbol": symbol, "product": product, "entry_timestamp": entry}


def test_unfilled_normal_mis_within_engine_cutoff():
    c = ctx(10, 0, cfg=UNF_CFG)
    # 09:45 IST, 15 min: the engine's own 15-min sweep has not yet had its say
    assert o.Unfilled().evaluate(data(paper=[sub(entry=utc(4, 15))]), c) == []


def test_unfilled_breach_stale_mis_paper_and_live():
    c = ctx(10, 0, cfg=UNF_CFG)
    fs = o.Unfilled().evaluate(
        data(paper=[sub(entry=utc(4, 0), id_=7)], live=[sub(entry=utc(4, 0), id_=8)]), c
    )
    assert [(f.mode, f.severity, f.subject) for f in fs] == [
        ("paper", "P1", "paper_trades#7"),
        ("live", "P1", "trades#8"),
    ]
    assert fs[0].message.startswith("PAPER ") and fs[1].message.startswith("LIVE ")
    assert "\n" not in fs[0].message


def test_unfilled_mis_not_judged_out_of_session():
    c = ctx(16, 0, cfg=UNF_CFG)
    assert o.Unfilled().evaluate(data(paper=[sub(entry=utc(4, 0))]), c) == []


def test_unfilled_open_state_row_is_flagged():
    # The DB fetch returns OPEN rows too (engine persists OPEN for acknowledged entries)
    c = ctx(10, 0, cfg=UNF_CFG)
    assert len(o.Unfilled().evaluate(data(live=[sub(entry=utc(4, 0))]), c)) == 1


async def test_unfilled_fetch_asks_for_submitted_and_open():
    db = FakeDB()
    await o.Unfilled().fetch(db, ctx(10, cfg=UNF_CFG))
    assert len(db.sql) == 2 and all("'SUBMITTED', 'OPEN'" in s for s in db.sql)


def test_unfilled_null_product_treated_as_cnc():
    # placed Mon 10:00 IST; session closes 15:30, +30 grace -> not flagged at 15:59, flagged 16:01
    row = sub(product=None, entry=utc(4, 30))
    assert o.Unfilled().evaluate(data(paper=[row]), ctx(15, 59, cfg=UNF_CFG)) == []
    fs = o.Unfilled().evaluate(data(paper=[row]), ctx(16, 1, cfg=UNF_CFG))
    assert len(fs) == 1 and fs[0].message.startswith("PAPER CNC ")


def test_unfilled_delivery_is_cnc():
    row = sub(product="delivery", entry=utc(4, 30))
    assert o.Unfilled().evaluate(data(paper=[row]), ctx(11, cfg=UNF_CFG)) == []
    assert o.Unfilled().evaluate(data(paper=[row]), ctx(16, 1, cfg=UNF_CFG))


def test_unfilled_cnc_resting_all_session_is_normal():
    # swing LIMIT placed Fri evening (AMO), still resting mid-session Monday: the engine is
    # working it, no alert, even hours after the open
    row = sub("CNC", entry=utc(12, 0, day=date(2026, 1, 2)))
    assert o.Unfilled().evaluate(data(paper=[row]), ctx(14, 0, cfg=UNF_CFG)) == []


def test_unfilled_cnc_flagged_only_after_its_session_close_plus_grace():
    row = sub("CNC", entry=utc(12, 0, day=date(2026, 1, 2)))  # Fri 17:30 IST -> Monday session
    assert o.Unfilled().evaluate(data(paper=[row]), ctx(15, 59, cfg=UNF_CFG)) == []
    assert len(o.Unfilled().evaluate(data(paper=[row]), ctx(16, 1, cfg=UNF_CFG))) == 1


def test_unfilled_cnc_after_market_order_waits_for_next_session():
    row = sub("CNC", entry=utc(11, 30))  # Mon 17:00 IST -> valid for Tuesday's session
    assert o.Unfilled().evaluate(data(paper=[row]), ctx(18, 0, cfg=UNF_CFG)) == []
    tue = date(2026, 1, 6)
    assert o.Unfilled().evaluate(data(paper=[row]), ctx(15, 59, day=tue, cfg=UNF_CFG)) == []
    assert o.Unfilled().evaluate(data(paper=[row]), ctx(16, 1, day=tue, cfg=UNF_CFG))


def test_unfilled_cnc_over_weekend_waits_for_monday():
    row = sub("CNC", entry=utc(12, 0, day=date(2026, 1, 2)))
    sat = ctx(11, day=date(2026, 1, 3), trading=False, cfg=UNF_CFG)
    assert o.Unfilled().evaluate(data(paper=[row]), sat) == []


async def test_unfilled_cannot_run_is_unknown():
    res = await run_check(o.Unfilled(), BoomDB(), ctx(10, cfg=UNF_CFG), 5)
    assert res.status == "UNKNOWN"


async def test_unfilled_old_config_key_is_unknown_not_ok():
    cfg = {"mis_minutes": 20, "cnc_minutes_after_open": 30}
    row = sub("CNC", entry=utc(4, 30))
    res = await run_check(
        o.Unfilled(), FakeDB(trades=[row], paper_trades=[row]), ctx(11, cfg=cfg), 5
    )
    assert res.status == "UNKNOWN"


# ---- orders.no_stop -------------------------------------------------------------------------


def filled(id_=1, sl=Decimal("95.5"), gtt=None, sl_order=None, symbol="TESTSYM"):
    return {
        "id": id_,
        "symbol": symbol,
        "product": "CNC",
        "current_sl": sl,
        "gtt_sl_id": gtt,
        "sl_order_id": sl_order,
    }


def test_no_stop_normal():
    d = data(paper=[filled()], live=[filled(gtt="G1"), filled(id_=2, sl_order="S1")])
    assert o.NoStop().evaluate(d, ctx(11)) == []


@pytest.mark.parametrize("sl", [None, Decimal("0"), Decimal("-1")])
def test_no_stop_breach_paper_missing_sl(sl):
    fs = o.NoStop().evaluate(data(paper=[filled(sl=sl)]), ctx(11))
    assert len(fs) == 1 and fs[0].severity == "P1" and fs[0].mode == "paper"
    assert fs[0].message.startswith("PAPER ") and fs[0].subject == "paper_trades#1"


def test_no_stop_live_needs_gtt_or_order_id():
    fs = o.NoStop().evaluate(data(live=[filled()]), ctx(11))  # sl > 0 but nothing at the broker
    assert len(fs) == 1 and fs[0].mode == "live" and fs[0].message.startswith("LIVE ")


def test_no_stop_paper_does_not_need_broker_ids():
    assert o.NoStop().evaluate(data(paper=[filled(gtt=None, sl_order=None)]), ctx(11)) == []


def test_no_stop_evidence_is_json_serialisable():
    import json

    fs = o.NoStop().evaluate(data(paper=[filled(sl=None)]), ctx(11))
    json.dumps(fs[0].evidence)
    fs = o.NoStop().evaluate(data(live=[filled(sl=Decimal("5"))]), ctx(11))
    json.dumps(fs[0].evidence)


async def test_no_stop_cannot_run_is_unknown():
    assert (await run_check(o.NoStop(), BoomDB(), ctx(11), 5)).status == "UNKNOWN"


async def test_no_stop_fetch_filters_filled_in_sql():
    db = FakeDB()
    await o.NoStop().fetch(db, ctx(11))
    assert len(db.sql) == 2 and all("'FILLED'" in s for s in db.sql)


# ---- orders.mis_past_flat_by ----------------------------------------------------------------

FLAT_CFG = {"grace_minutes": 5}


def mis(id_=1, fill=None, entry=None, product="MIS"):
    return {
        "id": id_,
        "symbol": "TESTSYM",
        "product": product,
        "entry_timestamp": entry or fill,
        "fill_timestamp": fill,
    }


def test_mis_filled_0930_ist_not_flagged_at_1400():
    row = mis(fill=utc(4, 0))  # 09:30 IST
    assert o.MisPastFlatBy().evaluate(data(paper=[row]), ctx(14, 0, cfg=FLAT_CFG)) == []


def test_mis_open_1525_ist_flagged():
    row = mis(fill=utc(4, 0))
    fs = o.MisPastFlatBy().evaluate(data(paper=[row]), ctx(15, 25, cfg=FLAT_CFG))
    assert len(fs) == 1 and fs[0].severity == "P1" and fs[0].mode == "paper"
    assert fs[0].message.startswith("PAPER ") and fs[0].subject == "paper_trades#1"


def test_mis_within_grace_not_flagged():
    row = mis(fill=utc(4, 0))
    assert o.MisPastFlatBy().evaluate(data(paper=[row]), ctx(15, 14, cfg=FLAT_CFG)) == []
    assert o.MisPastFlatBy().evaluate(data(paper=[row]), ctx(15, 16, cfg=FLAT_CFG))


def test_mis_from_earlier_day_flagged_even_mid_session_and_off_day():
    row = mis(fill=utc(4, 0, day=date(2026, 1, 2)))
    assert o.MisPastFlatBy().evaluate(data(live=[row]), ctx(11, cfg=FLAT_CFG))
    off = ctx(11, day=date(2026, 1, 3), trading=False, cfg=FLAT_CFG)
    fs = o.MisPastFlatBy().evaluate(data(live=[row]), off)
    assert fs and fs[0].mode == "live" and fs[0].message.startswith("LIVE ")


def test_mis_utc_evening_is_next_ist_day_not_earlier():
    # 20:00 UTC on 01-04 is 01:30 IST on 01-05 -> entry date is TODAY in IST
    row = mis(fill=utc(20, 0, day=date(2026, 1, 4)))
    assert o.MisPastFlatBy().evaluate(data(paper=[row]), ctx(11, cfg=FLAT_CFG)) == []


def test_mis_past_flat_by_not_judged_on_non_trading_day_for_todays_entry():
    row = mis(fill=utc(4, 0))
    c = ctx(16, trading=False, cfg=FLAT_CFG)
    assert o.MisPastFlatBy().evaluate(data(paper=[row]), c) == []


def test_open_mis_row_flagged_past_flat_by():
    row = mis(fill=utc(4, 0))  # an OPEN row may hold a partial fill
    fs = o.MisPastFlatBy().evaluate(data(live=[row]), ctx(15, 25, cfg=FLAT_CFG))
    assert len(fs) == 1 and fs[0].mode == "live"


async def test_mis_past_flat_by_cannot_run_is_unknown():
    assert (await run_check(o.MisPastFlatBy(), BoomDB(), ctx(15, 25, cfg=FLAT_CFG), 5)).status == (
        "UNKNOWN"
    )


async def test_mis_fetch_filters_in_sql():
    db = FakeDB()
    await o.MisPastFlatBy().fetch(db, ctx(15, 25, cfg=FLAT_CFG))
    assert all("'FILLED', 'OPEN'" in s and "'MIS'" in s for s in db.sql)


# ---- orders.options_past_expiry -------------------------------------------------------------

EXP_CFG = {"grace_minutes": 10}


def opt(expiry, is_paper=True, pid="POS1"):
    return {
        "position_id": pid,
        "underlying": "TESTIDX",
        "strategy_type": "straddle",
        "expiry": expiry,
        "is_paper": is_paper,
        "opened_at": utc(4, 0),
    }


def opt_data(*rows):
    return {"options_positions": list(rows)}


def test_options_normal_future_expiry_and_today_before_close():
    c = ctx(15, 35, cfg=EXP_CFG)  # contract closes 15:30, grace to 15:40
    rows = [opt(date(2026, 1, 8)), opt(date(2026, 1, 5), pid="POS2")]
    assert o.OptionsPastExpiry().evaluate(opt_data(*rows), c) == []


def test_options_breach_expiry_in_the_past():
    fs = o.OptionsPastExpiry().evaluate(opt_data(opt(date(2026, 1, 2))), ctx(10, cfg=EXP_CFG))
    assert len(fs) == 1 and fs[0].severity == "P1"
    assert fs[0].subject == "options_positions#POS1"


def test_options_breach_expiry_today_after_close_plus_grace():
    fs = o.OptionsPastExpiry().evaluate(opt_data(opt(date(2026, 1, 5))), ctx(15, 41, cfg=EXP_CFG))
    assert len(fs) == 1


def test_options_past_expiry_uses_is_paper_for_mode():
    c = ctx(10, cfg=EXP_CFG)
    rows = [opt(date(2026, 1, 2), True, "A"), opt(date(2026, 1, 2), False, "B")]
    fs = o.OptionsPastExpiry().evaluate(opt_data(*rows), c)
    assert {f.subject: f.mode for f in fs} == {
        "options_positions#A": "paper",
        "options_positions#B": "live",
    }
    assert {f.mode: f.message.split()[0] for f in fs} == {"paper": "PAPER", "live": "LIVE"}


async def test_options_cannot_run_is_unknown():
    res = await run_check(o.OptionsPastExpiry(), BoomDB(), ctx(10, cfg=EXP_CFG), 5)
    assert res.status == "UNKNOWN"


async def test_options_fetch_filters_open_in_sql():
    db = FakeDB()
    await o.OptionsPastExpiry().fetch(db, ctx(10, cfg=EXP_CFG))
    assert "'OPEN'" in db.sql[0]


# ---- orders.duplicate_symbol ----------------------------------------------------------------


def dup(id_, symbol="TESTSYM", state="FILLED", strategy="s1"):
    return {"id": id_, "symbol": symbol, "order_state": state, "strategy_name": strategy}


def test_duplicate_symbol_normal_distinct_symbols():
    d = data(paper=[dup(1), dup(2, "FAKECO")])
    assert o.DuplicateSymbol().evaluate(d, ctx(11)) == []


def test_duplicate_symbol_breach_one_finding_per_symbol():
    d = data(paper=[dup(1), dup(2, state="SUBMITTED", strategy="s2"), dup(3, "FAKECO")])
    fs = o.DuplicateSymbol().evaluate(d, ctx(11))
    assert len(fs) == 1 and fs[0].severity == "P1" and fs[0].mode == "paper"
    assert fs[0].subject == "symbol:TESTSYM" and fs[0].message.startswith("PAPER ")
    assert sorted(fs[0].evidence["ids"]) == [1, 2]


def test_duplicate_symbol_paper_and_live_same_symbol_is_not_duplicate():
    d = data(paper=[dup(1)], live=[dup(2)])
    assert o.DuplicateSymbol().evaluate(d, ctx(11)) == []


def test_duplicate_symbol_counts_open_row():
    d = data(live=[dup(1), dup(2, state="OPEN", strategy="s2")])
    fs = o.DuplicateSymbol().evaluate(d, ctx(11))
    assert len(fs) == 1 and fs[0].evidence["states"] == ["FILLED", "OPEN"]


def test_duplicate_symbol_live_labelled_live():
    fs = o.DuplicateSymbol().evaluate(data(live=[dup(1), dup(2)]), ctx(11))
    assert fs[0].mode == "live" and fs[0].message.startswith("LIVE ")


async def test_duplicate_symbol_cannot_run_is_unknown():
    assert (await run_check(o.DuplicateSymbol(), BoomDB(), ctx(11), 5)).status == "UNKNOWN"


async def test_duplicate_fetch_filters_states_in_sql():
    db = FakeDB()
    await o.DuplicateSymbol().fetch(db, ctx(11))
    assert all("'FILLED'" in s and "'SUBMITTED'" in s and "'OPEN'" in s for s in db.sql)


# ---- orders.outside_window ------------------------------------------------------------------


def ow(entry, id_=1):
    return {"id": id_, "symbol": "TESTSYM", "entry_timestamp": entry, "order_state": "FILLED"}


def test_outside_window_normal_inside():
    d = data(paper=[ow(utc(5, 0))])  # 10:30 IST
    assert o.OutsideWindow().evaluate(d, ctx(16)) == []


def test_outside_window_breach_late_entry():
    fs = o.OutsideWindow().evaluate(data(paper=[ow(utc(9, 30))]), ctx(16))  # 15:00 IST
    assert len(fs) == 1 and fs[0].severity == "P2" and fs[0].message.startswith("PAPER ")


def test_outside_window_breach_early_entry_live():
    fs = o.OutsideWindow().evaluate(data(live=[ow(utc(3, 0))]), ctx(16))  # 08:30 IST
    assert len(fs) == 1 and fs[0].mode == "live" and fs[0].subject == "trades#1"


def test_outside_window_prior_day_entry_not_judged():
    d = data(paper=[ow(utc(9, 30, day=date(2026, 1, 2)))])
    assert o.OutsideWindow().evaluate(d, ctx(16)) == []


async def test_outside_window_cannot_run_is_unknown():
    assert (await run_check(o.OutsideWindow(), BoomDB(), ctx(16), 5)).status == "UNKNOWN"


# ---- segment on findings ----------------------------------------------------------------------


def test_no_stop_finding_segment_follows_product():
    rows = [
        {**filled(1, sl=None), "product": "CNC"},
        {**filled(2, sl=None), "product": "MIS"},
        {**filled(3, sl=None), "product": None},  # NULL is CNC, as the engine treats it
        {**filled(4, sl=None), "product": "NRML"},  # not told: no segment, fallback applies
    ]
    fs = o.NoStop().evaluate(data(paper=rows), ctx(11))
    assert [f.evidence.get("segment") for f in fs] == ["Swing", "Intraday", "Swing", None]


def test_unfilled_and_mis_past_flat_by_segments():
    unf = o.Unfilled().evaluate(
        data(paper=[sub("MIS", utc(4, 0), 1), sub("CNC", utc(4, 0, day=date(2026, 1, 1)), 2)]),
        ctx(11, cfg=UNF_CFG),
    )
    assert {f.subject: f.evidence["segment"] for f in unf} == {
        "paper_trades#1": "Intraday",
        "paper_trades#2": "Swing",
    }
    flat = o.MisPastFlatBy().evaluate(data(paper=[mis(fill=utc(4, 0))]), ctx(15, 25, cfg=FLAT_CFG))
    assert flat[0].evidence["segment"] == "Intraday"


def test_outside_window_is_always_intraday_because_sql_selects_only_mis():
    fs = o.OutsideWindow().evaluate(data(paper=[ow(utc(9, 30))]), ctx(16))
    assert fs[0].evidence["segment"] == "Intraday"


def test_options_past_expiry_is_options():
    fs = o.OptionsPastExpiry().evaluate(opt_data(opt(date(2026, 1, 2))), ctx(10, cfg=EXP_CFG))
    assert fs[0].evidence["segment"] == "Options"


def test_duplicate_symbol_segment_only_when_products_are_known():
    same = [{**dup(1), "product": "MIS"}, {**dup(2), "product": "INTRADAY"}]
    mixed = [{**dup(3, "FAKECO"), "product": "MIS"}, {**dup(4, "FAKECO"), "product": "CNC"}]
    fs = o.DuplicateSymbol().evaluate(data(paper=same + mixed), ctx(11))
    assert {f.subject: f.evidence["segment"] for f in fs} == {
        "symbol:TESTSYM": ["Intraday"],
        "symbol:FAKECO": ["Swing", "Intraday"],
    }
    # rows without a product column (older fixtures, other tables): no segment, fallback applies
    fs = o.DuplicateSymbol().evaluate(data(paper=[dup(1), dup(2)]), ctx(11))
    assert "segment" not in fs[0].evidence


async def test_duplicate_symbol_fetch_selects_product():
    db = FakeDB()
    await o.DuplicateSymbol().fetch(db, ctx(11))
    assert all("product" in s.split("FROM")[0] for s in db.sql)
