"""Pausing the options segment stops entries, never stops or expiry handling
."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from src import orchestrator
from src.options import options_kill_switch, seller_settings


async def test_paused_segment_still_runs_the_exit_sweeps(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = asyncio.Event()

    async def _sleep(_secs: float) -> None:
        stop.set()

    monkeypatch.setattr(orchestrator.asyncio, "sleep", _sleep)
    monkeypatch.setattr(orchestrator, "_options_desk_market_open", lambda now: True)
    monkeypatch.setattr(orchestrator, "_hosted_options_step", hosted := AsyncMock())
    monkeypatch.setattr(options_kill_switch, "refresh", AsyncMock())
    monkeypatch.setattr(seller_settings, "universe_indices", lambda: [])
    desk = MagicMock()
    desk.positions = {}
    for name in (
        "reconcile_duplicate_positions",
        "sweep_expiry_guardian",
        "sweep_position_manager",
        "sweep_margin_monitor",
        "sweep_portfolio_risk",
        "sweep_strategy_daily_loss",
    ):
        setattr(desk, name, AsyncMock(return_value=0))
    shared = {
        "crm_ctx": SimpleNamespace(
            segment_master_switch={"options": False},
            segment_autonomy_mode={},
            segment_shadow_mode={},
        ),
        "seller_options": {"desk": desk, "chain_fetcher": object(), "repo": object()},
        "broker": object(),
    }
    await orchestrator._seller_desk_loop(shared, stop)
    desk.sweep_expiry_guardian.assert_awaited_once()
    desk.sweep_position_manager.assert_awaited_once()
    hosted.assert_not_awaited()


def test_desk_manages_positions_until_the_fno_close() -> None:
    at_1540 = datetime(2026, 12, 14, 15, 40, tzinfo=ZoneInfo("Asia/Kolkata"))
    assert orchestrator._options_desk_market_open(at_1540)
