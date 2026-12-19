"""nifty_weekly_iron_condor (hypothesis AA): positional NIFTY weekly iron condor inside SellerDesk --
entry on a weekly expiry day into the NEXT expiry, risk-capped sizing, once-a-day stop, expiry exit,
and the guardian / risk-bucket / slot exceptions it needs."""

from __future__ import annotations

import math
from datetime import date, datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from src.options import seller_desk as sd
from src.options.nfo_chain import ChainStrike, OptionChain
from src.options.seller_desk import (
    WEEKLY_CONDOR_TYPE,
    OpenPosition,
    build_pct_condor,
    is_same_day_position,
)
from src.options.structure_selector import OptionLeg

from tests.unit.options.hosted_helpers import _q, _Repo
from tests.unit.options.test_seller_desk import _APPROVE_ALL_CRM
from tests.unit.options.test_seller_desk import _desk as _seller_desk

_IST = ZoneInfo("Asia/Kolkata")
_TODAY = date(2026, 12, 8)  # a weekly expiry (Tuesday)
_NEXT = date(2026, 12, 15)
_AT = datetime(2026, 12, 8, 15, 6, tzinfo=_IST)
_CFG = {
    "enabled": True,
    "registry_name": WEEKLY_CONDOR_TYPE,
    "underlying": "NIFTY",
    "entry_window": ["15:05", "15:14"],
    "short_distance_pct": 2.5,
    "wing_points": 400,
    "stop_value_multiple": 4.0,
    "stop_check_window": ["15:15", "15:25"],
    "exit_by": "15:00",
    "max_lots": 20,
    "skip_greeks_budget": True,
}


def _chain(expiry: date = _NEXT, spot: float = 24000.0) -> OptionChain:
    rows = []
    for k in range(22500, 25501, 50):
        rows.append(
            ChainStrike(
                strike=float(k),
                call=_q(max(0.5, 300.0 * math.exp(-(k - spot) / 250.0))),
                put=_q(max(0.5, 300.0 * math.exp(-(spot - k) / 250.0))),
                call_iv=0.13,
                put_iv=0.13,
                call_delta=0.1,
                put_delta=-0.1,
                call_symbol=f"NIFTY{k}CE",
                put_symbol=f"NIFTY{k}PE",
            )
        )
    exp = datetime(expiry.year, expiry.month, expiry.day, 15, 30, tzinfo=_IST)
    return OptionChain(
        underlying="NIFTY", spot=spot, expiry=exp, days_to_expiry=7, lot_size=65, strikes=rows
    )


def _desk(repo=None, *, expiry_today: bool = True):  # type: ignore[no-untyped-def]
    """fetch_tier2 returns NEXT week's chain; fetch_for_expiry(today) returns a chain only on an expiry."""
    desk, executor = _seller_desk(_chain(), repo=repo if repo is not None else _Repo())
    if expiry_today:
        desk._chain_fetcher.expiry_chains[_TODAY] = _chain(expiry=_TODAY)
    return desk, executor


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sd._seller_settings, "weekly_iron_condor", lambda settings=None: dict(_CFG))
    # 2% override (config/capital.json) of the test equity = Rs80k structure-loss budget.
    monkeypatch.setattr(sd.SellerDesk, "_equity_for", staticmethod(lambda key: 4_000_000.0))


def _ctx(mode: str = "paper") -> SimpleNamespace:
    return SimpleNamespace(
        llm_gate_required={},
        strategy_execution_mode={WEEKLY_CONDOR_TYPE: mode},
        mode_engine_open_positions={},
    )


async def _run(desk, *, today=_TODAY, now=_AT):  # type: ignore[no-untyped-def]
    return await desk.run_weekly_iron_condor_cycle(
        "NSE:NIFTY",
        today=today,
        now=now,
        available_margin=1e6,
        regime="UNKNOWN",
        vix=13.0,
        crm=_APPROVE_ALL_CRM,
        crm_ctx=_ctx(),
    )


def test_condor_strikes_are_pct_from_spot_with_exact_wings() -> None:
    prot, inc = build_pct_condor(_chain(), 1, distance_pct=2.5, wing_points=400)
    assert {(lg.instrument_type, lg.strike, lg.direction) for lg in inc} == {
        ("CE", 24600.0, "SELL"),
        ("PE", 23400.0, "SELL"),
    }
    assert {(lg.instrument_type, lg.strike, lg.direction) for lg in prot} == {
        ("CE", 25000.0, "BUY"),
        ("PE", 23000.0, "BUY"),
    }


def test_condor_refuses_a_missing_wing() -> None:
    chain = _chain()
    chain.strikes = [r for r in chain.strikes if r.strike != 25000.0]
    assert build_pct_condor(chain, 1, distance_pct=2.5, wing_points=400) is None


