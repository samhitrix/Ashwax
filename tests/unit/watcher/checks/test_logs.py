"""Log checks over a real LogScanner reading FAKE log lines (made-up components and messages)."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from src.watcher.checks import ALL_CHECKS
from src.watcher.checks import logs as lg
from src.watcher.config import DEFAULT_PATH
from src.watcher.logscan import LogScanner
from src.watcher.runner import run_check
from src.watcher.types import CheckContext

IST = ZoneInfo("Asia/Kolkata")
DAY = datetime(2031, 3, 10, 11, 0, 0, tzinfo=IST)  # a Monday, in session
FAKE_AUTH = "Incorrect `api_key` or `access_token`."  # same shape as the broker SDK message


class FakeState:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get_state(self, key: str) -> str | None:
        return self.data.get(key)

    async def set_state(self, key: str, value: str) -> None:
        self.data[key] = value


class FakeDB:
    """Serves ``watcher_state`` reads from a FakeState."""

    def __init__(self, state: FakeState) -> None:
        self.state = state

    async def fetch(self, sql: str, *args):
        assert "watcher_state" in sql
        val = self.state.data.get(args[0])
        return [] if val is None else [{"value": val}]


def ctx(now: datetime = DAY, *, session: bool = True, trading: bool = True, cfg=None):
    return CheckContext(now=now, trading_day=trading, in_session=session, cfg=cfg or {}, loops={})


def line(ts: datetime, level: str, comp: str, msg: str) -> str:
    return (
        f"{ts:%d-%m-%Y %H:%M:%S}.{ts.microsecond // 1000:03d} | {level:<8} | {comp:<20} | {msg}\n"
    )


def put(tmp: Path, when: datetime, *lines: str) -> None:
    with (tmp / f"trading-{when:%Y-%m-%d}.log").open("ab") as fh:
        fh.write("".join(lines).encode("utf-8"))


def errors(n: int, end: datetime, span_s: int, msg: str, level: str = "ERROR") -> list[str]:
    step = span_s / max(n, 1)
    return [
        line(end - timedelta(seconds=span_s - i * step - 1), level, "fakecomp", msg)
        for i in range(n)
    ]


async def run(check, scanner_dir: Path, c: CheckContext, state: FakeState | None = None):
    return await run_check(check, FakeDB(state or FakeState()), c, 20.0)


def mk(tmp_path: Path):
    state = FakeState()
    sc = LogScanner(tmp_path, state, window_minutes=60)
    return sc, state


# ---- (a) a quiet fake day -------------------------------------------------------------------


async def test_quiet_day_yields_no_burst_or_repeat_finding(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    burst = lg.ErrorBurst(sc)
    repeat = lg.RepeatException(sc)
    start = datetime(2031, 3, 10, 0, 0, 0, tzinfo=IST)
    n_events = 0
    for h in range(24):
        t = start + timedelta(hours=h, minutes=30)
        batch = []
        for i in range(12):  # one noisy signature, about 300 a day
            batch.append(
                line(t + timedelta(minutes=i * 4), "ERROR", "fakecomp", f"fake poll failed id={i}")
            )
        for i in range(3):
            batch.append(
                line(t + timedelta(minutes=i * 15 + 1), "ERROR", f"comp{h}", f"odd thing {h} {i} z")
            )
        n_events += len(batch)
        put(tmp_path, t, *batch)
        now = t + timedelta(minutes=50)
        c = ctx(now, cfg={"per_5min": 40, "count": 15, "window_min": 10})
        for chk in (burst, repeat):
            r = await run_check(chk, FakeDB(state), c, 20.0)
            assert r.status == "OK", (h, chk.id, [f.message for f in r.findings])
    assert n_events > 350


# ---- (b) burst -----------------------------------------------------------------------------


async def test_sixty_events_in_five_minutes_is_one_p2_burst(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(tmp_path, DAY, *errors(60, DAY, 240, "fake outage"))
    c = ctx(cfg={"per_5min": 40})
    r = await run_check(lg.ErrorBurst(sc), FakeDB(state), c, 20.0)
    assert r.status == "FINDING" and len(r.findings) == 1
    f = r.findings[0]
    assert (f.check_id, f.severity, f.mode, f.subject) == (
        "logs.error_burst",
        "P2",
        "system",
        "log:error_burst",
    )
    assert f.message.startswith("SYSTEM ") and "60" in f.message
    assert f.evidence["count"] == 60 and f.evidence["window_min"] == 5
    assert f.evidence["top"][0]["count"] == 60


async def test_burst_is_p1_in_session_at_five_times_threshold_only(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(tmp_path, DAY, *errors(210, DAY, 240, "fake outage"))
    big = await run_check(lg.ErrorBurst(sc), FakeDB(state), ctx(cfg={"per_5min": 40}), 20.0)
    assert big.findings[0].severity == "P1"
    off = await run_check(
        lg.ErrorBurst(sc), FakeDB(state), ctx(session=False, cfg={"per_5min": 40}), 20.0
    )
    assert off.findings[0].severity == "P2"


async def test_warnings_do_not_count_toward_the_burst(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(tmp_path, DAY, *errors(100, DAY, 240, "fake slow", level="WARNING"))
    r = await run_check(lg.ErrorBurst(sc), FakeDB(state), ctx(cfg={"per_5min": 40}), 20.0)
    assert r.status == "OK"


# ---- (c) repeat ----------------------------------------------------------------------------


async def test_twenty_identical_events_in_ten_minutes_is_one_repeat(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(tmp_path, DAY, *errors(20, DAY, 500, "fake feed died id=77"))
    c = ctx(cfg={"count": 15, "window_min": 10})
    r = await run_check(lg.RepeatException(sc), FakeDB(state), c, 20.0)
    assert r.status == "FINDING" and len(r.findings) == 1
    f = r.findings[0]
    assert (f.check_id, f.severity, f.mode) == ("logs.repeat_exception", "P2", "system")
    assert f.subject.startswith("log:") and "fakecomp" in f.subject
    assert f.message.startswith("SYSTEM ") and "20" in f.message
    assert f.evidence["count"] == 20 and f.evidence["window_min"] == 10
    assert f.evidence["signature"] in f.subject


async def test_a_traceback_still_being_written_is_not_counted_yet(tmp_path: Path) -> None:
    """Only finished events count: a half-written traceback carries a provisional signature."""
    sc, state = mk(tmp_path)
    tb = [
        line(
            DAY - timedelta(seconds=5), "ERROR", "api_stdout", "Traceback (most recent call last):"
        ),
        line(DAY - timedelta(seconds=4), "ERROR", "api_stdout", '  File "x.py", line 3, in f'),
    ]
    put(tmp_path, DAY, *tb)
    await sc.scan(DAY)
    assert sc.window(5)  # visible in the raw window
    data = await lg.ErrorBurst(sc).fetch(FakeDB(state), ctx(cfg={"per_5min": 40}))
    assert data["events"] == []
    put(tmp_path, DAY, line(DAY - timedelta(seconds=3), "ERROR", "api_stdout", "ValueError: fake"))
    put(tmp_path, DAY, line(DAY - timedelta(seconds=2), "INFO", "fakecomp", "next"))
    await sc.scan(DAY + timedelta(seconds=30))
    data = await lg.ErrorBurst(sc).fetch(
        FakeDB(state), ctx(DAY + timedelta(seconds=30), cfg={"per_5min": 40})
    )
    assert len(data["events"]) == 1 and "ValueError" in data["events"][0]["signature"]


# ---- (d) new exception ---------------------------------------------------------------------


async def test_new_exception_first_run_learns_then_reports_only_new(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    chk = lg.NewException(sc, state)
    cfg = {"lookback_days": 14, "max_seen": 3000}
    put(tmp_path, DAY, line(DAY - timedelta(minutes=2), "ERROR", "fakecomp", "fake known failure"))
    r1 = await run_check(chk, FakeDB(state), ctx(cfg=cfg), 20.0)
    assert r1.status == "OK"
    assert "logs_seen" not in state.data  # staged only: stored once the run was persisted
    await chk.commit()
    stored = json.loads(state.data["logs_seen"])
    assert list(stored.values()) == ["2031-03-10"] and "known failure" in next(iter(stored))

    t2 = DAY + timedelta(minutes=2)
    put(
        tmp_path,
        t2,
        line(t2 - timedelta(seconds=30), "ERROR", "fakecomp", "fake known failure"),
        line(t2 - timedelta(seconds=20), "ERROR", "fakecomp", "fake brand new failure"),
    )
    r2 = await run_check(chk, FakeDB(state), ctx(t2, cfg=cfg), 20.0)
    assert r2.status == "FINDING" and len(r2.findings) == 1
    f = r2.findings[0]
    assert (f.check_id, f.severity, f.mode) == ("logs.new_exception", "P3", "system")
    assert f.message.startswith("SYSTEM ") and "brand new" in f.subject
    await chk.commit()
    assert len(json.loads(state.data["logs_seen"])) == 2

    t3 = t2 + timedelta(minutes=2)
    r3 = await run_check(chk, FakeDB(state), ctx(t3, cfg=cfg), 20.0)
    assert r3.status == "OK"  # learned: not reported again


async def test_new_exception_prunes_by_lookback_and_caps_the_set(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    old = {"fakecomp|ancient": "2031-02-01", "fakecomp|recent": "2031-03-08"}
    state.data["logs_seen"] = json.dumps(old)
    put(tmp_path, DAY, line(DAY - timedelta(minutes=1), "ERROR", "fakecomp", "fresh zed"))
    chk = lg.NewException(sc, state)
    await run(chk, tmp_path, ctx(cfg={"lookback_days": 14, "max_seen": 3000}), state)
    await chk.commit()
    assert set(json.loads(state.data["logs_seen"])) == {"fakecomp|recent", "fakecomp|fresh zed"}

    state.data["logs_seen"] = json.dumps(
        {f"fakecomp|s{i}": f"2031-03-0{1 + i % 9}" for i in range(30)}
    )
    t = DAY + timedelta(minutes=5)
    put(tmp_path, t, line(t - timedelta(minutes=1), "ERROR", "fakecomp", "another zed"))
    chk = lg.NewException(sc, state)
    await run(chk, tmp_path, ctx(t, cfg={"lookback_days": 14, "max_seen": 10}), state)
    await chk.commit()
    kept = json.loads(state.data["logs_seen"])
    assert len(kept) == 10 and "fakecomp|another zed" in kept


async def test_new_exception_without_a_store_still_works_in_memory(tmp_path: Path) -> None:
    """The first tick of the engine runs before the writer store exists: state is held, nothing raises."""
    state = lg.LateState()
    sc = LogScanner(tmp_path, state, window_minutes=60)
    put(tmp_path, DAY, line(DAY - timedelta(minutes=1), "ERROR", "fakecomp", "fake early"))
    chk = lg.NewException(sc, state)
    r = await run_check(
        chk, FakeDB(FakeState()), ctx(cfg={"lookback_days": 14, "max_seen": 99}), 20.0
    )
    assert r.status == "OK"
    await chk.commit()
    backing = FakeState()
    state.bind(backing)
    await state.set_state("k", "v")
    assert (
        backing.data["k"] == "v" and "logs_seen" in backing.data
    )  # held writes flushed once bound


# ---- (e) telegram parse --------------------------------------------------------------------


async def test_telegram_parse_finds_the_fake_line_and_ignores_others(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(
        tmp_path,
        DAY,
        line(
            DAY - timedelta(minutes=10),
            "WARNING",
            "fake_notifier",
            "send failed: Bad Request: can't parse entities: fake tag at byte offset 5",
        ),
        line(DAY - timedelta(minutes=9), "ERROR", "fake_notifier", "send failed: timeout"),
        line(
            DAY - timedelta(minutes=8),
            "INFO",
            "fake_notifier",
            "can't parse entities (info is never kept)",
        ),
    )
    r = await run_check(lg.TelegramParse(sc), FakeDB(state), ctx(cfg={"window_min": 60}), 20.0)
    assert r.status == "FINDING" and len(r.findings) == 1
    f = r.findings[0]
    assert (f.check_id, f.severity, f.mode) == ("logs.telegram_parse", "P3", "system")
    assert f.message.startswith("SYSTEM ") and f.evidence["count"] == 1


async def test_telegram_parse_quiet_without_a_match(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(
        tmp_path,
        DAY,
        line(DAY - timedelta(minutes=9), "ERROR", "fake_notifier", "send failed: timeout"),
    )
    r = await run_check(lg.TelegramParse(sc), FakeDB(state), ctx(cfg={"window_min": 60}), 20.0)
    assert r.status == "OK"


# ---- broker auth ---------------------------------------------------------------------------

AUTH_CFG = {"pattern": "Incorrect `api_key` or `access_token`", "count": 3, "window_min": 5}


async def test_broker_auth_in_session_hits_are_p2_then_p1(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(
        tmp_path,
        DAY,
        *errors(
            5, DAY, 120, f"fake_call_failed err=TokenException('{FAKE_AUTH}')", level="WARNING"
        ),
    )
    r = await run_check(lg.BrokerAuth(sc), FakeDB(state), ctx(cfg=AUTH_CFG), 20.0)
    assert r.status == "FINDING" and len(r.findings) == 1
    f = r.findings[0]
    assert (f.check_id, f.severity, f.mode, f.subject) == (
        "logs.broker_auth",
        "P2",
        "system",
        "log:broker_auth",
    )
    assert f.message.startswith("SYSTEM ") and f.evidence["count"] == 5

    t = DAY + timedelta(minutes=10)
    put(tmp_path, t, *errors(25, t, 200, f"fake_call_failed err=TokenException('{FAKE_AUTH}')"))
    r = await run_check(lg.BrokerAuth(sc), FakeDB(state), ctx(t, cfg=AUTH_CFG), 20.0)
    assert r.findings[0].severity == "P1"


async def test_broker_auth_below_count_is_quiet(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(tmp_path, DAY, *errors(2, DAY, 60, f"x TokenException('{FAKE_AUTH}')", level="WARNING"))
    r = await run_check(lg.BrokerAuth(sc), FakeDB(state), ctx(cfg=AUTH_CFG), 20.0)
    assert r.status == "OK"


async def test_broker_auth_ignores_the_nightly_token_rotation(tmp_path: Path) -> None:
    """The broker rejects the old token every night until the engine renews it (about 04:30 to
    06:45): not a fault. Judged only on a trading day from 07:15 to 15:45."""
    sc, state = mk(tmp_path)
    night = datetime(2031, 3, 10, 5, 0, 0, tzinfo=IST)
    put(
        tmp_path,
        night,
        *errors(50, night, 200, f"x TokenException('{FAKE_AUTH}')", level="WARNING"),
    )
    chk = lg.BrokerAuth(sc)
    c = ctx(night, session=False, cfg=AUTH_CFG)
    r = await run_check(chk, FakeDB(state), c, 20.0)
    assert r.status == "OK" and r.judged is False
    sat = datetime(2031, 3, 8, 11, 0, 0, tzinfo=IST)
    put(tmp_path, sat, *errors(50, sat, 200, f"x TokenException('{FAKE_AUTH}')", level="WARNING"))
    r = await run_check(
        lg.BrokerAuth(LogScanner(tmp_path, FakeState(), window_minutes=60)),
        FakeDB(state),
        ctx(sat, session=False, trading=False, cfg=AUTH_CFG),
        20.0,
    )
    assert r.status == "OK" and r.judged is False


def test_broker_auth_config_pattern_matches_a_fake_line_of_the_real_shape() -> None:
    cfg = json.loads(DEFAULT_PATH.read_text(encoding="utf-8"))["checks"]["logs.broker_auth"]
    assert cfg["pattern"] in f"fake_call_failed err=TokenException('{FAKE_AUTH}')"


# ---- (f) purity, (g) unknown ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["ErrorBurst", "RepeatException", "TelegramParse", "BrokerAuth"])
async def test_evaluate_never_mutates_its_input(tmp_path: Path, name: str) -> None:
    sc, state = mk(tmp_path)
    cfgs = {
        "ErrorBurst": {"per_5min": 3},
        "RepeatException": {"count": 3, "window_min": 10},
        "TelegramParse": {"window_min": 60},
        "BrokerAuth": AUTH_CFG,
    }
    msg = {
        "TelegramParse": "x can't parse entities y",
        "BrokerAuth": f"x TokenException('{FAKE_AUTH}')",
    }.get(name, "fake same failure")
    put(
        tmp_path,
        DAY,
        *errors(6, DAY, 120, msg, level="WARNING" if name == "TelegramParse" else "ERROR"),
    )
    chk = getattr(lg, name)(sc)
    c = ctx(cfg=cfgs[name])
    data = await chk.fetch(FakeDB(state), c)
    before = copy.deepcopy(data)
    out = chk.evaluate(data, c)
    assert data == before and out


async def test_new_exception_evaluate_is_pure(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    chk = lg.NewException(sc, state)
    cfg = {"lookback_days": 14, "max_seen": 3000}
    await run_check(chk, FakeDB(state), ctx(cfg=cfg), 20.0)
    await chk.commit()
    t = DAY + timedelta(minutes=2)
    put(tmp_path, t, line(t - timedelta(seconds=5), "ERROR", "fakecomp", "fake never seen"))
    c = ctx(t, cfg=cfg)
    data = await chk.fetch(FakeDB(state), c)
    before = copy.deepcopy(data)
    assert chk.evaluate(data, c) and data == before


class RaisingScanner:
    async def scan(self, now):
        raise OSError("fake disk gone")

    def window(self, minutes, levels=None, include_pending=True):
        return []


@pytest.mark.parametrize("name", ["ErrorBurst", "RepeatException", "TelegramParse", "BrokerAuth"])
async def test_a_scanner_that_raises_is_unknown_not_a_crash(name: str) -> None:
    chk = getattr(lg, name)(RaisingScanner())
    r = await run_check(
        chk,
        FakeDB(FakeState()),
        ctx(cfg=AUTH_CFG | {"per_5min": 1, "count": 1, "window_min": 5}),
        20.0,
    )
    assert r.status == "UNKNOWN" and "fake disk gone" in r.detail


async def test_new_exception_scanner_failure_is_unknown() -> None:
    r = await run_check(
        lg.NewException(RaisingScanner(), FakeState()),
        FakeDB(FakeState()),
        ctx(cfg={"lookback_days": 14, "max_seen": 10}),
        20.0,
    )
    assert r.status == "UNKNOWN"


# ---- registration --------------------------------------------------------------------------


def test_log_checks_are_registered_in_group_logs_and_configured() -> None:
    raw = json.loads(DEFAULT_PATH.read_text(encoding="utf-8"))["checks"]
    by_id = {c.id: c for c in ALL_CHECKS}
    ids = [
        "logs.error_burst",
        "logs.repeat_exception",
        "logs.new_exception",
        "logs.telegram_parse",
        "logs.broker_auth",
        "logs.strategy_blocked",
    ]
    for cid in ids:
        assert by_id[cid].group == "logs" and cid in raw, cid
    assert raw["logs.error_burst"] == {"per_5min": 40} or "per_5min" in raw["logs.error_burst"]
    assert raw["logs.broker_auth"]["count"] == 3 and raw["logs.broker_auth"]["window_min"] == 5
    assert raw["logs.new_exception"]["lookback_days"] == 14
    scanners = {id(by_id[c]._scanner) for c in ids}
    assert len(scanners) == 1  # one shared scanner


# ---- a wrong log folder is UNKNOWN, a fresh day is not ---------------------------------------

_ALL_CFG = AUTH_CFG | {
    "per_5min": 40,
    "count": 15,
    "window_min": 10,
    "lookback_days": 14,
    "max_seen": 99,
}


def _all_five(sc, state):
    return [
        lg.StrategyBlocked(sc),
        lg.ErrorBurst(sc),
        lg.RepeatException(sc),
        lg.NewException(sc, state),
        lg.TelegramParse(sc),
        lg.BrokerAuth(sc),
    ]


async def test_missing_log_directory_is_unknown_for_every_log_check(tmp_path: Path) -> None:
    state = FakeState()
    sc = LogScanner(tmp_path / "no_such_dir", state, window_minutes=60)
    for chk in _all_five(sc, state):
        r = await run_check(chk, FakeDB(state), ctx(cfg=_ALL_CFG), 20.0)
        assert r.status == "UNKNOWN", chk.id
        assert "log directory not found" in r.detail


async def test_existing_log_directory_without_todays_file_is_ok(tmp_path: Path) -> None:
    state = FakeState()
    sc = LogScanner(tmp_path, state, window_minutes=60)
    for chk in _all_five(sc, state):
        r = await run_check(chk, FakeDB(state), ctx(cfg=_ALL_CFG), 20.0)
        assert r.status == "OK", chk.id


async def test_unreadable_todays_log_is_unknown_for_every_log_check(
    tmp_path: Path, monkeypatch
) -> None:
    from src.watcher import logscan

    put(tmp_path, DAY, line(DAY, "ERROR", "fakecomp", "boom"))

    def deny(*a, **k):
        raise PermissionError("fake: access denied")

    monkeypatch.setattr(logscan, "_read_chunk", deny)
    state = FakeState()
    sc = LogScanner(tmp_path, state, window_minutes=60)
    for chk in _all_five(sc, state):  # one shared scanner: each check must see the failure
        r = await run_check(chk, FakeDB(state), ctx(cfg=_ALL_CFG), 20.0)
        assert r.status == "UNKNOWN", chk.id


async def test_new_signature_is_reported_again_until_its_run_was_committed(tmp_path: Path) -> None:
    """If the incident could not be stored (no commit), the signature is not "learned": the next
    run reports it again, so a failed upsert never loses the P3."""
    sc, state = mk(tmp_path)
    chk = lg.NewException(sc, state)
    cfg = {"lookback_days": 14, "max_seen": 3000}
    await run_check(chk, FakeDB(state), ctx(cfg=cfg), 20.0)
    await chk.commit()  # first run learns the (empty) set
    t = DAY + timedelta(minutes=2)
    put(tmp_path, t, line(t - timedelta(seconds=5), "ERROR", "fakecomp", "fake lost if learned"))
    r1 = await run_check(chk, FakeDB(state), ctx(t, cfg=cfg), 20.0)
    assert len(r1.findings) == 1  # persist failed here: no commit
    t2 = t + timedelta(minutes=2)
    r2 = await run_check(chk, FakeDB(state), ctx(t2, cfg=cfg), 20.0)
    assert len(r2.findings) == 1 and r2.findings[0].dedup_key == r1.findings[0].dedup_key
    await chk.commit()  # now it was stored
    r3 = await run_check(chk, FakeDB(state), ctx(t2 + timedelta(minutes=2), cfg=cfg), 20.0)
    assert r3.status == "OK"


# ---- strategy blocked by a system fault ------------------------------------------------------

BLOCK_CFG = {"count": 3, "window_min": 30}
G9_MSG = (
    "strategy=fake_desk | fake_desk_g9_no_verdict underlying=FAKE:IDX "
    "- LLM gate required, cycle skipped (no provider configured)"
)


async def test_strategy_blocked_names_the_strategy_and_the_fix(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(tmp_path, DAY, *errors(4, DAY, 600, G9_MSG, level="WARNING"))
    r = await run_check(lg.StrategyBlocked(sc), FakeDB(state), ctx(cfg=BLOCK_CFG), 20.0)
    assert r.status == "FINDING" and len(r.findings) == 1
    f = r.findings[0]
    assert (f.check_id, f.severity, f.mode) == ("logs.strategy_blocked", "P2", "system")
    assert f.message.startswith("SYSTEM fake_desk cannot trade") and "API key" in f.message
    assert f.evidence["strategy"] == "fake_desk" and f.evidence["count"] == 4
    assert "FAKE:IDX" not in json.dumps(f.evidence)  # never a raw log line in the evidence


async def test_strategy_blocked_uses_the_default_strategy_when_the_line_names_none(
    tmp_path: Path,
) -> None:
    sc, state = mk(tmp_path)
    msg = "scan skipped slot=a reason=no_llm_provider"
    put(tmp_path, DAY, *errors(3, DAY, 300, msg, level="WARNING"))
    r = await run_check(lg.StrategyBlocked(sc), FakeDB(state), ctx(cfg=BLOCK_CFG), 20.0)
    assert r.findings[0].evidence["strategy"] == "llm_intraday_agent"


async def test_strategy_blocked_below_count_or_unrelated_lines_is_quiet(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(tmp_path, DAY, *errors(2, DAY, 300, G9_MSG, level="WARNING"))  # under count
    put(tmp_path, DAY, *errors(9, DAY, 300, "strategy=x | seller_desk_cycle_no_trade", "WARNING"))
    r = await run_check(lg.StrategyBlocked(sc), FakeDB(state), ctx(cfg=BLOCK_CFG), 20.0)
    assert r.status == "OK"


async def test_strategy_blocked_is_not_judged_outside_the_session(tmp_path: Path) -> None:
    sc, state = mk(tmp_path)
    put(tmp_path, DAY, *errors(9, DAY, 300, G9_MSG, level="WARNING"))
    r = await run_check(
        lg.StrategyBlocked(sc), FakeDB(state), ctx(session=False, cfg=BLOCK_CFG), 20.0
    )
    assert r.status == "OK" and r.judged is False


def test_strategy_blocked_config_is_shipped() -> None:
    raw = json.loads(DEFAULT_PATH.read_text(encoding="utf-8"))["checks"]
    assert raw["logs.strategy_blocked"] == {"count": 3, "window_min": 30}
