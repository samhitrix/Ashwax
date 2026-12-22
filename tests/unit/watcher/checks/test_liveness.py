"""Liveness checks: normal / breach / cannot-run per check, the four named review-focus cases and
one test per controller ruling (own-pid rows, dead vs one-shot, stale basis, heartbeat gate,
recorder silence, candle window)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from src.watcher.checks import ALL_CHECKS
from src.watcher.checks import liveness as lv
from src.watcher.config import DEFAULT_PATH
from src.watcher.runner import run_check
from src.watcher.types import CheckContext

IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 1, 5)  # a Monday
TICKING = {
    "_fix_request_loop",
    "_reconciliation_loop",
    "_closed_fill_sweep_loop",
    "_crm_loop",
    "_monitor_loop",
    "_equity_loop",
    "_ohlcv_intraday_loop",
    "_intraday_signal_scan_loop",
    "_swing_signal_scan_loop",
    "_options_structure_exit_loop",
    "_flattrade_stop_watchdog_loop",
    "_seller_desk_loop",
    "_seller_desk_fast_exit_loop",
    "_options_intraday_short_premium_loop",
    "_options_trend_call_buyer_loop",
}
ONE_SHOT = [
    "_startup_ohlcv_backfill",
    "worker_pool",
    "supervisor",
    "ingester",
    "_notifier_supervisor_loop",
    "_kite_token_refresh_loop",
    "_angel_token_refresh_loop",
    "_flattrade_token_refresh_loop",
    "_flattrade_stop_watchdog_loop",
    "_options_seller_vol_loop",
]
CONDITIONAL = ["_closed_fill_sweep_loop", "_flattrade_stop_watchdog_loop"]
LOOPS = {
    "_crm_loop": {"max_gap_s": 36},
    "_monitor_loop": {"max_gap_s": 36},
    "_equity_loop": {"max_gap_s": 210},
    "_closed_fill_sweep_loop": {"max_gap_s": 225},
}
HB_CFG = {"dead_s": 120}
DEAD_CFG = {"dead_s": 120, "one_shot": ONE_SHOT}
STALE_CFG = {
    "dead_s": 120,
    "start_grace_s": 60,
    "recorder_lag_s": 30,
    "conditional": CONDITIONAL,
}
PID = 4242


def ctx(h=11, mi=0, *, day=DAY, trading=True, session=None, cfg=None, loops=None):
    now = datetime(day.year, day.month, day.day, h, mi, tzinfo=IST)
    if session is None:
        session = trading and 9 * 60 + 15 <= h * 60 + mi < 15 * 60 + 30
    return CheckContext(
        now=now, trading_day=trading, in_session=session, cfg=cfg or {}, loops=loops or {}
    )


def at(c: CheckContext, **delta) -> datetime:
    """A UTC timestamp ``delta`` before the context's now."""
    return (c.now - timedelta(**delta)).astimezone(UTC)


def hb(c, *, age_s=5, pid=PID):
    return {"engine_name": "orchestrator", "pid": pid, "last_beat": at(c, seconds=age_s)}


def row(c, name, *, state="RUNNING", tick_s=5, started_s=3600, pid=PID, err=None, upd_s=5):
    return {
        "loop_name": name,
        "state": state,
        "started_at": at(c, seconds=started_s),
        "last_tick": None if tick_s is None else at(c, seconds=tick_s),
        "ticks": 10,
        "last_error": err,
        "pid": pid,
        "updated_at": at(c, seconds=upd_s),
    }


class FakeDB:
    """Canned rows per table (found by name in the SQL); records SQL and args."""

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


def d(c, heartbeat=None, loops=()):
    return {
        "engine_heartbeats": [] if heartbeat is None else [heartbeat],
        "loop_status": list(loops),
    }


@pytest.fixture(autouse=True)
def _no_real_process_lookup(monkeypatch):
    """The recorder-grace lookup must never touch the real process table in tests."""
    monkeypatch.setattr(lv, "_process_age_s", lambda pid: None)


# ---- registration / config ------------------------------------------------------------------


def test_five_liveness_checks_registered_with_intervals():
    ids = {c.id: (c.interval_s, c.group) for c in ALL_CHECKS}
    assert ids["live.engine_heartbeat"] == (60, "live")
    assert ids["live.loop_dead"] == (60, "live")
    assert ids["live.loop_stale"] == (60, "live")
    assert ids["live.candles_stale"] == (120, "live")
    assert ids["live.telegram_failures"] == (300, "live")


