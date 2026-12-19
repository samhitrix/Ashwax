"""capital.json swing.paper_own_book_strategies: a PAPER swing strategy runs its own slots and
fixed notional, outside swing's shared caps. Live signals and every other strategy are unchanged."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from src.orchestrator import _paper_own_book_pos, _without_swing_own_books
from src.risk.budget import CapitalConfigError, _check_invariants
from src.risk.crm import (
    CentralRiskManager,
    CRMContext,
    CRMSignal,
    GateDecision,
    paper_own_book_cap,
    swing_own_book,
)

_IST = ZoneInfo("Asia/Kolkata")
OWN = "band_book"
crm = CentralRiskManager()


@pytest.fixture(autouse=True)
def _pin_clock():
    with patch("src.risk.crm.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 1, 15, 20, 30, tzinfo=_IST)
        yield


def _ctx(mode: str = "paper", **kw: Any) -> CRMContext:
    base: dict[str, Any] = dict(
        total_capital=4_000_000.0,
        max_risk_per_trade=2_000.0,
        max_daily_loss=6_000.0,
        max_open_positions=10,
        max_new_trades_per_day=2,
        min_risk_reward_ratio=1.5,
        max_stop_loss_pct=0.08,
        current_equity=4_000_000.0,
        master_switch_on=True,
        session_open_hour=0,
        session_close_hour=24,
        max_swing_loss_per_trade=10_000.0,
        max_swing_shared_risk=120_000.0,
        max_swing_open_positions=12,
        max_swing_trades_per_day=2,
        max_swing_per_strategy=2,
        max_total_exposure_rupees=1_000_000.0,
        paper_own_book_loss_cap={OWN: 6_000.0},
        swing_own_book_slots={OWN: 20},
        swing_own_book_open={OWN: 3},
        strategy_execution_mode={OWN: mode, "other": mode},
    )
    base.update(kw)
    return CRMContext(**base)


def _sig(strategy: str = OWN, qty: int = 16, entry: float = 1255.0, sl_pct: float = 0.286):
    return CRMSignal(
        signal_id="S1",
        symbol="FAKESYM",
        direction="BUY",
        strategy_name=strategy,
        intended_quantity=qty,
        stop_loss_pct=sl_pct,
        target_pct=sl_pct * 50,
        risk_rupees=entry * sl_pct * qty,
        entry_price=entry,
        engine="swing",
        meta={"autonomy_mode": "autonomous"},
    )


# --- config -----------------------------------------------------------------------------


def test_live_config_sma445_slice() -> None:
    from src.risk.budget import get_budget

    notional, cap, slots = get_budget().swing.paper_own_book("sma445_band_portfolio", 4_000_000.0)
    assert (notional, cap, slots) == (20_000.0, 6_000.0, 20)
    assert get_budget().swing.paper_own_book("flat_resistance_breakout", 4_000_000.0) is None


def test_worst_case_above_account_ceiling_rejected() -> None:
    from src.risk.budget import get_budget

    b = get_budget()
    bad = b.swing.__class__(**{**vars(b.swing), "paper_own_book_pct": ((OWN, 0.5, 0.2, 20),)})
    with pytest.raises(CapitalConfigError, match="swing.paper_own_book_strategies"):
        _check_invariants(b.__class__(**{**vars(b), "swing": bad}))


def test_name_also_an_intraday_own_book_rejected() -> None:
    from src.risk.budget import get_budget

    b = get_budget()
    iname = b.intraday.paper_own_book_pct[0][0]
    bad = b.swing.__class__(**{**vars(b.swing), "paper_own_book_pct": ((iname, 0.5, 0.1, 20),)})
    with pytest.raises(CapitalConfigError, match="intraday own book"):
        _check_invariants(b.__class__(**{**vars(b), "swing": bad}))


# --- CRM gates --------------------------------------------------------------------------


def test_own_book_only_for_paper() -> None:
    assert swing_own_book(_sig(), _ctx("paper"))
    assert paper_own_book_cap(_sig(), _ctx("paper")) == 6_000.0
    assert not swing_own_book(_sig(), _ctx("live"))
    assert not swing_own_book(_sig("other"), _ctx("paper"))


def test_g1_wide_band_stop_allowed_only_for_paper_own_book() -> None:
    assert crm._g1_hard_caps(_sig(), _ctx("paper"), 16).decision == GateDecision.PASS
    live = crm._g1_hard_caps(_sig(), _ctx("live"), 16)
    assert live.decision == GateDecision.BLOCK and "SL" in live.reason
    other = crm._g1_hard_caps(_sig("other"), _ctx("paper"), 16)
    assert other.decision == GateDecision.BLOCK and "SL" in other.reason


def test_g7_own_book_skips_swing_day_caps() -> None:
    ctx = _ctx(
        "paper",
        mode_engine_trades_today={"paper:swing": 2},
        mode_engine_open_positions={"paper:swing": 12},
        mode_new_trades_today={"paper": 5},
    )
    assert crm._g7_portfolio_margin(_sig(), ctx, 16).decision == GateDecision.PASS
    # the same caps still stop every other strategy
    assert crm._g7_portfolio_margin(_sig("other", sl_pct=0.05), ctx, 16).decision == (
        GateDecision.BLOCK
    )


def test_g7_own_book_full_blocks() -> None:
    res = crm._g7_portfolio_margin(_sig(), _ctx("paper", swing_own_book_open={OWN: 20}), 16)
    assert res.decision == GateDecision.BLOCK and "own book full" in res.reason


def test_g8_own_cap_sizes_and_trims() -> None:
    assert crm._g8_sl_sizing(_sig(), _ctx("paper"), 16).decision == GateDecision.PASS
    big = crm._g8_sl_sizing(_sig(qty=40), _ctx("paper"), 40)  # Rs14.4k risk > Rs6k cap
    assert big.decision == GateDecision.MODIFY
    assert big.modified_quantity * 1255.0 * 0.286 <= 6_000.0


def test_g8_other_swing_strategy_unchanged() -> None:
    res = crm._g8_sl_sizing(_sig("other", qty=200, sl_pct=0.05), _ctx("paper"), 200)
    assert res.decision == GateDecision.MODIFY
    assert res.modified_quantity * 1255.0 * 0.05 <= 10_000.0  # swing max_loss_per_trade


def _failed_backtest(strategy: str = OWN, health: str = "HEALTHY") -> CRMSignal:
    sig = _sig(strategy)
    sig.meta["backtest_passed"] = False
    sig.strategy_health = health
    return sig


def test_g6_failed_backtest_keeps_full_size_only_for_paper_own_book() -> None:
    assert crm._g6_strategy_health(_failed_backtest(), _ctx("paper"), 16).decision == (
        GateDecision.PASS
    )
    for sig, ctx in (
        (_failed_backtest(), _ctx("live")),
        (_failed_backtest("other"), _ctx("paper")),
    ):
        res = crm._g6_strategy_health(sig, ctx, 16)
        assert res.decision == GateDecision.MODIFY and res.modified_quantity == 8


def test_g6_own_book_still_obeys_health_and_pause() -> None:
    sig = _failed_backtest(health="SUSPENDED")
    assert crm._g6_strategy_health(sig, _ctx("paper"), 16).decision == GateDecision.BLOCK
    paused = _ctx("paper", paused_strategies={OWN})
    assert crm._g6_strategy_health(_failed_backtest(), paused, 16).decision == GateDecision.BLOCK
    res = crm._g6_strategy_health(_failed_backtest(health="DEGRADED"), _ctx("paper"), 16)
    assert res.decision == GateDecision.MODIFY and res.modified_quantity == 8


# --- shared-pool counts -----------------------------------------------------------------


def test_cnc_own_book_position_left_out_of_shared_sums() -> None:
    ctx = SimpleNamespace(paper_own_book_loss_cap={OWN: 6_000.0}, swing_own_book_slots={OWN: 20})
    assert _paper_own_book_pos(True, SimpleNamespace(product="CNC", strategy_name=OWN), ctx)
    assert not _paper_own_book_pos(False, SimpleNamespace(product="CNC", strategy_name=OWN), ctx)
    assert not _paper_own_book_pos(True, SimpleNamespace(product="CNC", strategy_name="x"), ctx)


def test_counters_drop_own_book_rows() -> None:
    ctx = SimpleNamespace(swing_own_book_slots={OWN: 20}, swing_own_book_open={})
    c = {
        "new_trades_today": 9,
        "open_position_count": 15,
        "per_strategy": {OWN: 7, "other": 2},
        "open_per_strategy": {OWN: 10, "other": 5},
    }
    out = _without_swing_own_books(c, ctx)
    assert out["new_trades_today"] == 2 and out["open_position_count"] == 5
    assert out["per_strategy"] == {"other": 2} and out["open_per_strategy"] == {"other": 5}
    assert ctx.swing_own_book_open == {OWN: 10}


def test_counters_untouched_without_own_books() -> None:
    c = {"new_trades_today": 9, "per_strategy": {"other": 9}}
    assert _without_swing_own_books(c, SimpleNamespace(swing_own_book_slots={})) is c
