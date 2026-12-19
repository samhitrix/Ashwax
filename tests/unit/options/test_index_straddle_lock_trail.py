"""options_intraday_{sensex,nifty}_straddle (the design notes): short-premium
engine instances with Total-MTM target/SL and Lock & Trail, every rupee value per 1 lot and scaled by lots.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from src.options import seller_desk as sd
from src.options import seller_settings as ss
from src.options import short_premium as st
from src.options.seller_desk import OpenPosition
from src.options.short_premium import (
    NIFTY_STRADDLE_TYPE,
    SENSEX_STRADDLE_TYPE,
    SHORT_PREMIUM2_TYPE,
)
from src.options.structure_selector import OptionLeg
from src.risk import budget as rb
from src.risk import crm

from tests.unit.options.test_options_intraday_short_premium import _new_desk
from tests.unit.options.test_seller_desk import _APPROVE_ALL_CRM

_IST = ZoneInfo("Asia/Kolkata")
_MON = date(2026, 10, 12)
_AT = datetime(2026, 10, 12, 9, 19, tzinfo=_IST)
_T1 = datetime(2026, 10, 12, 11, 0, tzinfo=_IST)
_CFG: dict[str, Any] = {
    "enabled": True,
    "registry_name": NIFTY_STRADDLE_TYPE,
    "underlying": "NIFTY",
    "entry_time": "09:18",
    "entry_grace_minutes": 10,
    "exit_time": "14:45",
    "skip_weekdays": [],
    "ce_offset_points": 0,
    "pe_offset_points": 0,
    "sl_pct": 50,
    "smart_sl": False,
    "target_pct": 0,
    "mtm_target_per_lot": 15000,
    "mtm_stop_loss_per_lot": 6000,
    "lock_trigger_per_lot": 1500,
    "lock_profit_per_lot": 0,
    "trail_step_per_lot": 500,
    "trail_profit_per_lot": 500,
    "lots": 1,
    "max_lots": 10,
    "wing_points": 0,
    "allow_naked": True,
    "llm_shadow": False,
}
_MTM_1LOT = {
    "target": 15000.0,
    "stop_loss": 6000.0,
    "lock_trigger": 1500.0,
    "lock_profit": 0.0,
    "trail_step": 500.0,
    "trail_profit": 500.0,
    "lots": 1,
}


def _cfg(**over: Any) -> st.ShortPremiumCfg:
    return st.parse_cfg({**_CFG, **over}, strategy_type=NIFTY_STRADDLE_TYPE)


# ---------------------------------------------------------------- floor math
@pytest.mark.parametrize(
    ("peak", "floor"),
    [
        (1499.0, None),
        (1500.0, 0.0),
        (1999.0, 0.0),
        (2000.0, 500.0),
        (2499.0, 500.0),
        (2500.0, 1000.0),
        (3000.0, 1500.0),
    ],
)
def test_trail_floor_matches_stockmock_lock_and_trail(peak: float, floor: float | None) -> None:
    assert st.trail_floor(_MTM_1LOT, peak) == floor


def test_lock_only_when_trail_step_is_zero() -> None:
    m = {**_MTM_1LOT, "lock_profit": 500.0, "trail_step": 0.0, "trail_profit": 0.0}
    assert st.trail_floor(m, 1500.0) == 500.0
    assert st.trail_floor(m, 9000.0) == 500.0


def test_every_rupee_value_scales_with_lots() -> None:
    m10 = st.mtm_meta(_cfg(), 10)
    assert m10 is not None
    assert (m10["stop_loss"], m10["target"], m10["lock_trigger"]) == (60000.0, 150000.0, 15000.0)
    assert (m10["trail_step"], m10["trail_profit"], m10["lots"]) == (5000.0, 5000.0, 10)
    assert st.trail_floor(m10, 30000.0) == 10 * st.trail_floor(_MTM_1LOT, 3000.0)  # type: ignore[operator]


def test_mtm_meta_is_none_when_all_exits_are_off() -> None:
    off = {k: 0 for k in _CFG if k.startswith(("mtm_", "lock_", "trail_"))}
    assert st.mtm_meta(_cfg(**off), 5) is None


# ---------------------------------------------------------------- config validation
@pytest.mark.parametrize(
    "bad",
    [
        {"mtm_stop_loss_per_lot": -1},
        {"lock_profit_per_lot": 1500},  # must be below the trigger
        {"trail_profit_per_lot": 600},  # above trail_step (StockMock's own limit)
        {"lock_trigger_per_lot": 0},  # lock/trail values without a trigger
    ],
)
def test_bad_mtm_config_is_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _cfg(**bad)


def test_shipped_blocks_load_with_the_tested_rules() -> None:
    ss.reload()
    for t, und, sl in (
        (NIFTY_STRADDLE_TYPE, "NIFTY", 6000.0),
        (SENSEX_STRADDLE_TYPE, "SENSEX", 8000.0),
    ):
        cfg = st.load_instance_cfg(t)
        assert cfg is not None and cfg.strategy_type == t and cfg.registry_name == t
        assert cfg.underlying == und and (cfg.ce_offset, cfg.pe_offset) == (0.0, 0.0)
        assert cfg.smart_sl is False  # StockMock tested a plain first-touch leg stop
        assert cfg.mtm_stop_loss_per_lot == sl and cfg.lock_trigger_per_lot == 1500.0


def test_registry_entries_are_paper() -> None:
    reg = json.loads(Path("config/strategies_registry.json").read_text(encoding="utf-8"))
    rows = {r["name"]: r for r in reg["strategies"]}
    for t in (NIFTY_STRADDLE_TYPE, SENSEX_STRADDLE_TYPE):
        assert rows[t]["execution_mode"] == "paper" and rows[t]["broker"] == "paper"
        assert Path(rows[t]["spec_path"]).exists()


# ---------------------------------------------------------------- exits on open positions
def _open(desk, *, mtm: dict[str, Any] | None = _MTM_1LOT, sl: float = 50) -> OpenPosition:  # type: ignore[no-untyped-def]
    def leg(sym: str, kind: str) -> OptionLeg:
        return OptionLeg(
            tradingsymbol=sym,
            instrument_type=kind,
            strike=25000.0,
            direction="SELL",
            lots=1,
            lot_size=100,  # MTM = (300 - (ce + pe)) x 100
            premium=150.0,
            delta=0.5,
        )

    meta: dict[str, Any] = {"sl_pct": {"CE": sl, "PE": sl}, "exit_time": "14:45"}
    if mtm is not None:
        meta["mtm"] = dict(mtm)
    pos = OpenPosition(
        position_id="OPT-NS",
        underlying="NSE:NIFTY",
        strategy_type=NIFTY_STRADDLE_TYPE,
        direction="credit",
        protection_legs=[],
        income_legs=[leg("NFO:NC", "CE"), leg("NFO:NP", "PE")],
        entry_premium=300.0 * 100,
        entry_margin=200000.0,
        expiry=date(2026, 10, 13),
        entered_at=_AT,
        meta=meta,
    )
    desk.positions[pos.position_id] = pos
    return pos


async def _tick(
    desk, ex, ce: float, pe: float | None, strategy_type: str = NIFTY_STRADDLE_TYPE
) -> None:  # type: ignore[no-untyped-def]
    prices = {"NFO:NC": ce} | ({} if pe is None else {"NFO:NP": pe})
    ex.prices.update(prices)
    await st.manage(desk, _MON, _T1, prices, _cfg(), strategy_type)


def _reasons(pos: OpenPosition) -> list[str]:
    return [c["reason"] for c in pos.closed_legs]


async def test_trail_lock_exits_all_legs_when_mtm_falls_to_the_floor() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, 140.0, 145.0)  # MTM 1500 -> armed, floor 0
    await _tick(desk, ex, 135.0, 135.0)  # MTM 3000 -> floor 1500
    assert pos.meta["_mtm_floor"] == 1500.0 and len(pos.income_legs) == 2
    await _tick(desk, ex, 142.0, 142.0)  # MTM 1600 > floor: hold
    assert len(pos.income_legs) == 2
    await _tick(desk, ex, 143.0, 142.0)  # MTM 1500 <= floor: exit both
    assert pos.income_legs == [] and "OPT-NS" not in desk.positions
    assert all(r.startswith("SHORT_PREMIUM_TRAIL_LOCK") for r in _reasons(pos))


async def test_mtm_stop_loss_closes_the_position_before_any_leg_stop() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, 200.0, 160.0)  # MTM -6000; legs below their 225 stop
    assert pos.income_legs == []
    assert all(r.startswith("SHORT_PREMIUM_MTM_SL") for r in _reasons(pos))


async def test_mtm_target_closes_the_position() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, 75.0, 75.0)  # MTM +15000
    assert pos.income_legs == []
    assert all(r.startswith("SHORT_PREMIUM_MTM_TARGET") for r in _reasons(pos))


async def test_closed_leg_loss_counts_toward_total_mtm() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, 226.0, 150.0)  # CE leg stop (50%): -7600 realised -> also past MTM SL
    assert pos.income_legs == []
    assert _reasons(pos)[0].startswith("SHORT_PREMIUM_SL 50")
    assert _reasons(pos)[1].startswith("SHORT_PREMIUM_MTM_SL")


async def test_a_missing_price_never_triggers_an_mtm_exit() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    await _tick(desk, ex, 210.0, None)  # blind mark on the PE leg
    assert len(pos.income_legs) == 2


async def test_peak_restored_from_meta_after_a_restart_still_governs() -> None:
    desk, ex = _new_desk()
    pos = _open(desk)
    pos.meta["_mtm_peak"] = 3000.0  # as persisted before the restart (floor 1500)
    await _tick(desk, ex, 143.0, 143.0)  # MTM 1400
    assert pos.income_legs == []
    assert all(r.startswith("SHORT_PREMIUM_TRAIL_LOCK") for r in _reasons(pos))


async def test_position_without_frozen_mtm_is_never_touched_by_the_new_exits() -> None:
    desk, ex = _new_desk()
    pos = _open(desk, mtm=None, sl=500)  # e.g. a short_premium2 position, live
    pos.strategy_type = SHORT_PREMIUM2_TYPE
    await _tick(desk, ex, 250.0, 250.0, SHORT_PREMIUM2_TYPE)  # MTM -20000
    await _tick(desk, ex, 20.0, 20.0, SHORT_PREMIUM2_TYPE)  # MTM +28000
    assert len(pos.income_legs) == 2 and "_mtm_peak" not in pos.meta


# ---------------------------------------------------------------- entry
def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        llm_gate_required={NIFTY_STRADDLE_TYPE: False},
        strategy_execution_mode={NIFTY_STRADDLE_TYPE: "paper"},
        mode_engine_open_positions={},
    )


async def _enter(desk, **over: Any):  # type: ignore[no-untyped-def]
    return await st.run_entry(
        desk,
        _cfg(**over),
        "NSE:NIFTY",
        today=_MON,
        now=_AT,
        available_margin=1e9,
        regime="UNKNOWN",
        vix=13.0,
        crm=_APPROVE_ALL_CRM,
        crm_ctx=_ctx(),
    )


@pytest.fixture
def _equity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rb, "get_current_equity", lambda key=None: 4_000_000.0)


@pytest.mark.usefixtures("_equity")
async def test_entry_freezes_the_lot_scaled_mtm_exits() -> None:
    desk, _ = _new_desk()
    pos = await _enter(desk, lots=2)
    assert pos is not None and pos.strategy_type == NIFTY_STRADDLE_TYPE
    assert pos.meta["mtm"]["stop_loss"] == 12000.0 and pos.meta["mtm"]["lock_trigger"] == 3000.0
    assert desk._nifty_straddle_entered_day == _MON


@pytest.mark.usefixtures("_equity")
async def test_budget_never_refuses_lots_whose_mtm_sl_exceeds_the_percent_cap() -> None:
    # test equity x 0.35% = Rs14,000 % cap < 3 lots x Rs6,000 stop: earlier the daily cap is floored at
    # 1.25 x the planned stop, so the entry goes ahead and the planned loss is frozen for the daily kill.
    assert st.mtm_cap_refusal(_cfg(), 3) is None
    desk, _ = _new_desk()
    pos = await _enter(desk, lots=3)
    assert pos is not None
    assert pos.meta["designed_max_loss"] == 18000.0


def test_unknown_live_broker_equity_still_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rb, "get_current_equity", lambda key=None: 0.0)
    assert "equity unknown" in (st.mtm_cap_refusal(_cfg(), 2, "live:kite") or "")


# ---------------------------------------------------------------- wiring
async def test_tick_runs_both_new_instances(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_tick_one(shared, now, strategy_type, cfg):  # type: ignore[no-untyped-def]
        seen[strategy_type] = cfg

    monkeypatch.setattr(st, "_tick_one", fake_tick_one)
    monkeypatch.setattr(
        ss, "instance_block", lambda name, settings=None: {**_CFG, "registry_name": name}
    )
    await st.tick({}, _AT)
    for t in (NIFTY_STRADDLE_TYPE, SENSEX_STRADDLE_TYPE):
        assert seen[t] is not None and seen[t].strategy_type == t


def test_new_names_are_in_every_hosted_set() -> None:
    for t in (NIFTY_STRADDLE_TYPE, SENSEX_STRADDLE_TYPE):
        assert t in sd.HOSTED_STRATEGY_TYPES and t in sd.HOSTED_OWN_MODE_TYPES
        assert t in crm._HOSTED_OPTIONS_STRATEGIES
        assert t in crm._UNCAPPED_OPTIONS_STRATEGIES
        assert t in crm._SAME_DAY_OPTION_STRATEGIES


# ---------------------------------------------------------------- exact-time wake-up
def test_loop_wakes_exactly_at_the_next_entry_or_exit_time(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("load_cfg", "load_cfg2", "load_expiry_cfg"):
        monkeypatch.setattr(st, name, lambda: None)
    monkeypatch.setattr(
        st, "load_instance_cfg", lambda t: _cfg() if t == NIFTY_STRADDLE_TYPE else None
    )
    at = datetime(2026, 10, 12, 9, 17, 53, 500000, tzinfo=_IST)
    assert st.seconds_to_next_boundary(at) == pytest.approx(6.5)  # 09:18:00 entry
    after_entry = datetime(2026, 10, 12, 14, 44, 58, tzinfo=_IST)
    assert st.seconds_to_next_boundary(after_entry) == pytest.approx(2.0)  # 14:45:00 exit
    assert st.seconds_to_next_boundary(datetime(2026, 10, 12, 14, 46, tzinfo=_IST)) is None
