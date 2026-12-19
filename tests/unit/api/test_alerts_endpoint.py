"""Dashboard API: /api/alerts returns alerts.json only, never the open DB incidents."""

from __future__ import annotations

from typing import Any

import pytest
from src.api import server

_FILE_ITEM = {
    "id": "abc",
    "tier": "ALERT",
    "message": "f",
    "acknowledged": False,
    "ts": "t",
}


class _FakeRepo:
    def __init__(self, rows: list[dict[str, Any]] | None, exc: Exception | None = None) -> None:
        self._rows = rows or []
        self._exc = exc

    async def open_incidents(self) -> list[dict[str, Any]]:
        if self._exc is not None:
            raise self._exc
        return self._rows


def _patch(monkeypatch, repo: _FakeRepo) -> None:
    import src.db.repositories.supervisor as sup_mod

    monkeypatch.setattr(server, "_db_pool", object())
    monkeypatch.setattr(sup_mod, "SupervisorRepository", lambda pool: repo)
    monkeypatch.setattr(
        server,
        "_read_log",
        lambda name, default=None: [dict(_FILE_ITEM)] if name == "alerts.json" else default,
    )


@pytest.mark.asyncio
async def test_alerts_returns_file_items_and_ignores_open_db_incidents(monkeypatch):
    _patch(
        monkeypatch,
        _FakeRepo(
            [
                {
                    "id": 5,
                    "severity": "CRITICAL",
                    "message": "old strategy row",
                    "created_at": "2026-09-21T10:00:00",
                }
            ]
        ),
    )

    out = await server.get_alerts()

    assert out == [_FILE_ITEM]


@pytest.mark.asyncio
async def test_alerts_without_db_pool_returns_file_items(monkeypatch):
    _patch(monkeypatch, _FakeRepo(None))
    monkeypatch.setattr(server, "_db_pool", None)

    out = await server.get_alerts()

    assert out == [_FILE_ITEM]
