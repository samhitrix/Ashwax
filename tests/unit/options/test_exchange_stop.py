"""Exchange-resting stops (the design notes)."""

from __future__ import annotations

import pytest
from src.options import exchange_stop as xs
from src.options import short_premium as st

from tests.unit.options.test_options_intraday_short_premium import _CFG


def test_exchange_stop_cfg_defaults_off() -> None:
    cfg = st.parse_cfg(_CFG)
    assert cfg.exchange_stop is False
    assert cfg.exchange_stop_limit_buffer_pct == 7.0
    assert cfg.exchange_stop_rescue_seconds == 2.0


@pytest.mark.parametrize("buf", [0, 0.5, 25])
def test_exchange_stop_cfg_rejects_bad_buffer(buf: float) -> None:
    with pytest.raises(ValueError, match="exchange_stop_limit_buffer_pct"):
        st.parse_cfg({**_CFG, "exchange_stop_limit_buffer_pct": buf})


@pytest.mark.parametrize("secs", [0, 11])
def test_exchange_stop_cfg_rejects_bad_rescue(secs: float) -> None:
    with pytest.raises(ValueError, match="exchange_stop_rescue_seconds"):
        st.parse_cfg({**_CFG, "exchange_stop_rescue_seconds": secs})


@pytest.mark.parametrize(
    "broker", ["kite", "flattrade", "angel_one", "upstox", "paper", None, "nope"]
)
def test_broker_verified_false_by_default(broker: str | None) -> None:
    assert xs.broker_exchange_stop_verified(broker) is False


def test_shipped_config_has_switch_off_in_every_short_premium_block() -> None:
    import json
    from pathlib import Path

    blocks = json.loads(Path("config/options_settings.json").read_text(encoding="utf-8"))[
        "options_trading"
    ]
    names = [
        "options_expiry_day",
        "options_intraday_short_premium",
        "options_intraday_short_premium2",
        "options_intraday_sensex_straddle",
        "options_intraday_nifty_straddle",
    ]
    for name in names:
        assert blocks[name]["exchange_stop"] is False, name
        assert blocks[name]["exchange_stop_limit_buffer_pct"] == 7, name
        assert blocks[name]["exchange_stop_rescue_seconds"] == 2, name


# --- lifecycle, desk routing, engine wiring, rescue -------------------------------------------------

from datetime import datetime  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from typing import Any  # noqa: E402

from tests.unit.options.test_options_intraday_short_premium import (  # noqa: E402
    _IST,
    _MON,
    _new_desk,
    _open,
)

_T = datetime(2026, 10, 12, 11, 0, tzinfo=_IST)
_ON: dict[str, Any] = {**_CFG, "exchange_stop": True}


class _XExec:
    """Live executor fake: records stop calls; stop status scripted per order id."""

    def __init__(self) -> None:
        self.placed: list[tuple[str, float, float]] = []
        self.moved: list[tuple[str, float, float]] = []
        self.via_stop: list[tuple[str, str, float]] = []
        self.market: list[str] = []
        self.status: dict[str, str] = {}
        self.avg: dict[str, float] = {}
        self.ltp: dict[str, float] = {}
        self.place_raises = False
        self.status_reads = 0
        self.estimated_closes: set[str] = set()

    async def place_stop(self, leg, trigger, limit, signal_id):  # type: ignore[no-untyped-def]
        if self.place_raises:
            raise RuntimeError("margin shortfall")
        oid = f"X{len(self.placed)}"
        self.placed.append((leg.tradingsymbol, trigger, limit))
        return oid

    async def stop_status(self, order_id):  # type: ignore[no-untyped-def]
        self.status_reads += 1
        return SimpleNamespace(
            status=self.status.get(order_id, "OPEN"),
            average_price=self.avg.get(order_id, 0.0),
            rejection_reason=None,
        )

    async def move_stop(self, order_id, trigger, limit):  # type: ignore[no-untyped-def]
        self.moved.append((order_id, trigger, limit))

    async def close_via_stop(self, leg, order_id, price, signal_id):  # type: ignore[no-untyped-def]
        self.via_stop.append((leg.tradingsymbol, order_id, price))
        return price

    async def close_leg(self, leg, signal_id):  # type: ignore[no-untyped-def]
        self.market.append(leg.tradingsymbol)
        return self.ltp.get(leg.tradingsymbol, leg.premium)

    async def last_price(self, sym):  # type: ignore[no-untyped-def]
        return self.ltp.get(sym)


