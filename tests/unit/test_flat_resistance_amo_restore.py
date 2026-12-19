"""flat_resistance_breakout overnight paper AMO survives a restart.

Root cause: its CNC entries are placed as AMOs at 16:00 and rest SUBMITTED until the
next open, but (1) the 15-min startup stale sweep marked them TIMED_OUT on any evening
restart, and (2) the paper order book is in-memory, so even a surviving row was unknown
to the restarted paper broker and could never fill. First scoped to this one strategy;
widened to every paper swing (CNC) entry earlier after llm_swing_agent lost 4
entries the same way (migration 100).
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from src.brokers.adapters.paper.adapter import PaperAdapter
from src.brokers.base import BrokerInterface, OrderRequest
from src.execution.order_lifecycle import OrderLifecycleManager, OrderState

_IST = ZoneInfo("Asia/Kolkata")
_ORDER_TYPES = {"CNC_swing_sl": "GTT", "CNC_swing_target": "GTT"}


class _FakePool:
    def __init__(self, rows):
        self._rows = rows
        self.executed: list[tuple] = []

    async def fetch(self, query, *args):
        return self._rows

    async def execute(self, query, *args):
        self.executed.append((query, args))


def _row(**overrides):
    row = {
        "agent_trade_id": "TRD-TEST00000001",
        "broker_order_id": "PAPER-000777",
        "symbol": "TESTSYM",
        "exchange": "NSE",
        "direction": "long",
        "quantity": 10,
        "intended_price": 100.0,
        "initial_sl": 95.0,
        "current_sl": 95.0,
        "initial_target": 200.0,
        "current_target": 200.0,
        "product": "CNC",
        "strategy_name": "flat_resistance_breakout",
        # Friday 16:00 IST AMO
        "entry_timestamp": datetime(2030, 1, 4, 16, 0, tzinfo=_IST),
    }
    row.update(overrides)
    return row


def _paper(ltp: float = 99.0) -> PaperAdapter:
    market = MagicMock(spec=BrokerInterface)
    market.get_ltp = AsyncMock(return_value={"TESTSYM": ltp, "NSE:TESTSYM": ltp})
    return PaperAdapter(market_data_broker=market, slippage_bps=0.0)


@pytest.fixture(autouse=True)
def _weekdays_only(monkeypatch):
    from src import orchestrator

    monkeypatch.setattr(orchestrator, "is_trading_day", lambda d: d.weekday() < 5)


# ── AMO validity window ────────────────────────────────────────────────────────


def test_friday_evening_amo_valid_until_monday_close() -> None:
    from src import orchestrator

    until = orchestrator._amo_valid_until(datetime(2030, 1, 4, 16, 0, tzinfo=_IST))
    assert until == datetime(2030, 1, 7, 15, 30, tzinfo=_IST)


def test_in_session_order_valid_until_same_day_close() -> None:
    from src import orchestrator

    placed = datetime(2030, 1, 7, 4, 0, tzinfo=UTC)  # 09:30 IST Monday
    assert orchestrator._amo_valid_until(placed) == datetime(2030, 1, 7, 15, 30, tzinfo=_IST)


# ── Reseed: restore vs expire ──────────────────────────────────────────────────


@pytest.mark.asyncio  # type: ignore[misc]
async def test_restart_before_open_restores_order_into_paper_broker() -> None:
    from src import orchestrator

    paper = _paper()
    mgr = OrderLifecycleManager(paper, is_paper=True)
    pool = _FakePool([_row()])
    added = await orchestrator._reseed_pending_entries(
        mgr,
        pool,
        paper_mode=True,
        order_types=_ORDER_TYPES,
        now=datetime(2030, 1, 5, 14, 48, tzinfo=_IST),  # Saturday restart
    )

    assert added == 1
    assert pool.executed == []  # not expired
    status = await paper.get_order_status("PAPER-000777")
    assert status.status == "FILLED"  # ltp 99 <= limit 100 -> fills like a resting order
    rec = mgr._trades["TRD-TEST00000001"]
    assert rec.state == OrderState.OPEN


@pytest.mark.asyncio  # type: ignore[misc]
async def test_unfilled_after_valid_session_close_is_expired() -> None:
    from src import orchestrator

    paper = _paper(ltp=110.0)
    mgr = OrderLifecycleManager(paper, is_paper=True)
    pool = _FakePool([_row()])
    added = await orchestrator._reseed_pending_entries(
        mgr,
        pool,
        paper_mode=True,
        order_types=_ORDER_TYPES,
        now=datetime(2030, 1, 7, 16, 0, tzinfo=_IST),  # after Monday close
    )

    assert added == 0
    assert "TRD-TEST00000001" not in mgr.pending_entry_ids()
    assert len(pool.executed) == 1
    query, args = pool.executed[0]
    assert "AMO_EXPIRED_UNFILLED" in query and "fill_price IS NULL" in query
    assert args == ("TRD-TEST00000001",)


@pytest.mark.asyncio  # type: ignore[misc]
async def test_tracked_order_expires_on_reconciliation_cycle() -> None:
    """No restart: the reconciliation-cycle reseed must still expire it after close."""
    from src import orchestrator

    paper = _paper(ltp=110.0)
    mgr = OrderLifecycleManager(paper, is_paper=True)
    pool = _FakePool([_row()])
    await orchestrator._reseed_pending_entries(
        mgr, pool, True, _ORDER_TYPES, now=datetime(2030, 1, 6, 10, 0, tzinfo=_IST)
    )
    assert "TRD-TEST00000001" in mgr.pending_entry_ids()

    await orchestrator._reseed_pending_entries(
        mgr, pool, True, _ORDER_TYPES, now=datetime(2030, 1, 7, 15, 31, tzinfo=_IST)
    )
    assert "TRD-TEST00000001" not in mgr.pending_entry_ids()
    assert mgr._trades["TRD-TEST00000001"].state == OrderState.CANCELLED
    assert (await paper.get_order_status("PAPER-000777")).status == "CANCELLED"
    assert len(pool.executed) == 1


@pytest.mark.asyncio  # type: ignore[misc]
async def test_any_swing_strategy_restored_after_restart() -> None:
    """earlier: widened from flat_resistance_breakout to every paper CNC entry."""
    from src import orchestrator

    paper = _paper()
    mgr = OrderLifecycleManager(paper, is_paper=True)
    pool = _FakePool([_row(strategy_name="some_other_swing_strategy")])
    added = await orchestrator._reseed_pending_entries(
        mgr, pool, True, _ORDER_TYPES, now=datetime(2030, 1, 5, 14, 48, tzinfo=_IST)
    )

    assert added == 1
    assert pool.executed == []
    assert (await paper.get_order_status("PAPER-000777")).status == "FILLED"


@pytest.mark.asyncio  # type: ignore[misc]
async def test_any_swing_strategy_expired_after_valid_session() -> None:
    from src import orchestrator

    paper = _paper(ltp=110.0)
    mgr = OrderLifecycleManager(paper, is_paper=True)
    pool = _FakePool([_row(strategy_name="some_other_swing_strategy")])
    added = await orchestrator._reseed_pending_entries(
        mgr, pool, True, _ORDER_TYPES, now=datetime(2030, 1, 7, 16, 0, tzinfo=_IST)
    )

    assert added == 0
    assert len(pool.executed) == 1
    assert "AMO_EXPIRED_UNFILLED" in pool.executed[0][0]


@pytest.mark.asyncio  # type: ignore[misc]
async def test_intraday_mis_row_untouched() -> None:
    from src import orchestrator

    paper = _paper()
    mgr = OrderLifecycleManager(paper, is_paper=True)
    pool = _FakePool([_row(product="MIS", strategy_name="some_intraday_strategy")])
    added = await orchestrator._reseed_pending_entries(
        mgr, pool, True, _ORDER_TYPES, now=datetime(2030, 1, 8, 16, 0, tzinfo=_IST)
    )

    assert added == 1  # reseeded exactly as before
    assert pool.executed == []  # never expired by the AMO rule
    with pytest.raises(KeyError):
        await paper.get_order_status("PAPER-000777")  # not restored into the broker


def test_migration_100_sweep_skips_every_paper_cnc_row() -> None:
    from pathlib import Path

    sql = (
        Path(__file__).resolve().parents[2]
        / "migrations"
        / "100_stale_sweep_skip_all_paper_swing_amo.sql"
    ).read_text()
    assert "NOT IN ('CNC', 'DELIVERY')" in sql
    assert "strategy_name" not in sql.split("CREATE OR REPLACE FUNCTION", 1)[1]


# ── Paper adapter ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio  # type: ignore[misc]
async def test_new_order_ids_skip_restored_ids() -> None:
    import src.brokers.adapters.paper.adapter as mod

    paper = _paper()
    req = OrderRequest(
        symbol="TESTSYM",
        exchange="NSE",
        direction="BUY",
        quantity=1,
        order_type="LIMIT",
        product="CNC",
        validity="DAY",
        agent_trade_id="AT1",
        signal_id="S1",
        price=100.0,
    )
    nxt = int(paper._next_order_id().split("-")[1]) + 1
    restored_id = f"{mod._ORDER_ID_PREFIX}-{nxt:06d}"
    assert paper.restore_resting_order(restored_id, req, None) is True
    assert paper.restore_resting_order(restored_id, req, None) is False
    assert paper._next_order_id() != restored_id


# ── G9 prompt ──────────────────────────────────────────────────────────────────


def test_prompt_shows_exit_plan_and_hides_placeholder_target() -> None:
    from src.llm.trade_evaluator import _build_prompt
    from src.orchestrator import _G9_TRAIL_ONLY_EXIT_PLANS

    plan = _G9_TRAIL_ONLY_EXIT_PLANS["flat_resistance_breakout"]
    prompt = _build_prompt({"symbol": "X", "target_pct": None, "exit_plan": plan})
    assert "exit_plan: " + plan in prompt
    assert "target_pct" not in prompt
    assert "exit_plan" not in _build_prompt({"symbol": "X", "target_pct": 12.0})


# ── Reseed keeps the approved risk cap ────────────────────────────


@pytest.mark.asyncio  # type: ignore[misc]
async def test_reseed_keeps_approved_risk_so_fill_does_not_tighten_stop() -> None:
    """A restored AMO must carry the risk CRM approved (entry-to-initial-stop x qty).

    Without it the post-fill reanchor fell back to the smaller fixed operator cap and
    moved a correctly-sized stop up at a zero-slippage fill.
    """
    from src import orchestrator
    from src.execution.post_fill_risk import reanchor_protection

    # Operator cap 20 < approved risk (100-95) x 10 = 50.
    mgr = OrderLifecycleManager(_paper(ltp=110.0), is_paper=True, max_risk_rupees=20.0)
    await orchestrator._reseed_pending_entries(
        mgr,
        _FakePool([_row()]),
        paper_mode=True,
        order_types=_ORDER_TYPES,
        now=datetime(2030, 1, 5, 14, 48, tzinfo=_IST),
    )
    rec = mgr._trades["TRD-TEST00000001"]
    assert rec.max_risk_rupees == pytest.approx(50.0)

    ra = reanchor_protection(
        fill_price=100.0,
        signal_entry=rec.entry_price,
        signal_sl=rec.sl_price,
        signal_target=rec.target_price,
        direction="long",
        quantity=10,
        max_risk_rupees=rec.max_risk_rupees or mgr._max_risk,
    )
    assert ra.sl == pytest.approx(95.0)
    assert ra.cap_breached is False


@pytest.mark.asyncio  # type: ignore[misc]
async def test_reseed_without_initial_sl_leaves_cap_to_operator_fallback() -> None:
    from src import orchestrator

    mgr = OrderLifecycleManager(_paper(ltp=110.0), is_paper=True, max_risk_rupees=20.0)
    await orchestrator._reseed_pending_entries(
        mgr,
        _FakePool([_row(initial_sl=None)]),
        paper_mode=True,
        order_types=_ORDER_TYPES,
        now=datetime(2030, 1, 5, 14, 48, tzinfo=_IST),
    )
    assert mgr._trades["TRD-TEST00000001"].max_risk_rupees == 0.0
