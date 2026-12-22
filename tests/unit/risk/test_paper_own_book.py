"""capital.json intraday.paper_own_book_strategies: a PAPER intraday strategy trades its own
fixed notional, outside intraday's shared risk pool. Live signals must never get it."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from src.orchestrator import _paper_own_book_pos
from src.risk.budget import CapitalConfigError, _check_invariants, _own_books
from src.risk.crm import (
    CentralRiskManager,
    CRMContext,
    CRMSignal,
    GateDecision,
    paper_own_book_cap,
)

_IST = ZoneInfo("Asia/Kolkata")
OWN = "own_book_strat"
crm = CentralRiskManager()


@pytest.fixture(autouse=True)
def _pin_clock():
    with patch("src.risk.crm.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 1, 15, 11, 30, tzinfo=_IST)
        yield


def _ctx(mode: str = "paper", **kw: Any) -> CRMContext:
    base: dict[str, Any] = dict(
        total_capital=4_000_000.0,
        max_risk_per_trade=2_000.0,
        max_daily_loss=6_000.0,
        max_open_positions=10,
        max_new_trades_per_day=10,
        min_risk_reward_ratio=1.0,
        max_stop_loss_pct=0.10,
        current_equity=4_000_000.0,
        master_switch_on=True,
        session_open_hour=0,
        session_close_hour=24,
        max_intraday_loss_per_trade=2_000.0,
        max_intraday_shared_risk=4_000.0,
        max_intraday_daily_loss=6_000.0,
        max_total_exposure_rupees=1_000_000.0,
        paper_own_book_loss_cap={OWN: 28_000.0},
        strategy_execution_mode={OWN: mode, "other": mode},
    )
    base.update(kw)
    return CRMContext(**base)


def _sig(
    strategy: str = OWN, qty: int = 300, entry: float = 1000.0, sl_pct: float = 0.075
) -> CRMSignal:
    return CRMSignal(
        signal_id="S1",
        symbol="FAKESYM",
        direction="SHORT",
        strategy_name=strategy,
        intended_quantity=qty,
        stop_loss_pct=sl_pct,
        target_pct=0.5,
        risk_rupees=entry * sl_pct * qty,
        entry_price=entry,
        engine="intraday",
        meta={"autonomy_mode": "autonomous"},
    )


# --- config -----------------------------------------------------------------------------


def test_own_books_parse_and_rupees() -> None:
    books = _own_books(
        {
            "paper_own_book_strategies": {
                "_note": "x",
                OWN: {"notional_per_trade": "7.5%", "max_loss_per_trade": "0.7%"},
            }
        },
        "intraday",
    )
    assert books == ((OWN, 7.5, 0.7),)


def test_own_book_missing_key_rejected() -> None:
    with pytest.raises(CapitalConfigError):
        _own_books({"paper_own_book_strategies": {OWN: {"notional_per_trade": "7.5%"}}}, "intraday")


def test_own_book_worst_case_above_account_cap_rejected() -> None:
    from src.risk.budget import get_budget

    b = get_budget()
    bad = b.intraday.__class__(**{**vars(b.intraday), "paper_own_book_pct": ((OWN, 7.5, 2.0),)})
    with pytest.raises(CapitalConfigError, match="paper_own_book_strategies"):
        _check_invariants(b.__class__(**{**vars(b), "intraday": bad}))


def test_live_config_has_vol_fade_book() -> None:
    from src.risk.budget import get_budget

    notional, cap = get_budget().intraday.paper_own_book("llm_trader_vol_fade", 4_000_000.0)
    assert notional == pytest.approx(300_000.0)
    assert cap >= notional * 0.08  # the runner's max stop (8%) fits the loss cap


# --- CRM gates --------------------------------------------------------------------------


def test_cap_only_for_paper_intraday_own_book() -> None:
    assert paper_own_book_cap(_sig(), _ctx("paper")) == 28_000.0
    assert paper_own_book_cap(_sig(), _ctx("live")) == 0.0
    assert paper_own_book_cap(_sig("other"), _ctx("paper")) == 0.0


def test_g7_paper_own_book_skips_shared_risk_and_exposure() -> None:
    ctx = _ctx("paper", open_exposure_rupees=900_000.0)
    res = crm._g7_portfolio_margin(_sig(), ctx, qty=300)  # risk and notional from the test fixture
    assert res.decision == GateDecision.PASS, res.reason


def test_g7_live_same_strategy_still_capped() -> None:
    res = crm._g7_portfolio_margin(_sig(), _ctx("live"), qty=300)
    assert res.decision == GateDecision.MODIFY
    assert res.modified_quantity == 53  # shared intraday room Rs4_000 at Rs75/share


def test_g7_other_paper_strategy_still_capped() -> None:
    res = crm._g7_portfolio_margin(_sig("other"), _ctx("paper"), qty=300)
    assert res.decision == GateDecision.MODIFY
    assert res.modified_quantity == 53


def test_g8_uses_own_cap_for_paper_own_book() -> None:
    res = crm._g8_sl_sizing(_sig(), _ctx("paper"), qty=300)
    assert res.decision == GateDecision.PASS, res.reason
    live = crm._g8_sl_sizing(_sig(), _ctx("live"), qty=300)
    assert live.decision == GateDecision.MODIFY  # back to the shared Rs2k per-trade cap


def test_g8_own_cap_still_trims_oversized_stop() -> None:
    res = crm._g8_sl_sizing(_sig(qty=400, sl_pct=0.09), _ctx("paper"), qty=400)  # Rs36k > Rs28k
    assert res.decision == GateDecision.MODIFY
    assert res.modified_quantity * 1000.0 * 0.09 <= 28_000.0


def test_g1_intraday_daily_loss_skipped_only_for_own_book() -> None:
    ctx = _ctx("paper", mode_intraday_daily_loss_so_far={"paper": 7_000.0})
    assert crm._g1_hard_caps(_sig(), ctx, 300).decision == GateDecision.PASS
    assert crm._g1_hard_caps(_sig("other"), ctx, 300).decision == GateDecision.BLOCK


# --- shared-pool aggregation ------------------------------------------------------------


def test_position_excluded_only_when_paper_mis_own_book() -> None:
    ctx = SimpleNamespace(paper_own_book_loss_cap={OWN: 28_000.0})
    pos = SimpleNamespace(product="MIS", strategy_name=OWN)
    assert _paper_own_book_pos(True, pos, ctx)
    assert not _paper_own_book_pos(False, pos, ctx)  # a live stack never excludes
    assert not _paper_own_book_pos(True, SimpleNamespace(product="CNC", strategy_name=OWN), ctx)
    assert not _paper_own_book_pos(True, SimpleNamespace(product="MIS", strategy_name="other"), ctx)


def _g6(strategy: str, mode: str) -> tuple[GateDecision, int | None]:
    sig = _sig(strategy)
    sig.strategy_health = "HEALTHY"
    sig.meta["backtest_passed"] = False
    res = crm._g6_strategy_health(sig, _ctx(mode, backtest_override_size_mult=0.5), 300)
    return res.decision, res.modified_quantity


def test_g6_failed_backtest_does_not_halve_paper_intraday_own_book() -> None:
    assert _g6(OWN, "paper") == (GateDecision.PASS, None)


def test_g6_failed_backtest_still_halves_live_and_other_strategies() -> None:
    assert _g6(OWN, "live") == (GateDecision.MODIFY, 150)
    assert _g6("other", "paper") == (GateDecision.MODIFY, 150)


def _g9(strategy: str, mode: str, flag: str = "OK", required: bool = False) -> GateDecision:
    sig = _sig(strategy)
    sig.meta.update(llm_evaluated=True, llm_flag=flag, llm_confidence=0.32, llm_provider="x")
    ctx = _ctx(mode, g9_min_confidence=0.35, llm_gate_required={strategy: required})
    return crm._g9_llm_confirmation(sig, ctx, 300).decision


def _g9_floor(conf: float, flag: str = "NEUTRAL", floors: dict[str, float] | None = None):
    sig = _sig(OWN)
    sig.meta.update(llm_evaluated=True, llm_flag=flag, llm_confidence=conf, llm_provider="x")
    ctx = _ctx(
        "paper",
        g9_min_confidence=0.35,
        llm_gate_required={OWN: False},
        llm_min_confidence=floors if floors is not None else {OWN: 0.45},
    )
    return crm._g9_llm_confirmation(sig, ctx, 300)


def test_g9_min_confidence_blocks_paper_own_book_below_floor() -> None:
    res = _g9_floor(0.42)
    assert res.decision == GateDecision.BLOCK
    assert "0.42 below floor 0.45" in res.reason


def test_g9_min_confidence_passes_at_or_above_floor() -> None:
    assert _g9_floor(0.45).decision == GateDecision.PASS
    assert _g9_floor(0.62).decision == GateDecision.PASS


def test_g9_min_confidence_makes_reject_binding_for_own_book() -> None:
    assert _g9_floor(0.90, flag="REJECT").decision == GateDecision.BLOCK


def test_g9_without_min_confidence_stays_advisory_for_own_book() -> None:
    assert _g9_floor(0.10, floors={}).decision == GateDecision.PASS


def test_g9_verdict_is_advisory_for_paper_intraday_own_book() -> None:
    assert _g9(OWN, "paper") == GateDecision.PASS
    assert _g9(OWN, "paper", flag="REJECT") == GateDecision.PASS


def test_g9_still_blocks_live_other_strategies_and_required_gate() -> None:
    assert _g9(OWN, "live") == GateDecision.BLOCK
    assert _g9("other", "paper") == GateDecision.BLOCK
    assert _g9(OWN, "paper", required=True) == GateDecision.BLOCK
