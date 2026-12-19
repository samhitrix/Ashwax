"""Fix requests, watcher side: ask the engine to run a fix action, then report how it went.

The watcher never runs an action itself. ``Fixer.tick`` inserts PENDING rows into
``watcher_fix_requests`` (the engine claims and finishes them), fails requests the engine never
processed, and sends one Telegram message per finished request. ``FixRequests`` owns the SQL and
is shared with the dashboard's "Fix now" route, so both callers go through the same insert.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from src.infrastructure.logger import get_logger
from src.watcher.config import FixConfig, WatcherConfig
from src.watcher.notify import WatcherNotifier, fix_text
from src.watcher.settings import MODE_KEY, action_for, fix_allowed, get_mode
from src.watcher.store import IncidentStore

log = get_logger("watcher.fixer")

IST = ZoneInfo("Asia/Kolkata")
MAX_TRIES_CEILING = 5  # whatever the config says
STALE_AFTER = timedelta(minutes=10)
STALE_RESULT = "the engine did not process this request within 10 minutes"
# Total time one tick may spend sending Telegram messages; the watcher heartbeat waits for it.
SEND_BUDGET_S = 10.0

_LOCK_KEY = 0x6173687761666978  # any constant, the same for every process that inserts

_LOCK_SQL = "SELECT pg_advisory_xact_lock($1)"
# Tries and "busy" are counted over every incident row with the same dedup_key, so a fault that
# clears and reopens under a new id does not get a fresh set of tries.
_REQUEST_STATE_SQL = """
SELECT (i.lifecycle = 'OPEN' AND (i.muted_until IS NULL OR i.muted_until <= $2)) AS is_open,
       (SELECT count(*)
          FROM watcher_fix_requests r JOIN runtime_incidents o ON o.id = r.incident_id
         WHERE o.source = 'watcher' AND o.dedup_key = i.dedup_key
           AND r.created_at >= $3) AS tries,
       EXISTS (SELECT 1
          FROM watcher_fix_requests r JOIN runtime_incidents o ON o.id = r.incident_id
         WHERE o.source = 'watcher' AND o.dedup_key = i.dedup_key
           AND (r.status IN ('PENDING', 'RUNNING')
                OR (r.status = 'DONE' AND COALESCE(r.finished_at, r.created_at) > $4))) AS busy
  FROM runtime_incidents i
 WHERE i.id = $1 AND i.source = 'watcher'
"""
_INSERT_SQL = """
INSERT INTO watcher_fix_requests (incident_id, action, requested_by, created_at)
VALUES ($1, $2, $3, $4)
RETURNING id
"""
_EXPIRE_SQL = """
UPDATE watcher_fix_requests
   SET status = 'FAILED', finished_at = $1, result = $3
 WHERE status IN ('PENDING', 'RUNNING') AND created_at < $2
"""
_UNREPORTED_SQL = """
SELECT r.id, r.incident_id, r.action, r.status, r.created_at, r.finished_at, r.result,
       i.lifecycle, i.resolved_at, i.message,
       EXISTS (SELECT 1 FROM runtime_incidents o
                WHERE o.source = 'watcher' AND o.lifecycle = 'OPEN'
                  AND o.dedup_key = i.dedup_key AND o.id <> i.id) AS open_again,
       c.status AS run_status, c.last_run
  FROM watcher_fix_requests r
  LEFT JOIN runtime_incidents i ON i.id = r.incident_id AND i.source = 'watcher'
  LEFT JOIN watcher_check_runs c ON c.check_id = i.invariant_id
 WHERE r.status IN ('DONE', 'FAILED', 'REFUSED') AND r.outcome_notified_at IS NULL
 ORDER BY r.id
"""
_MARK_SQL = """
UPDATE watcher_fix_requests SET outcome_notified_at = $2
 WHERE id = $1 AND outcome_notified_at IS NULL
"""
_RECENT_SQL = """
SELECT id, incident_id, action, requested_by, status, created_at, finished_at, result,
       outcome_notified_at
  FROM watcher_fix_requests
 ORDER BY id DESC
 LIMIT $1