def test_config_blocks_and_ticking_loops():
    raw = json.loads(DEFAULT_PATH.read_text(encoding="utf-8"))
    blocks, loops = raw["checks"], raw["loops"]
    assert blocks["live.engine_heartbeat"]["dead_s"] == 120
    assert set(blocks["live.loop_dead"]["one_shot"]) == set(ONE_SHOT)
    assert blocks["live.loop_stale"]["dead_s"] == 120
    assert blocks["live.loop_stale"]["recorder_lag_s"] == 30
    # a failing flush must be recognised before the tightest healthy loop looks stale
    assert blocks["live.loop_stale"]["recorder_lag_s"] < min(v["max_gap_s"] for v in loops.values())
    # pinned so a typo in the shipped limits cannot pass
    assert loops["_monitor_loop"]["max_gap_s"] == 36
    assert loops["_crm_loop"]["max_gap_s"] == 36
    assert loops["_reconciliation_loop"]["max_gap_s"] == 121
    assert loops["_closed_fill_sweep_loop"]["max_gap_s"] == 225
    assert set(blocks["live.loop_stale"]["conditional"]) >= {"_closed_fill_sweep_loop"}
    assert blocks["live.candles_stale"]["stale_minutes"] >= 25
    assert blocks["live.telegram_failures"] == {"window_minutes": 60}
    assert set(loops) == TICKING
    assert all(isinstance(v["max_gap_s"], int) and v["max_gap_s"] > 0 for v in loops.values())


# ---- live.engine_heartbeat ------------------------------------------------------------------


def test_heartbeat_normal():
    c = ctx(cfg=HB_CFG)
    assert lv.EngineHeartbeat().evaluate(d(c, hb(c, age_s=30)), c) == []


def test_heartbeat_breach_stale_is_p1_system_any_time():
    c = ctx(22, cfg=HB_CFG, trading=False)  # Sunday-style night: no session gate
    fs = lv.EngineHeartbeat().evaluate(d(c, hb(c, age_s=300)), c)
    assert [(f.severity, f.mode, f.subject) for f in fs] == [("P1", "system", "engine:heartbeat")]
    assert fs[0].message.startswith("SYSTEM ")
    assert "may still be running" in fs[0].message
    assert fs[0].evidence["pid"] == PID


def test_heartbeat_breach_missing_row():
    c = ctx(cfg=HB_CFG)
    fs = lv.EngineHeartbeat().evaluate(d(c), c)
    assert len(fs) == 1 and fs[0].severity == "P1" and "missing" in fs[0].message


async def test_heartbeat_fetch_reads_only_the_orchestrator_row():
    db = FakeDB()
    await lv.EngineHeartbeat().fetch(db, ctx(cfg=HB_CFG))
    assert len(db.sql) == 1 and "'orchestrator'" in db.sql[0]


async def test_heartbeat_cannot_run_is_unknown():
    assert (await run_check(lv.EngineHeartbeat(), BoomDB(), ctx(cfg=HB_CFG), 5)).status == "UNKNOWN"
    assert (await run_check(lv.EngineHeartbeat(), FakeDB(), ctx(), 5)).status == "UNKNOWN"  # no cfg


# ---- live.loop_dead -------------------------------------------------------------------------


def test_loop_dead_normal_all_running():
    c = ctx(cfg=DEAD_CFG)
    rows = [row(c, "_crm_loop"), row(c, "_monitor_loop[0]")]
    assert lv.LoopDead().evaluate(d(c, hb(c), rows), c) == []


def test_loop_dead_breach_crashed_and_exited():
    c = ctx(cfg=DEAD_CFG)
    rows = [
        row(c, "_crm_loop", state="CRASHED", err="ValueError: boom"),
        row(c, "_equity_loop", state="EXITED"),
    ]
    fs = lv.LoopDead().evaluate(d(c, hb(c), rows), c)
    assert [(f.severity, f.mode, f.subject) for f in fs] == [
        ("P1", "system", "loop:_crm_loop"),
        ("P1", "system", "loop:_equity_loop"),
    ]
    assert "crashed" in fs[0].message and "exited" in fs[1].message
    assert fs[0].message.startswith("SYSTEM ")


