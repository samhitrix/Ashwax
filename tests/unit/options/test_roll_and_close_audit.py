"""A roll books the leg it bought back; paper closes pay slippage; live rows are never
auto-deleted."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from src.db.repositories.options import OptionsRepository
from src.options.options_leg_executor import OptionsLegExecutor
from src.options.seller_desk import SellerDesk

from tests.unit.options.test_leg_unsettled_orders import _Broker, _leg


async def test_roll_reports_the_exit_price_of_the_leg_it_closed() -> None:
    old, new = _leg(100, "SELL"), _leg(110, "SELL")
    ex = OptionsLegExecutor(_Broker(), poll_interval_seconds=0.001, fill_timeout_seconds=0.03)  # type: ignore[arg-type]
    assert await ex.roll_leg(old, new, "P1") is new
    assert ex.roll_exits == {old.tradingsymbol: 55.0}


async def test_paper_close_of_a_sold_leg_pays_above_the_mark() -> None:
    executor = MagicMock()
    executor.last_price = AsyncMock(return_value=100.0)
    leg = _leg(100, "SELL")
    await SellerDesk._hint_paper_close(MagicMock(), executor, leg, "STOP_LOSS")
    ((hinted,), _) = executor.hint_prices.call_args
    assert hinted[leg.tradingsymbol] > 100.0


async def test_live_duplicate_reconcile_deletes_nothing() -> None:
    pool = MagicMock()
    deleted = await OptionsRepository(pool).delete_duplicate_open_positions(
        is_paper=False, keep_per_underlying=1
    )
    assert deleted == []
    pool.acquire.assert_not_called()
