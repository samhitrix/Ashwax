"""Kite fills a market order; Flattrade only takes limits, so the adapter has to chase."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from src.brokers.adapters.flattrade import adapter as adapter_mod
from src.brokers.base import OrderRequest

from tests.unit.brokers.fixtures.flattrade_fakes import (
    NOW,
    make_adapter,
    order_row,
    quote,
    seq,
)

_ID = "26101500000123"


@pytest.fixture(autouse=True)
def _session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_mod, "_now", lambda: NOW)
    monkeypatch.setattr(adapter_mod, "_order_variety", lambda now: "REGULAR")
    monkeypatch.setitem(adapter_mod._CAPS, "live_orders_verified", True)
    monkeypatch.setattr(adapter_mod, "_CHASE_WAIT_S", 0.0)


def _req(**kw: Any) -> OrderRequest:
    base: dict[str, Any] = {
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "direction": "BUY",
        "quantity": 10,
        "order_type": "MARKET",
        "product": "INTRADAY",
        "validity": "DAY",
        "agent_trade_id": "T1",
        "signal_id": "S1",
    }
    return OrderRequest(**{**base, **kw})


def _replies(history: Any) -> dict[str, Any]:
    return {
        "PlaceOrder": {"stat": "Ok", "norenordno": _ID},
        "ModifyOrder": {"stat": "Ok", "result": _ID},
        "CancelOrder": {"stat": "Ok", "result": _ID},
        "GetQuotes": quote("100.00", sp1="100.00", bp1="100.00"),
        "SingleOrdHist": history,
    }


OPEN = [order_row(status="OPEN", prc="100.50")]
DONE = [order_row(status="COMPLETE", fillshares="10")]


async def test_a_market_order_that_fills_is_left_alone() -> None:
    adapter, router, _ = make_adapter(_replies(DONE))
    assert await adapter.place_order(_req()) == _ID
    assert router.payloads("PlaceOrder")[0]["ret"] == "DAY"
    assert router.payloads("ModifyOrder") == router.payloads("CancelOrder") == []


async def test_an_unfilled_market_order_is_repriced_further() -> None:
    adapter, router, _ = make_adapter(_replies(seq(OPEN, OPEN, DONE)))
    await adapter.place_order(_req())
    (first,), (again,) = router.payloads("PlaceOrder"), router.payloads("ModifyOrder")
    assert float(first["prc"]) == 100.50
    assert (again["norenordno"], float(again["prc"])) == (_ID, 101.00)
    assert router.payloads("CancelOrder") == []


async def test_a_market_order_that_never_fills_is_cancelled_not_resent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter, router, _ = make_adapter(_replies(OPEN))
    with caplog.at_level(logging.ERROR):
        assert await adapter.place_order(_req()) == _ID
    assert len(router.payloads("PlaceOrder")) == 1
    assert [float(p["prc"]) for p in router.payloads("ModifyOrder")] == [101.00, 102.00]
    assert [p["norenordno"] for p in router.payloads("CancelOrder")] == [_ID]
    assert "flattrade_market_unfilled" in caplog.text


async def test_an_option_starts_with_a_wider_band_than_a_share() -> None:
    adapter, router, _ = make_adapter(_replies(DONE))
    await adapter.place_order(
        _req(symbol="NIFTY26DEC21050PE", exchange="NFO", product="MARGIN", quantity=65)
    )
    assert float(router.payloads("PlaceOrder")[0]["prc"]) == 102.00


async def test_a_failure_while_chasing_never_loses_the_order_id() -> None:
    replies = _replies(OPEN)
    replies["ModifyOrder"] = {"stat": "Not_Ok", "emsg": "Order not found"}
    replies["CancelOrder"] = {"stat": "Not_Ok", "emsg": "Order not found"}
    adapter, _, _ = make_adapter(replies)
    assert await adapter.place_order(_req()) == _ID
