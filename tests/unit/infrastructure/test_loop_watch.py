"""watched()/tick()/snapshot()/flush(): passive per-loop status for the watcher."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from src.infrastructure import loop_watch


@pytest.fixture(autouse=True)
def _clean() -> None:
    loop_watch._reset_for_testing()


def _state(name: str) -> loop_watch.LoopState:
    return next(s for s in loop_watch.snapshot() if s.loop_name == name)


async def test_watched_records_crash_and_reraises(caplog: pytest.LogCaptureFixture) -> None:
    async def boom() -> None:
        raise ValueError("x" * 500)

    with caplog.at_level(logging.ERROR), pytest.raises(ValueError):
        await loop_watch.watched("FAKE_loop", boom())
    s = _state("FAKE_loop")
    assert s.state == "CRASHED"
    assert s.last_error is not None and len(s.last_error) == 300
    assert s.last_error_at is not None
    assert s.started_at is not None
    assert any(
        "loop_crashed" in r.getMessage() and "FAKE_loop" in r.getMessage() for r in caplog.records
    )


async def test_watched_normal_return_marks_exited() -> None:
    async def fine() -> str:
        return "ok"

    assert await loop_watch.watched("FAKE_ok", fine()) == "ok"
    s = _state("FAKE_ok")
    assert s.state == "EXITED"
    assert s.exited_at is not None
    assert s.last_error is None


async def test_watched_running_while_awaiting() -> None:
    gate = asyncio.Event()

    async def wait() -> None:
        await gate.wait()

    task = asyncio.create_task(loop_watch.watched("FAKE_run", wait()))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert _state("FAKE_run").state == "RUNNING"
    assert _state("FAKE_run").started_at is not None
    gate.set()
    await task
    assert _state("FAKE_run").state == "EXITED"


async def test_watched_cancel_marks_exited_and_reraises() -> None:
    async def forever() -> None:
        await asyncio.sleep(3600)

    task = asyncio.create_task(loop_watch.watched("FAKE_cancel", forever()))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _state("FAKE_cancel").state == "EXITED"


async def test_watched_accepts_an_existing_task() -> None:
    async def fine() -> int:
        return 7

    assert await loop_watch.watched("FAKE_task", asyncio.ensure_future(fine())) == 7
    assert _state("FAKE_task").state == "EXITED"


async def test_tick_resolves_to_the_indexed_instance_of_the_calling_task() -> None:
    gate = asyncio.Event()

    async def body(n: int) -> None:
        for _ in range(n):
            loop_watch.tick("FAKE_mon")
        await gate.wait()

    t0 = asyncio.create_task(loop_watch.watched("FAKE_mon[0]", body(2)))
    t1 = asyncio.create_task(loop_watch.watched("FAKE_mon[1]", body(5)))
    await asyncio.sleep(0.01)
    assert _state("FAKE_mon[0]").ticks == 2
    assert _state("FAKE_mon[1]").ticks == 5
    assert {s.loop_name for s in loop_watch.snapshot()} == {"FAKE_mon[0]", "FAKE_mon[1]"}
    gate.set()
    await asyncio.gather(t0, t1)


def test_tick_counts_without_db() -> None:
    loop_watch.tick("FAKE_t")
    loop_watch.tick("FAKE_t")
    s = _state("FAKE_t")
    assert s.ticks == 2
    assert s.last_tick is not None


class _Pool:
    def __init__(self, exc: Exception | None = None) -> None:
        self.exc, self.calls = exc, []

    async def executemany(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        self.calls.append((sql, rows))
        if self.exc:
            raise self.exc


async def test_flush_upserts_one_executemany() -> None:
    loop_watch.tick("FAKE_a")
    loop_watch.tick("FAKE_b")
    pool = _Pool()
    await loop_watch.flush(pool)
    assert len(pool.calls) == 1
    sql, rows = pool.calls[0]
    assert "loop_status" in sql and "ON CONFLICT" in sql
    assert {r[0] for r in rows} == {"FAKE_a", "FAKE_b"}


async def test_flush_failure_never_raises(caplog: pytest.LogCaptureFixture) -> None:
    loop_watch.tick("FAKE_a")
    with caplog.at_level(logging.WARNING):
        await loop_watch.flush(_Pool(RuntimeError("db down")))
    assert any(r.levelno == logging.WARNING for r in caplog.records)


async def test_flush_with_nothing_registered_does_not_touch_db() -> None:
    pool = _Pool()
    await loop_watch.flush(pool)
    assert pool.calls == []
