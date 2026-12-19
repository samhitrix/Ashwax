"""Engine side of the watcher's fix requests: claim, gate, wake, finish."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from src.infrastructure import fix_requests as fr
from src.infrastructure import loop_watch
from src.infrastructure.wake import WakeRegistry
from src.watcher.config import FixConfig, load_watcher_config

ON = replace(load_watcher_config(), fix=FixConfig(enabled=True))
OFF = replace(load_watcher_config(), fix=FixConfig(enabled=False))
TOKEN_LOOPS = {
    "_kite_token_refresh_loop",
    "_angel_token_refresh_loop",
    "_flattrade_token_refresh_loop",
}


class FakePool:
    """An in-memory watcher_fix_requests + watcher_state behind the asyncpg pool calls."""

    def __init__(self, *actions: str, state: dict[str, str] | None = None) -> None:
        self.rows: list[dict[str, Any]] = [
            {
                "id": i,
                "action": a,
                "status": "PENDING",
                "created_at": datetime.now(UTC),
                "finished_at": None,
                "result": None,
            }
            for i, a in enumerate(actions, start=1)
        ]
        self.state = state if state is not None else {"mode": "fix"}
        if state is None:
            self.state |= {f"fix_on:{a}": "1" for a in fr.ENGINE_ACTIONS}
        self.sql: list[str] = []
        self.state_error: Exception | None = None
        self.before_finish: Any = None

    async def fetchrow(self, sql: str, *_args: Any) -> dict[str, Any] | None:
        self.sql.append(sql)
        cutoff = datetime.now(UTC) - timedelta(minutes=10)
        row = next(
            (r for r in self.rows if r["status"] == "PENDING" and r["created_at"] > cutoff), None
        )
        if row is None:
            return None
        row["status"] = "RUNNING"
        await asyncio.sleep(0)  # let a second claimer run
        return dict(row)

    async def fetch(self, sql: str, keys: list[str]) -> list[dict[str, str]]:
        self.sql.append(sql)
        if self.state_error is not None:
            raise self.state_error
        return [{"key": k, "value": self.state[k]} for k in keys if k in self.state]

    async def execute(self, sql: str, status: str, result: str, request_id: int) -> str:
        self.sql.append(sql)
        if self.before_finish is not None:
            self.before_finish()
        for r in self.rows:
            if r["id"] == request_id and r["status"] == "RUNNING":
                r.update(status=status, result=result, finished_at=datetime.now(UTC))
                return "UPDATE 1"
        return "UPDATE 0"


class SpyWake(WakeRegistry):
    def __init__(self, running: set[str] | None = None) -> None:
        names = (
            running
            if running is not None
            else {n for loops in fr.ENGINE_ACTIONS.values() for n in loops}
        )
        super().__init__(is_running=lambda n: n in names)
        self.woken: list[str] = []

    def wake(self, name: str) -> bool:
        ok = super().wake(name)
        if ok:
            self.woken.append(name)
        return ok


async def _once(pool: FakePool, wake: SpyWake, cfg: Any = ON) -> int:
    return await fr.run_requests_once(pool, wake, lambda: cfg)


def test_the_only_engine_action() -> None:
    assert fr.ENGINE_ACTIONS == {
        "token_check_now": (
            "_kite_token_refresh_loop",
            "_angel_token_refresh_loop",
            "_flattrade_token_refresh_loop",
        ),
    }


# ---- good requests --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "loops"),
    [
        ("token_check_now", TOKEN_LOOPS),
    ],
)
async def test_done_for_a_good_action(action: str, loops: set[str]) -> None:
    pool, wake = FakePool(action), SpyWake()
    assert await _once(pool, wake) == 1
    assert set(wake.woken) == loops
    row = pool.rows[0]
    assert row["status"] == "DONE" and row["finished_at"] is not None
    assert all(n in row["result"] for n in loops)


async def test_one_running_token_loop_is_enough() -> None:
    pool, wake = FakePool("token_check_now"), SpyWake({"_kite_token_refresh_loop"})
    await _once(pool, wake)
    assert wake.woken == ["_kite_token_refresh_loop"]
    assert pool.rows[0]["status"] == "DONE"
    assert "_angel" not in pool.rows[0]["result"]


async def test_failed_when_no_loop_of_the_action_is_running() -> None:
    pool, wake = FakePool("token_check_now"), SpyWake(set())
    await _once(pool, wake)
    assert pool.rows[0]["status"] == "FAILED"
    assert "not running" in pool.rows[0]["result"]


async def test_nothing_pending() -> None:
    assert await _once(FakePool(), SpyWake()) == 0


# ---- refusals: every gate fails closed ------------------------------------------------------


@pytest.mark.parametrize("action", ["place_order", "cancel_order", "restart_engine", ""])
async def test_refuses_an_action_that_is_not_on_the_list(action: str) -> None:
    pool, wake = FakePool(action), SpyWake()
    pool.state[f"fix_on:{action}"] = "1"
    await _once(pool, wake)
    assert pool.rows[0]["status"] == "REFUSED"
    assert pool.rows[0]["result"] == "there is no such fix action"
    assert wake.woken == []


@pytest.mark.parametrize("action", ["recon_now", "candles_now"])
async def test_refuses_a_dropped_action_without_waking_anything(action: str) -> None:
    """Hand-inserted, with every gate open, its old switch on and its old loop running."""
    pool = FakePool(action)
    pool.state[f"fix_on:{action}"] = "1"
    wake = SpyWake(TOKEN_LOOPS | {"_reconciliation_loop", "_ohlcv_intraday_loop"})
    await _once(pool, wake)
    assert pool.rows[0]["status"] == "REFUSED"
    assert pool.rows[0]["result"] == "there is no such fix action"
    assert wake.woken == []


async def test_refuses_while_the_master_switch_is_off() -> None:
    pool, wake = FakePool("token_check_now"), SpyWake()
    await _once(pool, wake, OFF)
    assert pool.rows[0]["status"] == "REFUSED"
    assert "fix.enabled" in pool.rows[0]["result"]
    assert wake.woken == []


@pytest.mark.parametrize("mode", [None, "alert", "FIX", ""])
async def test_refuses_unless_the_stored_mode_is_fix(mode: str | None) -> None:
    state = {"fix_on:token_check_now": "1"} | ({} if mode is None else {"mode": mode})
    pool, wake = FakePool("token_check_now", state=state), SpyWake()
    await _once(pool, wake)
    assert pool.rows[0]["status"] == "REFUSED"
    assert "alert mode" in pool.rows[0]["result"]
    assert wake.woken == []


@pytest.mark.parametrize("switch", [None, "0", "true", ""])
async def test_refuses_unless_the_action_switch_is_on(switch: str | None) -> None:
    state = {"mode": "fix", "fix_on:recon_now": "1"}
    if switch is not None:
        state["fix_on:token_check_now"] = switch
    pool, wake = FakePool("token_check_now", state=state), SpyWake()
    await _once(pool, wake)
    assert pool.rows[0]["status"] == "REFUSED"
    assert "is off" in pool.rows[0]["result"]
    assert wake.woken == []


async def test_refuses_when_the_settings_cannot_be_read() -> None:
    pool, wake = FakePool("token_check_now"), SpyWake()
    pool.state_error = RuntimeError("fake db error")
    await _once(pool, wake)
    assert pool.rows[0]["status"] == "REFUSED"
    assert "could not be read" in pool.rows[0]["result"]
    assert wake.woken == []


async def test_refuses_when_the_config_cannot_be_read() -> None:
    def _broken() -> Any:
        raise ValueError("fake bad json")

    pool, wake = FakePool("token_check_now"), SpyWake()
    await fr.run_requests_once(pool, wake, _broken)
    assert pool.rows[0]["status"] == "REFUSED"
    assert "config/watcher.json" in pool.rows[0]["result"]
    assert wake.woken == []


async def test_the_gates_are_read_again_for_every_request() -> None:
    pool, wake = FakePool("token_check_now", "token_check_now"), SpyWake()
    cfgs = iter([ON, OFF])
    assert await fr.run_requests_once(pool, wake, lambda: next(cfgs)) == 2
    assert [r["status"] for r in pool.rows] == ["DONE", "REFUSED"]
    assert set(wake.woken) == TOKEN_LOOPS and len(wake.woken) == 3


# ---- claiming and finishing -----------------------------------------------------------------


async def test_two_claimers_never_process_the_same_row() -> None:
    pool, wake = FakePool("token_check_now"), SpyWake()
    counts = await asyncio.gather(_once(pool, wake), _once(pool, wake))
    assert sorted(counts) == [0, 1]
    assert sorted(wake.woken) == sorted(TOKEN_LOOPS)


async def test_an_old_pending_row_is_left_for_the_watcher_to_expire() -> None:
    pool, wake = FakePool("token_check_now"), SpyWake()
    pool.rows[0]["created_at"] = datetime.now(UTC) - timedelta(minutes=11)
    assert await _once(pool, wake) == 0
    assert pool.rows[0]["status"] == "PENDING"
    assert wake.woken == []


async def test_a_row_the_watcher_expired_meanwhile_is_not_overwritten() -> None:
    pool, wake = FakePool("token_check_now"), SpyWake()

    def _expire() -> None:
        pool.rows[0].update(status="FAILED", result="fake expiry")

    pool.before_finish = _expire
    await _once(pool, wake)
    assert (pool.rows[0]["status"], pool.rows[0]["result"]) == ("FAILED", "fake expiry")


def test_claim_sql() -> None:
    sql = " ".join(fr._CLAIM_SQL.split())
    assert "SET status = 'RUNNING' WHERE id = (SELECT id FROM watcher_fix_requests" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "status = 'PENDING' AND created_at > NOW() - INTERVAL '10 minutes'" in sql
    assert "RETURNING *" in sql


def test_finish_sql() -> None:
    sql = " ".join(fr._FINISH_SQL.split())
    assert "finished_at = NOW()" in sql
    assert sql.endswith("WHERE id = $3 AND status = 'RUNNING'")


# ---- the loop -------------------------------------------------------------------------------


@pytest.fixture
def _clean_loop_watch():  # type: ignore[no-untyped-def]
    loop_watch._reset_for_testing()
    yield
    loop_watch._reset_for_testing()


async def _passes(
    monkeypatch: pytest.MonkeyPatch, shared: dict[str, Any], cfg_loader: Any, n: int = 1
) -> list[float]:
    """Run the loop for n iterations; returns the poll interval of each."""
    stop = asyncio.Event()
    pauses: list[float] = []

    async def _pause(seconds: float, ev: asyncio.Event) -> None:
        pauses.append(seconds)
        if len(pauses) >= n:
            ev.set()

    monkeypatch.setattr(fr, "_pause", _pause)
    await asyncio.wait_for(fr._fix_request_loop(shared, stop, cfg_loader), 5.0)
    return pauses


@pytest.mark.parametrize(("cfg", "expected"), [(ON, 5.0), (OFF, 60.0)])
async def test_poll_interval(monkeypatch: pytest.MonkeyPatch, cfg: Any, expected: float) -> None:
    shared = {"db_pool": FakePool(), "wake": SpyWake()}
    assert await _passes(monkeypatch, shared, lambda: cfg) == [expected]


async def test_unreadable_config_polls_slowly(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken() -> Any:
        raise ValueError("fake bad json")

    shared = {"db_pool": FakePool(), "wake": SpyWake()}
    assert await _passes(monkeypatch, shared, _broken) == [60.0]


async def test_no_pool_is_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _passes(monkeypatch, {"db_pool": None}, lambda: OFF) == [60.0]


async def test_a_db_error_does_not_end_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Boom(FakePool):
        async def fetchrow(self, sql: str, *_args: Any) -> None:
            raise RuntimeError("fake db down")

    shared = {"db_pool": _Boom(), "wake": SpyWake()}
    assert await _passes(monkeypatch, shared, lambda: ON, n=3) == [5.0, 5.0, 5.0]


async def test_a_hung_db_call_is_cut_off(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Hung(FakePool):
        async def fetchrow(self, sql: str, *_args: Any) -> None:
            await asyncio.Event().wait()

    assert fr.DB_TIMEOUT_S == 5.0
    monkeypatch.setattr(fr, "DB_TIMEOUT_S", 0.05)
    shared = {"db_pool": _Hung(), "wake": SpyWake()}
    assert await _passes(monkeypatch, shared, lambda: ON, n=2) == [5.0, 5.0]


async def test_cancellation_propagates() -> None:
    class _Hung(FakePool):
        async def fetchrow(self, sql: str, *_args: Any) -> None:
            await asyncio.Event().wait()

    shared = {"db_pool": _Hung(), "wake": SpyWake()}
    task = asyncio.create_task(fr._fix_request_loop(shared, asyncio.Event(), lambda: ON))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_stop_ends_the_wait_at_once() -> None:
    stop = asyncio.Event()
    shared = {"db_pool": None}
    task = asyncio.create_task(fr._fix_request_loop(shared, stop, lambda: OFF))
    await asyncio.sleep(0.05)
    assert not task.done()
    stop.set()
    await asyncio.wait_for(task, 2.0)


@pytest.mark.usefixtures("_clean_loop_watch")
async def test_it_ticks(monkeypatch: pytest.MonkeyPatch) -> None:
    await _passes(monkeypatch, {"db_pool": None}, lambda: OFF, n=2)
    row = next(s for s in loop_watch.snapshot() if s.loop_name == "_fix_request_loop")
    assert row.ticks == 2
