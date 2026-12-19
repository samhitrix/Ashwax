"""Shared watcher types: findings, check context/result, and the Check/ReadDB protocols."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

Severity = Literal["P1", "P2", "P3"]
Mode = Literal["paper", "live", "system"]
Status = Literal["OK", "FINDING", "UNKNOWN"]


@dataclass(frozen=True)
class Finding:
    check_id: str
    severity: Severity
    mode: Mode
    subject: str  # e.g. "paper_trades#123", "loop:_crm_loop"
    message: str  # one line, starts with "PAPER " / "LIVE " / "SYSTEM "
    evidence: dict[str, Any]

    @property
    def dedup_key(self) -> str:
        return f"{self.check_id}:{self.mode}:{self.subject}"


@dataclass(frozen=True)
class CheckContext:
    now: datetime  # tz-aware, Asia/Kolkata
    trading_day: bool  # src.market.calendar.is_trading_day(now.date())
    in_session: bool  # trading_day and src.market.sessions.is_regular_session(now)
    cfg: dict[str, Any]  # this check's block from watcher.json "checks"
    loops: dict[str, Any] = field(default_factory=dict)  # watcher.json "loops" (name -> max_gap_s)


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    group: str
    status: Status
    findings: list[Finding]
    duration_ms: int
    detail: str = ""
    # False when the check did not really look at its faults this run (gate closed, engine dead):
    # an incident that resolves on such a run is resolved silently, never announced as CLEARED.
    judged: bool = True


class ReadDB(Protocol):
    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]: ...


class Check(Protocol):
    id: str
    group: str
    interval_s: int

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> dict[str, list[dict[str, Any]]]: ...

    def evaluate(
        self, data: dict[str, list[dict[str, Any]]], ctx: CheckContext
    ) -> list[Finding]: ...

    # Optional: ``judged(data, ctx) -> bool``. The runner treats a check without it as always judged.
