"""The Flattrade 1-share smoke test must never leave a position or an order behind."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from scripts.smoke_flattrade_orders import run, run_gtt
from src.brokers.base import Order, OrderRequest, Position

_SYM = "TESTCO"


class FakeBroker:
    """MARKET fills at once, LIMIT / SL-M rest until cancelled."""

    def __init__(self, *, reject: str = "", unfilled_market: bool = False, held: int = 0) -> None:
        self.placed: list[OrderRequest] = []
        self.orders: dict[str, Order] = {}
        self.net = held
        self.reject = reject  # order_type the broker rejects
        self.unfilled_market = unfilled_market

    async def get_ltp(self, symbols: list[str]) -> dict[str, float]:
        return {s: 100.0 for s in symbols}

    async def place_order(self, req: OrderRequest) -> str:
        self.placed.append(req)
        oid = str(len(self.placed))
        status = "OPEN"
        if req.order_type == self.reject:
            status = "REJECTED"
        elif req.order_type == "MARKET":
            status = "CANCELLED" if self.unfilled_market else "FILLED"
            if status == "FILLED":
                self.net += req.quantity if req.direction == "BUY" else -req.quantity
        self.orders[oid] = Order(
            broker_order_id=oid,
            symbol=req.symbol,
            direction=req.direction,
            quantity=req.quantity,
            filled_quantity=req.quantity if status == "FILLED" else 0,
            pending_quantity=0,
            status=status,
            order_type=req.order_type,
            product=req.product,
            average_price=100.0 if status == "FILLED" else 0.0,
            tag=req.tag,
            placed_at=datetime(2026, 10, 13, 10, 0),
        )
        return oid

    async def modify_order(self, order_id: str, params: dict[str, Any]) -> str:
        return order_id

    async def cancel_order(self, order_id: str) -> bool:
        self.orders[order_id].status = "CANCELLED"
        return True

    async def get_order_status(self, order_id: str) -> Order:
        return self.orders[order_id]

    async def get_all_orders(self) -> list[Order]:
        return list(self.orders.values())

    async def get_positions(self) -> list[Position]:
        if not self.net:
            return []
        return [
            Position(
                symbol=_SYM,
                exchange="NSE",
                direction="long" if self.net > 0 else "short",
                quantity=abs(self.net),
                average_price=100.0,
                last_price=100.0,
                pnl=0.0,
                product="INTRADAY",
            )
        ]

    def sent(self) -> list[tuple[str, str]]:
        return [(r.direction, r.order_type) for r in self.placed]

    def open_orders(self) -> list[Order]:
        return [o for o in self.orders.values() if o.status == "OPEN"]


async def _run(broker: FakeBroker, answers: list[bool] | None = None) -> bool:
    replies = iter(answers) if answers is not None else None

    def ask(_prompt: str) -> bool:
        return True if replies is None else next(replies)

    return await run(broker, _SYM, ask, poll_seconds=0.0)  # type: ignore[arg-type]


async def test_full_round_trip_ends_flat_with_nothing_resting() -> None:
    b = FakeBroker()
    assert await _run(b) is True
    assert b.sent() == [("BUY", "LIMIT"), ("BUY", "MARKET"), ("SELL", "SL-M"), ("SELL", "MARKET")]
    assert all(r.quantity == 1 and r.product == "INTRADAY" for r in b.placed)
    assert b.net == 0 and b.open_orders() == []


async def test_saying_no_at_the_first_prompt_sends_nothing() -> None:
    b = FakeBroker()
    assert await _run(b, [False]) is False
    assert b.placed == []


async def test_refuses_a_symbol_that_already_has_a_position() -> None:
    b = FakeBroker(held=5)
    assert await _run(b) is False
    assert b.placed == [] and b.net == 5


async def test_stopping_after_the_buy_still_closes_the_share() -> None:
    b = FakeBroker()
    # limit, modify, market buy: yes; stop-loss: no
    assert await _run(b, [True, True, True, False]) is False
    assert b.net == 0 and b.open_orders() == []
    assert b.sent()[-1] == ("SELL", "MARKET")


async def test_a_rejected_stop_still_closes_the_share() -> None:
    b = FakeBroker(reject="SL-M")
    assert await _run(b) is False
    assert b.net == 0 and b.open_orders() == []


async def test_an_unfilled_market_buy_never_sells() -> None:
    b = FakeBroker(unfilled_market=True)
    assert await _run(b) is False
    assert all(direction == "BUY" for direction, _ in b.sent())
    assert b.net == 0 and b.open_orders() == []


async def test_an_option_lot_is_traded_on_its_own_exchange() -> None:
    b = FakeBroker()
    ok = await run(
        b, _SYM, lambda _p: True, exchange="NFO", quantity=65, poll_seconds=0.0  # type: ignore[arg-type]
    )  # fmt: skip
    assert ok is True and b.net == 0
    assert {(r.exchange, r.quantity, r.product) for r in b.placed} == {("NFO", 65, "INTRADAY")}


class _Triggering(FakeBroker):
    """An SL-M fills as soon as the watchdog is asked to look."""

    async def chase_triggered_stops(self) -> list[str]:
        for order in self.orders.values():
            if order.order_type == "SL-M" and order.status == "OPEN":
                order.status = "FILLED"
                self.net -= order.quantity
        return []


async def test_a_triggered_stop_closes_the_position_by_itself() -> None:
    b = _Triggering()
    assert await run(b, _SYM, lambda _p: True, trigger=True, poll_seconds=0.0) is True  # type: ignore[arg-type]
    assert b.net == 0 and b.open_orders() == []
    assert b.sent() == [("BUY", "LIMIT"), ("BUY", "MARKET"), ("SELL", "SL-M"), ("SELL", "SL-M")]


class _GttBroker(FakeBroker):
    def __init__(self, *, fires_at_once: bool = False) -> None:
        super().__init__()
        self.gtts: dict[str, Any] = {}
        self.fires_at_once = fires_at_once
        self.log: list[str] = []

    async def place_gtt(self, gtt: Any) -> str:
        self.log.append("place")
        if not self.fires_at_once:
            self.gtts["G1"] = gtt
        return "G1"

    async def get_all_gtts(self) -> list[Any]:
        return [type("G", (), {"gtt_id": i}) for i in self.gtts]

    async def modify_gtt(self, gtt_id: str, params: dict[str, Any]) -> str:
        self.log.append("modify")
        return gtt_id

    async def cancel_gtt(self, gtt_id: str) -> bool:
        self.log.append("cancel")
        self.gtts.pop(gtt_id, None)
        return True


async def test_gtt_is_placed_changed_and_removed() -> None:
    b = _GttBroker()
    assert await run_gtt(b, _SYM, lambda _p: True, wait_seconds=0.0) is True  # type: ignore[arg-type]
    assert b.log == ["place", "modify", "cancel"] and b.gtts == {} and b.placed == []


async def test_a_gtt_that_fires_immediately_fails_the_test() -> None:
    b = _GttBroker(fires_at_once=True)
    assert await run_gtt(b, _SYM, lambda _p: True, wait_seconds=0.0) is False  # type: ignore[arg-type]


async def test_stop_only_buys_then_stops_one_tick_under_and_ends_flat() -> None:
    """Rerun of just the live stop: no rest/modify/cancel steps, trigger = LTP - one tick."""
    b = _Triggering()
    ok = await run(
        b, _SYM, lambda _p: True, stop_only=True, tick=0.01, poll_seconds=0.0  # type: ignore[arg-type]
    )  # fmt: skip
    assert ok is True and b.net == 0 and b.open_orders() == []
    assert b.sent() == [("BUY", "MARKET"), ("SELL", "SL-M")]
    assert b.placed[1].trigger_price == 99.99  # FakeBroker LTP 100.0 minus one 0.01 tick


async def test_stop_only_that_never_fires_still_ends_flat() -> None:
    """A quiet stock (stop not reached in the wait) fails the test but leaves nothing behind."""
    b = FakeBroker()
    ok = await run(
        b, _SYM, lambda _p: True, stop_only=True, tick=0.01, poll_seconds=0.0  # type: ignore[arg-type]
    )  # fmt: skip
    assert ok is False and b.net == 0 and b.open_orders() == []
