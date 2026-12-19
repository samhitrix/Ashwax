"""risk.json live_loss_halt: the losing-run halt judges LIVE money only and has a master switch."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from src.risk.crm import CentralRiskManager, CRMContext, CRMSignal, GateDecision
from src.risk.live_loss_halt import live_loss_halted, weekly_streak

crm = CentralRiskManager()


@pytest.fixture(autouse=True)
def _pin_clock():
    with patch("src.risk.crm.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 1, 15, 11, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
        yield


def test_halt_trips_at_limit_only_when_enabled() -> None:
    assert live_loss_halted(True, -120_000.0, 4_000_000.0, 3.0)  # exactly 3%
    assert not live_loss_halted(True, -119_999.0, 4_000_000.0, 3.0)
    assert not live_loss_halted(False, -500_000.0, 4_000_000.0, 3.0)  # master switch off


def test_halt_fails_closed_without_equity() -> None:
    assert live_loss_halted(True, 0.0, 0.0, 3.0)


def test_weekly_streak_counts_newest_losing_run() -> None:
    trades = [
        {"exit_ts": "2026-01-05T10:00:00", "net_pnl": 500.0},  # W02 +
        {"exit_ts": "2026-01-12T10:00:00", "net_pnl": -100.0},  # W03 -
        {"exit_ts": "2026-01-19T10:00:00", "net_pnl": -50.0},  # W04 -
        {"exit_ts": "2026-01-20T10:00:00", "net_pnl": 20.0},  # W04 net -30
        {"exit_ts": "", "net_pnl": -999.0},  # unparseable, skipped
    ]
    weekly, streak = weekly_streak(trades)
    assert weekly["2026-W04"] == pytest.approx(-30.0)
    assert streak == 2


def _sig() -> CRMSignal:
    return CRMSignal(
        signal_id="S1",
        symbol="FAKESYM",
        direction="LONG",
        strategy_name="halt_strat",
        intended_quantity=10,
        stop_loss_pct=0.02,
        target_pct=0.05,
        risk_rupees=200.0,
        entry_price=1000.0,
        engine="swing",
    )


def _ctx(mode: str) -> CRMContext:
    return CRMContext(
        total_capital=4_000_000.0,
        max_risk_per_trade=2_000.0,
        max_daily_loss=6_000.0,
        max_open_positions=10,
        max_new_trades_per_day=10,
        min_risk_reward_ratio=1.0,
        max_stop_loss_pct=0.10,
        current_equity=4_000_000.0,
        master_switch_on=True,
        halt_trading_weeks=True,
        strategy_execution_mode={"halt_strat": mode},
    )


def test_g2_halt_blocks_live_entry() -> None:
    res = crm._g2_circuit_breakers(_sig(), _ctx("live"), 10)
    assert res.decision == GateDecision.BLOCK and "Live trading halted" in res.reason


def test_g2_halt_never_blocks_paper() -> None:
    assert crm._g2_circuit_breakers(_sig(), _ctx("paper"), 10).decision != GateDecision.BLOCK
