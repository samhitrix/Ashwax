"""TickIngester.start: a broker without a tick-callback feed must not crash the loop."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import MagicMock

from src.ingestion.tick_ingester import TickIngester


class _TokensOnlyBroker:
    """Like the Kite, Angel and paper adapters: subscribe_ticks(tokens) only."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def subscribe_ticks(self, tokens: list[str]) -> None:
        self.calls.append(tokens)


class _CallbackBroker:
    """Like the Flattrade adapter: subscribe_ticks(tokens, on_tick)."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def subscribe_ticks(self, tokens: list[str], on_tick: Any = None) -> None:
        self.calls.append((tokens, on_tick))


def _ingester(broker: Any) -> tuple[TickIngester, MagicMock]:
    registry = MagicMock()
    ing = TickIngester(
        broker=broker,
        tick_block=MagicMock(),
        candle_block=MagicMock(),
        orb_block=MagicMock(),
        registry=registry,
        trigger_queue=asyncio.Queue(),
    )
    return ing, registry


async def test_tokens_only_broker_logs_a_warning_and_does_not_raise(caplog) -> None:
    broker = _TokensOnlyBroker()
    ing, registry = _ingester(broker)

    with caplog.at_level(logging.WARNING):
        await ing.start(["NSE:FAKEA", "NSE:FAKEB"])

    assert broker.calls == []
    assert "tick_ingester_no_tick_feed" in caplog.text
    assert "_TokensOnlyBroker" in caplog.text
    assert registry.register.call_count == 2


async def test_callback_broker_still_gets_the_callback() -> None:
    broker = _CallbackBroker()
    ing, _ = _ingester(broker)

    await ing.start(["NSE:FAKEA"])

    assert broker.calls == [(["NSE:FAKEA"], ing._on_tick)]
