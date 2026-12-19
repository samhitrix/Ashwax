"""An intraday entry that fills late, partly, or unreadably must keep its stop and stay
tracked."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from src.brokers.base import BrokerInterface, Order, OrderRequest
from src.execution.order_lifecycle import OrderLifecycleManager, OrderState

_NOW = datetime(2026, 1, 15, 9, 30, tzinfo=ZoneInfo("Asia/Kolkata"))


def _order(status: str, filled: int = 0, avg: float = 0.0) -> Order:
    return Order(
        broker_order_id="E1",
        symbol="AAA",
        direction="BUY",
        quantity=10,
        filled_quantity=filled,
        pending_quantity=10 - filled,
        status=status,
        order_type="LIMIT",
        product="INTRADAY",
        average_price=avg,
        tag="",
        placed_at=_NOW,
    )


def _broker(status: Order | Exception) -> MagicMock:
    b = MagicMock(spec=BrokerInterface)
    b.get_order_status = AsyncMock(
        side_effect=status if isinstance(status, Exception) else None,
        return_value=None if isinstance(status, Exception) else status,
    )
    b.get_trades = AsyncMock(return_value=[])
    b.cancel_order = AsyncMock(return_value=True)
    b.modify_order = AsyncMock(return_value="ok")
    return b


def _resting(b: MagicMock) -> OrderLifecycleManager:
    mgr = OrderLifecycleManager(b)
    record = mgr.create_trade(
        OrderRequest(
            symbol="AAA",
            exchange="NSE",
            direction="BUY",
            quantity=10,
            order_type="LIMIT",
            product="INTRADAY",
            validity="DAY",
            agent_trade_id="T1",
            signal_id="S1",
            price=100.0,
        )
    )
    record.broker_order_id, record.sl_order_id, record.target_order_id = "E1", "SL1", "TG1"
    record.direction, record.entry_price = "BUY", 100.0
    mgr.transition("T1", OrderState.SUBMITTED)
    mgr.transition("T1", OrderState.OPEN)
    return mgr


def _cancelled(b: MagicMock) -> list[str]:
    return [c.args[0] for c in b.cancel_order.await_args_list]


async def test_timeout_keeps_the_stop_when_the_entry_filled_first() -> None:
    b = _broker(_order("FILLED", 10, 100.5))
    b.cancel_order = AsyncMock(side_effect=RuntimeError("already complete"))
    mgr = _resting(b)
    await mgr.cancel_entry_if_unfilled("T1", 0.0)
    assert _cancelled(b) == ["E1"]
    assert mgr.get_trade("T1").state != OrderState.CANCELLED
    assert "T1" in mgr.pending_entry_ids()


async def test_timeout_keeps_the_stop_when_the_entry_cannot_be_read() -> None:
    b = _broker(TimeoutError("read timed out"))
    mgr = _resting(b)
    await mgr.cancel_entry_if_unfilled("T1", 0.0)
    assert _cancelled(b) == ["E1"]
    assert "T1" in mgr.pending_entry_ids()


async def test_timeout_on_a_confirmed_zero_fill_removes_the_legs() -> None:
    b = _broker(_order("CANCELLED"))
    mgr = _resting(b)
    await mgr.cancel_entry_if_unfilled("T1", 0.0)
    assert _cancelled(b) == ["E1", "SL1", "TG1"]
    assert mgr.get_trade("T1").state == OrderState.CANCELLED


async def test_part_fill_is_tracked_and_the_stop_resized() -> None:
    b = _broker(_order("CANCELLED", 4, 100.5))
    mgr = _resting(b)
    await mgr.cancel_entry_if_unfilled("T1", 0.0)
    record = mgr.get_trade("T1")
    assert (record.state, record.filled_quantity, record.fill_price) == (
        OrderState.FILLED,
        4,
        100.5,
    )
    assert [c.args for c in b.modify_order.await_args_list] == [
        ("SL1", {"quantity": 4}),
        ("TG1", {"quantity": 4}),
    ]
    assert _cancelled(b) == ["E1"]
    assert "T1" in mgr.pending_entry_ids()


async def test_broker_cancelled_entry_removes_the_legs() -> None:
    b = _broker(_order("CANCELLED"))
    mgr = _resting(b)
    await mgr.poll("T1")
    assert _cancelled(b) == ["SL1", "TG1"]
    assert mgr.get_trade("T1").state == OrderState.CANCELLED


async def test_fill_price_falls_back_to_the_order_when_trades_cannot_be_read() -> None:
    b = _broker(_order("FILLED", 10, 101.0))
    b.get_trades = AsyncMock(side_effect=RuntimeError("tradebook lag"))
    mgr = _resting(b)
    record = await mgr.poll("T1")
    assert (record.state, record.filled_quantity, record.fill_price) == (
        OrderState.FILLED,
        10,
        101.0,
    )


async def test_fill_with_no_price_anywhere_is_polled_again() -> None:
    b = _broker(_order("FILLED", 10, 0.0))
    mgr = _resting(b)
    record = await mgr.poll("T1")
    assert record.state == OrderState.OPEN


async def test_saving_stop_ids_does_not_mark_a_resting_entry_filled() -> None:
    b = _broker(_order("OPEN"))
    repo = MagicMock()
    repo.update_state = AsyncMock()
    mgr = _resting(b)
    mgr._trade_repo = repo
    await mgr._persist_protection_ids(mgr.get_trade("T1"))
    assert repo.update_state.await_args.args[1] == "OPEN"


async def test_failed_first_poll_leaves_the_entry_pending(monkeypatch: Any) -> None:
    b = _broker(TimeoutError("read timed out"))
    b.place_order = AsyncMock(side_effect=["E1", "SL1", "TG1"])
    b.supports_gtt = MagicMock(return_value=True)
    mgr = OrderLifecycleManager(b)
    record = await mgr.place_entry_protection_and_poll("S1", "AAA", "BUY", 10, 100.0, 98.0, 104.0)
    assert record.agent_trade_id in mgr.pending_entry_ids()
