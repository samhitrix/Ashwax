"""Seller desk shared-risk ceiling: counts MAX LOSS (not broker margin), shrinks lots to fit the room
left, and says "entered" / "not entered" only after the order outcome is known (operator decision).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from src.options.seller_desk import OpenPosition, estimate_economics
from src.risk import budget as budget_module

from tests.unit.options.test_seller_desk import (
    _APPROVE_ALL_CRM,
    _DUMMY_CTX,
    _IST,
    _TODAY,
    _BlockAllCRM,
    _desk,
    _FakeRepo,
    _open_pos,
    _rich_chain,
)

_CHAIN = _rich_chain()
_CALENDAR = {"NIFTY": [_CHAIN.expiry.date() + timedelta(days=i) for i in range(-2, 3)]}


@pytest.fixture(autouse=True)
def _equity() -> Iterator[None]:
    budget_module._current_equity = (
        100_000_000.0  # ceiling far above anything unless a test lowers it
    )
    try:
        yield
    finally:
        budget_module._current_equity = None


def _set_ceiling(rupees: float) -> None:
    pct_of_one = budget_module.get_budget().options.max_share_of_shared_risk_rupees(1.0)
    budget_module._current_equity = rupees / pct_of_one


@pytest.fixture()
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    raised: list[str] = []
    monkeypatch.setattr(
        "src.infrastructure.operator_alerts.raise_alert",
        lambda msg, **k: raised.append(msg) or True,
    )
    return raised


async def _cycle(desk: Any, crm: Any = _APPROVE_ALL_CRM) -> OpenPosition | None:
    return await desk.run_cycle(
        "NSE:NIFTY",
        regime="HIGH_VOL_RANGE_BOUND",
        ivr=65.0,
        term_structure="contango",
        today=_TODAY,
        now=datetime.now(_IST),
        expiry_calendar=_CALENDAR,
        available_margin=100_000_000.0,
        crm=crm,
        crm_ctx=_DUMMY_CTX,
    )


def _lots(pos: OpenPosition) -> int:
    return pos.income_legs[0].lots


def _max_loss(pos: OpenPosition) -> float:
    return estimate_economics(
        pos.strategy_type,
        pos.protection_legs,
        pos.income_legs,
        pos.income_legs[0].lot_size,
        _lots(pos),
    )[0]


async def _unconstrained() -> OpenPosition:
    desk, _ = _desk(_CHAIN)
    pos = await _cycle(desk)
    assert pos is not None and _lots(pos) >= 3, "fixture must size at least 3 lots to shrink from"
    return pos


def test_ceiling_counts_max_loss_not_broker_margin() -> None:
    desk, _ = _desk(_CHAIN)
    pos = _open_pos(_CHAIN, margin=250_000.0)
    pos.max_loss = 18_000.0
    desk.positions[pos.position_id] = pos
    _set_ceiling(120_000.0)
    assert desk.shared_risk_ceiling_reason(18_000.0) is None
    reason = desk.shared_risk_ceiling_reason(103_000.0)  # 121,000 > 120,000
    assert reason is not None and "open=Rs18000" in reason


def test_ceiling_falls_back_to_margin_when_max_loss_is_unknown() -> None:
    desk, _ = _desk(_CHAIN)
    pos = _open_pos(_CHAIN, margin=250_000.0)
    desk.positions[pos.position_id] = pos
    _set_ceiling(120_000.0)
    assert desk.shared_risk_ceiling_reason(1.0) is not None  # fail closed, never counted as zero


def test_ceiling_counts_the_wider_loss_of_a_rolled_position() -> None:
    desk, _ = _desk(_CHAIN)
    pos = _open_pos(_CHAIN)
    real = _max_loss(pos)
    pos.max_loss = real / 2  # entry figure; the legs now carry more risk
    pos.adjustments_made = 1
    desk.positions[pos.position_id] = pos
    _set_ceiling(real)
    assert desk.shared_risk_ceiling_reason(1.0) is not None


async def test_entry_records_the_max_loss_and_restart_restores_it() -> None:
    repo = _FakeRepo()
    desk, _ = _desk(_CHAIN, repo=repo)
    pos = await _cycle(desk)
    assert pos is not None
    assert pos.max_loss == pytest.approx(_max_loss(pos))
    row = {
        "position_id": "OPT-R",
        "underlying": "NSE:NIFTY",
        "strategy_type": "bull_put_spread",
        "legs": {"protection": [], "income": []},
        "net_credit": 100.0,
        "entry_margin": 250_000.0,
        "max_loss": 7_500.0,
        "expiry": _TODAY + timedelta(days=30),
        "opened_at": datetime.now(_IST),
        "is_paper": True,
    }
    restored, _ = _desk(_CHAIN, repo=_FakeRepo(open_rows=[row]))
    await restored.restore_positions()
    assert restored.positions["OPT-R"].max_loss == 7_500.0


async def test_lots_shrink_to_fit_the_shared_risk_room(alerts: list[str]) -> None:
    full = await _unconstrained()
    per_lot = full.max_loss / _lots(full)
    desk, executor = _desk(_CHAIN)
    _set_ceiling(per_lot * (_lots(full) - 0.5))
    pos = await _cycle(desk)
    assert pos is not None
    assert _lots(pos) == _lots(full) - 1
    assert all(leg.lots == _lots(pos) for leg in executor.executed[0][0] + executor.executed[0][1])
    assert pos.max_loss == pytest.approx(per_lot * _lots(pos))
    assert any("entered" in m and "shared risk" in m for m in alerts)


async def test_no_order_when_not_even_the_minimum_lots_fit() -> None:
    full = await _unconstrained()
    desk, executor = _desk(_CHAIN)
    _set_ceiling(full.max_loss / _lots(full) * 1.5)  # room for 1 lot, desk minimum is 2
    desk._min_lots_for = lambda is_paper: 2  # type: ignore[method-assign]
    assert await _cycle(desk) is None
    assert executor.executed == []


async def test_a_refused_trade_says_not_entered_with_the_reason(alerts: list[str]) -> None:
    full = await _unconstrained()
    alerts.clear()
    desk, executor = _desk(_CHAIN)
    _set_ceiling(full.max_loss / _lots(full) * (_lots(full) - 0.5))  # shrinks, then CRM refuses
    assert await _cycle(desk, crm=_BlockAllCRM()) is None
    assert executor.executed == []
    assert len(alerts) == 1
    assert "not entered" in alerts[0] and "seller_desk_crm" in alerts[0]
    assert "sized" not in alerts[0]
