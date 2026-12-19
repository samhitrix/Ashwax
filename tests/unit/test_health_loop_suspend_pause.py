"""_health_loop must pause a SUSPENDED strategy even when its incident is already OPEN.

open_incident raises UniqueViolationError on every re-score (and after a restart) because
uq_incidents_dedup_open allows one OPEN row per dedup_key. That exception used to skip the
paused_strategies.add() line, leaving a SUSPENDED strategy trading.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
import src.orchestrator as orch
from src.monitoring.strategy_health import HealthTier


class UniqueViolationError(Exception):
    """Stand-in with asyncpg's class name (the loop matches on the name)."""


class _RepoIncidentAlreadyOpen:
    def __init__(self) -> None:
        self.calls = 0

    async def open_incident(self, **_: Any) -> int:
        self.calls += 1
        raise UniqueViolationError("duplicate key value violates uq_incidents_dedup_open")

    async def resolve_incident(self, *_: Any, **__: Any) -> None:
        return None


class _RepoBroken(_RepoIncidentAlreadyOpen):
    async def open_incident(self, **_: Any) -> int:
        self.calls += 1
        raise RuntimeError("db down")


async def _run_one_pass(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, repo: Any) -> dict:
    async def _no_trades(*_: Any, **__: Any) -> list:
        return []

    monkeypatch.setattr(orch, "_fetch_closed_trades_from_db", _no_trades)
    monkeypatch.setattr(
        orch,
        "_effective_health",
        lambda *a, **k: (SimpleNamespace(tier=HealthTier.SUSPENDED, score=10.0), "test"),
    )
    monkeypatch.setattr(orch, "_LOGS", tmp_path)
    shared: dict[str, Any] = {"supervisor_repo": repo}
    compiled = [SimpleNamespace(spec=SimpleNamespace(meta=SimpleNamespace(name="strat_x")))]
    stop = asyncio.Event()
    task = asyncio.create_task(orch._health_loop(compiled, shared, stop))
    for _ in range(200):
        if repo.calls:
            break
        await asyncio.sleep(0.01)
    stop.set()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    return shared


@pytest.mark.asyncio
async def test_suspended_paused_when_incident_already_open(monkeypatch, tmp_path) -> None:
    repo = _RepoIncidentAlreadyOpen()
    shared = await _run_one_pass(monkeypatch, tmp_path, repo)
    assert repo.calls == 1
    assert "strat_x" in shared.get("paused_strategies", set())


@pytest.mark.asyncio
async def test_suspended_paused_even_when_incident_db_fails(monkeypatch, tmp_path) -> None:
    repo = _RepoBroken()
    shared = await _run_one_pass(monkeypatch, tmp_path, repo)
    assert "strat_x" in shared.get("paused_strategies", set())
