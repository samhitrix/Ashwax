"""run_check, read-only pool settings, DB-down alerting and the disabled exit."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from src.watcher import __main__ as wmain
from src.watcher import db as wdb
from src.watcher.config import ROOT, load_watcher_config
from src.watcher.runner import run_check
from src.watcher.types import CheckContext, Finding

IST = ZoneInfo("Asia/Kolkata")


def _ctx() -> CheckContext:
    return CheckContext(
        now=datetime(2026, 1, 5, 11, 0, tzinfo=IST), trading_day=True, in_session=True, cfg={}
    )


class _FakeDB:
    async def fetch(self, sql, *args):
        return []


class _Check:
    group = "test"
    interval_s = 60

    def __init__(self, id_="c1", *, fetch_exc=None, fetch_sleep=0.0, findings=None, eval_exc=None):
        self.id = id_
        self._fetch_exc = fetch_exc
        self._fetch_sleep = fetch_sleep
        self._findings = findings or []
        self._eval_exc = eval_exc

    async def fetch(self, db, ctx):
        if self._fetch_sleep:
            await asyncio.sleep(self._fetch_sleep)
        if self._fetch_exc:
            raise self._fetch_exc
        return {"rows": [{"a": 1}]}

    def evaluate(self, data, ctx):
        if self._eval_exc:
            raise self._eval_exc
        return list(self._findings)


async def test_run_check_exception_is_unknown_with_finding() -> None:
    res = await run_check(_Check(fetch_exc=RuntimeError("boom")), _FakeDB(), _ctx(), 5)
    assert res.status == "UNKNOWN"
    assert len(res.findings) == 1
    f = res.findings[0]
    assert (f.check_id, f.severity, f.mode) == ("c1", "P2", "system")
    assert f.subject == "unknown:c1"
    assert f.message == "SYSTEM check c1 cannot run: boom"
    assert f.dedup_key == "c1:system:unknown:c1"


async def test_run_check_evaluate_exception_is_unknown() -> None:
    res = await run_check(_Check(eval_exc=ValueError("bad row")), _FakeDB(), _ctx(), 5)
    assert res.status == "UNKNOWN"
    assert "bad row" in res.findings[0].message


async def test_run_check_timeout_is_unknown() -> None:
    res = await run_check(_Check(fetch_sleep=1.0), _FakeDB(), _ctx(), 0.05)
    assert res.status == "UNKNOWN"
    assert res.findings[0].message.startswith("SYSTEM check c1 cannot run: ")
    assert "timeout" in res.findings[0].message


async def test_run_check_ok_and_finding_status() -> None:
    ok = await run_check(_Check(), _FakeDB(), _ctx(), 5)
    assert ok.status == "OK"
    assert ok.findings == []
    assert ok.group == "test"
    assert ok.duration_ms >= 0

    f = Finding("c1", "P1", "paper", "paper_trades#1", "PAPER something wrong", {"k": 1})
    res = await run_check(_Check(findings=[f]), _FakeDB(), _ctx(), 5)
    assert res.status == "FINDING"
    assert res.findings == [f]


async def test_make_read_pool_sets_read_only(monkeypatch) -> None:
    seen: dict = {}

    async def fake_create_pool(dsn, **kw):
        seen["dsn"] = dsn
        seen.update(kw)
        return "POOL"

    monkeypatch.setattr(wdb.asyncpg, "create_pool", fake_create_pool)
    assert await wdb.make_read_pool("postgresql://x") == "POOL"
    assert seen["min_size"] == 1 and seen["max_size"] == 2
    assert seen["server_settings"] == {
        "default_transaction_read_only": "on",
        "statement_timeout": "15000",
        "application_name": "ashwax_watcher_read",
    }

    seen.clear()
    await wdb.make_write_pool("postgresql://x")
    assert seen["min_size"] == 1 and seen["max_size"] == 1
    assert seen["server_settings"]["application_name"] == "ashwax_watcher_write"
    assert "default_transaction_read_only" not in seen["server_settings"]


class _Ok:
    """Probe works once (DB healthy), then fails (DB went down after connect)."""

    def __init__(self):
        self.calls = 0

    async def fetch(self, sql, *args):
        self.calls += 1
        if self.calls > 1:
            raise ConnectionResetError("db went away")
        return [{"?column?": 1}]


async def _run_ticks(connect, send, n):
    cfg = load_watcher_config()
    sleeps = 0

    async def fake_sleep(_s):
        nonlocal sleeps
        sleeps += 1

    await wmain.run_loop(cfg, connect=connect, send=send, checks=[], sleep=fake_sleep, max_ticks=n)
    return sleeps


async def test_db_down_three_failures_sends_one_direct_telegram() -> None:
    sent: list[str] = []

    async def connect():
        raise ConnectionRefusedError("db down")

    async def send(text):
        sent.append(text)
        return True

    await _run_ticks(connect, send, 5)
    assert sent == ["ASHWAX WATCHER SYSTEM watcher cannot read DB: db down"]


async def test_db_down_resends_only_after_recovery() -> None:
    sent: list[str] = []
    script = iter(["x"] * 3 + ["ok"] + ["x"] * 3)

    async def connect():
        step = next(script, "x")
        if step == "x":
            raise ConnectionRefusedError("db down")
        return _Ok()

    async def send(text):
        sent.append(text)
        return True

    await _run_ticks(connect, send, 7)
    assert len(sent) == 2


async def test_db_down_two_failures_sends_nothing() -> None:
    sent: list[str] = []

    async def connect():
        raise ConnectionRefusedError("db down")

    async def send(text):
        sent.append(text)
        return True

    await _run_ticks(connect, send, 2)
    assert sent == []


def test_disabled_exits_zero(monkeypatch, tmp_path) -> None:
    p = _disabled_cfg(tmp_path)
    monkeypatch.setattr(wmain, "setup_logging", lambda *_a, **_k: None)

    async def boom(*_a, **_k):
        raise AssertionError("must not connect when disabled")

    monkeypatch.setattr(wmain, "make_read_pool", boom)
    assert wmain.main(["--config", str(p)]) == 0


class _HangingProbe:
    """Connects fine, then the probe never returns (half-open TCP)."""

    async def fetch(self, sql, *args):
        await asyncio.sleep(3600)


async def test_hanging_probe_counts_toward_streak_and_loop_keeps_ticking() -> None:
    cfg = replace(load_watcher_config(), check_timeout_s=0.05)
    sent: list[str] = []
    connects = 0

    async def connect():
        nonlocal connects
        connects += 1
        return _HangingProbe()

    async def send(text):
        sent.append(text)
        return True

    async def fake_sleep(_s):
        pass

    # every tick: connect ok (tick 1) then the probe hangs -> 3 timeouts in 3 ticks, then keeps ticking.
    await asyncio.wait_for(
        wmain.run_loop(cfg, connect=connect, send=send, checks=[], sleep=fake_sleep, max_ticks=5),
        timeout=10,
    )
    assert len(sent) == 1
    assert sent[0].startswith("ASHWAX WATCHER SYSTEM watcher cannot read DB: timeout")


async def test_hanging_connect_counts_toward_streak() -> None:
    cfg = replace(load_watcher_config(), check_timeout_s=0.05)
    sent: list[str] = []

    async def connect():
        await asyncio.sleep(3600)

    async def send(text):
        sent.append(text)
        return True

    async def fake_sleep(_s):
        pass

    await asyncio.wait_for(
        wmain.run_loop(cfg, connect=connect, send=send, checks=[], sleep=fake_sleep, max_ticks=5),
        timeout=10,
    )
    assert len(sent) == 1


class _FakePool:
    def __init__(self):
        self.terminated = False

    async def close(self):
        await asyncio.sleep(3600)

    def terminate(self):
        self.terminated = True


async def test_close_timeout_falls_back_to_terminate() -> None:
    pool = _FakePool()
    await asyncio.wait_for(wmain._close(wdb.PoolReadDB(pool), 0.05), timeout=10)
    assert pool.terminated is True


async def test_dry_run_connect_timeout_message(monkeypatch, capsys) -> None:
    cfg = replace(load_watcher_config(), check_timeout_s=0.05)

    async def hang():
        await asyncio.sleep(3600)

    monkeypatch.setattr(wmain, "_connect", hang)
    assert await wmain._dry_run(cfg) == 1
    assert "cannot read DB: timeout after 0.05s" in capsys.readouterr().out


class _BadTerminatePool(_FakePool):
    def terminate(self):
        raise RuntimeError("terminate failed")


class _RaisingClosePool(_FakePool):
    async def close(self):
        raise OSError("socket reset")


async def test_close_never_raises_when_terminate_raises() -> None:
    await asyncio.wait_for(wmain._close(wdb.PoolReadDB(_BadTerminatePool()), 0.05), timeout=10)


async def test_close_non_timeout_error_falls_back_to_terminate() -> None:
    pool = _RaisingClosePool()
    await wmain._close(wdb.PoolReadDB(pool), 5)
    assert pool.terminated is True


async def test_loop_keeps_ticking_when_close_and_terminate_both_fail() -> None:
    cfg = replace(load_watcher_config(), check_timeout_s=0.05)
    sent: list[str] = []
    made: list[wdb.PoolReadDB] = []
    closes = 0

    class _Db(wdb.PoolReadDB):
        async def fetch(self, sql, *args):
            raise ConnectionResetError("db went away")

        async def close(self):
            nonlocal closes
            closes += 1
            await asyncio.sleep(3600)

        def terminate(self):
            raise RuntimeError("terminate failed")

    async def connect():
        d = _Db(_FakePool())
        made.append(d)
        return d

    async def send(text):
        sent.append(text)
        return True

    async def fake_sleep(_s):
        pass

    await asyncio.wait_for(
        wmain.run_loop(cfg, connect=connect, send=send, checks=[], sleep=fake_sleep, max_ticks=4),
        timeout=10,
    )
    assert len(made) == 4  # reconnected every tick, loop never died
    assert closes == 4  # each pool closed exactly once (no double-close in finally)
    assert len(sent) == 1


def _disabled_cfg(tmp_path):
    raw = json.loads((ROOT / "config/watcher.json").read_text(encoding="utf-8"))
    raw["enabled"] = False
    p = tmp_path / "watcher.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    return p


def test_dry_run_runs_even_when_the_watcher_is_disabled(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(wmain, "setup_logging", lambda *_a, **_k: None)
    seen: list[bool] = []

    async def fake_dry_run(cfg):
        seen.append(cfg.enabled)
        return 0

    monkeypatch.setattr(wmain, "_dry_run", fake_dry_run)
    assert wmain.main(["--dry-run", "--config", str(_disabled_cfg(tmp_path))]) == 0
    assert seen == [False]  # it ran, and the config was left as it is


async def test_dry_run_output_starts_with_whether_the_watcher_is_enabled(
    monkeypatch, capsys
) -> None:
    async def hang():
        raise OSError("no db in this test")

    monkeypatch.setattr(wmain, "_connect", hang)
    cfg = replace(load_watcher_config(), enabled=False)
    await wmain._dry_run(cfg)
    first = capsys.readouterr().out.splitlines()[0]
    assert first.startswith("watcher dry-run | watcher DISABLED")
    await wmain._dry_run(replace(cfg, enabled=True))
    assert capsys.readouterr().out.splitlines()[0] == "watcher dry-run | watcher enabled"
