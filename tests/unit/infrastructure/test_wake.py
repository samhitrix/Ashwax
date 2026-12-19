"""WakeRegistry, the three token loops that sleep through it, and the loops that must not."""

from __future__ import annotations

import ast
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import src.orchestrator as orch_mod
from src.infrastructure import loop_watch
from src.infrastructure.wake import WakeRegistry, wake_sleep

_ORCH_TREE = ast.parse(Path(orch_mod.__file__).read_text(encoding="utf-8"))


def _registry() -> WakeRegistry:
    return WakeRegistry(is_running=lambda _name: True)


async def _timed(reg: WakeRegistry, seconds: float, stop: asyncio.Event) -> float:
    t0 = time.monotonic()
    await asyncio.wait_for(reg.sleep("FAKE_loop", seconds, stop), 5.0)
    return time.monotonic() - t0


# ---- WakeRegistry ---------------------------------------------------------------------------


async def test_sleeps_the_full_time_when_nothing_wakes_it() -> None:
    assert await _timed(_registry(), 0.3, asyncio.Event()) >= 0.27


async def test_returns_early_on_wake() -> None:
    reg = _registry()
    asyncio.get_running_loop().call_later(0.05, reg.wake, "FAKE_loop")
    assert await _timed(reg, 3.0, asyncio.Event()) < 1.5


async def test_returns_early_on_stop() -> None:
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.05, stop.set)
    assert await _timed(_registry(), 3.0, stop) < 1.5


async def test_a_wake_before_the_sleep_starts_is_not_lost() -> None:
    reg = _registry()
    assert reg.wake("FAKE_loop") is True
    assert await _timed(reg, 3.0, asyncio.Event()) < 1.5


async def test_a_wake_gives_one_early_pass_only() -> None:
    reg = _registry()
    reg.wake("FAKE_loop")
    reg.wake("FAKE_loop")
    await _timed(reg, 3.0, asyncio.Event())
    assert not reg.event("FAKE_loop").is_set()
    assert await _timed(reg, 0.3, asyncio.Event()) >= 0.27


async def test_a_wake_for_one_loop_does_not_wake_another() -> None:
    reg = _registry()
    reg.wake("FAKE_other")
    assert await _timed(reg, 0.3, asyncio.Event()) >= 0.27


async def test_cancellation_propagates() -> None:
    reg = _registry()
    task = asyncio.create_task(reg.sleep("FAKE_loop", 30.0, asyncio.Event()))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_a_loop_that_is_not_running_is_not_woken() -> None:
    reg = WakeRegistry(is_running=lambda _name: False)
    assert reg.wake("FAKE_loop") is False
    assert not reg.event("FAKE_loop").is_set()


async def test_default_running_test_is_loop_watch() -> None:
    loop_watch._reset_for_testing()
    reg = WakeRegistry()
    seen: list[bool] = []

    async def _loop() -> None:
        seen.append(reg.wake("FAKE_loop"))

    try:
        assert reg.wake("FAKE_loop") is False  # never started
        await loop_watch.watched("FAKE_loop", _loop())
        assert seen == [True]  # running
        assert reg.wake("FAKE_loop") is False  # exited
    finally:
        loop_watch._reset_for_testing()


async def test_without_a_registry_it_is_a_plain_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []

    async def _sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    await wake_sleep({}, "FAKE_loop", 123.0, asyncio.Event())
    assert slept == [123.0]


# ---- the loops keep their interval -----------------------------------------------------


