"""Watcher DB pools. Check queries run on a read-only session; the writer pool is separate
and is used only for the watcher's own tables (Task 6)."""

from __future__ import annotations

from typing import Any

import asyncpg

_READ_SETTINGS = {
    "default_transaction_read_only": "on",
    "statement_timeout": "15000",
    "application_name": "ashwax_watcher_read",
}
_WRITE_SETTINGS = {
    "statement_timeout": "15000",
    "application_name": "ashwax_watcher_write",
}


async def make_read_pool(dsn: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        dsn, min_size=1, max_size=2, server_settings=dict(_READ_SETTINGS)
    )


async def make_write_pool(dsn: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        dsn, min_size=1, max_size=1, server_settings=dict(_WRITE_SETTINGS)
    )


class PoolReadDB:
    """Adapts an asyncpg pool to the ReadDB protocol (rows as plain dicts)."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in await self._pool.fetch(sql, *args)]

    async def close(self) -> None:
        await self._pool.close()

    def terminate(self) -> None:
        """Drop all connections at once (synchronous). Used when a graceful close hangs."""
        self._pool.terminate()
