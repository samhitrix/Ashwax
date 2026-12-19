"""The 30 s reseed must not overwrite an entry being placed, must restore stop ids, and the
MIS safety nets must not depend on reconciliation succeeding."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from src import orchestrator
from src.execution.order_lifecycle import OrderState

from tests.unit.test_pending_entry_reseed import _ORDER_TYPES, _FakePool, _mgr, _row


async def _reseed(mgr: Any, row: dict[str, Any]) -> int:
    return await orchestrator._reseed_pending_entries(
        mgr, _FakePool([row]), paper_mode=False, order_types=_ORDER_TYPES
    )


async def test_reseed_restores_the_stop_and_target_order_ids() -> None:
    mgr = _mgr()
    await _reseed(mgr, _row(sl_order_id="SL9", target_order_id="TG9"))
    record = mgr._trades["TRD-E79CE1F16545"]
    assert (record.sl_order_id, record.target_order_id) == ("SL9", "TG9")
    assert record.monitor_template.sl_order_id == "SL9"
    assert record.monitor_template.target_order_id == "TG9"


async def test_reseed_leaves_an_entry_that_is_still_being_placed() -> None:
    mgr = _mgr()
    await _reseed(mgr, _row())
    placing = mgr._trades["TRD-E79CE1F16545"]
    placing.sl_order_id = "SL-LIVE"
    mgr._pending_entry_ids.clear()  # as during placement: known, not yet registered
    assert await _reseed(mgr, _row()) == 0
    assert mgr._trades["TRD-E79CE1F16545"] is placing
    assert placing.state == OrderState.OPEN


async def test_reseeded_intraday_entry_gets_its_timeout_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = _mgr()
    timeout = AsyncMock()
    monkeypatch.setattr(mgr, "cancel_entry_if_unfilled", timeout)
    await _reseed(mgr, _row(product="MIS"))
    timeout.assert_called_once_with("TRD-E79CE1F16545", 20.0)


async def test_safety_nets_carry_on_past_a_failing_step(monkeypatch: pytest.MonkeyPatch) -> None:
    flatten = AsyncMock()
    monkeypatch.setattr(
        orchestrator, "_reseed_order_monitor", AsyncMock(side_effect=RuntimeError("down"))
    )
    monkeypatch.setattr(orchestrator, "_flatten_untracked_mis_stack", flatten)
    monkeypatch.setattr(orchestrator, "_reseed_pending_entries", AsyncMock())
    monkeypatch.setattr(orchestrator, "_reseed_scope", lambda *a: {})
    stacks = {"live:flattrade": {"order_monitor": object(), "lifecycle": object()}}
    await orchestrator._stack_safety_nets(stacks, object(), {}, "kite")
    flatten.assert_awaited_once()
