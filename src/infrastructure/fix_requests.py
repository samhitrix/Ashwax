"""Engine side of the watcher's fix requests.

The watcher and the dashboard insert PENDING rows into ``watcher_fix_requests``. This module
claims them, re-checks every fix-mode gate and, only if all are open, wakes the loops of the
action so that their normal pass runs now. It does nothing else: DONE means "woken".
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Mapping
from typing import Any

from src.infrastructure.logger import get_logger
from src.infrastructure.loop_watch import tick
from src.infrastructure.wake import WakeRegistry
from src.watcher.config import WatcherConfig, load_watcher_config
from src.watcher.settings import MODE_KEY, fix_denial, switch_key

_log = get_logger("fix_requests")

ENGINE_ACTIONS: dict[str, tuple[str, ...]] = {
    "token_check_now": (
        "_kite_token_refresh_loop",
        "_angel_token_refresh_loop",
        "_flattrade_token_refresh_loop",
    ),
}

POLL_ON_S = 5.0
POLL_OFF_S = 60.0
DB_TIMEOUT_S = 5.0
_MAX_PER_POLL = 5  # keeps one poll bounded; the rest wait for the next one

# Older PENDING rows are not claimed: the watcher expires them after 10 minutes.
_CLAIM_SQL = """
UPDATE watcher_fix_requests SET status = 'RUNNING'
 WHERE id = (SELECT id FROM watcher_fix_requests
              WHERE status = 'PENDING' AND created_at > NOW() - INTERVAL '10 minutes'
              ORDER BY id
              LIMIT 1
              FOR UPDATE SKIP LOCKED)
RETURNING *
"""
_STATE_SQL = "SELECT key, value FROM watcher_state WHERE key = ANY($1::text[])"
_FINISH_SQL = """
UPDATE watcher_fix_requests SET status = $1, result = $2, finished_at = NOW()
 WHERE id = $3 AND status = 'RUNNING'
"""

CfgLoader = Callable[[], WatcherConfig]


class _Snapshot:
    """The watcher_state values of one fresh read, in the shape ``fix_denial`` reads."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = values

    async def get_state(self, key: str) -> str | None:
        return self._values.get(key)


async def _refusal(pool: Any, cfg_loader: CfgLoader, action: str) -> str | None:
    """Why ``action`` must not run now, or None when all three gates are open."""
    if action not in ENGINE_ACTIONS:
        return "there is no such fix action"
    try:
        cfg = cfg_loader()
    except Exception as exc:  # noqa: BLE001 - an unreadable gate is a closed gate
        _log.warning("fix_request_config_unreadable err=%r", exc)
        return "config/watcher.json could not be read"
    keys = [MODE_KEY, switch_key(action)]
    try:
        rows = await asyncio.wait_for(pool.fetch(_STATE_SQL, keys), DB_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - an unreadable gate is a closed gate
        _log.warning("fix_request_state_unreadable err=%r", exc)
        return "the fix mode and switch could not be read from the database"
    return await fix_denial(cfg, _Snapshot({r["key"]: r["value"] for r in rows}), action)


async def run_requests_once(pool: Any, wake: WakeRegistry, cfg_loader: CfgLoader) -> int:
    """Claim and finish the waiting fix requests. Returns how many rows were claimed."""
    claimed = 0
    while claimed < _MAX_PER_POLL:
        row = await asyncio.wait_for(pool.fetchrow(_CLAIM_SQL), DB_TIMEOUT_S)
        if row is None:
            break
        claimed += 1
        action = row["action"]
        why = await _refusal(pool, cfg_loader, action)
        if why is not None:
            status, result = "REFUSED", why
        else:
            loops = ENGINE_ACTIONS[action]
            woken = [name for name in loops if wake.wake(name)]
            if woken:
                status, result = "DONE", "woke " + ", ".join(woken)
            else:
                status, result = "FAILED", "not running in the engine: " + ", ".join(loops)
        # "UPDATE 0" = the watcher expired the row meanwhile; its verdict stands.
        done = await asyncio.wait_for(
            pool.execute(_FINISH_SQL, status, result, row["id"]), DB_TIMEOUT_S
        )
        _log.info(
            "fix_request id=%s action=%s status=%s result=%s db=%s",
            row["id"],
            action,
            status,
            result,
            done,
        )
    return claimed


async def _pause(seconds: float, stop: asyncio.Event) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def _fix_request_loop(
    shared: Mapping[str, Any],
    stop: asyncio.Event,
    cfg_loader: CfgLoader = load_watcher_config,
) -> None:
    """Poll for fix requests: every 5 s while ``fix.enabled`` is true, else every 60 s."""
    while not stop.is_set():
        tick("_fix_request_loop")
        interval = POLL_OFF_S
        try:
            with contextlib.suppress(Exception):
                if cfg_loader().fix.enabled is True:
                    interval = POLL_ON_S
            pool = shared.get("db_pool")
            if pool is not None:
                await run_requests_once(pool, shared["wake"], cfg_loader)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - this loop must never break the engine
            _log.warning("fix_request_loop_failed err=%r", exc)
        await _pause(interval, stop)
