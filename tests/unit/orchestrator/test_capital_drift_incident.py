"""CAPITAL_DRIFT incident writes use the real SupervisorRepository.open_incident signature."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from src.orchestrator import (
    _equity_loop,
    _record_capital_drift_incident,
    _resolve_capital_drift_incident,
)


class _RealSignatureRepo:
    def __init__(self) -> None:
        self.opened: list[dict[str, str]] = []
        self.resolved: list[str] = []

    async def open_incident(
        self,
        dedup_key: str,
        invariant_id: str,
        severity: str,
        message: str,
        remediation_hint: str = "",
    ) -> int:
        self.opened.append(
            dict(
                dedup_key=dedup_key,
                invariant_id=invariant_id,
                severity=severity,
                message=message,
            )
        )
        return 1

    async def resolve_incident(self, dedup_key: str, auto_fix: str | None = None) -> None:
        self.resolved.append(dedup_key)


class _RaisingRepo:
    async def open_incident(self, *a: object, **k: object) -> int:
        raise RuntimeError("db down")

    async def resolve_incident(self, *a: object, **k: object) -> None:
        raise RuntimeError("db down")


async def test_critical_drift_opens_critical_incident() -> None:
    repo = _RealSignatureRepo()
    await _record_capital_drift_incident(repo, True, "drift 12% TESTSYM")
    assert repo.opened == [
        dict(
            dedup_key="capital_drift",
            invariant_id="CAPITAL_DRIFT",
            severity="CRITICAL",
            message="drift 12% TESTSYM",
        )
    ]


async def test_reconcile_drift_opens_warning_incident() -> None:
    repo = _RealSignatureRepo()
    await _record_capital_drift_incident(repo, False, "drift 3%")
    assert repo.opened[0]["severity"] == "WARNING"
    assert repo.opened[0]["dedup_key"] == "capital_drift"


async def test_drift_write_failure_is_swallowed() -> None:
    await _record_capital_drift_incident(_RaisingRepo(), True, "x")
    await _resolve_capital_drift_incident(_RaisingRepo())


async def test_drift_back_to_ok_resolves_incident() -> None:
    repo = _RealSignatureRepo()
    await _resolve_capital_drift_incident(repo)
    assert repo.resolved == ["capital_drift"]


async def _run_ticks(
    monkeypatch: pytest.MonkeyPatch, repo: Any, equities: list[tuple[float, float]]
) -> None:
    """Drive _equity_loop once per (broker_equity, db_equity) pair, then stop."""
    import src.risk.budget as _budget

    monkeypatch.setattr(_budget, "set_current_equity", lambda *a, **k: None)
    ticks = iter(equities)
    shared: dict[str, Any] = {"supervisor_repo": repo}
    stop = asyncio.Event()
    state: dict[str, Any] = {}

    async def _get_margins() -> Any:
        broker_eq, db_eq = next(ticks)
        shared["current_equity"] = db_eq
        return SimpleNamespace(equity=broker_eq, available_cash=broker_eq, used_margin=0.0)

    async def _fake_sleep(_s: float) -> None:
        state["n"] = state.get("n", 0) + 1
        if state["n"] >= len(equities):
            stop.set()

    monkeypatch.setattr("src.orchestrator.asyncio.sleep", _fake_sleep)
    await _equity_loop(SimpleNamespace(get_margins=_get_margins), shared, None, stop)


async def test_first_ok_tick_after_boot_resolves_stale_open_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _RealSignatureRepo()
    await _run_ticks(monkeypatch, repo, [(100_000.0, 100_000.0), (100_000.0, 100_000.0)])
    assert repo.opened == []
    assert repo.resolved == ["capital_drift"]  # one resolve only, not one per tick


async def test_critical_then_ok_opens_then_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _RealSignatureRepo()
    await _run_ticks(monkeypatch, repo, [(100_000.0, 80_000.0), (100_000.0, 100_000.0)])
    assert [o["severity"] for o in repo.opened] == ["CRITICAL"]
    assert repo.resolved == ["capital_drift"]


class _HangingRepo:
    async def open_incident(self, *a: object, **k: object) -> int:
        await asyncio.Event().wait()
        return 1

    async def resolve_incident(self, *a: object, **k: object) -> None:
        await asyncio.Event().wait()


async def test_hanging_incident_write_is_bounded_and_swallowed(monkeypatch) -> None:
    import src.orchestrator as orch

    monkeypatch.setattr(orch, "_DRIFT_INCIDENT_TIMEOUT_S", 0.05)
    await asyncio.wait_for(_record_capital_drift_incident(_HangingRepo(), True, "x"), 2)
    await asyncio.wait_for(_resolve_capital_drift_incident(_HangingRepo()), 2)


async def test_equity_update_happens_while_the_incident_write_hangs(monkeypatch) -> None:
    import src.orchestrator as orch
    from src.risk import budget

    monkeypatch.setattr(orch, "_DRIFT_INCIDENT_TIMEOUT_S", 0.05)
    seen: list[float] = []
    monkeypatch.setattr(budget, "set_current_equity", seen.append)

    class _Broker:
        async def get_margins(self) -> Any:
            return SimpleNamespace(equity=123456.0, available_cash=100000.0, used_margin=1.0)

    shared: dict[str, Any] = {"current_equity": 123456.0, "supervisor_repo": _HangingRepo()}
    stop = asyncio.Event()
    task = asyncio.create_task(_equity_loop(_Broker(), shared, None, stop))
    try:
        for _ in range(100):  # boot tick resolves the old incident: that write hangs
            if seen:
                break
            await asyncio.sleep(0.02)
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert seen == [123456.0]
    assert shared["available_cash"] == 100000.0
