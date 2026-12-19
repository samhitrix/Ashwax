"""Passive per-loop status for the engine's main gather.

watched() wraps every long-lived loop and records start / exit / crash in memory;
tick() marks one iteration; flush() mirrors the snapshot into ``loop_status`` (called
from the engine's 10 s heartbeat). The watcher reads that table.

This module is observation only: it never changes what a loop does. Exceptions are
re-raised exactly as before, and tick()/flush() never raise.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from src.infrastructure.logger import get_logger

_log = get_logger("loop_watch")

_ERR_MAX = 300
_FLUSH_TIMEOUT_S = 5.0

# Name of the watched() instance running in this task. Lets tick("_monitor_loop")
# land on the right "_monitor_loop[i]" row when one function runs once per stack.
_current: contextvars.ContextVar[str | None] = contextvars.ContextVar("loop_watch", default=None)

_UPSERT = """
INSERT INTO loop_status (loop_name, state, started_at, last_tick, ticks, last_error,
                         last_error_at, exited_at, pid, updated_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, NOW())
ON CONFLICT (loop_name) DO UPDATE SET
    state = EXCLUDED.state, started_at = EXCLUDED.started_at,
    last_tick = EXCLUDED.last_tick, ticks = EXCLUDED.ticks,
    last_error = EXCLUDED.last_error, last_error_at = EXCLUDED.last_error_at,
    exited_at = EXCLUDED.exited_at, pid = EXCLUDED.pid, updated_at = NOW()
"""


@dataclass(frozen=True)
class LoopState:
    """One loop_status row."""

    loop_name: str
    state: str  # RUNNING | EXITED | CRASHED
    started_at: datetime | None
    last_tick: datetime | None
    ticks: int
    last_error: str | None
    last_error_at: datetime | None
    exited_at: datetime | None
    pid: int


_states: dict[str, dict[str, Any]] = {}


def _now() -> datetime:
    return datetime.now(UTC)


def _entry(name: str) -> dict[str, Any]:
    e = _states.get(name)
    if e is None:
        e = {
            "state": "RUNNING",
            "started_at": None,
            "last_tick": None,
            "ticks": 0,
            "last_error": None,
            "last_error_at": None,
            "exited_at": None,
        }
        _states[name] = e
    return e


def _mark(name: str, **fields: Any) -> None:
    """Update a loop's record in memory. Never raises."""
    try:
        e = _entry(name)
        e.update(fields)
    except Exception:  # noqa: BLE001 - observation must never break a loop
        pass


async def watched(name: str, aw: Awaitable[Any]) -> Any:
    """Await ``aw`` and record its start, exit or crash under ``name``.

    A crash is logged and re-raised unchanged; cancellation counts as a normal exit and is
    re-raised. Behaviour of the wrapped awaitable is otherwise untouched.
    """
    _mark(name, state="RUNNING", started_at=_now(), exited_at=None)
    token = _current.set(name)
    try:
        result = await aw
    except asyncio.CancelledError:
        _mark(name, state="EXITED", exited_at=_now())
        raise
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"[:_ERR_MAX]
        now = _now()
        _mark(name, state="CRASHED", last_error=err, last_error_at=now, exited_at=now)
        try:
            _log.error("loop_crashed name=%s err=%s", name, err)
        except Exception:  # noqa: BLE001
            pass
        raise
    else:
        _mark(name, state="EXITED", exited_at=_now())
        return result
    finally:
        with contextlib.suppress(ValueError):
            _current.reset(token)


def tick(name: str) -> None:
    """Mark one iteration of loop ``name``. Memory only; never raises."""
    try:
        cur = _current.get()
        if cur is not None and (cur == name or cur.startswith(name + "[")):
            name = cur
        e = _entry(name)
        now = _now()
        e["last_tick"] = now
        e["ticks"] += 1
    except Exception:  # noqa: BLE001
        pass


def snapshot() -> list[LoopState]:
    """Current state of every known loop."""
    pid = os.getpid()
    return [
        LoopState(
            loop_name=n,
            state=e["state"],
            started_at=e["started_at"],
            last_tick=e["last_tick"],
            ticks=e["ticks"],
            last_error=e["last_error"],
            last_error_at=e["last_error_at"],
            exited_at=e["exited_at"],
            pid=pid,
        )
        for n, e in list(_states.items())
    ]


async def flush(pool: Any) -> None:
    """Upsert the snapshot into loop_status in one executemany. Never raises."""
    try:
        rows = [
            (
                s.loop_name,
                s.state,
                s.started_at,
                s.last_tick,
                s.ticks,
                s.last_error,
                s.last_error_at,
                s.exited_at,
                s.pid,
            )
            for s in snapshot()
        ]
        if rows:
            await asyncio.wait_for(pool.executemany(_UPSERT, rows), timeout=_FLUSH_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            _log.warning("loop_status_flush_failed err=%s", exc)
        except Exception:  # noqa: BLE001
            pass


def _reset_for_testing() -> None:
    """Forget every loop. TEST USE ONLY."""
    _states.clear()
