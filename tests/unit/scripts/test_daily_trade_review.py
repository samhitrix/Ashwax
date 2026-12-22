"""Daily trade review maths. All symbols, prices and quantities here are made up."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from scripts.reports.daily_trade_review import (
    cost_drag,
    entry_slip_rupees,
    exit_verdicts,
    late_square_off,
    leak_by_strategy,
    no_stop,
    stop_slip_rupees,
    stuck_intents,
)

IST = ZoneInfo("Asia/Kolkata")


def _stock(direction: str, intended: float, fill: float, qty: int = 10) -> dict:
    return {"direction": direction, "intended_price": intended, "fill_price": fill, "quantity": qty}


def test_entry_slip_long_paid_more_is_a_loss() -> None:
    assert entry_slip_rupees(_stock("long", 100.0, 100.5)) == 5.0


def test_entry_slip_short_sold_lower_is_a_loss() -> None:
    assert entry_slip_rupees(_stock("short", 100.0, 99.5)) == 5.0


def test_entry_slip_better_fill_is_negative() -> None:
    assert entry_slip_rupees(_stock("long", 100.0, 99.0)) == -10.0
    assert entry_slip_rupees(_stock("short", 100.0, 101.0)) == -10.0


def test_entry_slip_unknown_direction_or_missing_price_gives_none() -> None:
    assert entry_slip_rupees(_stock("sideways", 100.0, 101.0)) is None
    assert entry_slip_rupees(_stock("long", 0, 101.0)) is None


def test_stop_slip_short_leg_bought_back_above_trigger_is_a_loss() -> None:
    leg = {"direction": "SELL", "trigger": 100.0, "exit_premium": 103.0, "lots": 2, "lot_size": 10}
    assert stop_slip_rupees(leg) == 60.0


def test_stop_slip_leg_without_trigger_gives_none() -> None:
    assert (
        stop_slip_rupees({"direction": "SELL", "exit_premium": 50.0, "lots": 1, "lot_size": 1})
        is None
    )


def test_leak_sums_entry_stop_and_charges_per_strategy() -> None:
    stock = [{"strategy_name": "alpha", **_stock("long", 100.0, 101.0), "charges_taxes": 3.0}]
    leg = {"direction": "SELL", "trigger": 100.0, "exit_premium": 102.0, "lots": 1, "lot_size": 10}
    options = [{"strategy_type": "beta", "charges_taxes": 4.0, "legs": {"closed": [leg]}}]

    out = leak_by_strategy(stock, options)

    assert out["alpha"]["total"] == 10.0 + 3.0
    assert out["beta"]["total"] == 20.0 + 4.0


def test_cost_drag_flags_more_than_half_and_ignores_unrecorded_costs() -> None:
    rows = [{"s": "a", "pnl": 40.0, "charges_taxes": 60.0}] * 5 + [
        {"s": "a", "pnl": 999.0, "charges_taxes": None}
    ]

    out = cost_drag(rows, "pnl", "s")

    assert out["a"]["n"] == 5
    assert "MORE THAN HALF" in out["a"]["verdict"]


def test_cost_drag_small_sample_gives_no_verdict() -> None:
    out = cost_drag([{"s": "a", "pnl": 40.0, "charges_taxes": 1.0}] * 3, "pnl", "s")

    assert out["a"]["verdict"] == "not enough"


def test_cost_drag_no_gross_profit_is_stated() -> None:
    out = cost_drag([{"s": "a", "pnl": -50.0, "charges_taxes": 10.0}] * 5, "pnl", "s")

    assert out["a"]["verdict"] == "no gross profit to pay costs from"


def test_late_square_off_only_flags_intraday_exits_after_the_window() -> None:
    day = datetime(2026, 1, 5, tzinfo=IST)
    rows = [
        {"product": "MIS", "exit_timestamp": day.replace(hour=15, minute=40)},
        {"product": "MIS", "exit_timestamp": day.replace(hour=15, minute=10)},
        {"product": "CNC", "exit_timestamp": day.replace(hour=15, minute=40)},
    ]

    assert late_square_off(rows) == [rows[0]]


def test_no_stop_flags_missing_or_zero_stop() -> None:
    rows = [{"initial_sl": None}, {"initial_sl": 0}, {"initial_sl": 95.0}]

    assert no_stop(rows) == rows[:2]


def test_stuck_intents_only_old_submitted_ones() -> None:
    now = datetime(2026, 1, 5, 18, 0, tzinfo=IST)
    intents = [
        {"state": "SUBMITTED", "created_at": now - timedelta(hours=30)},
        {"state": "SUBMITTED", "created_at": now - timedelta(hours=2)},
        {"state": "FILLED", "created_at": now - timedelta(hours=30)},
    ]

    assert stuck_intents(intents, now) == [intents[0]]


def test_exit_verdicts_groups_by_reason_and_sums_hold_minus_exit() -> None:
    rows = [
        {
            "reason": "DELTA_BREACH_CLOSE single-sided: delta 0.36 > 0.35",
            "verdict": "COST",
            "delta_vs_exit": 1500.0,
        },
        {
            "reason": "DELTA_BREACH_CLOSE single-sided: delta 0.40 > 0.35",
            "verdict": "SAVED",
            "delta_vs_exit": -4000.0,
        },
        {"reason": "SHORT_PREMIUM_SL leg", "verdict": "NEUTRAL", "delta_vs_exit": 20.0},
        {
            "reason": "SHORT_PREMIUM_SL leg",
            "verdict": "NO_DATA",
            "delta_vs_exit": None,
        },  # no mark: ignored
    ]

    out = exit_verdicts(rows)

    assert out["DELTA_BREACH_CLOSE"] == {
        "n": 2,
        "SAVED": 1,
        "COST": 1,
        "NEUTRAL": 0,
        "delta": -2500.0,
    }
    assert out["SHORT_PREMIUM_SL"]["n"] == 1