def test_loop_dead_ignores_rows_from_previous_engine_pid():
    c = ctx(cfg=DEAD_CFG)
    old = [
        row(c, "_crm_loop", state="CRASHED", pid=1111),
        row(c, "_equity_loop", state="EXITED", pid=1111),
    ]
    assert lv.LoopDead().evaluate(d(c, hb(c, pid=PID), old), c) == []


def test_loop_dead_one_shot_exit_is_normal_but_crash_is_not():
    c = ctx(cfg=DEAD_CFG)
    done = [row(c, n, state="EXITED") for n in ONE_SHOT]
    assert lv.LoopDead().evaluate(d(c, hb(c), done), c) == []
    crashed = [row(c, "_startup_ohlcv_backfill", state="CRASHED", err="X")]
    fs = lv.LoopDead().evaluate(d(c, hb(c), crashed), c)
    assert len(fs) == 1 and fs[0].subject == "loop:_startup_ohlcv_backfill"


def test_loop_dead_stale_or_missing_heartbeat_reports_nothing():
    c = ctx(cfg=DEAD_CFG)
    rows = [row(c, "_crm_loop", state="CRASHED")]
    assert lv.LoopDead().evaluate(d(c, hb(c, age_s=600), rows), c) == []
    assert lv.LoopDead().evaluate(d(c, None, rows), c) == []


async def test_loop_dead_fetch_reads_both_tables():
    db = FakeDB()
    await lv.LoopDead().fetch(db, ctx(cfg=DEAD_CFG))
    assert any("FROM engine_heartbeats" in s for s in db.sql)
    assert any("FROM loop_status" in s for s in db.sql)


async def test_loop_dead_cannot_run_is_unknown():
    assert (await run_check(lv.LoopDead(), BoomDB(), ctx(cfg=DEAD_CFG), 5)).status == "UNKNOWN"
    assert (await run_check(lv.LoopDead(), FakeDB(), ctx(), 5)).status == "UNKNOWN"  # no cfg


# ---- live.loop_stale ------------------------------------------------------------------------


def stale_ctx(h=11, mi=0, **kw):
    return ctx(h, mi, cfg=STALE_CFG, loops=LOOPS, **kw)


def healthy_rows(c):
    return [
        row(c, "_crm_loop", tick_s=2),
        row(c, "_monitor_loop[0]", tick_s=2),
        row(c, "_equity_loop", tick_s=30),
        row(c, "_closed_fill_sweep_loop", tick_s=30),
    ]


def test_loop_stale_normal():
    c = stale_ctx()
    assert lv.LoopStale().evaluate(d(c, hb(c), healthy_rows(c)), c) == []


def test_loop_stale_breach_is_p1_in_session():
    c = stale_ctx()
    rows = healthy_rows(c)
    rows[2] = row(c, "_equity_loop", tick_s=900)
    fs = lv.LoopStale().evaluate(d(c, hb(c), rows), c)
    assert [(f.severity, f.mode, f.subject) for f in fs] == [("P1", "system", "loop:_equity_loop")]
    assert fs[0].message.startswith("SYSTEM ")


def test_loop_stale_is_p2_out_of_session():
    c = stale_ctx(21, session=False)
    rows = healthy_rows(c)
    rows[2] = row(c, "_equity_loop", tick_s=900)
    fs = lv.LoopStale().evaluate(d(c, hb(c), rows), c)
    assert [(f.severity, f.subject) for f in fs] == [("P2", "loop:_equity_loop")]


def test_loop_stale_uses_started_at_when_no_tick_yet():
    c = stale_ctx()
    fresh = healthy_rows(c)
    fresh[2] = row(c, "_equity_loop", tick_s=None, started_s=20)
    assert lv.LoopStale().evaluate(d(c, hb(c), fresh), c) == []
    old = healthy_rows(c)
    old[2] = row(c, "_equity_loop", tick_s=None, started_s=3000)
    fs = lv.LoopStale().evaluate(d(c, hb(c), old), c)
    assert [f.subject for f in fs] == ["loop:_equity_loop"]


def test_loop_stale_configured_loop_without_row_is_a_finding():
    c = stale_ctx()
    rows = [r for r in healthy_rows(c) if r["loop_name"] != "_equity_loop"]
    fs = lv.LoopStale().evaluate(d(c, hb(c), rows), c)
    assert [f.subject for f in fs] == ["loop:_equity_loop"] and "no loop_status row" in fs[
        0
    ].message