def _live(monkeypatch, *, verified: bool = True, paper: bool = False, wings: bool = False):  # type: ignore[no-untyped-def]
    desk, _ = _new_desk()
    ex = _XExec()
    pos = _open(desk, wings=wings)
    pos.is_paper = paper
    pos.exec_broker = "kite"
    monkeypatch.setattr(desk, "_executor_for_position", lambda p, allow_held=False: ex)
    monkeypatch.setattr(xs, "broker_exchange_stop_verified", lambda b: verified)
    alerts: list[str] = []
    monkeypatch.setattr(st, "_alert", lambda d, **kw: alerts.append(kw["reason"]))
    return desk, ex, pos, alerts


async def _manage(desk, prices, raw, now=_T):  # type: ignore[no-untyped-def]
    await st.manage(desk, _MON, now, prices, st.parse_cfg(raw))


def _closed(pos, sym):  # type: ignore[no-untyped-def]
    return next(c for c in pos.closed_legs if c["tradingsymbol"] == sym)


async def test_manage_off_by_default_places_no_stop(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, _pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _CFG)
    assert ex.placed == []


async def test_manage_places_stop_at_normal_trigger(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    assert sorted(ex.placed) == [("SC", 49.2, 52.64), ("SP", 49.2, 52.64)]
    assert xs.live_stop(pos, "SC")["order_id"] in ("X0", "X1")


async def test_ensure_skips_paper_position(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, _pos, _ = _live(monkeypatch, paper=True)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    assert ex.placed == []


async def test_ensure_skips_unverified_broker(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, _pos, _ = _live(monkeypatch, verified=False)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    assert ex.placed == []


async def test_ensure_adopts_existing_stop_after_restart(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    pos.meta["exchange_stop"] = {
        "SC": {
            "state": "live",
            "order_id": "OLD",
            "trigger": 49.2,
            "limit": 52.64,
            "buffer_pct": 7.0,
            "rescue_s": 2.0,
            "reason": "x",
            "near_since": None,
        }
    }
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    assert [p[0] for p in ex.placed] == ["SP"]
    assert xs.live_stop(pos, "SC")["order_id"] == "OLD"


async def test_rejected_placement_keeps_engine_stop_and_alerts(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, alerts = _live(monkeypatch)
    ex.place_raises = True
    await _manage(desk, {"SP": 41.0, "SC": 50.0}, _ON)
    assert ex.market == ["SC"]  # today's engine stop closed it
    assert pos.meta["exchange_stop"]["SP"]["state"] == "rejected"
    assert sum("refused" in a for a in alerts) == 2  # one per leg, first refusal only
    await _manage(desk, {"SP": 41.0}, _ON)  # one retry, still refused: no second alert
    await _manage(desk, {"SP": 41.0}, _ON)
    assert sum("refused" in a for a in alerts) == 2


async def test_manage_books_exchange_fill_at_real_average(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    oid = xs.live_stop(pos, "SC")["order_id"]
    ex.status[oid], ex.avg[oid] = "FILLED", 51.0
    await _manage(desk, {"SP": 41.0, "SC": 55.0}, _ON)
    rec = _closed(pos, "SC")
    assert rec["exit_premium"] == 51.0
    assert rec["exit_method"] == "exchange" and rec["stop_order_id"] == oid
    assert rec["reason"] == "SHORT_PREMIUM_SL 23% (exchange)"
    assert ex.market == [] and ex.via_stop == []


async def test_cancelled_stop_goes_dead_never_replaced(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, alerts = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    oid = xs.live_stop(pos, "SC")["order_id"]
    ex.status[oid] = "CANCELLED"
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    assert pos.meta["exchange_stop"]["SC"]["state"] == "dead"
    assert len(ex.placed) == 2
    assert any("CANCELLED" in a for a in alerts)


async def test_manage_smart_sl_rests_instant_level(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, _pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, {**_ON, "smart_sl": True})
    assert ("SC", 53.8, 57.57) in ex.placed  # 23% x hard 1.5 = 34.5% -> 53.8


async def test_sl_to_cost_modifies_resting_trigger(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    raw = {**_ON, "sl_to_cost_after_first_stop": True}
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, raw)
    sp = xs.live_stop(pos, "SP")["order_id"]
    sc = xs.live_stop(pos, "SC")["order_id"]
    ex.status[sp], ex.avg[sp] = "FILLED", 50.0
    await _manage(desk, {"SP": 52.0, "SC": 35.0}, raw)  # SP stopped at the exchange
    await _manage(desk, {"SC": 35.0}, raw)  # next tick: survivor's resting stop moves to cost
    assert ex.moved == [(sc, 40.0, 42.8)]
    assert len(ex.placed) == 2


async def test_time_exit_with_live_stop_reprices_same_order(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    late = datetime(2026, 10, 12, 15, 2, tzinfo=_IST)
    await _manage(desk, {"SP": 30.0, "SC": 30.0}, _ON, now=late)
    assert sorted(v[0] for v in ex.via_stop) == ["SC", "SP"]
    assert ex.market == []
    assert all(c["exit_method"] == "exchange" for c in pos.closed_legs)
    assert ("SC", xs.limit_for(30.0, 7.0)) in [(v[0], v[2]) for v in ex.via_stop]


async def test_close_without_stop_unchanged(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 50.0}, _CFG)  # switch off: today's market close
    assert ex.market == ["SC"] and ex.via_stop == []
    assert _closed(pos, "SC")["exit_method"] == "engine"


async def test_sync_books_exchange_fill_not_external_close(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    oid = xs.live_stop(pos, "SC")["order_id"]

    async def net() -> dict[str, int]:
        return {"SP": -65, "SC": 0}

    ex.net_quantities = net  # type: ignore[attr-defined]
    monkeypatch.setattr(desk, "_expected_live_net", lambda b: {"SP": -65, "SC": -65})
    monkeypatch.setattr(sd_mod, "_net_key", lambda s: s)
    ex.status[oid], ex.avg[oid] = "FILLED", 50.5
    booked, blocked = await desk._sync_position_with_broker(pos, now=_T)
    assert booked == 1 and not blocked
    assert _closed(pos, "SC")["reason"].endswith("(exchange)")


async def test_sync_working_stop_blocks_orders(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)

    async def net() -> dict[str, int]:
        return {"SP": -65, "SC": -30}  # part filled

    ex.net_quantities = net  # type: ignore[attr-defined]
    monkeypatch.setattr(desk, "_expected_live_net", lambda b: {"SP": -65, "SC": -65})
    monkeypatch.setattr(sd_mod, "_net_key", lambda s: s)
    _booked, blocked = await desk._sync_position_with_broker(pos, now=_T)
    assert blocked == {"SC"}
    _booked, blocked = await desk._sync_position_with_broker(pos, now=_T, closing=True)
    assert blocked == set()  # a close re-prices the same order for the rest


async def test_rescue_no_near_legs_makes_no_calls(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, _pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    reads = ex.status_reads
    await xs.rescue_once(desk, _T, mono=100.0)
    assert ex.status_reads == reads and ex.via_stop == []


async def test_rescue_waits_rescue_seconds_then_reprices(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    xs._AT_TRIGGER.clear()
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    await _manage(desk, {"SP": 41.0, "SC": 48.0}, _ON)  # 48 >= 0.95 x 49.2: watched
    ex.ltp["SC"] = 50.0  # at/past trigger, stop not filled
    await xs.rescue_once(desk, _T, mono=100.0)
    await xs.rescue_once(desk, _T, mono=101.5)
    assert ex.via_stop == []
    await xs.rescue_once(desk, _T, mono=102.1)
    assert [v[0] for v in ex.via_stop] == ["SC"]
    assert _closed(pos, "SC")["reason"] == "SHORT_PREMIUM_SL 23% (exchange rescue)"


async def test_rescue_books_fill_seen_by_loop(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    await _manage(desk, {"SP": 41.0, "SC": 48.0}, _ON)
    oid = xs.live_stop(pos, "SC")["order_id"]
    ex.status[oid], ex.avg[oid] = "FILLED", 50.1
    await xs.rescue_once(desk, _T, mono=100.0)
    assert _closed(pos, "SC")["exit_premium"] == 50.1
    assert ex.via_stop == [] and ex.market == []


from src.options import seller_desk as sd_mod  # noqa: E402


async def test_whole_position_close_goes_through_resting_stops(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    ex.ltp.update({"SP": 30.0, "SC": 30.0})
    await desk._close_position(pos.position_id, reason="OPTIONS_KILL_SWITCH")
    assert sorted(v[0] for v in ex.via_stop) == ["SC", "SP"]
    assert ex.market == []  # no second exit order beside a resting stop


async def test_whole_position_close_books_exchange_fill_once(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    await _manage(desk, {"SP": 41.0, "SC": 41.0}, _ON)
    oid = xs.live_stop(pos, "SC")["order_id"]
    ex.status[oid], ex.avg[oid] = "FILLED", 50.2
    ex.ltp["SP"] = 30.0
    await desk._close_position(pos.position_id, reason="OPTIONS_KILL_SWITCH")
    assert [v[0] for v in ex.via_stop] == ["SP"]
    assert ex.market == []
    assert _closed(pos, "SC")["exit_premium"] == 50.2


async def test_ensure_never_places_on_closed_leg(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, ex, pos, _ = _live(monkeypatch)
    leg = pos.income_legs[0]
    pos.income_legs.remove(leg)
    await xs.ensure_stop(desk, pos, leg, 49.2, st.parse_cfg(_ON), _T, "x")
    assert ex.placed == []
