"""Survivor-leg exits after the first stop: ratchet stop and breakeven exit (src/options/survivor_exit.py).

Fixture: SC/SP sold at 40 x 65, sl 23% -> normal stop 49.2.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from src.options import exchange_stop as xs
from src.options import short_premium as st
from src.options import survivor_exit as sx

from tests.unit.options.test_exchange_stop import _ON, _live, _manage
from tests.unit.options.test_options_intraday_short_premium import (
    _CFG,
    _IST,
    _MON,
    _new_desk,
    _open,
)

_T0 = datetime(2026, 10, 12, 11, 0, tzinfo=_IST)
_RATCHET: dict[str, Any] = {**_CFG, "survivor_ratchet": "on"}
_BE: dict[str, Any] = {**_CFG, "survivor_breakeven": "on"}


async def _tick(desk, ex, prices, seconds, raw):  # type: ignore[no-untyped-def]
    ex.prices.update(prices)
    await st.manage(desk, _MON, _T0 + timedelta(seconds=seconds), prices, st.parse_cfg(raw))


def _open_syms(pos) -> list[str]:  # type: ignore[no-untyped-def]
    return sorted(leg.tradingsymbol for leg in pos.income_legs)


# --- the formula ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entry", "low", "sl", "expected"),
    [
        (142.0, 80.0, 23.0, 98.4),  # follows the low
        (142.0, 142.0, 23.0, 174.66),  # never fell: the normal stop
        (142.0, 150.0, 23.0, 174.66),  # never above the normal stop
    ],
)
def test_ratchet_stop(entry: float, low: float, sl: float, expected: float) -> None:
    assert sx.ratchet_stop(entry, low, sl) == pytest.approx(expected)


# --- config ---------------------------------------------------------------------------------------


def test_both_off_by_default() -> None:
    cfg = st.parse_cfg(_CFG)
    assert (cfg.survivor_ratchet, cfg.survivor_breakeven) == ("off", "off")


@pytest.mark.parametrize("key", ["survivor_ratchet", "survivor_breakeven"])
def test_unknown_mode_is_refused(key: str) -> None:
    with pytest.raises(ValueError, match=key):
        st.parse_cfg({**_CFG, key: "maybe"})


def test_shipped_modes() -> None:
    import json
    from pathlib import Path

    blocks = json.loads(Path("config/options_settings.json").read_text(encoding="utf-8"))[
        "options_trading"
    ]
    nifty = blocks["options_intraday_short_premium"]
    assert (nifty["survivor_ratchet"], nifty["survivor_breakeven"]) == ("on", "on")
    sensex_live = blocks["options_intraday_short_premium2"]
    assert (sensex_live["survivor_ratchet"], sensex_live["survivor_breakeven"]) == ("record", "on")
    for name in (
        "options_intraday_sensex_straddle",
        "options_intraday_nifty_straddle",
        "options_expiry_day",
    ):
        for key in ("survivor_ratchet", "survivor_breakeven"):
            assert blocks[name][key] == "record", (name, key)


# --- ratchet --------------------------------------------------------------------------------------


async def test_ratchet_follows_low_down_and_never_back_up() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, {"SC": 50.0, "SP": 30.0}, 0, _RATCHET)  # SC stopped
    await _tick(desk, ex, {"SP": 20.0}, 10, _RATCHET)  # stop now 24.6
    await _tick(desk, ex, {"SP": 24.0}, 20, _RATCHET)
    assert _open_syms(pos) == ["SP"]
    await _tick(desk, ex, {"SP": 24.7}, 30, _RATCHET)
    assert _open_syms(pos) == []
    last = pos.closed_legs[-1]
    assert last["reason"].startswith("SHORT_PREMIUM_SL_RATCHET")
    assert last["trigger"] == pytest.approx(24.6)


async def test_ratchet_counts_the_low_seen_before_the_first_stop() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, {"SC": 45.0, "SP": 20.0}, 0, _RATCHET)
    await _tick(desk, ex, {"SC": 50.0, "SP": 22.0}, 10, _RATCHET)  # SC stopped
    await _tick(desk, ex, {"SP": 25.0}, 20, _RATCHET)  # 20 x 1.23 = 24.6
    assert _open_syms(pos) == []


async def test_ratchet_does_nothing_while_both_legs_are_open() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, {"SC": 45.0, "SP": 20.0}, 0, _RATCHET)
    await _tick(desk, ex, {"SC": 41.0, "SP": 30.0}, 10, _RATCHET)  # SP 50% off its low
    assert _open_syms(pos) == ["SC", "SP"]


async def test_ratchet_low_survives_a_restart() -> None:
    desk, ex = _new_desk()
    _open(desk)
    await _tick(desk, ex, {"SC": 50.0, "SP": 30.0}, 0, _RATCHET)
    await _tick(desk, ex, {"SP": 20.0}, 10, _RATCHET)
    assert desk._repo.metas[-1]["leg_low"]["SP"]["low"] == 20.0


async def test_ratchet_ignores_a_zero_price() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, {"SC": 50.0, "SP": 30.0}, 0, _RATCHET)
    await _tick(desk, ex, {"SP": 0.0}, 10, _RATCHET)
    await _tick(desk, ex, {"SP": 31.0}, 20, _RATCHET)  # stop still 36.9
    assert _open_syms(pos) == ["SP"]


async def test_tighter_of_cost_and_ratchet_wins() -> None:
    raw = {**_RATCHET, "sl_to_cost_after_first_stop": True}
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, {"SC": 50.0, "SP": 38.0}, 0, raw)  # ratchet 46.7, cost 40
    await _tick(desk, ex, {"SP": 40.0}, 10, raw)
    assert pos.closed_legs[-1]["reason"].startswith("SHORT_PREMIUM_SL_COST")


async def test_record_mode_notes_the_exit_once_and_closes_nothing() -> None:
    raw = {**_CFG, "survivor_ratchet": "record"}
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, {"SC": 50.0, "SP": 20.0}, 0, raw)
    await _tick(desk, ex, {"SP": 25.0}, 10, raw)
    await _tick(desk, ex, {"SP": 30.0}, 20, raw)
    assert _open_syms(pos) == ["SP"]
    row = pos.meta["survivor_record"]["ratchet"]
    assert (row["leg"], row["ltp"]) == ("SP", 25.0)


# --- breakeven ------------------------------------------------------------------------------------


async def test_breakeven_waits_until_charges_and_slippage_are_covered() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, {"SC": 50.0, "SP": 35.0}, 0, _BE)  # SC stopped at 50 -> -650
    await _tick(desk, ex, {"SP": 30.0}, 10, _BE)  # gross exactly 0, net negative
    assert _open_syms(pos) == ["SP"]
    await _tick(desk, ex, {"SP": 27.0}, 20, _BE)  # gross +195 covers ~Rs 100 charges + slippage
    assert _open_syms(pos) == []
    assert pos.closed_legs[-1]["reason"].startswith("SHORT_PREMIUM_BREAKEVEN")


async def test_breakeven_does_nothing_before_a_leg_is_stopped() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, {"SC": 30.0, "SP": 30.0}, 0, _BE)
    assert _open_syms(pos) == ["SC", "SP"]


async def test_breakeven_record_mode_closes_nothing() -> None:
    raw = {**_CFG, "survivor_breakeven": "record"}
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, {"SC": 50.0, "SP": 35.0}, 0, raw)
    await _tick(desk, ex, {"SP": 20.0}, 10, raw)
    assert _open_syms(pos) == ["SP"]
    assert pos.meta["survivor_record"]["breakeven"]["net"] > 0


# --- resting exchange stop ------------------------------------------------------------------------


def test_resting_stop_moves_only_in_steps() -> None:
    # brokers cap the number of changes per order, so the resting order follows in 10% steps
    assert sx.resting_trigger(None, 40.0) == 40.0
    assert sx.resting_trigger(40.0, 38.0) == 40.0
    assert sx.resting_trigger(40.0, 36.0) == 36.0


async def test_ratchet_moves_the_same_resting_order(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    raw = {**_ON, "survivor_ratchet": "on"}
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, raw)
    sp = xs.live_stop(pos, "SP")["order_id"]
    sc = xs.live_stop(pos, "SC")["order_id"]
    ex.status[sp], ex.avg[sp] = "FILLED", 50.0
    await _manage(desk, {"SP": 52.0, "SC": 39.0}, raw)  # SP stopped at the exchange
    await _manage(desk, {"SC": 39.0}, raw)  # ratchet 47.97: under one step, the order stays
    assert ex.moved == []
    await _manage(desk, {"SC": 20.0}, raw)  # ratchet 24.6: the SAME order moves down
    assert [(m[0], round(m[1], 2)) for m in ex.moved] == [(sc, 24.6)]
    assert len(ex.placed) == 2


async def test_breakeven_closes_a_live_leg_with_one_market_order(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    raw = {**_CFG, "survivor_breakeven": "on"}
    ex.ltp["SP"] = 50.0
    await _manage(desk, {"SP": 50.0, "SC": 35.0}, raw)  # SP stopped
    assert _open_syms(pos) == ["SC"]
    ex.ltp["SC"] = 20.0
    await _manage(desk, {"SC": 20.0}, raw)
    assert _open_syms(pos) == []
    assert ex.market == ["SP", "SC"]  # one order per leg, nothing sent twice
    assert pos.closed_legs[-1]["reason"].startswith("SHORT_PREMIUM_BREAKEVEN")


async def test_breakeven_fault_never_blocks_stop_or_time_exit(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def boom(*_a: Any, **_k: Any) -> float:
        raise RuntimeError("bad charges file")

    monkeypatch.setattr(sx, "net_if_closed", boom)
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(
        desk, ex, {"SC": 50.0, "SP": 35.0}, 0, _BE
    )  # SC stopped although breakeven is broken
    assert _open_syms(pos) == ["SP"]
    await _tick(desk, ex, {"SP": 50.0}, 10, _BE)  # SP's own stop still works
    assert _open_syms(pos) == []


async def test_record_fault_never_blocks_the_cost_stop(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def boom(*_a: Any, **_k: Any) -> float:
        raise RuntimeError("bad charges file")

    monkeypatch.setattr(sx, "net_if_closed", boom)
    raw = {**_CFG, "survivor_ratchet": "record", "sl_to_cost_after_first_stop": True}
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, {"SC": 50.0, "SP": 20.0}, 0, raw)
    await _tick(desk, ex, {"SP": 41.0}, 10, raw)  # past the ratchet (24.6) and past cost (40)
    assert _open_syms(pos) == []
