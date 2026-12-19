"""src/options/orders_view.py: options orders derived from a position's legs (made-up values)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from src.options.orders_view import exchange_of, ist_day, order_time, position_orders

_IST = timezone(timedelta(hours=5, minutes=30))
_OPEN = datetime(2030, 1, 7, 9, 20, tzinfo=_IST)
_CLOSE = datetime(2030, 1, 7, 15, 0, tzinfo=_IST)


def _leg(symbol: str, direction: str, premium: float, **extra: object) -> dict[str, object]:
    return {
        "tradingsymbol": symbol,
        "instrument_type": symbol[-2:],
        "strike": 100.0,
        "direction": direction,
        "lots": 2,
        "lot_size": 10,
        "premium": premium,
        **extra,
    }


def _row(legs: dict[str, object], **over: object) -> dict[str, object]:
    row: dict[str, object] = {
        "position_id": "P1",
        "legs": json.dumps(legs),
        "opened_at": _OPEN,
        "closed_at": None,
        "exit_reason": None,
        "is_paper": True,
    }
    row.update(over)
    return row


def test_open_leg_gives_one_entry_order() -> None:
    orders = position_orders(_row({"income": [_leg("NFO:TESTX100CE", "SELL", 50.0)]}), "kite")
    assert len(orders) == 1
    o = orders[0]
    assert (o["kind"], o["side"], o["qty"], o["price"]) == ("entry", "SELL", 20, 50.0)
    assert o["at"] == _OPEN.isoformat() and o["legClosed"] is False
    assert o["charges"]["stt"] == pytest.approx(1000 * 0.0015)


def test_position_closed_leg_exit_flips_side_and_takes_position_close() -> None:
    legs = {"income": [_leg("NFO:TESTX100PE", "SELL", 50.0, exit_premium=30.0)]}
    orders = position_orders(_row(legs, closed_at=_CLOSE, exit_reason="TIME_EXIT"), "kite")
    exit_o = next(o for o in orders if o["kind"] == "exit")
    assert exit_o["side"] == "BUY" and exit_o["price"] == 30.0
    assert exit_o["at"] == _CLOSE.isoformat() and exit_o["reason"] == "TIME_EXIT"
    assert exit_o["legPnl"] == pytest.approx(400.0)  # (50 - 30) * 20, short leg
    assert all(o["legClosed"] for o in orders)


def test_leg_closed_early_uses_its_own_exit_time_and_reason() -> None:
    legs = {
        "income": [],
        "closed": [
            _leg(
                "NFO:TESTX100CE",
                "BUY",
                10.0,
                exit_premium=14.0,
                exit_at="2030-01-07T11:00:00+05:30",
                reason="LEG_STOP",
            )
        ],
    }
    exit_o = next(o for o in position_orders(_row(legs), "kite") if o["kind"] == "exit")
    assert exit_o["side"] == "SELL" and exit_o["reason"] == "LEG_STOP"
    assert exit_o["at"] == "2030-01-07T11:00:00+05:30"
    assert exit_o["legPnl"] == pytest.approx(80.0)  # long leg, (14 - 10) * 20


def test_bse_contract_priced_at_bse_exchange_rate() -> None:
    nse = position_orders(_row({"income": [_leg("NFO:TESTX100CE", "SELL", 50.0)]}), "kite")[0]
    bse = position_orders(_row({"income": [_leg("BFO:TESTY100CE", "SELL", 50.0)]}), "kite")[0]
    assert bse["exchange"] == "BSE" and nse["exchange"] == "NSE"
    assert bse["charges"]["exchange"] < nse["charges"]["exchange"]


def test_malformed_legs_are_skipped_not_raised() -> None:
    assert position_orders(_row({"income": [{"direction": "SELL"}]}), "kite") == []
    assert position_orders({"position_id": "P2", "legs": "{bad"}, "kite") == []


def test_exchange_of_and_order_time() -> None:
    assert exchange_of("BFO:X") == "BSE" and exchange_of("NFO:X") == "NSE"
    early = {"at": "2030-01-07T09:00:00+05:30"}
    late = {"at": "2030-01-07T04:00:00+00:00"}  # 09:30 IST
    assert order_time(late) > order_time(early)
    assert order_time({"at": ""}) == 0.0


def test_ist_day_converts_utc_and_treats_naive_as_ist() -> None:
    assert ist_day({"at": "2030-01-07T20:00:00+00:00"}).isoformat() == "2030-01-08"  # 01:30 IST
    assert ist_day({"at": "2030-01-07T23:30:00"}).isoformat() == "2030-01-07"
    assert ist_day({"at": ""}) is None
