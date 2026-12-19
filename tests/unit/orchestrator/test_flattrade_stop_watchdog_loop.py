"""The orchestrator runs the Flattrade stop watchdog for a live Flattrade broker."""

from __future__ import annotations

import asyncio

import pytest
from src import orchestrator
from src.infrastructure import operator_alerts


class _Broker:
    def __init__(self, stop: asyncio.Event) -> None:
        self.stop, self.calls = stop, 0

    async def chase_triggered_stops(self) -> list[str]:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("one bad read must not end the watch")
        self.stop.set()
        return ["26101500000123"]


async def test_the_watchdog_survives_errors_and_alerts_on_a_stuck_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts: list[str] = []
    monkeypatch.setattr(operator_alerts, "raise_alert", lambda msg, **kw: alerts.append(msg))
    monkeypatch.setattr(orchestrator, "_FLATTRADE_STOP_WATCH_SECONDS", 0.001)
    stop = asyncio.Event()
    broker = _Broker(stop)
    await asyncio.wait_for(
        orchestrator._flattrade_stop_watchdog_loop({"flattrade_stop_watchers": [broker]}, stop),
        5,
    )
    assert broker.calls == 2
    assert "26101500000123" in alerts[0]


async def test_no_flattrade_broker_means_no_watch() -> None:
    await asyncio.wait_for(orchestrator._flattrade_stop_watchdog_loop({}, asyncio.Event()), 1)