def test_loop_stale_conditional_loop_without_row_is_quiet():
    c = stale_ctx()
    rows = [r for r in healthy_rows(c) if r["loop_name"] != "_closed_fill_sweep_loop"]
    assert lv.LoopStale().evaluate(d(c, hb(c), rows), c) == []


def test_loop_stale_matches_every_indexed_monitor_instance():
    c = stale_ctx()
    rows = healthy_rows(c) + [
        row(c, "_monitor_loop[1]", tick_s=500),
        row(c, "_monitor_loop[2]", tick_s=1),
    ]
    fs = lv.LoopStale().evaluate(d(c, hb(c), rows), c)
    assert [f.subject for f in fs] == ["loop:_monitor_loop[1]"]
    # no instance at all is a finding for the configured name
    none = [r for r in healthy_rows(c) if not r["loop_name"].startswith("_monitor_loop")]
    fs = lv.LoopStale().evaluate(d(c, hb(c), none), c)
    assert [f.subject for f in fs] == ["loop:_monitor_loop"]


def test_loop_stale_does_not_repeat_a_loop_loop_dead_reports():
    c = stale_ctx()
    rows = healthy_rows(c)
    rows[0] = row(c, "_crm_loop", state="CRASHED", tick_s=4000)
    assert lv.LoopStale().evaluate(d(c, hb(c), rows), c) == []
    rows[0] = row(c, "_crm_loop", state="EXITED", tick_s=4000)
    assert lv.LoopStale().evaluate(d(c, hb(c), rows), c) == []


def test_loop_stale_ignores_rows_from_previous_engine_pid():
    c = stale_ctx()
    rows = healthy_rows(c) + [row(c, "_equity_loop", tick_s=9000, pid=1111)]
    assert lv.LoopStale().evaluate(d(c, hb(c), rows), c) == []


def test_loop_stale_stale_or_missing_heartbeat_reports_nothing():
    c = stale_ctx()
    rows = [row(c, "_equity_loop", tick_s=9000)]
    assert lv.LoopStale().evaluate(d(c, hb(c, age_s=600), rows), c) == []
    assert lv.LoopStale().evaluate(d(c, None, []), c) == []


def test_loop_stale_alive_engine_with_no_rows_gives_one_recorder_finding():
    c = stale_ctx()
    fs = lv.LoopStale().evaluate(d(c, hb(c), []), c)
    assert len(fs) == 1 and fs[0].subject == "loop_recorder"
    assert fs[0].severity == "P2" and "loop recorder not reporting" in fs[0].message
    # rows that all belong to an earlier engine process count as "no rows" too
    old = [row(c, "_crm_loop", pid=1111), row(c, "_equity_loop", pid=1111)]
    fs = lv.LoopStale().evaluate(d(c, hb(c), old), c)
    assert [f.subject for f in fs] == ["loop_recorder"]


def test_loop_stale_recorder_finding_waits_out_start_up_grace(monkeypatch):
    c = stale_ctx()
    monkeypatch.setattr(lv, "_process_age_s", lambda pid: 20.0)  # engine started 20 s ago
    assert lv.LoopStale().evaluate(d(c, hb(c), []), c) == []
    monkeypatch.setattr(lv, "_process_age_s", lambda pid: 600.0)
    assert len(lv.LoopStale().evaluate(d(c, hb(c), []), c)) == 1


async def test_loop_stale_cannot_run_is_unknown():
    assert (await run_check(lv.LoopStale(), BoomDB(), stale_ctx(), 5)).status == "UNKNOWN"
    no_cfg = ctx(loops=LOOPS)
    assert (await run_check(lv.LoopStale(), FakeDB(), no_cfg, 5)).status == "UNKNOWN"
    no_loops = ctx(cfg=STALE_CFG)  # empty "loops" map in watcher.json
    assert (await run_check(lv.LoopStale(), FakeDB(), no_loops, 5)).status == "UNKNOWN"


# ---- live.candles_stale ---------------------------------------------------------------------

CAN_CFG = {"stale_minutes": 25}


def can_ctx(h, mi=0, **kw):
    return ctx(h, mi, cfg=CAN_CFG, **kw)


