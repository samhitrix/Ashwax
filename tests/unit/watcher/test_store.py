"""IncidentStore: SQL and parameters against a mock pool (no real Postgres)."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from src.watcher import __main__ as wmain
from src.watcher.config import load_watcher_config
from src.watcher.store import IncidentRow, IncidentStore
from src.watcher.types import CheckResult, Finding

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 1, 5, 11, 0, tzinfo=IST)


def _pool(fetchval=None, fetch=None, fetchrow=None):
    conn = AsyncMock()
    conn.execute = AsyncMock(return_value="UPDATE 1")
    conn.fetchval = AsyncMock(side_effect=fetchval if isinstance(fetchval, list) else None)
    if not isinstance(fetchval, list):
        conn.fetchval.return_value = fetchval
    conn.fetch = AsyncMock(return_value=fetch or [])
    conn.fetchrow = AsyncMock(return_value=fetchrow)
    tx = AsyncMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)
    pool = MagicMock()
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=conn)
    ctx.__aexit__ = AsyncMock(return_value=False)
    pool.acquire = MagicMock(return_value=ctx)
    return pool, conn


def _f(subject="paper_trades#1", severity="P2"):
    return Finding("c1", severity, "paper", subject, "PAPER FAKECO stuck", {"qty": 3})


def _db_row(id_=7, lifecycle="RESOLVED"):
    return {
        "id": id_,
        "dedup_key": "c1:paper:paper_trades#1",
        "invariant_id": "c1",
        "severity": "P2",
        "mode": "paper",
        "message": "PAPER FAKECO stuck",
        "created_at": NOW,
        "last_seen": NOW,
        "occurrences": 2,
        "lifecycle": lifecycle,
    }


async def test_upsert_opened_when_no_row() -> None:
    # not muted, no OPEN row updated -> INSERT
    pool, conn = _pool(fetchval=[None, None, 11])
    out = await IncidentStore(pool).upsert(_f(), NOW)
    assert out == "opened"
    conn.transaction.assert_called_once()
    sql, *args = conn.fetchval.await_args_list[2].args
    assert "INSERT INTO runtime_incidents" in sql and "'watcher'" in sql
    assert args[0] == "c1:paper:paper_trades#1" and args[1] == "c1" and args[2] == "P2"
    assert args[3] == "paper" and args[4] == "PAPER FAKECO stuck" and args[-1] == NOW
    assert '"qty": 3' in args[5]  # evidence as JSON text


async def test_upsert_seen_increments_and_resets_absent() -> None:
    pool, conn = _pool(fetchval=[None, 7])
    out = await IncidentStore(pool).upsert(_f(), NOW)
    assert out == "seen"
    assert conn.fetchval.await_count == 2  # no INSERT
    sql, *args = conn.fetchval.await_args_list[1].args
    assert "UPDATE runtime_incidents" in sql
    assert "occurrences = occurrences + 1" in sql and "absent_runs = 0" in sql
    assert "last_seen" in sql and "evidence" in sql
    # a re-sighting at the same or lower severity never re-arms the alert
    assert "notified_at = CASE WHEN $5::text < severity THEN NULL ELSE notified_at END" in sql
    assert "lifecycle = 'OPEN'" in sql and "source = 'watcher'" in sql
    assert NOW in args and "c1:paper:paper_trades#1" in args


async def test_upsert_muted_by_not_a_bug_until_expiry() -> None:
    pool, conn = _pool(fetchval=[1])
    out = await IncidentStore(pool).upsert(_f(), NOW)
    assert out == "muted"
    assert conn.fetchval.await_count == 1  # no UPDATE, no INSERT
    conn.execute.assert_not_called()
    sql, *args = conn.fetchval.await_args_list[0].args
    assert "NOT_A_BUG" in sql and "muted_until > $2" in sql
    assert args == ["c1:paper:paper_trades#1", NOW]


async def test_seen_refreshes_message_and_escalates_only_upward() -> None:
    pool, conn = _pool(fetchval=[None, 7])
    f = Finding("c1", "P1", "paper", "paper_trades#1", "PAPER FAKECO now in session", {})
    assert await IncidentStore(pool).upsert(f, NOW) == "seen"
    sql, *args = conn.fetchval.await_args_list[1].args
    assert "message = $4" in sql
    assert "severity = CASE WHEN $5::text < severity THEN $5::text ELSE severity END" in sql
    assert args[3] == "PAPER FAKECO now in session" and args[4] == "P1"


async def test_expired_mute_falls_through_to_open() -> None:
    # the mute query filters on muted_until > now, so an expired mute returns no row
    pool, _ = _pool(fetchval=[None, None, 12])
    assert await IncidentStore(pool).upsert(_f(), NOW) == "opened"


def _res(status="OK", findings=None, check_id="c1"):
    return CheckResult(check_id, "g", status, findings or [], 5)


async def test_resolve_absent_skips_unknown_runs() -> None:
    pool, conn = _pool()
    out = await IncidentStore(pool).resolve_absent(_res("UNKNOWN", [_f("unknown:c1")]), NOW, 3)
    assert out == []
    pool.acquire.assert_not_called()


async def test_resolve_absent_needs_consecutive_clean_runs() -> None:
    # flapping is safe because upsert("seen") zeroes absent_runs; here: SQL shape + returned rows
    pool, conn = _pool(fetch=[_db_row(7, "OPEN"), _db_row(8, "RESOLVED")])
    store = IncidentStore(pool)
    out = await store.resolve_absent(_res("FINDING", [_f("paper_trades#2")]), NOW, 3)
    sql, *args = conn.fetch.await_args.args
    assert "absent_runs = absent_runs + 1" in sql
    assert "absent_runs + 1 >= $3" in sql and "'RESOLVED'" in sql
    assert "COALESCE(notified_at, $4)" in sql and args[4] is False  # judged run: not quiet
    assert "source = 'watcher'" in sql and "lifecycle = 'OPEN'" in sql
    assert "invariant_id = $1" in sql and "dedup_key <> ALL($2" in sql
    assert args[0] == "c1" and args[1] == ["c1:paper:paper_trades#2"] and args[2] == 3
    assert [r.id for r in out] == [8]  # only rows that reached the threshold
    assert isinstance(out[0], IncidentRow) and out[0].check_id == "c1"


async def test_restart_does_not_reopen_open_incident() -> None:
    # a fresh store (restart) sees the existing OPEN row: "seen", notified_at never written
    pool, conn = _pool(fetchval=[None, 7])
    assert await IncidentStore(pool).upsert(_f(), NOW) == "seen"
    for call in conn.fetchval.await_args_list:
        assert "INSERT" not in call.args[0]
    sql = conn.fetchval.await_args_list[1].args[0]
    assert "notified_at = CASE WHEN $5::text < severity" in sql  # NULL only on escalation


async def test_record_run_upserts_check_row() -> None:
    pool, conn = _pool()
    await IncidentStore(pool).record_run(CheckResult("c1", "grp", "FINDING", [_f()], 42, "d"), NOW)
    sql, *args = conn.execute.await_args.args
    assert "INSERT INTO watcher_check_runs" in sql and "ON CONFLICT (check_id)" in sql
    assert args == ["c1", "grp", "FINDING", NOW, 42, 1, "d"]


async def test_record_run_stores_not_judged_instead_of_ok() -> None:
    """A check that did not look (judged False) must not leave an OK row behind."""
    pool, conn = _pool()
    res = CheckResult("c1", "grp", "OK", [], 5, "gate closed", judged=False)
    await IncidentStore(pool).record_run(res, NOW)
    assert conn.execute.await_args.args[3] == "NOT_JUDGED"
    # a finding or an UNKNOWN run is shown as it is, even when not judged
    for status in ("FINDING", "UNKNOWN"):
        await IncidentStore(pool).record_run(
            CheckResult(
                "c1", "grp", status, [_f()] if status == "FINDING" else [], 5, "d", judged=False
            ),
            NOW,
        )
        assert conn.execute.await_args.args[3] == status
    await IncidentStore(pool).record_run(CheckResult("c1", "grp", "OK", [], 5, "d"), NOW)
    assert conn.execute.await_args.args[3] == "OK"


async def test_heartbeat_writes_watcher_row() -> None:
    pool, conn = _pool()
    await IncidentStore(pool).heartbeat(NOW)
    sql, *args = conn.execute.await_args.args
    assert "INSERT INTO engine_heartbeats" in sql and "ON CONFLICT (engine_name)" in sql
    assert "'watcher'" in sql and "'ALIVE'" in sql
    assert args == [os.getpid(), NOW]


async def test_unsent_open_rows_mark_notified() -> None:
    pool, conn = _pool(fetch=[_db_row(7, "OPEN")])
    store = IncidentStore(pool)
    rows = await store.unsent("P1")
    sql, *args = conn.fetch.await_args.args
    assert (
        "notified_at IS NULL" in sql and "source = 'watcher'" in sql and "lifecycle = 'OPEN'" in sql
    )
    assert args == ["P1"] and rows[0].id == 7
    assert "lifecycle = 'RESOLVED'" in sql and "Asia/Kolkata" in sql  # today's short incidents
    assert "NOT_A_BUG" not in sql and rows[0].lifecycle == "OPEN"
    await store.open_rows()
    sql, *args = conn.fetch.await_args.args
    assert "source = 'watcher'" in sql and "lifecycle = 'OPEN'" in sql and args == []
    await store.mark_notified([7, 9], NOW)
    sql, *args = conn.execute.await_args.args
    assert "notified_at = $2" in sql and "source = 'watcher'" in sql and args == [[7, 9], NOW]
    conn.execute.reset_mock()
    await store.mark_notified([], NOW)
    conn.execute.assert_not_called()


async def test_state_get_set() -> None:
    pool, conn = _pool(fetchval="2026-01-05")
    store = IncidentStore(pool)
    assert await store.get_state("digest_date") == "2026-01-05"
    assert conn.fetchval.await_args.args[1] == "digest_date"
    await store.set_state("digest_date", "2026-01-06")
    sql, *args = conn.execute.await_args.args
    assert "INSERT INTO watcher_state" in sql and "ON CONFLICT (key)" in sql
    assert args == ["digest_date", "2026-01-06"]


# --- run_loop wiring -------------------------------------------------------------------


class _FakeStore:
    def __init__(self, fail=False):
        self.calls: list[str] = []
        self.fail = fail
        self.closed = False

    async def upsert(self, f, now):
        self.calls.append("upsert")
        if self.fail:
            raise RuntimeError("store down")
        return "opened"

    async def resolve_absent(self, result, now, clear_after_runs):
        self.calls.append("resolve_absent")
        self.clear = clear_after_runs
        return []

    async def record_run(self, result, now):
        self.calls.append("record_run")

    async def heartbeat(self, now):
        self.calls.append("heartbeat")

    async def close(self):
        self.closed = True


class _OkDB:
    async def fetch(self, sql, *args):
        return []


class _FindingCheck:
    id = "c1"
    group = "g"
    interval_s = 60

    async def fetch(self, db, ctx):
        return {}

    def evaluate(self, data, ctx):
        return [_f()]


async def _tick(store, **kw):
    cfg = load_watcher_config()

    async def connect():
        return _OkDB()

    async def connect_store():
        return store

    async def send(_t):
        return True

    async def fake_sleep(_s):
        pass

    await wmain.run_loop(
        cfg,
        connect=connect,
        connect_store=connect_store,
        send=send,
        checks=[_FindingCheck()],
        sleep=fake_sleep,
        max_ticks=1,
        **kw,
    )


async def test_loop_tick_writes_through_store() -> None:
    store = _FakeStore()
    await _tick(store)
    assert store.calls == ["upsert", "resolve_absent", "record_run", "heartbeat"]
    assert store.clear == load_watcher_config().clear_after_runs
    assert store.closed is True


class _CommitCheck(_FindingCheck):
    def __init__(self):
        self.commits = 0
        self.discards = 0

    async def commit(self):
        self.commits += 1

    def discard(self):
        self.discards += 1


async def test_checks_with_staged_state_are_committed_only_after_a_clean_persist() -> None:
    ok = _CommitCheck()
    await _tick_with(_FakeStore(), ok)
    assert ok.commits == 1
    bad = _CommitCheck()
    await _tick_with(_FakeStore(fail=True), bad)  # the incident write failed: not learned
    assert bad.commits == 0 and bad.discards == 1


async def _tick_with(store, check):
    async def connect():
        return _OkDB()

    async def connect_store():
        return store

    async def send(_t):
        return True

    async def fake_sleep(_s):
        pass

    await wmain.run_loop(
        load_watcher_config(),
        connect=connect,
        connect_store=connect_store,
        send=send,
        checks=[check],
        sleep=fake_sleep,
        max_ticks=1,
    )


async def test_loop_survives_store_failure() -> None:
    store = _FakeStore(fail=True)
    await _tick(store)  # must not raise
    # the failed upsert is isolated: the rest of the check is still stored
    assert store.calls == ["upsert", "resolve_absent", "record_run"]
    assert "heartbeat" not in store.calls  # a store that cannot write is not ALIVE


class _TwoFindingCheck(_FindingCheck):
    def evaluate(self, data, ctx):
        return [_f("paper_trades#1"), _f("paper_trades#2")]


async def test_poison_finding_does_not_abort_rest_of_check() -> None:
    class Poison(_FakeStore):
        async def upsert(self, f, now):
            self.calls.append(f"upsert:{f.subject}")
            if f.subject == "paper_trades#1":
                raise RuntimeError("bad row")
            return "opened"

        async def resolve_absent(self, result, now, clear_after_runs):
            self.calls.append("resolve_absent")
            # the poison key is still in the result, so it cannot be counted absent
            assert "paper_trades#1" in [f.subject for f in result.findings]
            return []

    store = Poison()
    cfg = load_watcher_config()
    errs = await wmain._persist(store, [await _result(_TwoFindingCheck())], cfg, NOW)
    assert len(errs) == 1
    assert store.calls == [
        "upsert:paper_trades#1",
        "upsert:paper_trades#2",
        "resolve_absent",
        "record_run",
    ]


async def _result(check):
    from src.watcher.runner import make_context, run_check

    return await run_check(check, _OkDB(), make_context(NOW, {}), 5)


async def test_store_down_streak_one_alert_no_heartbeat_then_rearm() -> None:
    class Flaky(_FakeStore):
        def __init__(self):
            super().__init__()
            self.ok_ticks: set[int] = set()
            self.tick = 0

        async def upsert(self, f, now):
            self.tick += 1
            if self.tick not in self.ok_ticks:
                raise RuntimeError("disk full")
            return "opened"

    store = Flaky()
    store.ok_ticks = {5}  # ticks 1-4 fail (>= 3 consecutive), tick 5 is clean, 6-8 fail again
    sent: list[str] = []
    cfg = load_watcher_config()

    async def connect():
        return _OkDB()

    async def connect_store():
        return store

    async def send(t):
        sent.append(t)
        return True

    async def fake_sleep(_s):
        pass

    class _Always(_FindingCheck):
        interval_s = 0

    await wmain.run_loop(
        cfg,
        connect=connect,
        connect_store=connect_store,
        send=send,
        checks=[_Always()],
        sleep=fake_sleep,
        max_ticks=8,
    )
    assert sent == [
        "ASHWAX WATCHER SYSTEM watcher cannot write incidents: disk full",
        "ASHWAX WATCHER SYSTEM watcher cannot write incidents: disk full",
    ]  # one per streak: after tick 3, and again after the clean tick 5 re-armed it (tick 8)
    assert store.calls.count("heartbeat") == 1  # only the clean tick 5 beats


async def test_loop_survives_store_connect_failure() -> None:
    cfg = load_watcher_config()
    sent: list[str] = []

    async def connect():
        return _OkDB()

    async def connect_store():
        raise OSError("writer pool refused")

    async def send(t):
        sent.append(t)
        return True

    async def fake_sleep(_s):
        pass

    await wmain.run_loop(
        cfg,
        connect=connect,
        connect_store=connect_store,
        send=send,
        checks=[_FindingCheck()],
        sleep=fake_sleep,
        max_ticks=4,
    )
    assert sent == ["ASHWAX WATCHER SYSTEM watcher cannot write incidents: writer pool refused"]


async def test_dry_run_never_touches_store(monkeypatch, capsys) -> None:
    async def boom():
        raise AssertionError("dry-run must not open a writer")

    monkeypatch.setattr(wmain, "_connect_store", boom, raising=False)

    async def connect():
        return _OkDB()

    monkeypatch.setattr(wmain, "_connect", connect)
    monkeypatch.setattr(wmain, "ALL_CHECKS", [_FindingCheck()])
    assert await wmain._dry_run(replace(load_watcher_config())) == 0
    assert "1 findings" in capsys.readouterr().out


async def test_notifier_queries_see_only_open_rows_and_carry_notified_and_ack() -> None:
    # NOT_A_BUG (muted) and RESOLVED rows are never listed, so the notifier never sends them
    for method, args in (("unsent", ("P1",)), ("open_rows", ())):
        pool, conn = _pool(fetch=[_db_row(7, "OPEN")])
        out = await getattr(IncidentStore(pool), method)(*args)
        sql = conn.fetch.await_args.args[0]
        assert "lifecycle = 'OPEN'" in sql and "source = 'watcher'" in sql
        assert "notified_at" in sql and "acknowledged_at" in sql
        assert out[0].notified_at is None and out[0].acknowledged_at is None


async def test_resolved_rows_carry_notified_at_so_a_cleared_is_sent_only_if_alerted() -> None:
    pool, conn = _pool(fetch=[{**_db_row(8, "RESOLVED"), "notified_at": NOW}])
    out = await IncidentStore(pool).resolve_absent(_res("OK"), NOW, 1)
    assert "notified_at" in conn.fetch.await_args.args[0]
    assert out[0].notified_at == NOW


async def test_resolve_absent_of_an_unjudged_run_marks_never_notified_rows_notified() -> None:
    pool, conn = _pool(fetch=[_db_row(8, "RESOLVED")])
    res = replace(_res("OK"), judged=False)
    await IncidentStore(pool).resolve_absent(res, NOW, 1)
    sql, *args = conn.fetch.await_args.args
    assert "THEN COALESCE(notified_at, $4)" in sql and args[4] is True  # quiet close


async def test_a_skipped_tick_does_not_learn_what_a_failed_tick_staged(tmp_path) -> None:
    """Tick 1: the check runs and its incident write fails. Tick 2: the check is not due, other
    writes succeed. The staged signature must NOT be learned; the next run reports it again."""
    import json
    from datetime import timedelta

    from src.watcher.checks import logs as lg
    from src.watcher.logscan import LogScanner
    from src.watcher.runner import run_check
    from src.watcher.types import CheckContext

    class St:
        data: dict = {}

        async def get_state(self, k):
            return self.data.get(k)

        async def set_state(self, k, v):
            self.data[k] = v

    class DB:
        async def fetch(self, sql, *args):
            return [{"value": "{}"}] if "watcher_state" in sql else []

    class Store(_FakeStore):
        async def upsert(self, f, now):
            self.calls.append(f"upsert:{f.check_id}")
            if f.check_id == "logs.new_exception":
                raise RuntimeError("incident write failed")
            return "opened"

    st = St()
    ts = datetime.now(IST) - timedelta(seconds=5)
    (tmp_path / f"trading-{ts:%Y-%m-%d}.log").write_text(
        f"{ts:%d-%m-%Y %H:%M:%S}.000 | ERROR    | fakecomp             | fake brand new\n",
        encoding="utf-8",
    )
    chk = lg.NewException(LogScanner(tmp_path, st, window_minutes=60), st)

    class _Other(_FindingCheck):
        id = "c_other"
        interval_s = 0

    cfg = load_watcher_config()
    cfg = replace(
        cfg, checks={**cfg.checks, "logs.new_exception": {"lookback_days": 14, "max_seen": 99}}
    )
    store = Store()

    async def connect():
        return DB()

    async def connect_store():
        return store

    async def send(_t):
        return True

    async def nap(_s):
        pass

    await wmain.run_loop(
        cfg,
        connect=connect,
        connect_store=connect_store,
        send=send,
        checks=[chk, _Other()],
        sleep=nap,
        max_ticks=2,
    )
    assert store.calls.count("upsert:logs.new_exception") == 1  # ran in tick 1 only
    assert "upsert:c1" in store.calls[store.calls.index("upsert:logs.new_exception") + 1 :]
    assert "logs_seen" not in st.data and not chk._seen and chk._staged is None
    c = CheckContext(
        now=datetime.now(IST),
        trading_day=True,
        in_session=False,
        cfg=cfg.checks["logs.new_exception"],
        loops={},
    )
    again = await run_check(chk, DB(), c, 20.0)
    assert len(again.findings) == 1 and "brand new" in again.findings[0].subject
    assert json.loads("{}") == {}