class _SpyWake:
    """Stands in for the registry: records each sleep and ends the loop."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, float]] = []

    async def sleep(self, name: str, seconds: float, stop: asyncio.Event) -> None:
        self.calls.append((name, seconds))
        stop.set()


class _Broker:
    def set_access_token(self, _token: str) -> None:
        pass


@pytest.fixture(autouse=True)
def _no_login_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.infrastructure import login_alerts

    monkeypatch.setattr(login_alerts, "report_login", lambda *_a, **_k: None)


async def test_kite_loop_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.brokers import kite_auth

    monkeypatch.setenv("KITE_API_KEY", "fake-key")
    monkeypatch.setattr(kite_auth, "is_token_valid", lambda *_a: True)
    spy = _SpyWake()
    shared = {"kite_brokers": [_Broker()], "wake": spy}
    await asyncio.wait_for(orch_mod._kite_token_refresh_loop(shared, asyncio.Event()), 5.0)
    assert spy.calls == [("_kite_token_refresh_loop", 300.0)]


async def test_angel_loop_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.brokers import angel_one_auth

    monkeypatch.setattr(angel_one_auth, "auto_refresh", lambda: "FAKETOKEN")
    spy = _SpyWake()
    shared = {"angel_brokers": [_Broker()], "wake": spy}
    await asyncio.wait_for(orch_mod._angel_token_refresh_loop(shared, asyncio.Event()), 5.0)
    assert spy.calls == [("_angel_token_refresh_loop", 1800.0)]


async def test_flattrade_loop_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.brokers import flattrade_auth, routing

    monkeypatch.setattr(flattrade_auth, "auto_refresh", lambda: "FAKETOKEN")
    monkeypatch.setattr(routing, "broker_is_configured", lambda *_a: True)
    spy = _SpyWake()
    shared = {"flattrade_token_targets": [lambda _t: None], "wake": spy}
    await asyncio.wait_for(orch_mod._flattrade_token_refresh_loop(shared, asyncio.Event()), 5.0)
    assert spy.calls == [("_flattrade_token_refresh_loop", 300.0)]


def _plain_asyncio(slept: list[float], stop: asyncio.Event) -> SimpleNamespace:
    async def _sleep(seconds: float) -> None:
        slept.append(seconds)
        stop.set()

    return SimpleNamespace(sleep=_sleep)


async def test_ohlcv_loop_is_not_wakeable(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = asyncio.Event()
    slept: list[float] = []
    monkeypatch.setattr(orch_mod, "_INGEST_TFS", [])
    monkeypatch.setattr(orch_mod, "_seconds_to_next_bar", lambda *_a, **_k: 187.5)
    monkeypatch.setattr(orch_mod, "asyncio", _plain_asyncio(slept, stop))
    spy = _SpyWake()
    await orch_mod._ohlcv_intraday_loop(None, {"wake": spy}, stop)
    assert slept == [187.5]
    assert spy.calls == []


async def test_reconciliation_loop_is_not_wakeable() -> None:
    # A closure inside _run: compile just that function and give it the names it closes over.
    fn = next(
        n
        for n in ast.walk(_ORCH_TREE)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_reconciliation_loop"
    )
    stop = asyncio.Event()
    slept: list[float] = []
    spy = _SpyWake()
    ns: dict[str, Any] = {
        **vars(orch_mod),
        "asyncio": _plain_asyncio(slept, stop),
        "_state": {"db_pool": None, "wake": spy},
        "stop": stop,
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<recon>", "exec"), ns)  # noqa: S102
    await ns["_reconciliation_loop"]()
    assert slept == [30.0]
    assert spy.calls == []


async def test_a_wake_gives_a_real_loop_one_early_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.brokers import angel_one_auth

    passes: list[float] = []

    def _refresh() -> str:
        passes.append(time.monotonic())
        return "FAKETOKEN"

    monkeypatch.setattr(angel_one_auth, "auto_refresh", _refresh)
    reg = _registry()
    stop = asyncio.Event()
    shared = {"angel_brokers": [_Broker()], "wake": reg}
    task = asyncio.create_task(orch_mod._angel_token_refresh_loop(shared, stop))
    try:
        await asyncio.sleep(0.3)
        assert len(passes) == 1
        reg.wake("_angel_token_refresh_loop")
        await asyncio.sleep(0.5)
        assert len(passes) == 2  # one early pass, then back on the 1800 s interval
    finally:
        stop.set()
        await asyncio.wait_for(task, 5.0)
