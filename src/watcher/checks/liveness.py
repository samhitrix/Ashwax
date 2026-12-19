"""Liveness checks (read-only): a dead engine, crashed or stalled engine loops, stale 5m candles
and failed Telegram sends.

``engine_heartbeats.orchestrator`` is written every 10 s by the engine's heartbeat loop;
``loop_status`` is mirrored by the same loop (``src.infrastructure.loop_watch``). ``updated_at``
in ``loop_status`` is the DB time of the last successful flush, NOT a loop's liveness: a stalled loop is judged
by ``last_tick`` (or ``started_at`` before its first tick). Rows left by an earlier engine
process keep their old ``pid`` and are never judged.

One fault must not send a dozen alerts: when the engine heartbeat itself is stale or missing,
``live.loop_dead`` and ``live.loop_stale`` stay quiet, because ``live.engine_heartbeat`` already
covers it. A missing config key raises KeyError, which ``run_check`` reports as UNKNOWN.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

from src.market import sessions
from src.watcher.checks._common import Rows, _at, _day_start, _evidence, _ist, _j
from src.watcher.types import CheckContext, Finding, ReadDB

_HEARTBEAT_SQL = (
    "SELECT engine_name, pid, last_beat FROM engine_heartbeats WHERE engine_name = 'orchestrator'"
)
_LOOP_SQL = (
    "SELECT loop_name, state, started_at, last_tick, ticks, last_error, pid, updated_at "
    "FROM loop_status"
)


def _base(name: str) -> str:
    """``_monitor_loop[1]`` -> ``_monitor_loop``."""
    return name.split("[", 1)[0]


def _engine(data: Rows, ctx: CheckContext) -> tuple[int, datetime] | None:
    """(pid, last_beat) of the running engine, or None when its heartbeat is missing or older
    than ``dead_s`` (then the loop checks report nothing: ``live.engine_heartbeat`` owns that
    fault)."""
    rows = data["engine_heartbeats"]
    dead = timedelta(seconds=ctx.cfg["dead_s"])
    if not rows or ctx.now - _ist(rows[0]["last_beat"]) > dead:
        return None
    return int(rows[0]["pid"]), _ist(rows[0]["last_beat"])


async def _fetch_engine_and_loops(db: ReadDB) -> Rows:
    return {
        "engine_heartbeats": await db.fetch(_HEARTBEAT_SQL),
        "loop_status": await db.fetch(_LOOP_SQL),
    }


def _process_age_s(pid: int) -> float | None:
    """Seconds since process ``pid`` started, or None when that cannot be read."""
    try:
        import psutil

        return float(time.time() - psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001 - no psutil, no such process or no access: no grace applies
        return None


class EngineHeartbeat:
    id = "live.engine_heartbeat"
    group = "live"
    interval_s = 60

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        return {"engine_heartbeats": await db.fetch(_HEARTBEAT_SQL)}

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        dead_s = ctx.cfg["dead_s"]
        rows = data["engine_heartbeats"]
        if not rows:
            return [self._finding("SYSTEM engine heartbeat row is missing", {"row": "missing"})]
        age = ctx.now - _ist(rows[0]["last_beat"])
        if age <= timedelta(seconds=dead_s):
            return []
        mins = int(age.total_seconds() // 60)
        return [
            self._finding(
                f"SYSTEM engine heartbeat is {mins} min old (last {_ist(rows[0]['last_beat']):%H:%M}); "
                f"the engine process (pid {rows[0]['pid']}) may still be running",
                {
                    "last_beat": _j(rows[0]["last_beat"]),
                    "age_s": int(age.total_seconds()),
                    "pid": rows[0]["pid"],
                },
            )
        ]

    def _finding(self, message: str, evidence: dict[str, Any]) -> Finding:
        return Finding(
            check_id=self.id,
            severity="P1",
            mode="system",
            subject="engine:heartbeat",
            message=message,
            evidence=evidence,
        )


class LoopDead:
    """A CRASHED loop is always a finding; an EXITED one is too, unless it is in ``one_shot``
    (loops that finish normally by design or return early when their feature is not set up)."""

    id = "live.loop_dead"
    group = "live"
    interval_s = 60

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        return await _fetch_engine_and_loops(db)

    def judged(self, data: Rows, ctx: CheckContext) -> bool:
        """Quiet while the engine heartbeat is dead: ``live.engine_heartbeat`` owns that fault."""
        return _engine(data, ctx) is not None

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        one_shot = set(ctx.cfg["one_shot"])
        engine = _engine(data, ctx)
        if engine is None:
            return []
        pid = engine[0]
        out: list[Finding] = []
        for r in data["loop_status"]:
            if r["pid"] != pid or r["state"] not in ("CRASHED", "EXITED"):
                continue
            name = r["loop_name"]
            if r["state"] == "EXITED" and _base(name) in one_shot:
                continue
            what = "crashed" if r["state"] == "CRASHED" else "exited"
            err = f": {str(r['last_error'])[:120]}" if r.get("last_error") else ""
            out.append(
                Finding(
                    check_id=self.id,
                    severity="P1",
                    mode="system",
                    subject=f"loop:{name}",
                    message=f"SYSTEM engine loop {name} {what}{err}",
                    evidence=_evidence(r),
                )
            )
        return out


class LoopStale:
    """A configured loop whose newest tick is older than its ``max_gap_s``, or that has no row.

    Only RUNNING rows of the live engine process are judged: a CRASHED/EXITED loop is
    ``live.loop_dead``'s business (or a one-shot that finished by design)."""

    id = "live.loop_stale"
    group = "live"
    interval_s = 60

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        return await _fetch_engine_and_loops(db)

    def judged(self, data: Rows, ctx: CheckContext) -> bool:
        """False whenever ``evaluate`` swaps the loop findings for nothing or for the recorder
        finding (engine dead, still starting, loop_status frozen), or skips a loop that is not
        RUNNING (CRASHED, or EXITED when not conditional): ``live.loop_dead`` owns that."""
        engine = _engine(data, ctx)
        if engine is None:
            return False
        pid, last_beat = engine
        rows = [r for r in data["loop_status"] if r["pid"] == pid]
        if not rows:
            return False
        newest = max(_ist(r["updated_at"]) for r in rows)
        if last_beat - newest > timedelta(seconds=ctx.cfg["recorder_lag_s"]):
            return False
        conditional = set(ctx.cfg["conditional"])
        for r in rows:
            name = _base(r["loop_name"])
            if name not in ctx.loops or r["state"] == "RUNNING":
                continue
            if r["state"] == "EXITED" and name in conditional:
                continue  # exits by design when its feature is off
            return False
        return True

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        if not ctx.loops:
            raise ValueError('watcher.json "loops" is empty: nothing to judge')
        conditional = set(ctx.cfg["conditional"])
        grace = ctx.cfg["start_grace_s"]
        lag_limit = timedelta(seconds=ctx.cfg["recorder_lag_s"])
        engine = _engine(data, ctx)
        if engine is None:
            return []
        pid, last_beat = engine
        rows = [r for r in data["loop_status"] if r["pid"] == pid]
        if not rows:
            age = _process_age_s(pid)
            if age is not None and age < grace:
                return []  # engine is still starting: its first flush has not landed
            return [
                self._recorder_finding(
                    pid, "the engine is alive but loop_status has no rows for it"
                )
            ]
        # loop_status is a mirror written by the heartbeat loop. If its newest flush lags the
        # heartbeat, the mirror is frozen (flush failing): every loop would look stalled.
        newest = max(_ist(r["updated_at"]) for r in rows)
        if last_beat - newest > lag_limit:
            lag = int((last_beat - newest).total_seconds())
            return [
                self._recorder_finding(
                    pid,
                    f"loop_status was last written {lag} s before the last heartbeat",
                    {"lag_s": lag, "newest_updated_at": _j(newest)},
                )
            ]
        # Money is at risk until the F&O close (15:45), not only the equity close: a stuck loop
        # with open options between 15:30 and 15:45 still matters.
        fo_open = _at(ctx.now.date(), sessions.regular_open("nse_fo")) <= ctx.now
        fo_open = fo_open and ctx.now <= _at(ctx.now.date(), sessions.regular_close("nse_fo"))
        severity = "P1" if ctx.trading_day and fo_open else "P2"
        out: list[Finding] = []
        for name, spec in ctx.loops.items():
            max_gap_s = spec["max_gap_s"]
            mine = [r for r in rows if _base(r["loop_name"]) == name]
            if not mine:
                if name not in conditional:
                    out.append(
                        self._finding(
                            severity,
                            name,
                            f"SYSTEM engine loop {name} has no loop_status row",
                            {"max_gap_s": max_gap_s},
                        )
                    )
                continue
            for r in mine:
                if r["state"] != "RUNNING":
                    continue
                # Age at the last heartbeat, never at now: the mirror freezes with the heartbeat.
                last = r["last_tick"] or r["started_at"]
                age_s = int((last_beat - _ist(last)).total_seconds()) if last else None
                if age_s is not None and age_s <= max_gap_s:
                    continue
                since = "no tick or start time" if age_s is None else f"no tick for {age_s} s"
                out.append(
                    self._finding(
                        severity,
                        r["loop_name"],
                        f"SYSTEM engine loop {r['loop_name']} stalled: {since} (limit {max_gap_s} s)",
                        {**_evidence(r), "age_s": age_s, "max_gap_s": max_gap_s},
                    )
                )
        return out

    def _recorder_finding(self, pid: int, why: str, extra: dict[str, Any] | None = None) -> Finding:
        return Finding(
            check_id=self.id,
            severity="P2",
            mode="system",
            subject="loop_recorder",
            message=f"SYSTEM loop recorder not reporting: {why} (loops cannot be judged)",
            evidence={"engine_pid": pid, **(extra or {})},
        )

    def _finding(self, severity: Any, name: str, message: str, evidence: dict[str, Any]) -> Finding:
        return Finding(
            check_id=self.id,
            severity=severity,
            mode="system",
            subject=f"loop:{name}",
            message=message,
            evidence=evidence,
        )


