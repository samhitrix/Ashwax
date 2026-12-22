"""``judged``: a check that stops looking at the fault (gate closed, engine dead, recorder frozen)
must not make its P1 look cleared. One gate-closed case (False) and one normal case (True) per
check that can emit a P1 behind a gate; every other check has no gate and is always judged."""

from __future__ import annotations

import pytest
from src.watcher.checks import ALL_CHECKS
from src.watcher.checks import liveness as lv
from src.watcher.checks import logs as lg
from src.watcher.checks import money as mn
from src.watcher.checks import orders as od
from src.watcher.runner import make_context, run_check

from tests.unit.watcher.checks.test_liveness import (
    CONDITIONAL,
    DEAD_CFG,
    ctx,
    d,
    hb,
    row,
    stale_ctx,
)


@pytest.fixture(autouse=True)
def _no_real_process_lookup(monkeypatch):
    monkeypatch.setattr(lv, "_process_age_s", lambda pid: None)


def judged(check, data, c) -> bool:
    return check.judged(data, c)


# ---- orders.unfilled: the MIS part only runs in session -----------------------------------


def test_unfilled_judged_only_in_session() -> None:
    check = od.Unfilled()
    assert judged(check, {}, ctx(11, 0, cfg={})) is True
    assert judged(check, {}, ctx(16, 0, cfg={})) is False
    assert judged(check, {}, ctx(11, 0, trading=False, cfg={})) is False


# ---- money.recon_stale_or_gaps: the stale part only runs in session -----------------------


def test_recon_judged_only_in_session() -> None:
    check = mn.ReconStaleOrGaps()
    assert judged(check, {}, ctx(11, 0, cfg={})) is True
    assert judged(check, {}, ctx(16, 0, cfg={})) is False


# ---- live.loop_dead: quiet while the engine heartbeat is dead -----------------------------


def test_loop_dead_judged_only_with_a_live_engine() -> None:
    c = ctx(11, 0, cfg=DEAD_CFG)
    check = lv.LoopDead()
    assert judged(check, d(c, hb(c)), c) is True
    assert judged(check, d(c, hb(c, age_s=1000)), c) is False
    assert judged(check, d(c, None), c) is False


# ---- live.loop_stale ----------------------------------------------------------------------


def _healthy(c):
    return [row(c, "_crm_loop", tick_s=2), row(c, "_monitor_loop", tick_s=2)]


def test_loop_stale_judged_on_a_normal_run() -> None:
    c = stale_ctx()
    assert judged(lv.LoopStale(), d(c, hb(c), _healthy(c)), c) is True


def test_loop_stale_not_judged_when_the_engine_heartbeat_is_dead() -> None:
    c = stale_ctx()
    assert judged(lv.LoopStale(), d(c, hb(c, age_s=1000), _healthy(c)), c) is False


def test_loop_stale_not_judged_when_the_recorder_is_silent_or_frozen() -> None:
    c = stale_ctx()
    check = lv.LoopStale()
    assert judged(check, d(c, hb(c), []), c) is False  # no rows for the engine pid
    frozen = [row(c, "_crm_loop", tick_s=2, upd_s=300)]
    assert judged(check, d(c, hb(c), frozen), c) is False  # mirror lags the heartbeat


def test_loop_stale_not_judged_when_a_loop_has_crashed() -> None:
    c = stale_ctx()
    rows = _healthy(c) + [row(c, "_equity_loop", state="CRASHED", tick_s=2)]
    assert judged(lv.LoopStale(), d(c, hb(c), rows), c) is False


def test_loop_stale_conditional_exited_loop_does_not_block_judging() -> None:
    c = stale_ctx()
    rows = _healthy(c) + [row(c, "_closed_fill_sweep_loop", state="EXITED", tick_s=2)]
    assert "_closed_fill_sweep_loop" in CONDITIONAL
    assert judged(lv.LoopStale(), d(c, hb(c), rows), c) is True


# ---- live.candles_stale: only from open+ until the engine's 5m scan stops -----------------


def test_candles_stale_judged_only_inside_its_window() -> None:
    check = lv.CandlesStale()
    cfg = {"stale_minutes": 25}
    assert judged(check, {}, ctx(11, 0, cfg=cfg)) is True
    assert judged(check, {}, ctx(15, 20, cfg=cfg)) is False  # past exit_only_start
    assert judged(check, {}, ctx(9, 20, cfg=cfg)) is False  # before open + 5 + 25 min
    assert judged(check, {}, ctx(11, 0, trading=False, cfg=cfg)) is False


# ---- checks without a gate are always judged ----------------------------------------------

UNGATED = [
    od.NoStop,
    od.MisPastFlatBy,
    od.DuplicateSymbol,
    od.OutsideWindow,
    od.OptionsPastExpiry,
    mn.ClosedMissingPnl,
    mn.PnlMismatch,
    mn.FillOutsideBar,
    mn.LossBeyondRisk,
    lv.EngineHeartbeat,
    lv.TelegramFailures,
]


@pytest.mark.parametrize("cls", UNGATED)
def test_ungated_check_is_always_judged(cls) -> None:
    check = cls()
    closed = ctx(22, 0, trading=False, session=False, cfg={})
    fn = getattr(check, "judged", None)
    assert fn is None or fn({}, closed) is True


def test_every_check_is_either_gated_or_listed_as_ungated() -> None:
    gated = {od.Unfilled, mn.ReconStaleOrGaps, lv.LoopDead, lv.LoopStale, lv.CandlesStale}
    gated.add(lg.BrokerAuth)  # judged only 07:15-15:45 on a trading day (tested in test_logs.py)
    gated.add(lg.StrategyBlocked)  # judged only in session (tested in test_logs.py)
    # the other log checks take a scanner, so they are not built here; they are always judged
    log_ungated = {lg.ErrorBurst, lg.RepeatException, lg.NewException, lg.TelegramParse}
    assert {type(c) for c in ALL_CHECKS} == gated | set(UNGATED) | log_ungated
    assert len(ALL_CHECKS) == 22


# ---- the runner ---------------------------------------------------------------------------


class _Fake:
    id = "x.y"
    group = "g"
    interval_s = 60

    async def fetch(self, db, c):
        return {}

    def evaluate(self, data, c):
        return []


async def test_runner_records_judged_and_defaults_to_true() -> None:
    c = make_context(ctx().now, {})
    assert (await run_check(_Fake(), object(), c, 5)).judged is True

    class No(_Fake):
        def judged(self, data, c):
            return False

    assert (await run_check(No(), object(), c, 5)).judged is False


async def test_a_judged_that_raises_makes_the_check_unknown() -> None:
    class Boom(_Fake):
        def judged(self, data, c):
            raise RuntimeError("cannot tell")

    res = await run_check(Boom(), object(), make_context(ctx().now, {}), 5)
    assert res.status == "UNKNOWN" and "cannot tell" in res.detail