def candles(c, age_min):
    return {"ohlcv_candles": [{"newest": None if age_min is None else at(c, minutes=age_min)}]}


def test_candles_stale_quiet_on_sunday():
    c = can_ctx(11, day=date(2026, 1, 4), trading=False, session=False)
    assert lv.CandlesStale().evaluate(candles(c, 600), c) == []


def test_candles_stale_quiet_before_first_bar():
    c = can_ctx(9, 17)
    assert lv.CandlesStale().evaluate(candles(c, 900), c) == []  # newest bar is yesterday's


def test_candles_stale_quiet_until_open_plus_five_plus_stale_minutes():
    # 09:15 + 5 + 25 = 09:45: at 09:44 a day-old newest bar is still not judged, at 09:46 it is.
    c = can_ctx(9, 44)
    assert lv.CandlesStale().evaluate(candles(c, None), c) == []
    c = can_ctx(9, 46)
    assert len(lv.CandlesStale().evaluate(candles(c, None), c)) == 1


def test_candles_stale_quiet_after_the_engine_stops_ingesting():
    # The engine's 5m scan stops at exit_only_start (15:15); the newest bar then stays put.
    c = can_ctx(15, 28)
    assert lv.CandlesStale().evaluate(candles(c, 20), c) == []


def test_candles_stale_normal_and_slow_cycle_age_is_not_a_finding():
    c = can_ctx(11)
    assert lv.CandlesStale().evaluate(candles(c, 12), c) == []
    assert lv.CandlesStale().evaluate(candles(c, 23), c) == []  # one slow ingest cycle (~20-23 min)


def test_candles_stale_breach_is_p1_system():
    c = can_ctx(11)
    fs = lv.CandlesStale().evaluate(candles(c, 40), c)
    assert [(f.severity, f.mode, f.subject) for f in fs] == [("P1", "system", "candles:5m")]
    assert fs[0].message.startswith("SYSTEM ") and fs[0].evidence["age_min"] == 40


def test_candles_stale_no_bar_today_is_a_breach():
    c = can_ctx(11)
    fs = lv.CandlesStale().evaluate(candles(c, None), c)
    assert len(fs) == 1 and "no 5m bar today" in fs[0].message


async def test_candles_stale_fetch_is_bounded_by_ts_and_only_runs_in_window():
    db = FakeDB()
    c = can_ctx(11)
    await lv.CandlesStale().fetch(db, c)
    assert len(db.sql) == 1
    assert "ts >= $1" in db.sql[0] and "'5m'" in db.sql[0]
    assert db.args[0][0] == datetime(2026, 1, 5, 0, 0, tzinfo=IST)  # IST midnight
    quiet = FakeDB()
    await lv.CandlesStale().fetch(quiet, can_ctx(9, 17))
    await lv.CandlesStale().fetch(
        quiet, can_ctx(11, day=date(2026, 1, 4), trading=False, session=False)
    )
    assert quiet.sql == []  # no query before the first judged minute or on a non-trading day


async def test_candles_stale_cannot_run_is_unknown():
    assert (await run_check(lv.CandlesStale(), BoomDB(), can_ctx(11), 5)).status == "UNKNOWN"
    assert (await run_check(lv.CandlesStale(), FakeDB(), ctx(11), 5)).status == "UNKNOWN"  # no cfg


# ---- live.telegram_failures -----------------------------------------------------------------

TG_CFG = {"window_minutes": 60}


def failed(c, id_, kind="POSITION_UPDATE", age_min=10, err="http_400: can't parse entities"):
    return {"id": id_, "kind": kind, "created_at": at(c, minutes=age_min), "error": err}


def test_telegram_normal_no_failed_rows():
    c = ctx(cfg=TG_CFG)
    assert lv.TelegramFailures().evaluate({"notifications_sent": []}, c) == []


def test_telegram_breach_is_one_p2_finding_with_counts_only():
    c = ctx(cfg=TG_CFG)
    rows = [failed(c, 7), failed(c, 8, kind="PARTIAL_BOOK", age_min=20), failed(c, 9)]
    fs = lv.TelegramFailures().evaluate({"notifications_sent": rows}, c)
    assert [(f.severity, f.mode, f.subject) for f in fs] == [("P2", "system", "telegram:failed")]
    assert fs[0].message.startswith("SYSTEM ") and "3 " in fs[0].message
    assert fs[0].evidence["count"] == 3 and fs[0].evidence["ids"] == [7, 8, 9]
    assert fs[0].evidence["kinds"] == {"POSITION_UPDATE": 2, "PARTIAL_BOOK": 1}