class CandlesStale:
    """Newest 5m bar of today older than ``stale_minutes``.

    ``ts`` is the bar START, so a healthy newest bar is already 5-10 min old plus the ingest
    delay (the engine fetches each just-closed bar at the next 5-min boundary +8 s; one fetch
    cycle takes about 165 s, or about 650 s when Kite is slow). Judged only from
    open + 5 min + ``stale_minutes`` (before that the newest bar is still yesterday's) until the
    engine's own 5m scan stops (``sessions.exit_only_start()``)."""

    id = "live.candles_stale"
    group = "live"
    interval_s = 120

    def _judged(self, ctx: CheckContext) -> bool:
        if not (ctx.trading_day and ctx.in_session):
            return False
        first = _at(ctx.now.date(), sessions.regular_open()) + timedelta(
            minutes=5 + ctx.cfg["stale_minutes"]
        )
        return first < ctx.now <= _at(ctx.now.date(), sessions.exit_only_start())

    def judged(self, data: Rows, ctx: CheckContext) -> bool:
        return self._judged(ctx)

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        if not self._judged(ctx):
            return {}
        # Bounded by ts so the (symbol, timeframe, ts) index is only walked for today's bars.
        return {
            "ohlcv_candles": await db.fetch(
                "SELECT max(ts) AS newest FROM ohlcv_candles WHERE timeframe = '5m' AND ts >= $1",
                _day_start(ctx),
            )
        }

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        if not self._judged(ctx):
            return []
        newest = data["ohlcv_candles"][0]["newest"] if data.get("ohlcv_candles") else None
        limit = ctx.cfg["stale_minutes"]
        if newest is None:
            age_min: int | None = None
            text = f"SYSTEM no 5m bar today ({limit} min limit)"
        else:
            age = ctx.now - _ist(newest)
            age_min = int(age.total_seconds() // 60)
            if age <= timedelta(minutes=limit):
                return []
            text = f"SYSTEM newest 5m bar is {age_min} min old ({limit} min limit)"
        return [
            Finding(
                check_id=self.id,
                severity="P1",
                mode="system",
                subject="candles:5m",
                message=text,
                evidence={"newest_ts": _j(newest), "age_min": age_min, "stale_minutes": limit},
            )
        ]


class TelegramFailures:
    """``notifications_sent`` rows with ``status = 'FAILED'`` (the notifier writes SENT or
    FAILED) inside the window. Evidence is ids and counts only, never the message body."""

    id = "live.telegram_failures"
    group = "live"
    interval_s = 300

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        since: datetime = ctx.now - timedelta(minutes=ctx.cfg["window_minutes"])
        return {
            "notifications_sent": await db.fetch(
                "SELECT id, kind, created_at, left(error, 80) AS error FROM notifications_sent "
                "WHERE status = 'FAILED' AND created_at >= $1 ORDER BY id",
                since,
            )
        }

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        rows = data["notifications_sent"]
        if not rows:
            return []
        kinds: dict[str, int] = {}
        for r in rows:
            kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
        window = ctx.cfg["window_minutes"]
        last = rows[-1]
        return [
            Finding(
                check_id=self.id,
                severity="P2",
                mode="system",
                subject="telegram:failed",
                message=(
                    f"SYSTEM {len(rows)} Telegram message(s) failed to send in the last "
                    f"{window} min ({', '.join(f'{k} x{n}' for k, n in sorted(kinds.items()))}); "
                    f"last error: {last.get('error') or 'none recorded'}"
                ),
                evidence={
                    "count": len(rows),
                    "ids": [r["id"] for r in rows],
                    "kinds": kinds,
                    "last_error": last.get("error"),
                },
            )
        ]
