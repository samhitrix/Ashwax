"""A leg whose order state is unreadable, partial or still resting must never be forgotten
(earlier money-path audit: entry polling let a broker timeout escape, and an unconfirmed
close was booked as closed)."""

from __future__ import annotations

from typing import Any

import pytest
from src.brokers.base import Order, OrderRequest
from src.options.options_leg_executor import OptionsLegExecutor
from src.options.structure_selector import OptionLeg

from tests.unit.options.test_desk_broker_executors import _capture_alerts


def _leg(strike: float, direction: str, lots: int = 1) -> OptionLeg:
    return OptionLeg(
        tradingsymbol=f"NFO:IDX{int(strike)}CE",
        instrument_type="CE",
        strike=strike,
        direction=direction,
        lots=lots,
        lot_size=25,
        premium=50.0,
    )


class _Broker:
    """Per symbol: `before` / `after` = (status, filled_qty) seen before / after a cancel.
    A status of "RAISE" makes the status read raise."""

    def __init__(self, script: dict[str, dict[str, Any]] | None = None) -> None:
        self.script = script or {}
        self.placed: list[OrderRequest] = []
        self.cancelled: list[str] = []
        self.reads: dict[str, int] = {}

    async def get_ltp(self, symbols: list[str]) -> dict[str, float]:
        return {s: 60.0 for s in symbols}

    async def place_order(self, order: OrderRequest) -> str:
        self.placed.append(order)
        return f"O{len(self.placed) - 1}"

    async def cancel_order(self, order_id: str) -> bool:
        rule = self.script.get(self.placed[int(order_id[1:])].symbol, {})
        if rule.get("cancel_raises"):
            raise RuntimeError("order already complete")
        self.cancelled.append(order_id)
        return True

    async def get_order_status(self, order_id: str) -> Order:
        req = self.placed[int(order_id[1:])]
        rule = self.script.get(req.symbol, {})
        n = self.reads[order_id] = self.reads.get(order_id, 0) + 1
        cancelled = order_id in self.cancelled or (rule.get("cancel_raises") and n > 1000)
        status, filled = rule.get("after" if cancelled else "before", ("FILLED", req.quantity))
        if status == "RAISE" or (n <= rule.get("raise_first", 0)):
            raise TimeoutError("read timed out")
        return Order(
            broker_order_id=order_id,
            symbol=req.symbol,
            direction=req.direction,
            quantity=req.quantity,
            filled_quantity=filled,
            pending_quantity=req.quantity - filled,
            status=status,
            order_type="MARKET",
            product=req.product,
            average_price=55.0 if filled else 0.0,
            tag="",
            placed_at=None,  # type: ignore[arg-type]
        )


def _exec(b: _Broker) -> OptionsLegExecutor:
    return OptionsLegExecutor(b, poll_interval_seconds=0.001, fill_timeout_seconds=0.03)  # type: ignore[arg-type]


async def test_one_failed_status_read_does_not_abort_the_entry() -> None:
    b = _Broker({"IDX100CE": {"raise_first": 1}})
    result = await _exec(b).execute_structure([], [_leg(100, "SELL")], "S1")
    assert result.outcome == "ALL_FILLED"


async def test_unreadable_short_is_held_not_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture_alerts(monkeypatch)
    b = _Broker({"IDX100CE": {"before": ("RAISE", 0), "after": ("RAISE", 0)}})
    result = await _exec(b).execute_structure([], [_leg(100, "SELL")], "S1")
    assert result.outcome == "ALL_FILLED"  # tracked: it gets a stop and a time exit
    assert result.income_legs[0].filled
    assert alerts


async def test_fill_that_beats_the_cancel_is_counted() -> None:
    b = _Broker({"IDX100CE": {"before": ("OPEN", 0), "after": ("FILLED", 25)}})
    result = await _exec(b).execute_structure([], [_leg(100, "SELL")], "S1")
    assert result.outcome == "ALL_FILLED"
    assert result.income_legs[0].filled


async def test_partly_filled_short_is_tracked_at_the_filled_quantity() -> None:
    leg = _leg(100, "SELL", lots=2)
    b = _Broker({"IDX100CE": {"before": ("PARTIAL", 25), "after": ("CANCELLED", 25)}})
    result = await _exec(b).execute_structure([], [leg], "S1")
    assert result.outcome == "PARTIAL_DEGRADED"
    assert result.income_legs[0].filled
    assert leg.lots == 1


async def test_refused_buy_back_of_a_wing_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture_alerts(monkeypatch)
    b = _Broker({"IDX200CE": {"before": ("OPEN", 0), "after": ("CANCELLED", 0)}})
    placed = b.place_order

    async def _place(order: OrderRequest) -> str:
        if order.tag == "opt-emergency-close":
            raise RuntimeError("margin")
        return await placed(order)

    b.place_order = _place  # type: ignore[method-assign]
    result = await _exec(b).execute_structure([_leg(300, "BUY")], [_leg(200, "SELL")], "S1")
    assert result.outcome == "PARTIAL_CLOSE_FAILED"
    assert alerts


async def test_resting_close_order_is_cancelled_and_the_leg_stays_open() -> None:
    b = _Broker({"IDX100CE": {"before": ("OPEN", 0), "after": ("CANCELLED", 0)}})
    with pytest.raises(RuntimeError, match="not filled"):
        await _exec(b).close_leg(_leg(100, "SELL"), "P1")
    assert b.cancelled == ["O0"]


async def test_close_that_fills_during_the_cancel_returns_that_fill() -> None:
    b = _Broker({"IDX100CE": {"before": ("OPEN", 0), "after": ("FILLED", 25)}})
    assert await _exec(b).close_leg(_leg(100, "SELL"), "P1") == 55.0
