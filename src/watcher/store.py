"""Watcher incident store: the only writer of the watcher's own rows.

Writes ``runtime_incidents`` (rows with ``source = 'watcher'`` only; engine rows are never
touched), ``watcher_check_runs``, ``watcher_state`` and the ``watcher`` row of
``engine_heartbeats``. Runs on the small writer pool from ``src.watcher.db``, which has a
single connection: no method here may acquire twice at once.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import asyncpg

from src.watcher.types import CheckResult, Finding, Severity

UpsertOutcome = Literal["opened", "seen", "muted"]


@dataclass(frozen=True)
class IncidentRow:
    id: int
    dedup_key: str
    check_id: str
    severity: str
    mode: str | None
    message: str
    created_at: datetime
    last_seen: datetime | None
    occurrences: int
    notified_at: datetime | None = None  # None = no alert was recorded as sent
    acknowledged_at: datetime | None = None
    lifecycle: str = "OPEN"  # OPEN, or RESOLVED for a short incident announced after it cleared


def _row(r: Any) -> IncidentRow:
    return IncidentRow(
        id=r["id"],
        dedup_key=r["dedup_key"],
        check_id=r["invariant_id"],
        severity=r["severity"],
        mode=r["mode"],
        message=r["message"],
        created_at=r["created_at"],
        last_seen=r["last_seen"],
        occurrences=r["occurrences"],
        notified_at=r.get("notified_at"),
        acknowledged_at=r.get("acknowledged_at"),
        lifecycle=r.get("lifecycle") or "OPEN",
    )


class IncidentStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @property
    def pool(self) -> asyncpg.Pool:
        return self._pool

    async def close(self) -> None:
        await self._pool.close()

    def terminate(self) -> None:
        self._pool.terminate()

    async def upsert(self, f: Finding, now: datetime) -> UpsertOutcome:
        """Open, re-see or mute one finding, in one transaction."""
        async with self._pool.acquire() as conn, conn.transaction():
            muted = await conn.fetchval(
                """
                SELECT 1 FROM runtime_incidents
                WHERE dedup_key = $1 AND lifecycle = 'NOT_A_BUG' AND source = 'watcher'
                  AND muted_until > $2
                LIMIT 1
                """,
                f.dedup_key,
                now,
            )
            if muted:
                return "muted"
            evidence = json.dumps(f.evidence, default=str)
            # Severity labels sort P1 < P2 < P3, so "$5 < severity" means a higher severity.
            # A re-sighting (or a watcher restart) never re-arms an alert already sent, except
            # on escalation: then notified_at is cleared so it is sent once at the new severity.
            # Severity is never lowered on an OPEN row. All right-hand sides read the old row.
            seen = await conn.fetchval(
                """
                UPDATE runtime_incidents
                SET last_seen = $2, occurrences = occurrences + 1, absent_runs = 0,
                    evidence = $3::jsonb, updated_at = $2, message = $4,
                    notified_at = CASE WHEN $5::text < severity THEN NULL ELSE notified_at END,
                    severity = CASE WHEN $5::text < severity THEN $5::text ELSE severity END
                WHERE dedup_key = $1 AND lifecycle = 'OPEN' AND source = 'watcher'
                RETURNING id
                """,
                f.dedup_key,
                now,
                evidence,
                f.message,
                f.severity,
            )
            if seen is not None:
                return "seen"
            await conn.fetchval(
                """
                INSERT INTO runtime_incidents
                    (dedup_key, invariant_id, severity, mode, message, evidence, source,
                     lifecycle, last_seen, created_at, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb, 'watcher', 'OPEN', $7, $7, $7)
                RETURNING id
                """,
                f.dedup_key,
                f.check_id,
                f.severity,
                f.mode,
                f.message,
                evidence,
                now,
            )
            return "opened"

    async def resolve_absent(
        self, result: CheckResult, now: datetime, clear_after_runs: int
    ) -> list[IncidentRow]:
        """Count one clean run for every OPEN row of this check not in ``result``.

        A row resolves once it has been absent ``clear_after_runs`` runs in a row
        (``upsert`` zeroes the counter on any sighting). An UNKNOWN run proves nothing, so it
        changes nothing.

        A run that did not really look (``judged`` False: gate closed, engine dead) closes its
        rows quietly, and in the same UPDATE marks the never-notified ones notified, so no batch
        or digest can later announce them as "already cleared" while the fault may still be there.
        """
        if result.status == "UNKNOWN":
            return []
        present = [f.dedup_key for f in result.findings]
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                UPDATE runtime_incidents
                SET absent_runs = absent_runs + 1,
                    lifecycle = CASE WHEN absent_runs + 1 >= $3 THEN 'RESOLVED' ELSE lifecycle END,
                    resolved_at = CASE WHEN absent_runs + 1 >= $3 THEN $4 ELSE resolved_at END,
                    notified_at = CASE WHEN absent_runs + 1 >= $3 AND $5::boolean
                                       THEN COALESCE(notified_at, $4) ELSE notified_at END,
                    updated_at = $4
                WHERE source = 'watcher' AND lifecycle = 'OPEN' AND invariant_id = $1
                  AND dedup_key <> ALL($2::text[])
                RETURNING id, dedup_key, invariant_id, severity, mode, message, created_at, last_seen, occurrences, notified_at, acknowledged_at, lifecycle
                """,
                result.check_id,
                present,
                clear_after_runs,
                now,
                not result.judged,
            )
        return [_row(r) for r in rows if r["lifecycle"] == "RESOLVED"]

    async def record_run(self, result: CheckResult, now: datetime) -> None:
        # A run that did not look must not leave an "OK" behind. A finding or UNKNOWN is kept:
        # it says something happened, and judged only qualifies a clean result.
        status = "NOT_JUDGED" if result.status == "OK" and not result.judged else result.status
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO watcher_check_runs
                    (check_id, grp, status, last_run, duration_ms, findings, detail)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (check_id) DO UPDATE
                    SET grp = EXCLUDED.grp, status = EXCLUDED.status,
                        last_run = EXCLUDED.last_run, duration_ms = EXCLUDED.duration_ms,
                        findings = EXCLUDED.findings, detail = EXCLUDED.detail
                """,
                result.check_id,
                result.group,
                status,
                now,
                result.duration_ms,
                len(result.findings),
                result.detail,
            )

    async def heartbeat(self, now: datetime) -> None:
        # Every reader of engine_heartbeats must exclude this row (engine_name <> 'watcher'): the
        # watcher keeps beating while the engine is frozen and would hide that from the launcher.
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO engine_heartbeats (engine_name, pid, status, last_beat)
                VALUES ('watcher', $1, 'ALIVE', $2)
                ON CONFLICT (engine_name) DO UPDATE
                    SET pid = EXCLUDED.pid, status = EXCLUDED.status, last_beat = EXCLUDED.last_beat
                """,
                os.getpid(),
                now,
            )

    async def unsent(self, severity: Severity) -> list[IncidentRow]:
        """Incidents the trader was never told about: every OPEN one, plus any that opened AND
        resolved today (IST) before a batch or digest went out, so a short fault is still
        announced once. Muted (NOT_A_BUG) rows and earlier days are never included."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, dedup_key, invariant_id, severity, mode, message, created_at, last_seen, occurrences, notified_at, acknowledged_at, lifecycle FROM runtime_incidents
                WHERE source = 'watcher' AND notified_at IS NULL AND severity = $1
                  AND (lifecycle = 'OPEN'
                       OR (lifecycle = 'RESOLVED'
                           AND (created_at AT TIME ZONE 'Asia/Kolkata')::date
                               = (NOW() AT TIME ZONE 'Asia/Kolkata')::date))
                ORDER BY id
                """,
                severity,
            )
        return [_row(r) for r in rows]

    async def mark_notified(self, ids: list[int], now: datetime) -> None:
        if not ids:
            return
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE runtime_incidents SET notified_at = $2
                WHERE id = ANY($1::bigint[]) AND source = 'watcher'
                """,
                ids,
                now,
            )

    async def open_rows(self) -> list[IncidentRow]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT id, dedup_key, invariant_id, severity, mode, message, created_at, last_seen, occurrences, notified_at, acknowledged_at, lifecycle FROM runtime_incidents
                WHERE source = 'watcher' AND lifecycle = 'OPEN'
                ORDER BY id
                """)
        return [_row(r) for r in rows]

    async def get_state(self, key: str) -> str | None:
        async with self._pool.acquire() as conn:
            val = await conn.fetchval("SELECT value FROM watcher_state WHERE key = $1", key)
        return None if val is None else str(val)

    async def set_state(self, key: str, value: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO watcher_state (key, value, updated_at) VALUES ($1, $2, NOW())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
                """,
                key,
                value,
            )
