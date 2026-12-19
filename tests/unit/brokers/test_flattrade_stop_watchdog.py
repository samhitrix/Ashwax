"""A Kite SL-M fills at market once it triggers. Ours is a stop-limit, so a gap can leave
it resting; the watchdog re-prices it and never cancels it."""

from __future__ import annotations

from typing import Any

import pytest
from src.brokers.adapters.flattrade import adapter as adapter_mod
from src.brokers.base import OrderRequest

from tests.unit.brokers.fixtures.flattrade_fakes import NOW, make_adapter, order_row, quote

_STOP = {"remarks": "T1_SLM-0a1b2c3d", "prctyp": "SL-LMT", "trgprc": "95.00", "trantype": "S"}


@pytest.fixture(autouse=True)
def _session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_mod, "_now", lambda: NOW)
    monkeypatch.setattr(adapter_mod, "_order_variety", lambda now: "REGULAR")
    monkeypatch.setitem(adapter_mod._CAPS, "live_orders_verified", True)


def _replies(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "OrderBook": [row],
        "SingleOrdHist": [row],
        "GetQuotes": quote("90.00", sp1="90.00", bp1="90.00"),
        "ModifyOrder": {"stat": "Ok", "result": row["norenordno"]},
        "PlaceOrder": {"stat": "Ok", "norenordno": "1"},
    }


async def test_a_stop_market_order_is_tagged_and_read_back_as_one() -> None:
    adapter, router, _ = make_adapter(_replies(order_row(**_STOP)))
    await adapter.place_order(
        OrderRequest(
            symbol="RELIANCE",
            exchange="NSE",
            direction="SELL",
            quantity=1,
            order_type="SL-M",
            product="INTRADAY",
            validity="DAY",
            agent_trade_id="T1",
            signal_id="S1",
            trigger_price=95.0,
        )  # fmt: skip
    )
    assert router.payloads("PlaceOrder")[0]["remarks"].rsplit("-", 1)[0] == "T1_SLM"
    (order,) = await adapter.get_all_orders()
    assert order.order_type == "SL-M"


async def test_a_triggered_unfilled_stop_is_repriced_to_the_market() -> None:
    adapter, router, _ = make_adapter(_replies(order_row(status="OPEN", **_STOP)))
    assert await adapter.chase_triggered_stops() == ["26101500000123"]
    (modify,) = router.payloads("ModifyOrder")
    assert (modify["prctyp"], float(modify["prc"])) == ("LMT", 89.10)
    assert router.payloads("CancelOrder") == []


@pytest.mark.parametrize(
    "fields",
    [
        {**_STOP, "status": "TRIGGER_PENDING"},
        {**_STOP, "status": "COMPLETE"},
        {**_STOP, "status": "OPEN", "remarks": "T1-0a1b2c3d"},  # a stop-LIMIT keeps its limit
    ],
)
async def test_other_orders_are_left_alone(fields: dict[str, Any]) -> None:
    adapter, router, _ = make_adapter(_replies(order_row(**fields)))
    assert await adapter.chase_triggered_stops() == []
    assert router.payloads("ModifyOrder") == []


async def test_nothing_is_read_while_live_orders_are_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(adapter_mod._CAPS, "live_orders_verified", False)
    adapter, router, _ = make_adapter(_replies(order_row(status="OPEN", **_STOP)))
    assert await adapter.chase_triggered_stops() == []
    assert router.calls == []
