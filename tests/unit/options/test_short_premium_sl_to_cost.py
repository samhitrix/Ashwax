"""sl_to_cost_after_first_stop for the short-premium engine (the design notes).

Off (default) = today's behaviour. On = once the first short leg is stopped, every remaining short leg's stop
moves to its own entry price and exits on first touch.
Fixture: SC/SP sold at 40, sl 23% -> normal stop 49.2.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from src.options import short_premium as st

from tests.unit.options.test_options_intraday_short_premium import (
    _CFG,
    _IST,
    _MON,
    _new_desk,
    _open,
)

_ON: dict[str, Any] = {**_CFG, "sl_to_cost_after_first_stop": True}
_T0 = datetime(2026, 10, 12, 11, 0, tzinfo=_IST)


async def _tick(desk, prices, seconds, raw):  # type: ignore[no-untyped-def]
    await st.manage(desk, _MON, _T0 + timedelta(seconds=seconds), prices, st.parse_cfg(raw))


def _open_syms(pos) -> list[str]:  # type: ignore[no-untyped-def]
    return sorted(leg.tradingsymbol for leg in pos.income_legs)


def test_off_by_default() -> None:
    assert st.parse_cfg(_CFG).sl_to_cost_after_first_stop is False


async def test_off_keeps_original_stop_on_survivor() -> None:
    desk, _ = _new_desk()
    pos = _open(desk)
    await _tick(desk, {"SC": 50.0, "SP": 30.0}, 0, _CFG)  # SC stopped
    await _tick(desk, {"SP": 45.0}, 10, _CFG)  # above cost, below 49.2
    assert _open_syms(pos) == ["SP"]
    assert "sl_to_cost" not in pos.meta


async def test_on_survivor_closes_at_cost_after_first_stop() -> None:
    desk, _ = _new_desk()
    pos = _open(desk)
    await _tick(desk, {"SC": 50.0, "SP": 30.0}, 0, _ON)
    assert _open_syms(pos) == ["SP"]
    await _tick(desk, {"SP": 39.9}, 10, _ON)
    assert _open_syms(pos) == ["SP"]  # below cost: still open
    assert pos.meta["sl_to_cost"]["legs"] == {"SP": 40.0}
    await _tick(desk, {"SP": 40.0}, 20, _ON)
    assert _open_syms(pos) == []
    assert pos.closed_legs[-1]["reason"].startswith("SHORT_PREMIUM_SL_COST")


async def test_on_does_nothing_before_any_leg_is_stopped() -> None:
    desk, _ = _new_desk()
    pos = _open(desk)
    await _tick(desk, {"SC": 45.0, "SP": 30.0}, 0, _ON)  # SC above cost but below its 49.2 stop
    assert _open_syms(pos) == ["SC", "SP"]
    assert "sl_to_cost" not in pos.meta


async def test_on_cost_stop_is_first_touch_even_with_smart_sl() -> None:
    raw = {**_ON, "smart_sl": True, "smart_sl_confirm_seconds": 60, "smart_sl_hard_multiple": 1.5}
    desk, _ = _new_desk()
    pos = _open(desk)
    await _tick(desk, {"SC": 54.0, "SP": 30.0}, 0, raw)  # hard stop closes SC at once
    assert _open_syms(pos) == ["SP"]
    await _tick(desk, {"SP": 40.5}, 10, raw)  # no 60 s confirm for the cost stop
    assert _open_syms(pos) == []
