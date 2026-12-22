"""Exit what-if recorder: pure maths, designed-end skip, marking schedule, and the tracker against a fake pool."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from src.analytics import exit_counterfactual as wi

_IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 15, 9, 28, tzinfo=_IST)  # a Tuesday, trading day

# made-up spread: short leg sold at 90, long leg bought at 70, closed at 120 / 100
SPREAD = [
    {"symbol": "NFO:TESTSHORT", "side": "SELL", "qty": 100, "entry_px": 90.0, "exit_px": 120.0},
    {"symbol": "NFO:TESTLONG", "side": "BUY", "qty": 100, "entry_px": 70.0, "exit_px": 100.0},
]


def test_exit_pnl_and_hold_pnl_signs() -> None:
    assert wi.exit_pnl(SPREAD) == pytest.approx(0.0)  # -30*100 + 30*100
    held = wi.hold_pnl(SPREAD, {"NFO:TESTSHORT": 150.0, "NFO:TESTLONG": 110.0})
    assert held == pytest.approx(-6000 + 4000)


def test_hold_pnl_is_none_when_a_leg_has_no_price() -> None:
    assert wi.hold_pnl(SPREAD, {"NFO:TESTSHORT": 100.0}) is None
    assert wi.hold_pnl(SPREAD, {"NFO:TESTSHORT": 100.0, "NFO:TESTLONG": 0.0}) is None


@pytest.mark.parametrize(
    ("reason", "skipped"),
    [
        ("SHORT_PREMIUM_TIME_EXIT 15:10", True),
        ("MIS_FORCE_EXIT", True),
        ("EXPIRY_DAY_TIME_EXIT 14:45", True),
        ("DELTA_BREACH_CLOSE single-sided", False),
        ("EXPIRY_DAY_SL pnl=-5", False),  # an early exit, not the designed end
        ("SHORT_PREMIUM_SL leg", False),
    ],
)
def test_designed_ends_are_not_recorded(reason: str, skipped: bool) -> None:
    assert wi.is_designed_end(reason) is skipped


def test_verdict_uses_a_rupee_tolerance() -> None:
    assert wi.verdict_of(-5000, -3000) == "SAVED"  # holding would have been 5000 worse
    assert wi.verdict_of(4000, -3000) == "COST"
    assert wi.verdict_of(50, -3000) == "NEUTRAL"


def test_finalize_subtracts_the_modelled_later_exit_cost() -> None:
    legs = [{"symbol": "NFO:X", "side": "SELL", "qty": 100, "entry_px": 100.0, "exit_px": 120.0}]
    series = [{"t": T0.isoformat(), "pnl": -1000.0, "px": {"NFO:X": 110.0}}]
    out = wi.finalize("OPTIONS", legs, exit_pnl_value=-2000.0, series=series)
    cost = 1.65 * 100  # 1.5% of 110 per fill (paper model, not a stop)
    assert out["hold_pnl_end"] == -1000.0
    assert out["delta_vs_exit"] == pytest.approx(-1000.0 - cost + 2000.0)
    assert out["verdict"] == "COST"


def test_finalize_with_no_marks_is_no_data() -> None:
    assert wi.finalize("OPTIONS", SPREAD, 0.0, []) == {"verdict": "NO_DATA"}


def test_mark_schedule_five_minutes_then_daily() -> None:
    assert wi.mark_due([], T0, T0)  # first mark straight away
    s = [{"t": T0.isoformat(), "pnl": 0, "px": {}}]
    assert not wi.mark_due(s, T0, T0 + timedelta(minutes=4))
    assert wi.mark_due(s, T0, T0 + timedelta(minutes=5))
    day2 = T0 + timedelta(days=1)
    assert not wi.mark_due(s, T0, day2.replace(hour=11))  # next session: only the 15:25 mark
    assert wi.mark_due(s, T0, day2.replace(hour=15, minute=25))


def test_horizons() -> None:
    intraday = wi.horizon_end_for("EQUITY", intraday=True, exited_at=T0)
    assert intraday == T0.replace(hour=15, minute=20, second=0)
    swing = wi.horizon_end_for("EQUITY", intraday=False, exited_at=T0)
    assert swing.date() == datetime(2026, 12, 22).date()  # 5 sessions after Tue 15 Dec
    near_expiry = wi.horizon_end_for(
        "OPTIONS", intraday=False, exited_at=T0, expiry=T0.date() + timedelta(days=2)
    )
    assert near_expiry.date() == T0.date() + timedelta(days=2)


class _FakePool:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def execute(self, sql: str, *args: Any) -> None:
        if sql.startswith("INSERT"):
            eid, kind, pid, strat, paper, reason, ex, hz, legs, pnl, ctx = args
            self.rows.setdefault(
                eid,
                {"event_id": eid, "kind": kind, "exited_at": ex, "horizon_end": hz, "legs": legs,
                 "exit_pnl": pnl, "series": "[]", "status": "TRACKING", "reason": reason, "context": ctx},
            )  # fmt: skip
        elif "status='DONE'" in sql:
            eid, series, end, best, worst, delta, verdict = args
            self.rows[eid].update(
                series=series, status="DONE", hold_pnl_end=end, delta_vs_exit=delta, verdict=verdict
            )
        else:
            self.rows[args[0]]["series"] = args[1]

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [r for r in self.rows.values() if r["status"] == "TRACKING"]


def _event(reason: str = "DELTA_BREACH_CLOSE x") -> wi.ExitEvent:
    return wi.ExitEvent(
        event_id="P1|NFO:TESTSHORT+NFO:TESTLONG|20261215092800",
        kind="OPTIONS",
        position_id="P1",
        strategy="test",
        is_paper=True,
        reason=reason,
        exited_at=T0,
        horizon_end=T0.replace(hour=15, minute=20),
        legs=SPREAD,
    )


async def test_register_then_sample_marks_and_finalizes(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = _FakePool()
    wi.configure(pool)
    try:
        wi.register(_event())
        await _drain()
        assert len(pool.rows) == 1

        async def ltp(symbols: list[str]) -> dict[str, float]:
            return {"NFO:TESTSHORT": 100.0, "NFO:TESTLONG": 80.0}

        assert await wi.sample(ltp, T0 + timedelta(minutes=5)) == 1
        row = next(iter(pool.rows.values()))
        assert row["status"] == "TRACKING"
        assert json.loads(row["series"])[0]["pnl"] == pytest.approx(-1000 + 1000)

        assert (
            await wi.sample(ltp, T0.replace(hour=15, minute=21)) == 1
        )  # past horizon -> final mark + verdict
        row = next(iter(pool.rows.values()))
        assert row["status"] == "DONE" and row["verdict"] in {"SAVED", "COST", "NEUTRAL"}
    finally:
        wi.configure(None)


async def test_sample_with_failing_prices_changes_nothing() -> None:
    pool = _FakePool()
    wi.configure(pool)
    try:
        wi.register(_event())
        await _drain()

        async def boom(symbols: list[str]) -> dict[str, float]:
            raise RuntimeError("quote down")

        assert await wi.sample(boom, T0 + timedelta(minutes=5)) == 0
        assert next(iter(pool.rows.values()))["series"] == "[]"
    finally:
        wi.configure(None)


async def test_designed_end_and_no_pool_are_noops() -> None:
    wi.register(_event())  # no pool configured: must not raise
    pool = _FakePool()
    wi.configure(pool)
    try:
        wi.register(_event("SHORT_PREMIUM_TIME_EXIT 15:10"))
        await _drain()
        assert pool.rows == {}
    finally:
        wi.configure(None)


async def _drain() -> None:
    import asyncio

    await asyncio.gather(*list(wi._TASKS))