async def test_telegram_fetch_uses_failed_status_and_window():
    db = FakeDB()
    c = ctx(cfg=TG_CFG)
    await lv.TelegramFailures().fetch(db, c)
    assert "status = 'FAILED'" in db.sql[0] and "created_at >= $1" in db.sql[0]
    assert db.args[0][0] == c.now - timedelta(minutes=60)


async def test_telegram_cannot_run_is_unknown():
    assert (
        await run_check(lv.TelegramFailures(), BoomDB(), ctx(cfg=TG_CFG), 5)
    ).status == "UNKNOWN"
    assert (await run_check(lv.TelegramFailures(), FakeDB(), ctx(), 5)).status == "UNKNOWN"


# ---- live.loop_stale: fix round 1 -----------------------------------------------------------


@pytest.mark.parametrize("hb_age", [40, 70, 119])
def test_loop_stale_loop_age_is_measured_at_the_last_beat_not_now(hb_age):
    # loop_status is a mirror written by the heartbeat loop: when that stops, every last_tick
    # freezes. Loops that were healthy at last_beat must not look stale as the heartbeat ages.
    c = stale_ctx()
    gone = hb_age + 2  # ticked 2 s before the last beat
    rows = [
        row(c, "_crm_loop", tick_s=gone, upd_s=gone),
        row(c, "_monitor_loop[0]", tick_s=gone, upd_s=gone),
        row(c, "_equity_loop", tick_s=gone + 30, upd_s=gone),
        row(c, "_closed_fill_sweep_loop", tick_s=gone + 30, upd_s=gone),
    ]
    assert lv.LoopStale().evaluate(d(c, hb(c, age_s=hb_age), rows), c) == []


def test_loop_stale_a_loop_that_stalled_before_the_last_beat_is_still_found():
    c = stale_ctx()
    rows = healthy_rows(c)
    rows = [row(c, r["loop_name"], tick_s=72, upd_s=72) for r in rows]
    rows[0] = row(c, "_crm_loop", tick_s=70 + 100, upd_s=72)  # 100 s before the beat (limit 36)
    fs = lv.LoopStale().evaluate(d(c, hb(c, age_s=70), rows), c)
    assert [f.subject for f in fs] == ["loop:_crm_loop"]
    assert fs[0].evidence["age_s"] == 100


def test_loop_stale_frozen_mirror_with_fresh_heartbeat_gives_one_finding():
    # flush() keeps failing: the heartbeat is fresh but every row froze 10 minutes ago.
    c = stale_ctx()
    rows = [
        row(c, n, tick_s=600, upd_s=600) for n in ("_crm_loop", "_monitor_loop[0]", "_equity_loop")
    ]
    fs = lv.LoopStale().evaluate(d(c, hb(c), rows), c)
    assert [(f.subject, f.severity) for f in fs] == [("loop_recorder", "P2")]
    assert "loop recorder not reporting" in fs[0].message


def test_loop_stale_mirror_lag_inside_the_limit_still_judges_loops():
    c = stale_ctx()
    rows = [
        row(c, n, tick_s=30, upd_s=30) for n in ("_crm_loop", "_monitor_loop[0]", "_equity_loop")
    ]
    rows.append(row(c, "_closed_fill_sweep_loop", tick_s=30, upd_s=30))
    rows[0] = row(c, "_crm_loop", tick_s=400, upd_s=30)  # really stalled
    fs = lv.LoopStale().evaluate(d(c, hb(c), rows), c)
    assert [f.subject for f in fs] == ["loop:_crm_loop"]


def test_loop_stale_recorder_lag_limit_comes_from_config():
    c = ctx(cfg={**STALE_CFG, "recorder_lag_s": 600}, loops=LOOPS)
    rows = [
        row(c, n, tick_s=300, upd_s=300) for n in ("_crm_loop", "_monitor_loop[0]", "_equity_loop")
    ]
    rows.append(row(c, "_closed_fill_sweep_loop", tick_s=300, upd_s=300))
    fs = lv.LoopStale().evaluate(d(c, hb(c), rows), c)
    assert all(f.subject != "loop_recorder" for f in fs)  # 300 s lag < 600 s: judged normally


