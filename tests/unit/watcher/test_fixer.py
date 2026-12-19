"""Fix requests, watcher side. Fake store, fake writer, fake clock; all values are made up."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from src.watcher import __main__ as wmain
from src.watcher import fixer as fx
from src.watcher.config import FixConfig, load_watcher_config
from src.watcher.notify import NotifyConfig, WatcherNotifier
from src.watcher.settings import FIX_ACTIONS
from src.watcher.store import IncidentRow

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2031, 3, 4, 11, 0, tzinfo=IST)
CHECK = "logs.broker_auth"
ACTION = "token_check_now"
MIN = timedelta(minutes=1)


@dataclass
class _Incident:
    id: int
    check_id: str
    lifecycle: str = "OPEN"
    dedup_key: str = ""
    message: str = "SYSTEM made-up fault on TESTSYM"
    resolved_at: datetime | None = None


class _Writer:
    """In-memory FixRequests: same interface, same ``refusal`` rule as the real one."""

    def __init__(self) -> None:
        self.incidents: dict[int, _Incident] = {}
        self.runs: dict[str, tuple[str, datetime]] = {}
        self.rows: list[dict[str, Any]] = []
        self.mark_error: Exception | None = None

    def add(self, check_id: str = CHECK, incident_id: int = 41, **kw: Any) -> _Incident:
        inc = _Incident(incident_id, check_id, dedup_key=f"{check_id}:system:fake", **kw)
        self.incidents[incident_id] = inc
        return inc

    async def request(
        self, incident_id: int, action: str, requested_by: str, now: datetime, fix: FixConfig
    ) -> fx.Requested:
        inc = self.incidents.get(incident_id)
        if inc is None:
            return fx.Requested("no_incident")
        same = [r for r in self.rows if self.incidents[r["incident_id"]].dedup_key == inc.dedup_key]
        day = fx.ist_day_start(now)
        cutoff = now - timedelta(seconds=fix.verify_after_s)
        refusal = fx.refusal(
            is_open=inc.lifecycle == "OPEN",
            tries=sum(1 for r in same if r["created_at"] >= day),
            busy=any(
                r["status"] in ("PENDING", "RUNNING")
                or (r["status"] == "DONE" and r["finished_at"] > cutoff)
                for r in same
            ),
            fix=fix,
        )
        if refusal:
            return fx.Requested(refusal)
        row = {
            "id": len(self.rows) + 1,
            "incident_id": incident_id,
            "action": action,
            "requested_by": requested_by,
            "status": "PENDING",
            "created_at": now,
            "finished_at": None,
            "result": None,
            "outcome_notified_at": None,
        }
        self.rows.append(row)
        return fx.Requested("created", row["id"])

    async def expire_stale(self, now: datetime) -> None:
        for r in self.rows:
            if r["status"] in ("PENDING", "RUNNING") and r["created_at"] < now - fx.STALE_AFTER:
                r.update(status="FAILED", finished_at=now, result=fx.STALE_RESULT)

    async def unreported(self) -> list[dict[str, Any]]:
        out = []
        for r in self.rows:
            if r["status"] in ("PENDING", "RUNNING") or r["outcome_notified_at"]:
                continue
            inc = self.incidents[r["incident_id"]]
            run = self.runs.get(inc.check_id)
            out.append(
                {
                    **r,
                    "lifecycle": inc.lifecycle,
                    "resolved_at": inc.resolved_at,
                    "message": inc.message,
                    "open_again": any(
                        o.lifecycle == "OPEN" and o.dedup_key == inc.dedup_key and o.id != inc.id
                        for o in self.incidents.values()
                    ),
                    "run_status": run[0] if run else None,
                    "last_run": run[1] if run else None,
                }
            )
        return out

    async def mark_reported(self, request_id: int, now: datetime) -> None:
        if self.mark_error:
            raise self.mark_error
        self.rows[request_id - 1]["outcome_notified_at"] = now

    def finish(self, status: str, at: datetime, result: str = "made-up result") -> None:
        self.rows[-1].update(status=status, finished_at=at, result=result)

    def resolve_on_run(self, inc: _Incident, at: datetime, run_status: str = "OK") -> None:
        inc.lifecycle, inc.resolved_at = "RESOLVED", at
        self.runs[inc.check_id] = (run_status, at)


class _Store:
    """watcher_state plus the open incidents."""

    def __init__(self, world: _Writer, state: dict[str, str]) -> None:
        self.world = world
        self.state = state

    async def get_state(self, key: str) -> str | None:
        return self.state.get(key)

    async def set_state(self, key: str, value: str) -> None:
        self.state[key] = value

    async def open_rows(self) -> list[IncidentRow]:
        return [
            IncidentRow(i.id, i.dedup_key, i.check_id, "P2", "system", i.message, T0, T0, 1)
            for i in self.world.incidents.values()
            if i.lifecycle == "OPEN"
        ]


class _Send:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.ok = True

    async def __call__(self, text: str) -> bool:
        if not self.ok:
            return False
        self.texts.append(text)
        return True


class _Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def _cfg(**fix: Any) -> Any:
    # A short verify window keeps the timelines below short; the shipped one is tested on its own.
    fix = {"enabled": True, "verify_after_s": 120, **fix}
    return replace(load_watcher_config(), fix=FixConfig(**fix))


def _open_state() -> dict[str, str]:
    return {"mode": "fix", **{f"fix_on:{a}": "1" for a in FIX_ACTIONS}}


def _make(
    state: dict[str, str] | None = None, cfg: Any = None, reload: Any = None
) -> tuple[fx.Fixer, _Store, _Writer, _Send]:
    w = _Writer()
    store = _Store(w, _open_state() if state is None else state)
    send = _Send()
    notifier = WatcherNotifier(store, send, NotifyConfig(15, "15:50", "09:05", "08:45"))  # type: ignore[arg-type]
    f = fx.Fixer(store, w, cfg or _cfg(), notifier, _Clock(), reload=reload)  # type: ignore[arg-type]
    return f, store, w, send


def _headers(send: _Send) -> list[str]:
    return [t.splitlines()[0] for t in send.texts]


# --- requesting -----------------------------------------------------------------------------


async def test_all_gates_open_makes_one_pending_request() -> None:
    f, _, w, send = _make()
    w.add()
    await f.tick(T0)
    assert [(r["incident_id"], r["action"], r["requested_by"], r["status"]) for r in w.rows] == [
        (41, ACTION, "watcher", "PENDING")
    ]
    assert send.texts == []


@pytest.mark.parametrize(
    ("enabled", "state"),
    [
        (False, _open_state()),
        (True, {**_open_state(), "mode": "alert"}),
        (True, {**_open_state(), f"fix_on:{ACTION}": "0"}),
        (True, {}),
    ],
    ids=["config-off", "alert-mode", "switch-off", "nothing-stored"],
)
async def test_no_request_when_a_gate_is_closed(enabled: bool, state: dict[str, str]) -> None:
    f, _, w, _ = _make(dict(state), _cfg(enabled=enabled))
    w.add()
    await f.tick(T0)
    assert w.rows == []


@pytest.mark.parametrize(
    "check_id",
    [
        "orders.no_stop",
        "money.pnl_mismatch",
        "money.recon_stale_or_gaps",
        "live.candles_stale",
        "live.loop_stale",
    ],
)
async def test_no_request_for_a_check_without_an_action(check_id: str) -> None:
    f, _, w, _ = _make()
    w.add(check_id)
    await f.tick(T0)
    assert w.rows == []


@pytest.mark.parametrize("lifecycle", ["NOT_A_BUG", "RESOLVED"])
async def test_no_request_for_a_muted_or_resolved_incident(lifecycle: str) -> None:
    f, _, w, _ = _make()
    w.add(lifecycle=lifecycle)
    await f.tick(T0)
    assert w.rows == []


@pytest.mark.parametrize("status", ["PENDING", "RUNNING"])
async def test_an_unfinished_request_blocks_a_second_one(status: str) -> None:
    f, _, w, _ = _make()
    w.add()
    await f.tick(T0)
    w.rows[0]["status"] = status
    await f.tick(T0 + MIN)
    assert len(w.rows) == 1


async def test_a_done_request_blocks_the_next_try_until_it_can_be_verified() -> None:
    f, _, w, _ = _make()
    w.add()
    await f.tick(T0)
    w.finish("DONE", T0 + MIN)
    await f.tick(T0 + 2 * MIN)
    assert len(w.rows) == 1
    await f.tick(T0 + 4 * MIN)
    assert len(w.rows) == 2


async def test_two_attempts_a_day_then_none_then_again_the_next_ist_day() -> None:
    f, _, w, _ = _make()
    w.add()
    now = T0
    for _ in range(6):
        await f.tick(now)
        if w.rows[-1]["status"] == "PENDING":
            w.finish("REFUSED", now)
        now += 5 * MIN
    assert len(w.rows) == 2
    await f.tick(T0.replace(hour=23, minute=59))
    assert len(w.rows) == 2
    await f.tick((T0 + timedelta(days=1)).replace(hour=0, minute=1))
    assert len(w.rows) == 3


def test_ist_day_start_is_ist_midnight_whatever_the_input_zone() -> None:
    utc_evening = datetime(2031, 3, 3, 20, 0, tzinfo=ZoneInfo("UTC"))  # 01:30 IST on 4 March
    assert fx.ist_day_start(utc_evening) == datetime(2031, 3, 4, tzinfo=IST)


@pytest.mark.parametrize(
    ("configured", "tries", "expected"),
    [
        (2, 1, None),
        (2, 2, "tries_used"),
        (50, 4, None),
        (50, 5, "tries_used"),
        (1, 1, "tries_used"),
    ],
)
def test_tries_are_capped_at_the_config_value_and_at_five(
    configured: int, tries: int, expected: str | None
) -> None:
    fix = FixConfig(True, configured, 120)
    assert fx.refusal(is_open=True, tries=tries, busy=False, fix=fix) == expected


def test_refusal_order() -> None:
    fix = FixConfig(True)
    assert fx.refusal(is_open=False, tries=9, busy=True, fix=fix) == "not_open"
    assert fx.refusal(is_open=True, tries=9, busy=True, fix=fix) == "busy"


# --- outcomes -------------------------------------------------------------------------------


async def _done(f: fx.Fixer, w: _Writer) -> _Incident:
    """One incident with one request, finished DONE at T0 + 1 min."""
    inc = w.add()
    await f.tick(T0)
    w.finish("DONE", T0 + MIN)
    return inc


async def test_done_and_resolved_on_a_judged_ok_run_is_fixed_exactly_once() -> None:
    f, _, w, send = _make()
    inc = await _done(f, w)
    w.resolve_on_run(inc, T0 + 2 * MIN)
    await f.tick(T0 + 2 * MIN)
    assert send.texts == []  # younger than verify_after_s
    await f.tick(T0 + 4 * MIN)
    await f.tick(T0 + 5 * MIN)
    assert len(send.texts) == 1
    text = send.texts[0]
    assert text.startswith("SYSTEM FIX: FIXED\n")
    assert FIX_ACTIONS[ACTION].label in text
    assert "Incident #41" in text and "TESTSYM" in text and "Result:" in text
    assert w.rows[0]["outcome_notified_at"] == T0 + 4 * MIN


@pytest.mark.parametrize("source", ["shipped-config", "code-default"])
async def test_an_incident_that_clears_after_two_clean_120s_runs_is_fixed(source: str) -> None:
    shipped = load_watcher_config()
    fix = shipped.fix if source == "shipped-config" else FixConfig()
    f, _, w, send = _make(cfg=replace(shipped, fix=replace(fix, enabled=True)))
    inc = await _done(f, w)
    second_clean_run = T0 + MIN + timedelta(seconds=270)
    now = T0 + MIN
    while now <= T0 + 12 * MIN:  # a watcher tick every 30 s
        if now == T0 + MIN + timedelta(seconds=150):
            w.runs[CHECK] = ("OK", now)  # first clean run: the incident stays open
        if now == second_clean_run:
            assert inc.lifecycle == "OPEN" and send.texts == []
            w.resolve_on_run(inc, now)
        await f.tick(now)
        now += timedelta(seconds=30)
    assert _headers(send) == ["SYSTEM FIX: FIXED"]
    assert len(w.rows) == 1  # and no second try was opened while it was clearing


async def test_the_evidence_survives_later_runs_of_the_check() -> None:
    f, _, w, send = _make()
    inc = await _done(f, w)
    w.resolve_on_run(inc, T0 + 2 * MIN)
    await f.tick(T0 + 2 * MIN)
    w.runs[CHECK] = ("NOT_JUDGED", T0 + 3 * MIN)
    await f.tick(T0 + 4 * MIN)
    assert _headers(send) == ["SYSTEM FIX: FIXED"]


@pytest.mark.parametrize("run_status", ["NOT_JUDGED", "UNKNOWN", "FINDING"])
async def test_resolved_without_a_judged_ok_run_is_not_verified(run_status: str) -> None:
    f, _, w, send = _make()
    inc = await _done(f, w)
    w.resolve_on_run(inc, T0 + 2 * MIN, run_status)
    await f.tick(T0 + 2 * MIN)
    w.runs[CHECK] = ("OK", T0 + 3 * MIN)  # a later clean run does not make it a fix
    await f.tick(T0 + 4 * MIN)
    assert _headers(send) == ["SYSTEM FIX: NOT VERIFIED"]


async def test_resolved_by_hand_is_not_verified() -> None:
    f, _, w, send = _make()
    inc = await _done(f, w)
    w.runs[CHECK] = ("OK", T0 + 2 * MIN)
    inc.lifecycle, inc.resolved_at = "RESOLVED", T0 + 2 * MIN + timedelta(seconds=7)
    await f.tick(T0 + 4 * MIN)
    assert _headers(send) == ["SYSTEM FIX: NOT VERIFIED"]


async def test_muted_by_hand_is_not_verified() -> None:
    f, _, w, send = _make()
    inc = await _done(f, w)
    inc.lifecycle = "NOT_A_BUG"
    w.runs[CHECK] = ("OK", T0 + 2 * MIN)
    await f.tick(T0 + 4 * MIN)
    assert _headers(send) == ["SYSTEM FIX: NOT VERIFIED"]
    assert "muted" in send.texts[0]


async def test_an_ok_run_from_before_the_action_finished_is_not_evidence() -> None:
    f, _, w, send = _make()
    inc = await _done(f, w)
    w.resolve_on_run(inc, T0 + timedelta(seconds=30))
    await f.tick(T0 + 4 * MIN)
    assert _headers(send) == ["SYSTEM FIX: NOT VERIFIED"]


async def test_done_and_still_open_is_fix_failed_once_and_the_incident_stays_open() -> None:
    f, store, w, send = _make()
    inc = await _done(f, w)
    store.state["mode"] = "alert"  # no second try, so only the outcome is in play
    await f.tick(T0 + 4 * MIN)
    await f.tick(T0 + 5 * MIN)
    assert _headers(send) == ["SYSTEM FIX: FIX FAILED"]
    assert "still open" in send.texts[0]
    assert inc.lifecycle == "OPEN"


async def test_resolved_and_then_open_again_is_fix_failed() -> None:
    f, store, w, send = _make()
    inc = await _done(f, w)
    store.state["mode"] = "alert"
    w.resolve_on_run(inc, T0 + 2 * MIN)
    await f.tick(T0 + 2 * MIN)
    again = w.add(incident_id=42)
    assert again.dedup_key == inc.dedup_key
    await f.tick(T0 + 4 * MIN)
    assert _headers(send) == ["SYSTEM FIX: FIX FAILED"]


@pytest.mark.parametrize(
    ("status", "header"), [("REFUSED", "FIX REFUSED"), ("FAILED", "FIX FAILED")]
)
async def test_refused_and_failed_are_reported_once_at_once(status: str, header: str) -> None:
    f, store, w, send = _make()
    w.add()
    await f.tick(T0)
    store.state["mode"] = "alert"
    w.finish(status, T0 + timedelta(seconds=10), "made-up reason")
    await f.tick(T0 + timedelta(seconds=30))
    await f.tick(T0 + MIN)
    assert _headers(send) == [f"SYSTEM FIX: {header}"]
    assert "Result: made-up reason" in send.texts[0]


async def test_reports_still_go_out_after_fix_mode_is_switched_off() -> None:
    f, store, w, send = _make()
    await _done(f, w)
    store.state.clear()
    await f.tick(T0 + 4 * MIN)
    assert len(send.texts) == 1


async def test_a_failed_send_is_retried_on_the_next_tick() -> None:
    f, store, w, send = _make()
    w.add()
    await f.tick(T0)
    store.state["mode"] = "alert"
    w.finish("REFUSED", T0)
    send.ok = False
    await f.tick(T0 + MIN)
    assert w.rows[0]["outcome_notified_at"] is None
    send.ok = True
    await f.tick(T0 + 2 * MIN)
    assert len(send.texts) == 1 and w.rows[0]["outcome_notified_at"] == T0 + 2 * MIN


async def test_a_sent_message_whose_mark_failed_is_not_sent_again() -> None:
    f, store, w, send = _make()
    w.add()
    await f.tick(T0)
    store.state["mode"] = "alert"
    w.finish("REFUSED", T0)
    w.mark_error = RuntimeError("made-up db error")
    await f.tick(T0 + MIN)
    await f.tick(T0 + 2 * MIN)
    assert len(send.texts) == 1
    w.mark_error = None
    await f.tick(T0 + 3 * MIN)
    assert len(send.texts) == 1 and w.rows[0]["outcome_notified_at"] == T0 + 3 * MIN


async def test_sending_stops_when_the_tick_budget_is_spent() -> None:
    f, _, w, send = _make(state={})
    for n in (41, 42):
        inc = w.add(incident_id=n)
        inc.dedup_key += str(n)
        await w.request(n, ACTION, "dashboard", T0, FixConfig(True))
        w.finish("REFUSED", T0)
    clock = f._clock

    async def slow(text: str) -> bool:
        clock.t += fx.SEND_BUDGET_S + 1
        return await send(text)

    f._notifier._send = slow
    await f.tick(T0 + MIN)
    assert len(send.texts) == 1
    await f.tick(T0 + 2 * MIN)
    assert len(send.texts) == 2


async def test_text_is_html_escaped() -> None:
    f, store, w, send = _make()
    inc = w.add()
    inc.message = "SYSTEM <b>made-up</b> & more"
    await f.tick(T0)
    store.state["mode"] = "alert"
    w.finish("FAILED", T0, "<script>")
    await f.tick(T0 + MIN)
    assert "&lt;b&gt;made-up&lt;/b&gt; &amp; more" in send.texts[0]
    assert "&lt;script&gt;" in send.texts[0]


# --- stale requests -------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["PENDING", "RUNNING"])
async def test_a_request_older_than_ten_minutes_fails_and_is_reported_once(status: str) -> None:
    f, store, w, send = _make()
    w.add()
    await f.tick(T0)
    w.rows[0]["status"] = status
    store.state["mode"] = "alert"
    await f.tick(T0 + 9 * MIN)
    assert w.rows[0]["status"] == status and send.texts == []
    await f.tick(T0 + 11 * MIN)
    await f.tick(T0 + 12 * MIN)
    assert w.rows[0]["status"] == "FAILED"
    assert _headers(send) == ["SYSTEM FIX: FIX FAILED"]
    assert "engine did not process" in send.texts[0]


async def test_a_stale_request_still_counts_as_a_try() -> None:
    f, _, w, _ = _make(cfg=_cfg(max_tries_per_day=1))
    w.add()
    await f.tick(T0)
    await f.tick(T0 + 11 * MIN)
    await f.tick(T0 + 30 * MIN)
    assert [r["status"] for r in w.rows] == ["FAILED"]


# --- mode reset -----------------------------------------------------------------------------


async def test_mode_is_reset_to_alert_while_the_file_switch_is_off() -> None:
    f, store, _, _ = _make(cfg=_cfg(enabled=False))
    await f.tick(T0)
    assert store.state["mode"] == "alert"


async def test_mode_is_left_alone_while_the_file_switch_is_on() -> None:
    f, store, _, _ = _make()
    await f.tick(T0)
    assert store.state["mode"] == "fix"


async def test_no_mode_row_is_written_when_none_is_stored() -> None:
    f, store, _, _ = _make(state={}, cfg=_cfg(enabled=False))
    await f.tick(T0)
    assert store.state == {}


async def test_the_file_switch_is_re_read_every_tick() -> None:
    cfgs = [_cfg(), _cfg(enabled=False), _cfg()]
    f, store, w, _ = _make(reload=lambda: cfgs.pop(0))
    await f.tick(T0)
    assert store.state["mode"] == "fix"
    await f.tick(T0 + MIN)
    assert store.state["mode"] == "alert"
    w.add()
    await f.tick(T0 + 2 * MIN)  # file back on: still alert until a new confirm click
    assert store.state["mode"] == "alert" and w.rows == []


async def test_an_unreadable_config_is_a_closed_gate() -> None:
    def broken() -> Any:
        raise ValueError("made-up parse error")

    f, store, w, _ = _make(reload=broken)
    w.add()
    await f.tick(T0)
    assert w.rows == [] and store.state["mode"] == "alert"


# --- FixRequests: the race-safe insert ------------------------------------------------------


class _Conn:
    """Fake asyncpg connection over shared rows. The advisory lock is a real lock held until
    the transaction ends, and every statement yields so two callers interleave."""

    def __init__(self, shared: dict[str, Any]) -> None:
        self.shared = shared
        self.locked = False

    @asynccontextmanager
    async def transaction(self):
        try:
            yield
        finally:
            if self.locked:
                self.locked = False
                self.shared["lock"].release()

    async def execute(self, sql: str, *args: Any) -> None:
        await asyncio.sleep(0)
        self.shared["sql"].append(sql)
        if "pg_advisory_xact_lock" in sql:
            await self.shared["lock"].acquire()
            self.locked = True

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        await asyncio.sleep(0)
        self.shared["sql"].append(sql)
        if args[0] != 41:
            return None
        n = len(self.shared["rows"])
        return {"is_open": True, "tries": n, "busy": n > 0}

    async def fetchval(self, sql: str, *args: Any) -> Any:
        await asyncio.sleep(0)
        self.shared["sql"].append(sql)
        assert "INSERT INTO watcher_fix_requests" in sql
        self.shared["rows"].append(args)
        return len(self.shared["rows"])


class _Pool:
    def __init__(self) -> None:
        self.shared: dict[str, Any] = {"lock": asyncio.Lock(), "rows": [], "sql": []}

    @asynccontextmanager
    async def acquire(self):
        yield _Conn(self.shared)


async def test_the_insert_runs_under_the_advisory_lock() -> None:
    pool = _Pool()
    out = await fx.FixRequests(pool).request(41, ACTION, "watcher", T0, FixConfig(True))
    assert out == fx.Requested("created", 1)
    lock, state, insert = pool.shared["sql"]
    assert "pg_advisory_xact_lock" in lock
    assert "AS is_open" in state
    assert insert.lstrip().startswith("INSERT INTO watcher_fix_requests")
    assert pool.shared["rows"] == [(41, ACTION, "watcher", T0)]


async def test_two_callers_at_once_insert_one_row() -> None:
    pool = _Pool()
    req = fx.FixRequests(pool)
    out = await asyncio.gather(
        req.request(41, ACTION, "watcher", T0, FixConfig(True)),
        req.request(41, ACTION, "dashboard", T0, FixConfig(True)),
    )
    assert sorted(o.outcome for o in out) == ["busy", "created"]
    assert len(pool.shared["rows"]) == 1


async def test_unknown_incident_inserts_nothing() -> None:
    pool = _Pool()
    out = await fx.FixRequests(pool).request(999, ACTION, "watcher", T0, FixConfig(True))
    assert out == fx.Requested("no_incident") and pool.shared["rows"] == []


def test_no_statement_writes_anything_but_the_fix_requests_table() -> None:
    sqls = [v for k, v in vars(fx).items() if k.endswith("_SQL")]
    assert len(sqls) >= 6
    for sql in sqls:
        flat = " ".join(sql.split()).upper()
        for verb in ("INSERT INTO ", "UPDATE "):
            for tail in flat.split(verb)[1:]:
                assert tail.startswith("WATCHER_FIX_REQUESTS"), sql
        assert "DELETE" not in flat


# --- wiring into the watcher loop -----------------------------------------------------------


class _LoopStore:
    def __init__(self) -> None:
        self.beats = 0
        self.runs = 0

    async def upsert(self, f: Any, now: datetime) -> str:
        return "opened"

    async def resolve_absent(self, r: Any, now: datetime, n: int) -> list[Any]:
        return []

    async def record_run(self, r: Any, now: datetime) -> None:
        self.runs += 1

    async def heartbeat(self, now: datetime) -> None:
        self.beats += 1

    async def unsent(self, severity: str) -> list[Any]:
        return []

    async def open_rows(self) -> list[Any]:
        return []

    async def get_state(self, key: str) -> str | None:
        return None

    async def set_state(self, key: str, value: str) -> None:
        pass

    async def close(self) -> None:
        pass


class _OkDB:
    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return []


class _Check:
    id = "fake.check"
    group = "fake"
    interval_s = 0

    async def fetch(self, db: Any, ctx: Any) -> dict[str, Any]:
        return {}

    def evaluate(self, data: Any, ctx: Any) -> list[Any]:
        return []


async def _loop(tick: Any, ticks: int = 3) -> tuple[_LoopStore, list[Any]]:
    store = _LoopStore()
    made: list[Any] = []

    class F:
        def __init__(self, s: Any) -> None:
            self.store = s

        async def tick(self, now: datetime) -> None:
            await tick(store)

    def make_fixer(s: Any, notifier: Any) -> Any:
        assert isinstance(notifier, WatcherNotifier)
        made.append(F(s))
        return made[-1]

    async def connect() -> Any:
        return _OkDB()

    async def connect_store() -> Any:
        return store

    async def sleep(_s: float) -> None:
        pass

    async def send(_t: str) -> bool:
        return True

    await wmain.run_loop(
        load_watcher_config(),
        connect=connect,
        connect_store=connect_store,
        send=send,
        checks=[_Check()],
        sleep=sleep,
        max_ticks=ticks,
        make_fixer=make_fixer,
    )
    return store, made


async def test_the_loop_builds_one_fixer_and_ticks_it_after_the_heartbeat() -> None:
    seen: list[int] = []

    async def tick(store: _LoopStore) -> None:
        seen.append(store.beats)

    _, made = await _loop(tick)
    assert seen == [1, 2, 3] and len(made) == 1


async def test_a_raising_fixer_stops_nothing() -> None:
    async def tick(store: _LoopStore) -> None:
        raise RuntimeError("made-up fixer failure")

    store, _ = await _loop(tick)
    assert store.beats == 3 and store.runs == 3


async def test_a_hanging_fixer_is_cut_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wmain, "FIXER_TIMEOUT_S", 0.05)

    async def tick(store: _LoopStore) -> None:
        await asyncio.Event().wait()

    store, _ = await asyncio.wait_for(_loop(tick), timeout=5)
    assert store.beats == 3


async def test_cancellation_propagates_out_of_the_fixer() -> None:
    async def tick(store: _LoopStore) -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _loop(tick)


def test_dry_run_never_constructs_or_ticks_the_fixer(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("the dry run touched the Fixer")

    async def connect() -> Any:
        return _OkDB()

    monkeypatch.setattr(fx.Fixer, "__init__", boom)
    monkeypatch.setattr(fx.Fixer, "tick", boom)
    monkeypatch.setattr(wmain, "_make_fixer", boom)
    monkeypatch.setattr(wmain, "_connect", connect)
    monkeypatch.setattr(wmain, "ALL_CHECKS", [_Check()])
    monkeypatch.setattr(wmain, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(wmain, "setup_logging", lambda *a, **k: None)
    assert wmain.main(["--dry-run"]) == 0
