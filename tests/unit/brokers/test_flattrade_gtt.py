"""Resting stop / target orders (GTT, OCO), mirroring KiteAdapter's contract."""

from __future__ import annotations

from typing import Any

import pytest
from src.brokers.adapters.flattrade import adapter as adapter_mod
from src.brokers.adapters.flattrade.client import FlattradeError
from src.brokers.base import GTTRequest

from tests.unit.brokers.fixtures.flattrade_fakes import make_adapter, quote


@pytest.fixture(autouse=True)
def _live_orders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(adapter_mod._CAPS, "live_orders_verified", True)


def _gtt(**kw: Any) -> GTTRequest:
    base: dict[str, Any] = {
        "symbol": "RELIANCE",
        "product": "DELIVERY",
        "gtt_type": "TWO_LEG",
        "quantity": 3,
        "agent_trade_id": "T1",
        "sl_trigger": 95.0,
        "sl_order_type": "LIMIT",
        "sl_price": 94.5,
        "target_trigger": 120.0,
        "target_price": 120.0,
    }
    return GTTRequest(**{**base, **kw})


_REPLIES: dict[str, Any] = {
    "GetQuotes": quote("100.00"),
    "PlaceGTTOrder": {"stat": "Oi created", "al_id": "A1"},
    "PlaceOCOOrder": {"stat": "OI created", "al_id": "A2"},
}


async def test_a_two_leg_stop_is_one_oco_with_the_target_above_and_the_stop_below() -> None:
    adapter, router, _ = make_adapter(_REPLIES)
    assert await adapter.place_gtt(_gtt()) == "A2"
    (p,) = router.payloads("PlaceOCOOrder")
    assert (p["ai_t"], p["validity"], p["tsym"], p["exch"]) == (
        "LMT_BOS_O",
        "GTT",
        "RELIANCE-EQ",
        "NSE",
    )
    assert p["oivariable"] == [{"d": "120.00", "var_name": "x"}, {"d": "95.00", "var_name": "y"}]
    target, stop = p["place_order_params"], p["place_order_params_leg2"]
    assert (target["prc"], stop["prc"]) == ("120.00", "94.50")
    for leg in (target, stop):
        assert (leg["trantype"], leg["prctyp"], leg["prd"], leg["qty"]) == ("S", "LMT", "C", "3")
        assert leg["actid"] == leg["uid"] == "FZ00000"


async def test_a_single_leg_stop_triggers_below() -> None:
    adapter, router, _ = make_adapter(_REPLIES)
    assert await adapter.place_gtt(_gtt(gtt_type="SINGLE_LEG", target_trigger=None)) == "A1"
    (p,) = router.payloads("PlaceGTTOrder")
    assert (p["ai_t"], p["d"], p["prc"], p["trantype"]) == ("LTP_B_O", "95.00", "94.50", "S")


async def test_a_market_leg_is_refused_like_kite() -> None:
    adapter, router, _ = make_adapter(_REPLIES)
    with pytest.raises(ValueError, match="LIMIT"):
        await adapter.place_gtt(_gtt(sl_order_type="MARKET"))
    assert router.calls == []


async def test_nothing_is_sent_while_live_orders_are_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(adapter_mod._CAPS, "live_orders_verified", False)
    adapter, router, _ = make_adapter(_REPLIES)
    with pytest.raises(adapter_mod.FlattradeLiveOrdersDisabled):
        await adapter.place_gtt(_gtt())
    assert router.calls == []


_PENDING_SINGLE = {
    "stat": "Ok", "al_id": "A1", "ai_t": "LTP_B_O", "tsym": "RELIANCE-EQ", "exch": "NSE",
    "d": "95.00", "trantype": "S", "prctyp": "LMT", "prd": "C", "qty": "3", "prc": "94.50",
    "validity": "GTT", "remarks": "T1",
}  # fmt: skip
_PENDING_OCO = {
    "stat": "Ok", "Al_id": "A2", "ai_t": "LMT_BOS_O", "tsym": "RELIANCE-EQ", "exch": "NSE",
    "validity": "GTT", "remarks": "T1",
    "oivariable": [{"d": "120.00", "var_name": "x"}, {"d": "95.00", "var_name": "y"}],
    "place_order_params": {"trantype": "S", "prd": "C", "qty": "3", "prc": "120.00"},
    "place_order_params_leg2": {"trantype": "S", "prd": "C", "qty": "3", "prc": "94.50"},
}  # fmt: skip


async def test_resting_stops_are_listed() -> None:
    adapter, _, _ = make_adapter({"GetPendingGTTOrder": [_PENDING_SINGLE, _PENDING_OCO]})
    single, oco = await adapter.get_all_gtts()
    assert (single.gtt_id, single.symbol, single.gtt_type, single.sl_trigger) == (
        "A1",
        "RELIANCE",
        "SINGLE_LEG",
        95.0,
    )
    assert (oco.gtt_id, oco.gtt_type, oco.sl_trigger, oco.target_trigger) == (
        "A2",
        "TWO_LEG",
        95.0,
        120.0,
    )


async def test_no_resting_stops_is_an_empty_list() -> None:
    reply = {"stat": "Not_Ok", "emsg": 'Error Occurred : 5 "no data"'}
    adapter, _, _ = make_adapter({"GetPendingGTTOrder": reply})
    assert await adapter.get_all_gtts() == []


async def test_trailing_a_stop_moves_its_trigger_and_limit_and_keeps_the_target() -> None:
    adapter, router, _ = make_adapter(
        {
            **_REPLIES,
            "GetPendingGTTOrder": [_PENDING_OCO],
            "ModifyOCOOrder": {"stat": "OI replaced"},
        }
    )
    assert await adapter.modify_gtt("A2", {"sl_trigger": 100.0}) == "A2"
    (p,) = router.payloads("ModifyOCOOrder")
    assert p["al_id"] == "A2"
    assert [v["d"] for v in p["oivariable"]] == ["120.00", "100.00"]
    assert p["place_order_params_leg2"]["prc"] == "100.00"  # like Kite: limit = new trigger
    assert p["place_order_params"]["prc"] == "120.00"


async def test_a_stop_that_cannot_be_rebuilt_is_left_as_it_is() -> None:
    bare = {k: v for k, v in _PENDING_OCO.items() if k != "place_order_params_leg2"}
    adapter, router, _ = make_adapter({**_REPLIES, "GetPendingGTTOrder": [bare]})
    with pytest.raises(FlattradeError):
        await adapter.modify_gtt("A2", {"sl_trigger": 100.0})
    assert router.payloads("ModifyOCOOrder") == []


@pytest.mark.parametrize(
    ("row", "gtt_id", "endpoint"),
    [(_PENDING_SINGLE, "A1", "CancelGTTOrder"), (_PENDING_OCO, "A2", "CancelOCOOrder")],
)
async def test_cancel_uses_the_matching_call(row: dict, gtt_id: str, endpoint: str) -> None:
    adapter, router, _ = make_adapter(
        {"GetPendingGTTOrder": [row], endpoint: {"stat": "Oi delete success"}}
    )
    assert await adapter.cancel_gtt(gtt_id) is True
    assert router.payloads(endpoint)[0]["al_id"] == gtt_id