async def test_loop_fetch_reads_updated_at():
    db = FakeDB()
    await lv.LoopStale().fetch(db, stale_ctx())
    assert any("FROM loop_status" in s and "updated_at" in s for s in db.sql)


def test_loop_stale_stays_p1_until_the_fo_close():
    stuck = lambda c: [row(c, "_equity_loop", tick_s=900, upd_s=5)] + healthy_rows(c)[:1]  # noqa: E731
    c = stale_ctx(15, 35)  # equity closed 15:30, F&O open until 15:45
    fs = lv.LoopStale().evaluate(d(c, hb(c), stuck(c)), c)
    assert [(f.subject, f.severity) for f in fs if f.subject == "loop:_equity_loop"] == [
        ("loop:_equity_loop", "P1")
    ]
    c = stale_ctx(15, 50)
    fs = lv.LoopStale().evaluate(d(c, hb(c), stuck(c)), c)
    assert {f.severity for f in fs if f.subject == "loop:_equity_loop"} == {"P2"}
    c = stale_ctx(11, trading=False, session=False)
    fs = lv.LoopStale().evaluate(d(c, hb(c), stuck(c)), c)
    assert {f.severity for f in fs if f.subject == "loop:_equity_loop"} == {"P2"}


# ---- live.loop_stale: fix round 2 (updated_at = last time the recorder wrote) -----------------


def test_loop_stale_fresh_mirror_with_every_loop_stuck_gives_real_stale_findings():
    # The recorder is writing (updated_at fresh) but no loop has ticked for 10 minutes: this is a
    # stalled engine, not a failed flush.
    c = stale_ctx()
    rows = [
        row(c, n, tick_s=600, upd_s=4)
        for n in ("_crm_loop", "_monitor_loop[0]", "_equity_loop", "_closed_fill_sweep_loop")
    ]
    fs = lv.LoopStale().evaluate(d(c, hb(c), rows), c)
    assert {f.subject for f in fs} == {
        "loop:_crm_loop",
        "loop:_monitor_loop[0]",
        "loop:_equity_loop",
        "loop:_closed_fill_sweep_loop",
    }
    assert {f.severity for f in fs} == {"P1"}


def test_loop_stale_old_mirror_with_fresh_heartbeat_gives_exactly_one_recorder_finding():
    c = stale_ctx()
    rows = [row(c, n, tick_s=3, upd_s=300) for n in ("_crm_loop", "_equity_loop")]
    fs = lv.LoopStale().evaluate(d(c, hb(c), rows), c)
    assert [(f.subject, f.severity) for f in fs] == [("loop_recorder", "P2")]
    assert fs[0].evidence["lag_s"] == 295  # last_beat (5 s ago) minus newest write (300 s ago)
    assert fs[0].evidence["newest_updated_at"] == at(c, seconds=300).astimezone(IST).isoformat()


def test_loop_stale_tick_slightly_after_the_last_beat_is_healthy():
    # The engine writes the heartbeat, then flushes: last_tick can be a little later than last_beat.
    c = stale_ctx()
    beat_age = 10
    rows = [
        row(c, n, tick_s=beat_age - 1, upd_s=beat_age - 1)
        for n in ("_crm_loop", "_monitor_loop[0]", "_equity_loop", "_closed_fill_sweep_loop")
    ]
    assert lv.LoopStale().evaluate(d(c, hb(c, age_s=beat_age), rows), c) == []


async def test_flush_stamps_updated_at_with_the_db_clock_on_insert_and_update():
    from src.infrastructure import loop_watch

    loop_watch._reset_for_testing()

    class Pool:
        def __init__(self):
            self.calls = []

        async def executemany(self, sql, rows):
            self.calls.append((sql, rows))

    loop_watch.tick("FAKE_flush")
    pool = Pool()
    await loop_watch.flush(pool)
    sql, rows = pool.calls[0]
    values_part, update_part = sql.split("ON CONFLICT")
    assert "NOW()" in values_part  # insert
    assert "updated_at = NOW()" in update_part  # conflict update
    assert len(rows[0]) == 9  # no client-side updated_at is sent any more
    assert not hasattr(loop_watch.snapshot()[0], "updated_at")
    loop_watch._reset_for_testing()