async def test_opens_on_expiry_day_into_next_expiry_risk_sized_with_frozen_stop() -> None:
    desk, _ = _desk()
    pos = await _run(desk)
    assert pos is not None and pos.strategy_type == WEEKLY_CONDOR_TYPE
    assert pos.expiry == _NEXT
    lots = pos.income_legs[0].lots
    assert lots >= sd.MIN_LOTS
    # Defined max loss fits the Rs80k structure-loss budget.
    assert pos.meta["designed_max_loss"] <= 80_000.0
    assert pos.meta["designed_max_loss"] == pytest.approx(400 * 65 * lots - pos.entry_premium)
    # Paper books worse-than-mid fills, and the stop is frozen on the GROSS credit.
    assert pos.entry_premium < pos.meta["gross_credit_rupees"]
    assert pos.meta["stop_cost_rupees"] == pytest.approx(4.0 * pos.meta["gross_credit_rupees"])


@pytest.mark.parametrize(
    "kwargs",
    [
        {
            "now": datetime(2026, 12, 8, 15, 20, tzinfo=_IST)
        },  # CRM G3 window: entries refused from 15:15
        {"now": datetime(2026, 12, 8, 14, 0, tzinfo=_IST)},
    ],
)
async def test_no_entry_outside_window(kwargs) -> None:  # type: ignore[no-untyped-def]
    desk, _ = _desk()
    assert await _run(desk, **kwargs) is None


async def test_no_entry_off_expiry_day() -> None:
    desk, _ = _desk(expiry_today=False)
    assert await _run(desk) is None


async def test_once_per_target_expiry() -> None:
    desk, _ = _desk(repo=_Repo(traded=True))
    assert await _run(desk) is None


