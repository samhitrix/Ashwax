"""Wakeable sleeps: an engine loop's normal pause, which a fix request may cut short once."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Any

from src.infrastructure import loop_watch


def _loop_is_running(name: str) -> bool:
    return any(s.loop_name == name and s.state == "RUNNING" for s in loop_watch.snapshot())


class WakeRegistry:
    """One event per loop name, on the engine's event loop."""

    def __init__(self, is_running: Callable[[str], bool] = _loop_is_running) -> None:
        self._events: dict[str, asyncio.Event] = {}
        self._is_running = is_running

    def event(self, name: str) -> asyncio.Event:
        """The wake event of loop ``name``, created on first use."""
        return self._events.setdefault(name, asyncio.Event())

    def wake(self, name: str) -> bool:
        """End loop ``name``'s current (or next) sleep. False if that loop is not running."""
        if not self._is_running(name):
            return False
        self.event(name).set()
        return True

    async def sleep(self, name: str, seconds: float, stop: asyncio.Event) -> None:
        """Sleep ``seconds``, returning early if ``name`` is woken or ``stop`` is set.

        The event is cleared on return, so any number of wakes buys one early pass.
        """
        ev = self.event(name)
        waiters = [asyncio.ensure_future(ev.wait()), asyncio.ensure_future(stop.wait())]
        try:
            await asyncio.wait(waiters, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()
            ev.clear()


async def wake_sleep(
    shared: Mapping[str, Any], name: str, seconds: float, stop: asyncio.Event
) -> None:
    """Sleep through ``shared["wake"]``; a plain ``asyncio.sleep`` when there is no registry."""
    registry = shared.get("wake")
    if registry is None:
        await asyncio.sleep(seconds)
    else:
        await registry.sleep(name, seconds, stop)
