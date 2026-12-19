"""One failing close must not stop the others; a leg closed elsewhere is not closed again
."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from src.options.seller_desk import SellerDesk

from tests.unit.options.test_desk_broker_executors import _capture_alerts


async def test_a_refused_close_alerts_and_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts = _capture_alerts(monkeypatch)
    desk = MagicMock()
    desk._close_position = AsyncMock(side_effect=RuntimeError("margin"))
    await SellerDesk._close_isolated(desk, "P1", reason="STOP")
    assert alerts


async def test_a_leg_already_closed_gets_no_second_order() -> None:
    desk = MagicMock()
    pos = SimpleNamespace(position_id="P1", income_legs=[], protection_legs=[], meta={})
    leg = SimpleNamespace(tradingsymbol="NFO:IDX100CE")
    sent = await SellerDesk._close_single_leg_locked(
        desk,
        pos,
        leg,
        ltp=10.0,
        now=datetime.now(ZoneInfo("Asia/Kolkata")),
        reason="STOP",
        trigger=None,
    )
    assert sent is True
    desk._executor_for_position.assert_not_called()