async def test_refused_when_two_lots_do_not_fit_the_budget(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(
        sd.SellerDesk, "_equity_for", staticmethod(lambda key: 1_000_000.0)
    )  # Rs20k
    desk, _ = _desk()
    assert await _run(desk) is None


async def test_disabled_config_never_enters(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(
        sd._seller_settings, "weekly_iron_condor", lambda settings=None: {**_CFG, "enabled": False}
    )
    desk, _ = _desk()
    assert await _run(desk) is None


async def test_entry_blocks_apply(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    desk, _ = _desk()
    monkeypatch.setattr(desk, "entries_blocked_reason", lambda *a, **k: "options_kill_switch")
    assert await _run(desk) is None


def _open(desk, expiry: date = _NEXT) -> OpenPosition:  # type: ignore[no-untyped-def]
    def leg(sym, kind, k, d, prem):  # type: ignore[no-untyped-def]
        return OptionLeg(
            tradingsymbol=sym,
            instrument_type=kind,
            strike=k,
            direction=d,
            lots=2,
            lot_size=65,
            premium=prem,
            delta=0.1,
        )

    prot = [leg("LP", "PE", 23000.0, "BUY", 5.0), leg("LC", "CE", 25000.0, "BUY", 5.0)]
    inc = [leg("SP", "PE", 23400.0, "SELL", 20.0), leg("SC", "CE", 24600.0, "SELL", 20.0)]
    pos = OpenPosition(
        position_id="OPT-W",
        underlying="NSE:NIFTY",
        strategy_type=WEEKLY_CONDOR_TYPE,
        direction="credit",
        protection_legs=prot,
        income_legs=inc,
        entry_premium=30.0 * 130,
        entry_margin=60_000.0,
        expiry=expiry,
        entered_at=_AT,
        is_paper=True,
    )
    # gross credit 30 pts x 130 qty; stop at 4x = Rs15,600 cost-to-close.
    pos.meta.update({"stop_cost_rupees": 4.0 * 30.0 * 130, "designed_max_loss": 48_100.0})
    desk.positions[pos.position_id] = pos
    return pos


_CALM = {"LP": 3.0, "LC": 3.0, "SP": 15.0, "SC": 15.0}  # cost 24 pts x 130 = Rs3,120
_HIT = {"LP": 1.0, "LC": 40.0, "SP": 0.5, "SC": 160.0}  # cost 119.5 pts x 130 = Rs15,535 < stop
_OVER = {"LP": 1.0, "LC": 45.0, "SP": 0.5, "SC": 170.0}  # cost 124.5 pts x 130 = Rs16,185 >= stop


async def _manage(desk, prices, now):  # type: ignore[no-untyped-def]
    pos = desk.positions.get("OPT-W")
    if pos is not None:
        await desk._manage_weekly_iron_condor("OPT-W", pos, prices, now.date(), [], now)


async def test_stop_only_inside_window_and_once_per_day() -> None:
    desk, _ = _desk()
    _open(desk)
    day = date(2026, 12, 10)
    await _manage(desk, _OVER, datetime.combine(day, time(14, 0), _IST))  # outside window
    assert "OPT-W" in desk.positions
    await _manage(desk, _HIT, datetime.combine(day, time(15, 16), _IST))  # checked, below stop
    assert "OPT-W" in desk.positions
    await _manage(desk, _OVER, datetime.combine(day, time(15, 21), _IST))  # already checked today
    assert "OPT-W" in desk.positions
    nxt = date(2026, 12, 11)
    await _manage(desk, _OVER, datetime.combine(nxt, time(15, 16), _IST))
    assert "OPT-W" not in desk.positions
    assert desk._repo.closed[0]["exit_reason"].startswith("WEEKLY_CONDOR_STOP")


async def test_unpriced_leg_skips_the_check_without_spending_the_day() -> None:
    desk, _ = _desk()
    pos = _open(desk)
    now = datetime(2026, 12, 10, 15, 16, tzinfo=_IST)
    await desk._manage_weekly_iron_condor("OPT-W", pos, _OVER, now.date(), ["SC"], now)
    assert "stop_checked_on" not in pos.meta
    await _manage(desk, _OVER, now)
    assert "OPT-W" not in desk.positions


async def test_expiry_day_exit_at_exit_by() -> None:
    desk, _ = _desk()
    _open(desk, expiry=_NEXT)
    await _manage(desk, _CALM, datetime.combine(_NEXT, time(14, 30), _IST))
    assert "OPT-W" in desk.positions
    await _manage(desk, _CALM, datetime.combine(_NEXT, time(15, 0), _IST))
    assert "OPT-W" not in desk.positions
    assert desk._repo.closed[0]["exit_reason"].startswith("WEEKLY_CONDOR_EXPIRY_EXIT")


async def test_guardian_holds_through_dte_3_and_backs_up_after_exit_by() -> None:
    desk, _ = _desk()
    _open(desk, expiry=_NEXT)
    for d in (
        date(2026, 12, 12),
        date(2026, 12, 14),
    ):  # DTE 3 and 1: the guardian would close others
        await desk.sweep_expiry_guardian(d, datetime.combine(d, time(15, 20), _IST))
        assert "OPT-W" in desk.positions
    await desk.sweep_expiry_guardian(_NEXT, datetime.combine(_NEXT, time(14, 0), _IST))
    assert "OPT-W" in desk.positions
    await desk.sweep_expiry_guardian(_NEXT, datetime.combine(_NEXT, time(15, 16), _IST))
    assert "OPT-W" not in desk.positions


def test_is_a_carry_position_with_its_own_registry_name() -> None:
    desk, _ = _desk()
    pos = _open(desk)
    assert not is_same_day_position(pos)
    assert sd._registry_strategy_for(WEEKLY_CONDOR_TYPE) == WEEKLY_CONDOR_TYPE
    assert WEEKLY_CONDOR_TYPE in sd.OWN_SLOT_TYPES


def _desk_spread(desk, pid: str, margin: float) -> None:  # type: ignore[no-untyped-def]
    desk.positions[pid] = OpenPosition(
        position_id=pid,
        underlying="NSE:NIFTY",
        strategy_type="bull_put_spread",
        direction="credit",
        protection_legs=[],
        income_legs=[],
        entry_premium=100.0,
        entry_margin=margin,
        expiry=date(2027, 1, 12),
        entered_at=_AT,
        is_paper=True,
    )


async def test_opens_when_desk_spreads_already_fill_the_shared_risk_ceiling() -> None:
    # desk spreads already above the shared ceiling -- the condor has its own slot.
    from src.risk import budget as budget_module

    budget_module._current_equity = 4_000_000.0  # ceiling = 3% = Rs120,000
    try:
        desk, _ = _desk()
        _desk_spread(desk, "OPT-D1", 150_000.0)
        assert (
            desk.shared_risk_ceiling_reason(70_000.0) is not None
        )  # a desk spread would be refused
        pos = await _run(desk)
        assert pos is not None and pos.strategy_type == WEEKLY_CONDOR_TYPE
    finally:
        budget_module._current_equity = None


def test_open_condor_does_not_eat_the_desks_shared_risk_headroom() -> None:
    from src.risk import budget as budget_module

    budget_module._current_equity = 4_000_000.0
    try:
        desk, _ = _desk()
        _desk_spread(desk, "OPT-D1", 50_000.0)
        _open(desk).entry_margin = 70_000.0
        assert (
            desk.shared_risk_ceiling_reason(60_000.0) is None
        )  # 50k + 60k <= 120k; condor ignored
    finally:
        budget_module._current_equity = None


async def test_legs_are_carry_forward_nrml_never_intraday() -> None:
    # Held overnight to next week's expiry: an MIS/INTRADAY leg would be squared off the same afternoon.
    desk, _ = _desk()
    pos = await _run(desk)
    assert pos is not None
    assert {lg.product for lg in pos.income_legs + pos.protection_legs} == {"MARGIN"}  # Kite NRML