"""


@dataclass(frozen=True)
class Requested:
    """``outcome`` is created, no_incident, not_open, busy or tries_used."""

    outcome: str
    id: int | None = None


def ist_day_start(now: datetime) -> datetime:
    """Midnight IST of the IST day that contains ``now`` (tz-aware)."""
    return now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)


def max_tries(fix: FixConfig) -> int:
    return min(fix.max_tries_per_day, MAX_TRIES_CEILING)


def refusal(*, is_open: bool, tries: int, busy: bool, fix: FixConfig) -> str | None:
    """Why no request may be inserted for an incident in this state, or None if one may."""
    if not is_open:
        return "not_open"
    if busy:
        return "busy"
    if tries >= max_tries(fix):
        return "tries_used"
    return None


class FixRequests:
    """SQL access to ``watcher_fix_requests``."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def request(
        self, incident_id: int, action: str, requested_by: str, now: datetime, fix: FixConfig
    ) -> Requested:
        """Insert one PENDING request if the incident is open, idle and has a try left.

        The lock is taken in its own statement first: under READ COMMITTED the count that
        follows then sees the row a concurrent caller committed, so two callers cannot both
        insert.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(_LOCK_SQL, _LOCK_KEY)
            row = await conn.fetchrow(
                _REQUEST_STATE_SQL,
                incident_id,
                now,
                ist_day_start(now),
                now - timedelta(seconds=fix.verify_after_s),
            )
            if row is None:
                return Requested("no_incident")
            why = refusal(is_open=row["is_open"], tries=row["tries"], busy=row["busy"], fix=fix)
            if why is not None:
                return Requested(why)
            new_id = await conn.fetchval(_INSERT_SQL, incident_id, action, requested_by, now)
        return Requested("created", new_id)

    async def expire_stale(self, now: datetime) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(_EXPIRE_SQL, now, now - STALE_AFTER, STALE_RESULT)

    async def unreported(self) -> list[Mapping[str, Any]]:
        async with self._pool.acquire() as conn:
            return list(await conn.fetch(_UNREPORTED_SQL))

    async def mark_reported(self, request_id: int, now: datetime) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(_MARK_SQL, request_id, now)

    async def recent(self, limit: int) -> list[Mapping[str, Any]]:
        async with self._pool.acquire() as conn:
            return list(await conn.fetch(_RECENT_SQL, limit))


def _clean_run_confirms(row: Mapping[str, Any]) -> bool:
    """True while the check's stored run is the judged OK run that resolved this incident.

    The watcher resolves a row and records the run with the same timestamp, so equality tells an
    automatic resolve apart from one made by hand on the dashboard.
    """
    finished = row["finished_at"] or row["created_at"]
    return (
        row["status"] == "DONE"
        and row["lifecycle"] == "RESOLVED"
        and row["run_status"] == "OK"
        and row["last_run"] is not None
        and row["last_run"] == row["resolved_at"]
        and row["last_run"] > finished
    )


class Fixer:
    def __init__(
        self,
        store: IncidentStore,
        writer: FixRequests,
        cfg: WatcherConfig,
        notifier: WatcherNotifier,
        clock: Callable[[], float],
        *,
        reload: Callable[[], WatcherConfig] | None = None,
    ) -> None:
        """``clock`` is monotonic seconds. ``reload`` re-reads the config each tick, so switching
        ``fix.enabled`` off in the file takes effect without a restart."""
        self.store = store  # run_loop swaps store and writer when it rebuilds the writer pool
        self.writer = writer
        self._cfg = cfg
        self._reload = reload
        self._notifier = notifier
        self._clock = clock
        # In memory only: after a restart a missing entry reads as "not verified", never FIXED.
        self._confirmed: set[int] = set()
        self._sent: set[int] = set()  # message sent, outcome_notified_at not yet written

    async def tick(self, now: datetime) -> None:
        """Run once per watcher tick, after the check results are stored. Each step is isolated."""
        cfg = self._current_cfg()
        steps: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
            ("mode", lambda: self._reset_mode(cfg)),
            ("expire", lambda: self.writer.expire_stale(now)),
            ("report", lambda: self._report(cfg.fix, now)),
            ("request", lambda: self._request(cfg, now)),
        )
        for name, step in steps:
            try:
                await step()
            except Exception as exc:  # noqa: BLE001 - one failing step must not block the rest
                log.warning(
                    "watcher_fixer_step_failed", extra={"ctx": {"step": name, "err": repr(exc)}}
                )

    def _current_cfg(self) -> WatcherConfig:
        if self._reload is None:
            return self._cfg
        try:
            return self._reload()
        except Exception as exc:  # noqa: BLE001 - an unreadable config is a closed gate
            log.warning("watcher_fixer_config_unreadable", extra={"ctx": {"err": repr(exc)}})
            return replace(self._cfg, fix=FixConfig())

    async def _reset_mode(self, cfg: WatcherConfig) -> None:
        # Otherwise turning the file switch back on would re-arm Fix mode with no confirm click.
        if cfg.fix.enabled is not True and await get_mode(self.store) == "fix":
            await self.store.set_state(MODE_KEY, "alert")
            log.info("watcher_fix_mode_reset")

    async def _request(self, cfg: WatcherConfig, now: datetime) -> None:
        for inc in await self.store.open_rows():
            action = action_for(inc.check_id)
            if action is None or not await fix_allowed(cfg, self.store, action):
                continue
            made = await self.writer.request(inc.id, action, "watcher", now, cfg.fix)
            if made.outcome == "created":
                log.info(
                    "watcher_fix_requested",
                    extra={"ctx": {"request": made.id, "incident": inc.id, "action": action}},
                )

    async def _report(self, fix: FixConfig, now: datetime) -> None:
        rows = await self.writer.unreported()
        # Before any send: the confirming run is overwritten by the check's next run.
        self._confirmed |= {r["id"] for r in rows if _clean_run_confirms(r)}
        deadline = self._clock() + SEND_BUDGET_S
        for row in rows:
            outcome = self._outcome(row, fix, now)
            if outcome is None:
                continue
            if row["id"] not in self._sent:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return
                kind, result = outcome
                text = fix_text(kind, row["action"], row["incident_id"], row["message"], result)
                if not await self._notifier.send_fix(text, remaining):
                    return  # Telegram is failing: try again next tick
                self._sent.add(row["id"])
            await self.writer.mark_reported(row["id"], now)
            self._sent.discard(row["id"])
            self._confirmed.discard(row["id"])

    def _outcome(
        self, row: Mapping[str, Any], fix: FixConfig, now: datetime
    ) -> tuple[str, str] | None:
        """(message kind, result line) for a finished request, or None while it is too early."""
        if row["status"] == "REFUSED":
            return "FIX REFUSED", row["result"] or "the engine refused the request"
        if row["status"] == "FAILED":
            return "FIX FAILED", row["result"] or "the action failed"
        age = now - (row["finished_at"] or row["created_at"])
        if age < timedelta(seconds=fix.verify_after_s):
            return None
        ran = f"the action ran ({row['result']})" if row["result"] else "the action ran"
        lifecycle = row["lifecycle"]
        if lifecycle == "OPEN":
            return "FIX FAILED", f"{ran}, but the problem is still open"
        if lifecycle == "NOT_A_BUG":
            return "NOT VERIFIED", f"{ran}, but the incident was muted by hand"
        if lifecycle == "RESOLVED" and row["open_again"]:
            return "FIX FAILED", f"{ran}, the incident closed and the same problem is open again"
        if lifecycle == "RESOLVED" and row["id"] in self._confirmed:
            return "FIXED", f"{ran} and a clean run of the check closed the incident"
        return "NOT VERIFIED", f"{ran}, but no clean run of the check was seen closing the incident"
