"""/api/agent_status: report 'unknown' (503) on DB error, never a false STOPPED.

Root cause of the Active/Stopped badge flickering: the endpoint swallowed any DB
error and returned active:false (HTTP 200), so a momentarily-busy shared asyncpg
pool was reported as "engine stopped". active:false is reserved for a genuine
absence of heartbeats; transient errors must surface as 503 so the dashboard
keeps last-good instead of flapping.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from src.api import server


class _RowPool:
    def __init__(self, row):
        self._row = row

    async def fetchrow(self, _query, *_args):
        return self._row


class _FailPool:
    async def fetchrow(self, _query, *_args):
        raise RuntimeError("pool exhausted")


async def test_active_true_for_fresh_heartbeat(monkeypatch):
    monkeypatch.setattr(server, "_db_pool", _RowPool({"last_beat": datetime.now(UTC)}))
    out = await server.agent_status()
    assert out["active"] is True


async def test_active_false_for_stale_heartbeat(monkeypatch):
    old = datetime.now(UTC) - timedelta(seconds=120)
    monkeypatch.setattr(server, "_db_pool", _RowPool({"last_beat": old}))
    out = await server.agent_status()
    assert out["active"] is False


async def test_active_false_when_no_heartbeats(monkeypatch):
    """Empty heartbeats table = engine never started → genuine STOPPED, not 503."""
    monkeypatch.setattr(server, "_db_pool", _RowPool(None))
    out = await server.agent_status()
    assert out["active"] is False


async def test_db_error_raises_503_not_false(monkeypatch):
    """The flicker bug: a transient DB error must NOT be reported as active:false."""
    monkeypatch.setattr(server, "_db_pool", _FailPool())
    with pytest.raises(HTTPException) as exc:
        await server.agent_status()
    assert exc.value.status_code == 503


async def test_no_pool_raises_503(monkeypatch):
    monkeypatch.setattr(server, "_db_pool", None)
    with pytest.raises(HTTPException) as exc:
        await server.agent_status()
    assert exc.value.status_code == 503


# --- the watcher's own heartbeat row must never count as the engine's ---


class _Beats:
    """engine_heartbeats as a table. It honours only the exclusion the SQL itself asks for,
    so a query that forgets `engine_name <> 'watcher'` sees the watcher row."""

    def __init__(self, ages_s: dict[str, float]):
        now = datetime.now(UTC)
        self._rows = [
            {"engine_name": n, "pid": 1, "status": "ALIVE", "metadata": None,
             "last_beat": now - timedelta(seconds=a)}
            for n, a in ages_s.items()
        ]  # fmt: skip

    def _visible(self, query: str) -> list[dict]:
        rows = self._rows
        if "engine_name <> 'watcher'" in query:
            rows = [r for r in rows if r["engine_name"] != "watcher"]
        return rows

    async def fetchrow(self, query, *_args):
        rows = sorted(self._visible(query), key=lambda r: r["last_beat"], reverse=True)
        return rows[0] if rows else None

    async def fetch(self, query, *_args):
        return self._visible(query)


async def test_frozen_engine_is_not_hidden_by_a_beating_watcher(monkeypatch):
    monkeypatch.setattr(server, "_db_pool", _Beats({"orchestrator": 300.0, "watcher": 5.0}))
    out = await server.agent_status()
    assert out["active"] is False
    assert out["heartbeat_age_s"] == pytest.approx(300.0, abs=3.0)  # what the launcher acts on


async def test_fresh_engine_is_active_while_the_watcher_row_is_old(monkeypatch):
    monkeypatch.setattr(server, "_db_pool", _Beats({"orchestrator": 5.0, "watcher": 300.0}))
    out = await server.agent_status()
    assert out["active"] is True
    assert out["heartbeat_age_s"] == pytest.approx(5.0, abs=3.0)


async def test_only_a_watcher_row_means_no_engine_heartbeat(monkeypatch):
    monkeypatch.setattr(server, "_db_pool", _Beats({"watcher": 5.0}))
    out = await server.agent_status()
    assert out["active"] is False and "heartbeat_age_s" not in out


async def test_engine_lists_do_not_show_the_watcher_as_an_engine(monkeypatch):
    """/api/components and /api/process_health: the Watcher page already shows the watcher, and
    its row would read STOPPED whenever the watcher is off."""
    monkeypatch.setattr(server, "_db_pool", _Beats({"orchestrator": 5.0, "watcher": 5.0}))
    assert [r["name"] for r in await server._engine_heartbeats()] == ["orchestrator"]
    assert [r["name"] for r in await server.get_components()] == ["orchestrator"]
    assert [r["name"] for r in await server.get_process_health()] == ["orchestrator"]


# --- summary mode: per-strategy execution_mode overrides the segment default ---

import json  # noqa: E402

_ALL_PAPER = {"intraday": "PAPER", "swing": "PAPER", "options": "PAPER"}


def _write_cfg(tmp_path, monkeypatch, strategies, locked=False):
    (tmp_path / "strategies_registry.json").write_text(json.dumps({"strategies": strategies}))
    (tmp_path / "operator.json").write_text(json.dumps({"account": {"paper_mode_locked": locked}}))
    monkeypatch.setattr(server, "_config_dir", lambda: tmp_path)


def test_enabled_live_strategy_in_paper_segments_is_mixed(tmp_path, monkeypatch):
    _write_cfg(
        tmp_path,
        monkeypatch,
        [
            {"name": "strat_a", "enabled": True, "execution_mode": "live"},
            {"name": "strat_b", "enabled": True, "execution_mode": "paper"},
        ],
    )
    assert server._summary_mode(_ALL_PAPER) == "MIXED"


def test_disabled_live_strategy_does_not_count(tmp_path, monkeypatch):
    _write_cfg(
        tmp_path, monkeypatch, [{"name": "strat_a", "enabled": False, "execution_mode": "live"}]
    )
    assert server._summary_mode(_ALL_PAPER) == "PAPER"


def test_paper_mode_locked_forces_paper(tmp_path, monkeypatch):
    _write_cfg(
        tmp_path,
        monkeypatch,
        [{"name": "strat_a", "enabled": True, "execution_mode": "live"}],
        locked=True,
    )
    assert server._summary_mode(_ALL_PAPER) == "PAPER"
