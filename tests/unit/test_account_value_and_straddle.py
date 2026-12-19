"""Account value must not fall when a position opens, and the systematic straddle must not be
stopped by equity, loss or floor gates (owner rule: same-day options are cut to 2 lots, never
blocked). earlier."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from src.brokers.adapters.flattrade.normalizer import margin_from_limits
from src.brokers.adapters.kite.adapter import _margin_from_kite
from src.options.seller_desk import SellerDesk
from src.risk import crm as crm_mod

from tests.unit.risk.test_crm import _ctx, _sig

_SP2 = "options_intraday_short_premium2"


def _kite(net: float, used: float) -> dict:
    return {
        "equity": {
            "net": net,
            "available": {"cash": 30_000.0, "collateral": 570_000.0},
            "utilised": {"debits": used},
        }
    }


def test_kite_account_value_is_steady_while_margin_is_used() -> None:
    flat, open_ = _margin_from_kite(_kite(600_000, 0)), _margin_from_kite(_kite(40_000, 560_000))
    assert flat.equity == open_.equity == pytest.approx(600_000)
    assert open_.fno_usable == pytest.approx(40_000)  # what can still be traded


def test_flattrade_account_value_is_steady_while_margin_is_used() -> None:
    raw = {"cash": "100000", "collateral": "50000", "marginused": "0"}
    flat = margin_from_limits(raw)
    open_ = margin_from_limits({**raw, "marginused": "90000"})
    assert flat.equity == open_.equity == pytest.approx(150_000)
    assert open_.fno_usable == pytest.approx(60_000)


def test_straddle_passes_at_two_lots_with_every_loss_gate_tripped() -> None:
    signal = _sig(
        asset_class="options",
        strategy_name=_SP2,
        intended_quantity=2,
        entry_price=0.0,
        risk_rupees=7_000.0,
    )
    ctx = _ctx(
        current_equity=10_000.0,
        total_capital=600_000.0,
        drawdown_pct=98.0,
        max_options_daily_loss=100.0,
        options_daily_loss_so_far=50_000.0,
    )
    crm_mod.set_system_halt(lambda: "capital floor breached")
    try:
        decision = crm_mod.CentralRiskManager().evaluate(signal, ctx)
    finally:
        crm_mod.set_system_halt(None)
    blocked = [(g.gate_id, g.reason) for g in decision.gate_results if g.decision == "BLOCK"]
    assert blocked == []
    assert decision.final_quantity == 2


@pytest.mark.parametrize(
    ("strategy_type", "reaches_broker"), [(None, True), ("iron_condor", False)]
)
async def test_broker_loss_halt_does_not_stop_the_straddle(
    strategy_type: str | None, reaches_broker: bool
) -> None:
    from src.options.seller_desk import SHORT_PREMIUM_TYPES

    today = date(2026, 12, 14)
    executor = MagicMock()
    executor.get_order_margin_for_structure = AsyncMock(side_effect=RuntimeError("stop here"))
    desk = SimpleNamespace(
        _is_paper=False,
        _executor_for=lambda *a: executor,
        _live_broker_of=lambda b: "kite",
        _equity_key=lambda *a: "live:kite",
        _entries_halted_keys={"live:kite": today},
    )
    await SellerDesk._place_and_track(
        desk,  # type: ignore[arg-type]
        underlying="SENSEX",
        strategy_type=strategy_type or sorted(SHORT_PREMIUM_TYPES)[0],
        protection_legs=[],
        income_legs=[],
        lots=2,
        chain=None,  # type: ignore[arg-type]
        net_premium=1.0,
        max_loss=1.0,
        max_profit=1.0,
        direction="credit",
        signal_id="S",
        regime="SIDEWAYS",
        today=today,
        now=datetime(2026, 12, 14, 10, 32, tzinfo=ZoneInfo("Asia/Kolkata")),
    )
    assert executor.get_order_margin_for_structure.await_count == int(reaches_broker)


def test_halt_never_lets_the_straddle_past_a_switched_off_options_segment() -> None:
    signal = _sig(asset_class="options", strategy_name=_SP2, intended_quantity=2, entry_price=0.0)
    crm_mod.set_system_halt(lambda: "capital floor breached")
    try:
        decision = crm_mod.CentralRiskManager().evaluate(
            signal, _ctx(segment_master_switch={"options": False})
        )
    finally:
        crm_mod.set_system_halt(None)
    assert (decision.approved, decision.blocking_gate) == (False, "G0")
