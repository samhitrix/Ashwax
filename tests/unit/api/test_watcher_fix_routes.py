"""Dashboard API: "Fix now" and the fix-request list. The DB is a fake pool; values are made up."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from src.api import server
from src.watcher.config import FixConfig, load_watcher_config

ON = {"mode": "fix", "fix_on:token_check_now": "1"}


class _Pool:
    """One fake incident (id 41), watcher_state in a dict, fix requests in a list."""

    def __init__(self) -> None:
        self.check_id = "logs.broker_auth"
        self.state: dict[str, str] = dict(ON)
        self.is_open = True
        self.tries = 0
        self.busy = False
        self.inserted: list[tuple[Any, ...]] = []
        self.fail: Exception | None = None
        self.rows: list[dict[str, Any]] = []
        self.limit: int | None = None

    def _go(self) -> None:
        if self.fail is not None:
            raise self.fail

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql: str, *args: Any) -> None:
        self._go()
        assert "pg_advisory_xact_lock" in sql

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self._go()
        if args[0] != 41:
            return None
        if "AS is_open" in sql:
            return {"is_open": self.is_open, "tries": self.tries, "busy": self.busy}
        return {"invariant_id": self.check_id}

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self._go()
        if "INSERT INTO watcher_fix_requests" in sql:
            self.inserted.append(args)
            return 7
        assert "FROM watcher_state" in sql
        return self.state.get(args[0])

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self._go()
        assert "FROM watcher_fix_requests" in sql
        self.limit = args[0]
        return self.rows


@pytest.fixture
def pool(monkeypatch) -> _Pool:
    p = _Pool()
    monkeypatch.setattr(server, "_db_pool", p)
    _fix(monkeypatch, enabled=True)
    return p


def _fix(monkeypatch, *, watcher_enabled: bool = True, **kw: Any) -> None:
    c = replace(load_watcher_config(), enabled=watcher_enabled, fix=FixConfig(**kw))
    monkeypatch.setattr(server, "_watcher_cfg", lambda: c)


async def _refused(incident_id: int = 41) -> HTTPException:
    with pytest.raises(HTTPException) as ei:
        await server.post_watcher_incident_fix(incident_id)
    return ei.value


@pytest.mark.asyncio
async def test_fix_now_inserts_one_dashboard_request(pool) -> None:
    out = await server.post_watcher_incident_fix(41)
    assert out == {"id": 7, "incidentId": 41, "action": "token_check_now", "status": "PENDING"}
    assert [a[:3] for a in pool.inserted] == [(41, "token_check_now", "dashboard")]
    assert pool.inserted[0][3].tzinfo is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("incident_id", [999, 0, -1, 2**63])
async def test_unknown_id_is_404(pool, incident_id: int) -> None:
    assert (await _refused(incident_id)).status_code == 404
    assert pool.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "check_id",
    [
        "orders.no_stop",
        "money.pnl_mismatch",
        "money.recon_stale_or_gaps",
        "live.candles_stale",
        "live.loop_stale",
    ],
)
async def test_check_without_an_action_is_422(pool, check_id: str) -> None:
    pool.check_id = check_id
    assert (await _refused()).status_code == 422
    assert pool.inserted == []


@pytest.mark.asyncio
async def test_config_gate_closed_is_403_with_the_reason(pool, monkeypatch) -> None:
    _fix(monkeypatch, enabled=False)
    e = await _refused()
    assert e.status_code == 403 and "fix.enabled" in e.detail
    assert pool.inserted == []


@pytest.mark.asyncio
async def test_unreadable_config_is_403(pool, monkeypatch) -> None:
    def broken() -> Any:
        raise ValueError("made-up parse error")

    monkeypatch.setattr(server, "_watcher_cfg", broken)
    assert (await _refused()).status_code == 403
    assert pool.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "alert", "FIX"])
async def test_mode_gate_closed_is_403_with_the_reason(pool, mode: str | None) -> None:
    pool.state.pop("mode")
    if mode is not None:
        pool.state["mode"] = mode
    e = await _refused()
    assert e.status_code == 403 and "alert mode" in e.detail
    assert pool.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "0", "true"])
async def test_switch_gate_closed_is_403_with_the_reason(pool, value: str | None) -> None:
    pool.state.pop("fix_on:token_check_now")
    if value is not None:
        pool.state["fix_on:token_check_now"] = value
    e = await _refused()
    assert e.status_code == 403 and "Check the broker login now" in e.detail and "off" in e.detail
    assert pool.inserted == []


@pytest.mark.asyncio
async def test_daily_tries_used_is_409(pool) -> None:
    pool.tries = 2
    e = await _refused()
    assert e.status_code == 409 and "tries" in e.detail
    assert pool.inserted == []


@pytest.mark.asyncio
async def test_tries_are_capped_at_five_whatever_the_config_says(pool, monkeypatch) -> None:
    _fix(monkeypatch, enabled=True, max_tries_per_day=50)
    pool.tries = 5
    assert (await _refused()).status_code == 409


@pytest.mark.asyncio
async def test_a_request_already_waiting_is_409(pool) -> None:
    pool.busy = True
    e = await _refused()
    assert e.status_code == 409 and "already" in e.detail
    assert pool.inserted == []


@pytest.mark.asyncio
async def test_muted_or_resolved_incident_is_409(pool) -> None:
    pool.is_open = False
    e = await _refused()
    assert e.status_code == 409 and "not open" in e.detail
    assert pool.inserted == []


@pytest.mark.asyncio
async def test_db_error_is_503_without_the_error_text(pool) -> None:
    pool.fail = RuntimeError("made-up secret dsn")
    resp = await server.post_watcher_incident_fix(41)
    assert resp.status_code == 503 and b"secret" not in resp.body


@pytest.mark.asyncio
async def test_no_pool_is_503(monkeypatch) -> None:
    monkeypatch.setattr(server, "_db_pool", None)
    assert (await server.post_watcher_incident_fix(41)).status_code == 503
    assert (await server.get_watcher_fix_requests()).status_code == 503


@pytest.mark.asyncio
async def test_list_shape(pool) -> None:
    t = datetime(2031, 3, 4, 5, 30, tzinfo=UTC)
    pool.rows = [
        {
            "id": 7,
            "incident_id": 41,
            "action": "token_check_now",
            "requested_by": "dashboard",
            "status": "DONE",
            "created_at": t,
            "finished_at": t,
            "result": "made-up result",
            "outcome_notified_at": None,
        }
    ]
    assert await server.get_watcher_fix_requests() == [
        {
            "id": 7,
            "incidentId": 41,
            "action": "token_check_now",
            "requestedBy": "dashboard",
            "status": "DONE",
            "createdAt": t.isoformat(),
            "finishedAt": t.isoformat(),
            "result": "made-up result",
            "outcomeNotifiedAt": None,
        }
    ]
    assert pool.limit == 20


@pytest.mark.asyncio
async def test_list_db_error_is_503(pool) -> None:
    pool.fail = RuntimeError("boom")
    assert (await server.get_watcher_fix_requests()).status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, 201])
async def test_list_limit_out_of_range_is_422(pool, limit: int) -> None:
    with pytest.raises(HTTPException) as ei:
        await server.get_watcher_fix_requests(limit)
    assert ei.value.status_code == 422


def test_routes_are_wired(pool) -> None:
    client = TestClient(server.app, base_url="http://localhost")
    assert client.get("/api/watcher/fix_requests?limit=20").status_code == 200
    resp = client.post("/api/watcher/incidents/999/fix")
    assert resp.status_code == 404 and json.loads(resp.content)["detail"]


@pytest.mark.asyncio
async def test_fix_now_refused_when_the_watcher_itself_is_switched_off(pool, monkeypatch) -> None:
    _fix(monkeypatch, watcher_enabled=False, enabled=True)
    exc = await _refused()
    assert exc.status_code == 403
    assert "switched off" in exc.detail and "enabled is false" in exc.detail
    assert pool.inserted == []
